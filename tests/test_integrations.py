"""Gmail and Telegram integrations (mock transports, no credentials) and the CLI."""

from __future__ import annotations

import json
import os

import pytest

from cbid_rnd.integrations.gmail import (
    DryRunGmailTransport,
    MockGmailTransport,
    OutreachError,
    OutreachManager,
    categorize_reply,
    detect_phi,
)
from cbid_rnd.integrations.telegram import HttpTelegramTransport, MockTelegramTransport, TelegramBot
from cbid_rnd.models import TaskSpec
from conftest import ScriptedProvider, make_ctx

BODY = (
    "Dear Dr. Rivera,\n\nI am an undergraduate biomedical engineering student at Example University exploring early "
    "sepsis recognition in emergency departments. Your published work on ED triage is directly relevant. Would "
    "you be open to a 20-minute conversation about current workflow limitations?\n\nThank you,\nAlex Student"
)


@pytest.fixture
def gctx(root):
    c = make_ctx(root, {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")})
    t = MockGmailTransport()
    return c, t, OutreachManager(c.db, c.approvals, t, max_drafts_per_day=3)


def contact(om, email="rivera@hospital.example.org"):
    return om.add_contact(
        "Dr. A. Rivera",
        email,
        "https://hospital.example.org/faculty/rivera",
        affiliation="Example Hospital",
        role="Emergency physician",
    )


# --- Gmail ------------------------------------------------------------------------------------------
def test_contact_dedupe_and_validation(gctx):
    c, t, om = gctx
    a = contact(om)
    assert contact(om, "  RIVERA@hospital.example.org ") == a
    with pytest.raises(OutreachError, match="source_url"):
        om.add_contact("X", "x@y.org", "not-a-url")
    with pytest.raises(OutreachError, match="invalid email"):
        om.add_contact("X", "nope", "https://a.org")


def test_send_requires_approval_and_happens_once(gctx):
    c, t, om = gctx
    comm = om.propose_message(contact(om), "Sepsis workflow question", BODY)
    assert om.propose_message(contact(om), "Sepsis workflow question", BODY) == comm  # idempotent
    with pytest.raises(OutreachError, match="not approved"):
        om.send(comm)
    assert t.sent == []
    aid = c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,))
    c.approvals.approve(aid, "human:test")
    r = om.send(comm)
    assert r["status"] == "sent" and len(t.sent) == 1
    assert om.send(comm)["status"] == "already_sent" and len(t.sent) == 1  # duplicate-send guard


def test_tampered_message_refused(gctx):
    c, t, om = gctx
    comm = om.propose_message(contact(om), "Question", BODY)
    c.approvals.approve(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "human")
    c.db.execute("UPDATE communications SET body=? WHERE id=?", (BODY + "\nP.S. send money", comm))
    with pytest.raises(OutreachError, match="not approved"):
        om.send(comm)
    assert t.sent == []


def test_failed_send_not_retried_automatically(gctx):
    c, t, om = gctx
    comm = om.propose_message(contact(om), "Question", BODY)
    c.approvals.approve(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "human")
    t.fail_next_send = True
    with pytest.raises(RuntimeError):
        om.send(comm)
    with pytest.raises(OutreachError):  # approval is now 'failed' -> needs a fresh human decision
        om.send(comm)
    assert t.sent == []


def test_rejection_marks_communication(gctx):
    c, t, om = gctx
    comm = om.propose_message(contact(om), "Question", BODY)
    c.approvals.reject(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "human", "tone")
    assert c.db.scalar("SELECT status FROM communications WHERE id=?", (comm,)) == "rejected"


@pytest.mark.parametrize(
    "body, match",
    [
        ("Patient name: John, MRN: 1234567", "patient-identifiable"),
        ("As we discussed at the conference, " + BODY, "familiarity"),
        ("Writing on behalf of Johns Hopkins CBID. " + BODY, "familiarity"),
        ("I am a physician researching this area. " + BODY, "familiarity"),
    ],
)
def test_drafting_guards(gctx, body, match):
    c, t, om = gctx
    with pytest.raises(OutreachError, match=match):
        om.propose_message(contact(om), "Hi", body)


def test_configured_forbidden_patterns(gctx):
    c, t, _ = gctx
    om = OutreachManager(c.db, c.approvals, t, forbidden_patterns=[r"(?i)\bdr\.? alex student\b"])
    with pytest.raises(OutreachError, match="familiarity"):
        om.propose_message(contact(om), "Hi", BODY.replace("Alex Student", "Dr. Alex Student"))


