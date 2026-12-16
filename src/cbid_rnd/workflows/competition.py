"""Competition requirements: retrieve the official page (or a director-supplied copy), extract
requirements with verbatim quotes, and keep a checklist. Nothing is assumed before verification."""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Any

from ..db import dumps, now
from ..gateway import ContextItem
from ..scheduler import Context, PermanentTaskError
from ..task_queue import Task
from .common import call_model, http_client, quote_supported
from .roles import untrusted

COMPETITION_URL = "https://cbid.bme.jhu.edu/news-events/design-competition/"

REQ_SCHEMA = {
    "type": "object",
    "required": ["requirements"],
    "properties": {
        "requirements": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["category", "requirement", "quote"],
                "properties": {
                    "category": {
                        "type": "string",
                        "enum": [
                            "eligibility",
                            "team",
                            "deadline",
                            "judging_criteria",
                            "deliverable",
                            "format",
                            "prize",
                            "other",
                        ],
                    },
                    "requirement": {"type": "string"},
                    "quote": {"type": "string"},
                },
            },
        },
        "not_found": {"type": "array", "items": {"type": "string"}},
    },
}


def html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style|noscript|svg)[^>]*>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>|</(p|div|li|h[1-6]|tr)>", "\n", raw)
    text = html.unescape(re.sub(r"<[^>]+>", " ", raw))
    lines = [re.sub(r"[ \t]+", " ", ln).strip() for ln in text.splitlines()]
    return "\n".join(ln for ln in lines if ln)


# --- deterministic extraction (no model) ---------------------------------------------------------------
# Section headings as they appear on the official page. Each line under a heading becomes a requirement
# whose quote IS that line, so every item is verbatim by construction (and is still quote-checked).
_SECTIONS = [
    (r"^timeline:?$", "deadline"),
    (r"^competition tracks:?$", "track"),
    (r"^eligibility( for application)?:?$", "eligibility"),
    (r"^(simplified )?rubric\b.*$", "judging_criteria"),
    (r"^content$", "judging_criteria"),
    (r"^format$", "format"),
    (r"^judges$", "judging_process"),
]
_END = re.compile(r"^(\d{4} judges|past winners|advice|\d{4} statistics)", re.I)
_MONTHS = "January|February|March|April|May|June|July|August|September|October|November|December"
_DATE_LINE = re.compile(rf"^(?P<date>(?:{_MONTHS})\s+\d{{1,2}}(?:,\s*\d{{4}})?)\s*[\u2013\u2014-]\s*(?P<what>.+)$")
_WEIGHT = re.compile(r"^(?P<name>.+?)\s*\((?P<w>\d{1,3})%\)$")


