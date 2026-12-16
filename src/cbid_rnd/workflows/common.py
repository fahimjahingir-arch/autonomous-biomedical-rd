"""Helpers shared by workflow handlers."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ..gateway import ContextItem, InvocationFailed, InvokeSpec
from ..providers.router import ExecutionOutcome
from ..scheduler import Context, PermanentTaskError, RetryableTaskError
from ..task_queue import Task
from .roles import system_for
from .sources import ClinicalTrials, Crossref, EuropePMC, HttpClient, OpenFDA, PubMed


def workspace_for(ctx: Context, task: Task) -> Path:
    """Isolated scratch directory per task (providers run here, never in the repo root)."""
    p = ctx.settings.path("system.workspaces_dir") / task.id
    p.mkdir(parents=True, exist_ok=True)
    return p


def call_model(
    ctx: Context,
    task: Task,
    instructions: str,
    *,
    items: list[ContextItem] | None = None,
    schema: dict | None = None,
    purpose: str | None = None,
    role: str | None = None,
    preferred: str | None = None,
    exclude: str | None = None,
    allow_fallback: bool | None = None,
    tools: list[str] | None = None,
    checkpoint: str | None = None,
    cache_namespace: str = "model_result",
) -> ExecutionOutcome:
    """The only model entry point for workflows: delegates to ctx.gateway (policy enforcement)."""
    role = role or task.role
    spec = InvokeSpec(
        purpose=purpose or task.kind,
        instructions=instructions,
        system=system_for(role),
        items=list(items or []),
        schema=schema,
        role=role,
        preferred=preferred or task.provider_pref,
        exclude=exclude,
        allow_fallback=task.allow_fallback if allow_fallback is None else allow_fallback,
        tools=list(tools or []),
        checkpoint=checkpoint,
        cache_namespace=cache_namespace,
        timeout_s=task.timeout_s,
    )
    try:
        return ctx.gateway.invoke(spec, task_id=task.id, task_kind=task.kind, workdir=workspace_for(ctx, task))
    except InvocationFailed as e:
        raise RetryableTaskError(str(e)) from e


def require(payload: dict, *keys: str) -> None:
    missing = [k for k in keys if k not in payload or payload[k] in (None, "")]
    if missing:
        raise PermanentTaskError(f"payload missing {missing}")


def http_client(ctx: Context) -> HttpClient:
    if "http" in ctx.extras:
        return ctx.extras["http"]
    s = ctx.settings
    pol = ctx.policy
    ttls = (
        {
            "source_retrieval": pol.get("cache.source_retrieval_ttl_s"),
            "citation_metadata": pol.get("cache.citation_metadata_ttl_s"),
            "competition_page": pol.get("cache.competition_page_ttl_s"),
        }
        if pol
        else {}
    )
    client = HttpClient(
        s.get("research.user_agent"),
        s.get("research.min_request_interval_s", 0.4),
        s.get("research.http_timeout_s", 45),
        db=ctx.db,
        cache=ctx.cache,
        ttls=ttls,
    )
    ctx.extras["http"] = client
    return client


def sources(ctx: Context) -> dict[str, Any]:
    http = http_client(ctx)
    return {
        "pubmed": PubMed(http, ctx.settings.secret("NCBI_API_KEY"), ctx.settings.secret("NCBI_EMAIL")),
        "europepmc": EuropePMC(http),
        "crossref": Crossref(http),
        "clinicaltrials": ClinicalTrials(http),
        "openfda": OpenFDA(http),
    }


_WS = re.compile(r"\s+")


def normalize_ws(text: str) -> str:
    return _WS.sub(" ", (text or "")).strip().lower()


def quote_supported(quote: str, source_text: str) -> bool:
    """Anti-fabrication check: the quoted evidence must appear verbatim (whitespace/case-insensitive)."""
    q = normalize_ws(quote)
    return len(q) >= 12 and q in normalize_ws(source_text)


def slugify(text: str, max_len: int = 48) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:max_len].rstrip("-") or "item"