def test_daily_cap_and_do_not_contact(gctx):
    c, t, om = gctx
    for i in range(3):
        om.propose_message(contact(om, f"d{i}@h.example.org"), f"Q{i}", BODY)
    with pytest.raises(OutreachError, match="cap"):
        om.propose_message(contact(om, "d9@h.example.org"), "Q9", BODY)
    om.mark_do_not_contact(contact(om, "d0@h.example.org"))
    c.db.execute("DELETE FROM communications")
    with pytest.raises(OutreachError, match="do-not-contact"):
        om.propose_message(contact(om, "d0@h.example.org"), "again", BODY)


def test_reply_sync_categorize_redact_notify(gctx):
    c, t, om = gctx
    k = contact(om)
    comm = om.propose_message(k, "Question", BODY)
    c.approvals.approve(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "human")
    thread = om.send(comm)["thread_id"]
    t.add_reply(
        thread,
        "rivera@hospital.example.org",
        "Happy to talk. Our biggest problem is alert fatigue. E.g. patient DOB: 01/02/1950 had 14 alerts.",
    )
    new = om.sync_replies()
    assert len(new) == 1 and new[0]["category"] == "interested" and new[0]["phi_redacted"]
    stored = c.db.scalar("SELECT body FROM communications WHERE direction='inbound'")
    assert "01/02/1950" not in stored and "alert fatigue" not in stored and "body not stored" in stored
    assert om.sync_replies() == []  # idempotent
    assert c.db.scalar("SELECT count(*) FROM notifications WHERE event_type='clinical_reply'") == 1
    fids = om.record_feedback(new[0]["communication_id"], ["Alert fatigue is the main barrier in ED sepsis screening"])
    assert c.db.scalar("SELECT evidence_level FROM findings WHERE id=?", (fids[0],)) == "clinician_feedback"
    with pytest.raises(OutreachError):
        om.record_feedback(comm, ["feedback from an outbound message is not feedback"])


def test_unsubscribe_sets_do_not_contact(gctx):
    c, t, om = gctx
    k = contact(om)
    comm = om.propose_message(k, "Q", BODY)
    c.approvals.approve(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "h")
    t.add_reply(om.send(comm)["thread_id"], "rivera@x.org", "Please remove me from your list.")
    om.sync_replies()
    assert c.db.scalar("SELECT do_not_contact FROM contacts WHERE id=?", (k,)) == 1