def extract_deterministic(text: str, raw_html: str = "") -> dict[str, Any] | None:
    """Parse the competition page's known structure without a model. Returns None when the structure is
    not recognised (caller then falls back to quote-verified model extraction)."""
    lines = text.splitlines()
    cycle = None
    for ln in lines[:80]:
        m = re.match(r"^(20\d\d) .*healthcare design competition$", ln, re.I)
        if m:
            cycle = int(m.group(1))
            break
    reqs: list[dict[str, Any]] = []
    deadlines: list[dict[str, Any]] = []
    rubric: list[dict[str, Any]] = []
    tracks: list[str] = []
    section, last_criterion = None, None
    for ln in lines:
        if _END.match(ln):
            section = None
            continue
        hit = next((cat for rx, cat in _SECTIONS if re.match(rx, ln, re.I)), None)
        if hit:
            section = hit
            continue
        if section is None:
            continue
        if section == "deadline":
            m = _DATE_LINE.match(ln)
            if not m:
                section = None
                continue
            d = {"date_as_written": m.group("date"), "event": m.group("what").strip(), "quote": ln}
            if cycle and not re.search(r"\d{4}", m.group("date")):
                d["year_inferred"] = cycle
                d["year_note"] = f"year not written; inferred from the {cycle} cycle title (inference, not quoted)"
            deadlines.append(d)
            reqs.append({"category": "deadline", "requirement": f"{d['event']}: {d['date_as_written']}", "quote": ln})
        elif section == "track":
            tracks.append(ln)
            reqs.append({"category": "track", "requirement": ln, "quote": ln})
        elif section == "judging_criteria":
            m = _WEIGHT.match(ln)
            if m:
                last_criterion = {
                    "criterion": m.group("name").strip(),
                    "weight_pct": int(m.group("w")),
                    "description": "",
                    "quote": ln,
                }
                rubric.append(last_criterion)
                reqs.append(
                    {
                        "category": "judging_criteria",
                        "requirement": f"{last_criterion['criterion']} ({last_criterion['weight_pct']}%)",
                        "quote": ln,
                    }
                )
            elif last_criterion is not None and not last_criterion["description"]:
                last_criterion["description"] = ln
                reqs.append(
                    {"category": "judging_criteria", "requirement": f"{last_criterion['criterion']}: {ln}", "quote": ln}
                )
            else:
                reqs.append({"category": "deliverable", "requirement": ln, "quote": ln})
        else:
            if section == "eligibility" and ln in tracks:
                continue  # track list repeated inside the eligibility section
            reqs.append({"category": section, "requirement": ln, "quote": ln})
    have = {r["category"] for r in reqs}
    if not ({"deadline", "eligibility", "judging_criteria"} <= have):
        return None
    issues = []
    total = sum(r["weight_pct"] for r in rubric)
    if rubric and total != 100:
        issues.append(f"rubric weights sum to {total}%, not 100%")
    for ln in lines:
        m = re.search(r"\b(?:either|any|one) of the (\d+) tracks\b", ln, re.I)
        if m and int(m.group(1)) != len(tracks):
            issues.append(f"page says '{m.group(0)}' but lists {len(tracks)} tracks: {tracks} (quote: \"{ln}\")")
    links = []
    for href, label in re.findall(
        r'<a [^>]*href="(https://docs\.google\.com/forms/[^"]+)"[^>]*>(.*?)</a>', raw_html, re.S | re.I
    ):
        links.append(
            {
                "purpose": "application form (button on official page)",
                "url": html.unescape(href),
                "label": html_to_text(label).strip(),
            }
        )
    images = sorted(
        set(re.findall(r'(https://[^"\s]+?/(?:\d{4}-)?[^"/\s]*flyer[^"/\s]*\.(?:png|jpe?g))', raw_html, re.I))
    )
    not_found = [
        label
        for cat, label in [
            ("prize", "2027 prize amounts (page lists only past prize pools)"),
            ("team", "maximum team size"),
        ]
        if cat not in have
    ]
    if images:
        not_found.append(f"text inside embedded flyer image(s), not machine-read: {images[0]}")
    return {
        "requirements": reqs,
        "deadlines": deadlines,
        "rubric": rubric,
        "tracks": tracks,
        "cycle": cycle,
        "consistency_issues": issues,
        "links": links,
        "not_found": not_found,
    }


def competition_requirements(ctx: Context, task: Task) -> dict[str, Any]:
    """payload: {url?, source_file?}. source_file = a copy of the page saved by the director (fallback when the
    site blocks automated retrieval). Retrieval method is recorded for provenance."""
    p = task.payload
    out_dir = ctx.settings.root / "research" / "competition"
    out_dir.mkdir(parents=True, exist_ok=True)
    if p.get("source_file"):
        src = Path(p["source_file"])
        src = src if src.is_absolute() else ctx.settings.root / src
        if not src.is_file():
            raise PermanentTaskError(f"source_file not found: {src}")
        raw = src.read_text(errors="replace")
        provenance = f"director-supplied copy: {src.name}"
    else:
        url = p.get("url", COMPETITION_URL)
        status, body = http_client(ctx).get(url)
        if status != 200:
            ctx.db.execute(
                "INSERT OR IGNORE INTO notifications(event_type,text,dedupe_key,created_at) VALUES(?,?,?,?)",
                (
                    "blocker",
                    f"Competition page returned HTTP {status} to automated retrieval. Please save the "
                    f"page from a browser to research/competition/source.html and run: cbid competition "
                    f"--source-file research/competition/source.html",
                    f"competition-http-{status}",
                    now(),
                ),
            )
            raise PermanentTaskError(f"HTTP {status} from competition site (automated access refused; not bypassing)")
        raw = body.decode("utf-8", errors="replace")
        provenance = f"retrieved {url} HTTP 200"
    text = html_to_text(raw) if "<" in raw[:2000] else raw
    (out_dir / "page.txt").write_text(text)
    det = extract_deterministic(text, raw)
    if det is not None:
        return _persist(ctx, out_dir, provenance, "deterministic", det["requirements"], det["not_found"], det)
    prompt = (
        "Extract every concrete requirement from this official competition page: eligibility, team composition, "
        "deadlines (with dates exactly as written), judging criteria (with weights if stated), deliverables and "
        "format. Each item needs an EXACT verbatim `quote` from the page. List in not_found the standard items "
        "(eligibility, deadline, judging criteria, deliverables, team rules) the page does not state."
    )
    page = ContextItem(
        "competition_page", untrusted("competition_page", text, 30000), source="evidence", essential=True
    )
    out = call_model(
        ctx, task, prompt, items=[page], schema=REQ_SCHEMA, role="competition_strategy", checkpoint="requirements"
    )
    return _persist(
        ctx,
        out_dir,
        provenance,
        out.provider,
        out.result.data["requirements"],
        out.result.data.get("not_found", []),
        {},
    )


