"""Application factory: wires settings, database, queue, router, approvals and handlers."""

from __future__ import annotations

from pathlib import Path

from .approvals import ApprovalManager
from .config import Settings, deep_merge, load_settings
from .db import Database
from .gateway import Cache, ModelGateway
from .logging_setup import setup_logging
from .models import TaskSpec
from .policy import ContextPolicy, load_policy
from .providers import Provider, ProviderRouter
from .scheduler import Context, Scheduler
from .task_queue import TaskQueue


def apply_policy(settings: Settings, policy: ContextPolicy) -> None:
    """The machine-readable policy is the single source of truth for these runtime limits."""
    settings.data = deep_merge(
        settings.data,
        {
            "scheduler": {
                "max_attempts": policy.get("retries.max_attempts"),
                "max_delegation_depth": policy.get("delegation.max_depth"),
                "max_children_per_task": policy.get("delegation.max_children_per_task"),
            }
        },
    )


def build_context(
    settings: Settings | None = None,
    providers: dict[str, Provider] | None = None,
    root: Path | None = None,
    extras: dict | None = None,
    policy: ContextPolicy | None = None,
) -> Context:
    settings = settings or load_settings(root)
    policy = policy or load_policy(settings.root)  # invalid policy -> PolicyError at startup
    apply_policy(settings, policy)
    settings.ensure_dirs()
    setup_logging(settings.log_dir)
    db = Database(settings.db_path)
    db.migrate()
    approvals = ApprovalManager(db, settings.get("approvals.default_ttl_hours", 72))
    queue = TaskQueue(db, settings, approvals)
    router = ProviderRouter(settings, db, providers)
    cache = Cache(db)
    gateway = ModelGateway(db, policy, router, cache, checkpoint_store=queue)
    return Context(settings, db, queue, router, approvals, extras or {}, policy=policy, gateway=gateway, cache=cache)


def build_scheduler(ctx: Context) -> Scheduler:
    from .workflows import HANDLERS

    return Scheduler(ctx, HANDLERS)


def install_default_recurring(ctx: Context) -> None:
    """Scheduled reports and planning. Safe to call repeatedly."""
    ctx.queue.add_recurring("daily_report", 86400, TaskSpec("daily_report", "Daily report", priority=70))
    ctx.queue.add_recurring("weekly_report", 7 * 86400, TaskSpec("weekly_report", "Weekly report", priority=70))
    ctx.queue.add_recurring(
        "director_plan",
        6 * 3600,
        TaskSpec(
            "director_plan",
            "Research Director planning round",
            role="research_director",
            priority=80,
            payload={"max_new": 3},
        ),
    )