def test_dry_run_transport_sends_nothing(root, tmp_path):
    c = make_ctx(root, {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")})
    dr = DryRunGmailTransport(tmp_path)
    om = OutreachManager(c.db, c.approvals, dr)
    comm = om.propose_message(contact(om), "Q", BODY)
    c.approvals.approve(c.db.scalar("SELECT approval_id FROM communications WHERE id=?", (comm,)), "h")
    r = om.send(comm)
    assert r["transport"] == "dry_run" and r["external_id"].startswith("dryrun-")
    assert "NOT SENT" in (tmp_path / "gmail_dry_run.jsonl").read_text()


def test_categorize_and_phi_helpers():
    assert categorize_reply("I'm out of office until Monday") == "out_of_office"
    assert categorize_reply("Unfortunately I don't have bandwidth") == "declined"
    assert categorize_reply("What institution are you with?") == "question"
    assert detect_phi("SSN 123-45-6789") == ["ssn"]


# --- Telegram ---------------------------------------------------------------------------------------
def upd(uid, text, n=1):
    return {"update_id": n, "message": {"from": {"id": uid}, "chat": {"id": uid}, "text": text}}


@pytest.fixture
def bot(root):
    c = make_ctx(
        root,
        {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")},
        extra={"telegram": {"allowed_user_ids": [42]}},
    )
    t = MockTelegramTransport()
    return c, t, TelegramBot(c, t)


def test_unauthorized_users_ignored_and_audited(bot):
    c, t, b = bot
    assert b.handle_update(upd(666, "/pause")) is None
    assert t.sent == [] and not c.queue.is_paused()
    assert c.db.scalar("SELECT count(*) FROM audit_log WHERE action='telegram.unauthorized'") == 1


def test_empty_allowlist_refuses_everyone(root):
    c = make_ctx(root, {"claude": ScriptedProvider("claude"), "codex": ScriptedProvider("codex")})
    t = MockTelegramTransport()
    assert TelegramBot(c, t).handle_update(upd(42, "/status")) is None and t.sent == []


@pytest.mark.parametrize(
    "cmd",
    [
        "/status",
        "/projects",
        "/tasks",
        "/progress",
        "/report",
        "/approvals",
        "/errors",
        "/providers",
        "/budget",
        "/metrics",
        "/help",
        "/nonsense",
    ],
)
def test_all_commands_respond(bot, cmd):
    c, t, b = bot
    reply = b.handle_update(upd(42, cmd))
    assert reply and t.sent[-1][0] == 42 and len(t.sent[-1][1]) <= 3900


def test_approve_reject_pause_resume(bot):
    c, t, b = bot
    tid = c.queue.enqueue(TaskSpec("echo", "submit entry", requires_approval="competition_submission"))
    aid = c.approvals.pending()[0].id
    assert "Approved" in b.handle_update(upd(42, f"/approve {aid} looks good"))
    assert c.queue.get(tid).status == "pending"
    assert "Error" in b.handle_update(upd(42, f"/approve {aid}"))  # not pending anymore
    assert "usage" in b.handle_update(upd(42, "/reject"))
    b.handle_update(upd(42, "/pause"))
    assert c.queue.is_paused()
    b.handle_update(upd(42, "/resume"))
    assert not c.queue.is_paused()
    assert c.db.scalar("SELECT decided_by FROM approvals WHERE id=?", (aid,)) == "telegram:42"


def test_offset_persisted_so_commands_never_replay(bot):
    c, t, b = bot
    c.queue.enqueue(TaskSpec("echo", "x", requires_approval="external_commitment"))
    aid = c.approvals.pending()[0].id
    t.updates = [upd(42, f"/approve {aid}", n=7)]
    assert b.poll_once() == 1
    assert c.db.get_state("telegram_offset") == "8"
    t.updates = [upd(42, f"/approve {aid}", n=7)]  # Telegram redelivers an old update
    b.poll_once()
    assert sum("Approved" in m for _, m in t.sent) == 1


def test_notifications_flushed_once(bot):
    c, t, b = bot
    c.approvals.request("financial_expenditure", "Buy sensor ($40)", {"usd": 40}, requested_by="eng")
    assert b.flush_notifications() == 1 and "Buy sensor" in t.sent[-1][1]
    assert b.flush_notifications() == 0


def test_http_transport_validates_token_and_hides_it():
    with pytest.raises(ValueError):
        HttpTelegramTransport("")
    tr = HttpTelegramTransport("123456:" + "A" * 35)
    assert "123456:" not in repr(tr.__dict__.get("timeout_s"))


# --- CLI ----------------------------------------------------------------------------------------------
def test_cli_end_to_end(root, monkeypatch, capsys):
    from cbid_rnd.cli import main

    monkeypatch.setenv("CBID_ROOT", str(root))
    assert main(["init"]) == 0
    assert main(["task", "add", "echo", "cli echo", "--payload", '{"message": "hi"}', "--priority", "99"]) == 0
    tid = json.loads(capsys.readouterr().out.split("}\n", 1)[1])["task_id"]
    assert main(["pause"]) == 0
    assert main(["run", "--max-tasks", "1"]) == 0
    assert '"executed": 0' in capsys.readouterr().out
    assert main(["resume"]) == 0
    assert main(["run", "--max-tasks", "1"]) == 0
    assert main(["task", "show", tid]) == 0
    assert '"echo": "hi"' in capsys.readouterr().out
    for cmd in (
        ["status"],
        ["integrity"],
        ["metrics"],
        ["policy"],
        ["cache", "stats"],
        ["providers"],
        ["approvals", "list"],
        ["projects"],
        ["audit"],
        ["notifications"],
        ["recover"],
        ["backup"],
        ["manifest", tid],
        ["funnel"],
        ["funnel", "needs"],
        ["effort"],
        ["worklog"],
        ["worklog", "add", "--minutes", "5", "--activity", "test"],
    ):
        assert main(cmd) == 0, cmd
    assert main(["run", "--forever"]) == 1  # supervised mode refuses unbounded runs
    assert main(["approvals", "approve"]) == 2
    assert main(["telegram", "--once"]) == 2 or os.environ.get("TELEGRAM_BOT_TOKEN")


def test_cli_competition_source_file_is_idempotent(root, monkeypatch, capsys):
    from cbid_rnd.cli import main

    monkeypatch.setenv("CBID_ROOT", str(root))
    assert main(["init"]) == 0
    (root / "page.html").write_text("<p>Rules</p>")
    capsys.readouterr()
    ids = []
    for _ in range(3):  # the director re-running the command must not queue duplicate ingestions
        assert main(["competition", "--source-file", "page.html"]) == 0
        ids.append(json.loads(capsys.readouterr().out)["task_id"])
    assert len(set(ids)) == 1
    (root / "page.html").write_text("<p>Rules v2</p>")  # changed content => new task
    assert main(["competition", "--source-file", "page.html"]) == 0
    assert json.loads(capsys.readouterr().out)["task_id"] != ids[0]
    assert main(["competition", "--source-file", "missing.html"]) == 2