def _persist(
    ctx: Context,
    out_dir: Path,
    provenance: str,
    extracted_by: str,
    reqs: list[dict[str, Any]],
    not_found: list[str],
    extra: dict[str, Any],
) -> dict[str, Any]:
    text = (out_dir / "page.txt").read_text()
    verified, unverified = [], []
    page_lines = set(text.splitlines())
    for r in reqs:
        if extracted_by == "deterministic":  # must be an exact, whole line of the page text
            (verified if r["quote"] in page_lines else unverified).append(r)
            continue
        (verified if quote_supported(r["quote"], text) else unverified).append(r)
    result = {
        "provenance": provenance,
        "retrieved_at": now(),
        "extracted_by": extracted_by,
        "verified": verified,
        "rejected_unquoted": unverified,
        "not_found": not_found,
    }
    for k in ("cycle", "deadlines", "rubric", "tracks", "consistency_issues", "links"):
        if k in extra:
            result[k] = extra[k]
    (out_dir / "requirements.json").write_text(dumps(result))
    md = [
        "# CBID competition requirements (auto-extracted, quote-verified)",
        "",
        f"Provenance: {provenance}  ",
        f"Extracted by: {extracted_by}  ",
        f"Cycle: {extra.get('cycle', 'unknown')}",
        "",
    ]
    if extra.get("deadlines"):
        md += ["## Deadlines", "| Date as written | Event | Year |", "|---|---|---|"]
        md += [
            f"| {d['date_as_written']} | {d['event']} | {d.get('year_inferred', '')}"
            f"{' (inferred)' if d.get('year_inferred') else ''} |"
            for d in extra["deadlines"]
        ]
        md.append("")
    if extra.get("rubric"):
        md += ["## Judging rubric (Design Brief)", "| Criterion | Weight | Description |", "|---|---|---|"]
        md += [f"| {r['criterion']} | {r['weight_pct']}% | {r['description']} |" for r in extra["rubric"]]
        md.append("")
    if extra.get("consistency_issues"):
        md += (
            ["## Inconsistencies on the official page (ask organisers)"]
            + [f"- {x}" for x in extra["consistency_issues"]]
            + [""]
        )
    if extra.get("links"):
        md += ["## Links"] + [f"- {x['purpose']}: {x['url']}" for x in extra["links"]] + [""]
    md += ["## All verified requirements", "| Category | Requirement | Verbatim source quote |", "|---|---|---|"]
    md += [f'| {r["category"]} | {r["requirement"]} | "{r["quote"]}" |' for r in verified]
    if unverified:
        md += ["", "## Rejected (quote not found verbatim on the page)"] + [f"- {r['requirement']}" for r in unverified]
    md += ["", "## Not stated on the page (must be verified elsewhere)"] + [f"- {x}" for x in result["not_found"]]
    (out_dir / "requirements.md").write_text("\n".join(md) + "\n")
    summary = "; ".join(f"{r['category']}: {r['requirement']}" for r in verified)[:3000]
    ctx.db.set_state("competition_requirements_summary", f"VERIFIED ({provenance}): {summary}")
    if not verified:
        raise PermanentTaskError("no requirement could be verified against the page text")
    return {k: v for k, v in result.items() if k not in ("retrieved_at", "verified")} | {"n_verified": len(verified)}
