"""Versioned, evidence-based assessments (audit 2026-12-12): research opportunity (opportunity-v2), competition
readiness (readiness-v1), claim-label hygiene and the reviewer evidence pack. All deterministic: no model calls.

- The legacy 8-criterion score (projects.score / project_scores) is preserved unchanged and never overwritten here.
- opportunity-v1 (D33) values stay inside historical dossier entries; v2 adds criterion-specific evidence rules.
- Every assessment is stored in score_assessments with its method version, trigger and full per-criterion detail.
"""

from __future__ import annotations

import re
from typing import Any

from ..db import dumps, loads, now
from .common import normalize_ws, quote_supported

NEED_KEYS = (
    "who",
    "where_when",
    "frequency",
    "consequences",
    "standard_of_care",
    "existing_solutions",
    "why_insufficient",
    "buyer_and_user",
    "adoption_justification",
    "addressable_population",
)

# --- claim-label hygiene --------------------------------------------------------------------------
_LEAD_LABEL = re.compile(
    r"^\s*[\[(]?\s*(?:verified[_ ]source|machine[- ]verified|verified)\s*[\])]?\s*[:\-–—]\s*", re.I
)
_INLINE_LABEL = re.compile(r"\s*[\[(]\s*(?:verified[_ ]source|machine[- ]verified|verified)\s*[\])]", re.I)


def clean_claim_label(statement: str) -> str:
    """Strip evidence labels written into free text ('verified_source: ...', '(verified)'). Used whenever
    structured verification downgrades a claim, and when rendering any non-verified claim, so the text never
    contradicts the structured status."""
    return _INLINE_LABEL.sub("", _LEAD_LABEL.sub("", statement or "")).strip()


# --- research opportunity score, method opportunity-v2 ------------------------------------------------
OPPORTUNITY_CRITERIA = (
    "clinical_importance",
    "novelty_differentiation",
    "engineering_feasibility",
    "validation_feasibility",
    "commercial_adoption",
    "resource_access",
)
# Mandatory for newly evaluated candidates (audit 2026-12-12): all six criteria, each with criterion-specific evidence.
OPPORTUNITY_SCHEMA = {
    "type": "object",
    "required": list(OPPORTUNITY_CRITERIA),
    "properties": {
        k: {
            "type": "object",
            "required": ["score", "basis", "evidence", "assumptions", "uncertainty"],
            "properties": {
                "score": {"type": "integer", "minimum": 1, "maximum": 5},
                "basis": {"type": "string", "enum": ["verified", "inference", "assumption"]},
                "evidence": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "required": ["citation_id", "quote", "supports"],
                        "properties": {
                            "citation_id": {"type": "integer"},
                            "quote": {"type": "string"},
                            "supports": {"type": "string"},
                        },
                    },
                },
                "citation_ids": {"type": "array", "items": {"type": "integer"}},
                "assumptions": {"type": "string"},
                "uncertainty": {"type": "string", "enum": ["low", "medium", "high"]},
            },
        }
        for k in OPPORTUNITY_CRITERIA
    },
}
OPPORTUNITY_INSTRUCTIONS = (
    "opportunity_assessment (MANDATORY, all six criteria): rate RESEARCH OPPORTUNITY (not current readiness) 1-5 on "
    "clinical_importance, novelty_differentiation, engineering_feasibility, validation_feasibility (meaningful validation "
    "before the submission deadline), commercial_adoption and resource_access. For each give basis (verified / inference / "
    "assumption), evidence = [{citation_id, quote (EXACT verbatim text from that source, machine-checked), supports (what "
    "this quote shows FOR THIS criterion)}], assumptions and uncertainty. Evidence is criterion-specific: a source about "
    "disease prevalence or harm supports clinical_importance only; it does NOT establish novelty, engineering feasibility or "
    "commercial adoption (those need prior-art/device/patent/510(k)/market or engineering sources). If a criterion has no "
    "such evidence, use basis inference or assumption and uncertainty high; do not invent confidence. Ratings without "
    "admissible verified evidence are capped automatically."
)


OPPORTUNITY_METHOD = "opportunity-v2"
OPPORTUNITY_WEIGHTS = {
    "clinical_importance": 25,
    "novelty_differentiation": 25,
    "engineering_feasibility": 20,
    "validation_feasibility": 15,
    "commercial_adoption": 10,
    "resource_access": 5,
}  # director-approved
OPPORTUNITY_CAP = {"verified": 5, "inference": 4, "assumption": 2}
# Which evidence roles can establish each criterion. A prevalence/harm source (need keys who, frequency,
# consequences ...) is admissible for clinical importance only. None = any machine-verified source.
ADMISSIBLE: dict[str, set[str] | None] = {
    "clinical_importance": None,
    "novelty_differentiation": {"patent", "510k", "alternative", "existing_solutions", "why_insufficient"},
    "engineering_feasibility": {
        "patent",
        "510k",
        "alternative:academic",
        "alternative:patent",
        "alternative:commercial",
    },
    "validation_feasibility": {"alternative:academic", "patent", "510k", "standard_of_care"},
    "commercial_adoption": {
        "510k",
        "patent",
        "alternative:commercial",
        "buyer_and_user",
        "adoption_justification",
        "standard_of_care",
    },
    "resource_access": set(),  # team access to clinicians/equipment cannot be established from literature
}
SOURCE_ROLE = {
    "patent_europepmc": "patent",
    "openfda_510k": "510k",
    "openfda_maude": "maude",
    "openfda_recall": "recall",
}


def citation_roles(data: dict | None, cits: dict[int, Any]) -> dict[int, set[str]]:
    """Role(s) each citation plays: its source type plus where the dossier uses it (need key, alternative kind)."""
    roles: dict[int, set[str]] = {cid: {SOURCE_ROLE.get(c["source"], "literature")} for cid, c in cits.items()}
    for key in NEED_KEYS:
        for c in ((data or {}).get("need_validation") or {}).get(key, []) or []:
            cid = c.get("citation_id")
            if cid in roles and c.get("status") == "verified":
                roles[cid].add(key)
    for a in (data or {}).get("closest_alternatives", []) or []:
        cid = a.get("citation_id")
        if cid in roles:
            roles[cid] |= {"alternative", f"alternative:{a.get('kind')}"}
    return roles


def opportunity_v2(assessment: dict | None, cits: dict[int, Any], data: dict | None = None) -> dict | None:
    """0-100 with the director's weights. A criterion is 'verified' only if at least one evidence item cites a
    supplied, machine-verified source, its quote is found verbatim in that source, and the source's role is
    admissible for THAT criterion. Otherwise the basis falls back to inference (cap 4) or assumption (cap 2) and
    the criterion is marked uncertain (uncertainty high) instead of inventing confidence."""
    if not assessment:
        return None
    roles = citation_roles(data, cits)
    total, detail, complete = 0.0, {}, True
    for k, w in OPPORTUNITY_WEIGHTS.items():
        c = assessment.get(k)
        if not isinstance(c, dict):
            complete = False
            c = {"score": 1, "basis": "assumption"}
        claimed_basis, claimed = c.get("basis", "assumption"), int(c.get("score", 1))
        ok_ids, rejected = [], []
        for ev in c.get("evidence") or []:
            cid = ev.get("citation_id")
            src = cits.get(cid)
            if src is None:
                rejected.append({"citation_id": cid, "reason": "source not supplied or not machine-verified"})
            elif not quote_supported(ev.get("quote", ""), f"{src['title']} {src['abstract'] or ''}"):
                rejected.append({"citation_id": cid, "reason": "quote not found verbatim in the source"})
            elif ADMISSIBLE[k] is not None and not (roles.get(cid, set()) & ADMISSIBLE[k]):
                rejected.append(
                    {"citation_id": cid, "reason": f"source role {sorted(roles.get(cid, set()))} cannot establish {k}"}
                )
            else:
                ok_ids.append(cid)
        basis = claimed_basis
        if basis == "verified" and not ok_ids:
            basis = "inference"
        uncertain = basis == "assumption" or (not ok_ids and basis != "verified")
        s = max(1, min(claimed, OPPORTUNITY_CAP.get(basis, 2)))
        detail[k] = {
            "score": s,
            "claimed_score": claimed,
            "basis": basis,
            "claimed_basis": claimed_basis,
            "uncertainty": "high" if uncertain else c.get("uncertainty"),
            "uncertain": uncertain,
            "admissible_evidence": ok_ids,
            "rejected_evidence": rejected,
            "clipped": s < claimed,
            "assumptions": (c.get("assumptions") or "")[:500],
        }
        total += w * (s - 1) / 4
    return {
        "method": OPPORTUNITY_METHOD,
        "score": round(total, 2),
        "criteria": detail,
        "complete": complete,
        "uncertain_criteria": sum(1 for d in detail.values() if d["uncertain"]),
    }


def verified_citations(ctx, ids: list[int]) -> dict[int, Any]:
    """Citations retrieved from a source of record (verified=1) with stored text, by id."""
    if not ids:
        return {}
    rows = ctx.db.all(
        f"SELECT id, source, pmid, external_id, title, abstract, year, url FROM citations WHERE id IN "
        f"({','.join('?' * len(ids))}) AND verified=1",
        tuple(ids),
    )
    return {r["id"]: r for r in rows}


def record_assessment(ctx, pid: int, kind: str, result: dict, trigger: str, task_id: str | None = None) -> int:
    return int(
        ctx.db.execute(
            "INSERT INTO score_assessments(project_id,kind,method,score,detail,trigger,task_id,created_at) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (pid, kind, result["method"], result["score"], dumps(result), trigger, task_id, now()),
        ).lastrowid
    )


def latest_assessment(ctx, pid: int, kind: str) -> dict | None:
    r = ctx.db.one(
        "SELECT method, score, detail, trigger, created_at FROM score_assessments WHERE project_id=? AND kind=? "
        "ORDER BY created_at DESC, id DESC LIMIT 1",
        (pid, kind),
    )
    return (
        None
        if r is None
        else {
            "method": r["method"],
            "score": r["score"],
            "trigger": r["trigger"],
            "at": r["created_at"],
            "detail": loads(r["detail"], {}),
        }
    )


# --- competition readiness, method readiness-v1 -----------------------------------------------------
READINESS_METHOD = "readiness-v2"  # verified CBID rubric, 25% each. v2 (loop): + supported preregistered experiments, resolved critical assumptions


def _latest_deep(ctx, pid: int) -> tuple[int, dict | None]:
    d = loads(ctx.db.scalar("SELECT dossier FROM projects WHERE id=?", (pid,)) or "{}", {}) or {}
    deep = d.get("deep") or {}
    if not deep:
        return 0, None
    v = max(deep, key=int)
    return int(v), deep[v]


def readiness_v1(ctx, pid: int) -> dict:
    """Demonstrated readiness only. Points come from persisted, checkable evidence: machine-verified findings,
    completed reviews, VALIDATED experiments, tested prototypes, received clinician feedback and verified
    regulatory records. Planned or hypothetical experiments earn nothing."""
    v, entry = _latest_deep(ctx, pid)
    data = (entry or {}).get("data") or {}
    keys = set()
    for r in ctx.db.all(
        "SELECT statement FROM findings WHERE project_id=? AND evidence_level='verified_source'", (pid,)
    ):
        m = re.match(r"\[(\w+)\]", r["statement"] or "")
        keys.add(m.group(1) if m else "general")
    clin = ctx.db.scalar(
        "SELECT count(*) FROM findings WHERE project_id=? AND evidence_level='clinician_feedback'", (pid,), 0
    )
    items: dict[str, list[tuple[str, int]]] = {
        "problem": [],
        "solution": [],
        "reduction_to_practice": [],
        "pathway": [],
    }
    add = lambda comp, label, pts, cond: items[comp].append((label, pts)) if cond else None
    # Problem (25)
    add("problem", "who/where verified from a source", 5, bool(keys & {"who", "where_when"}))
    add("problem", "frequency verified from a source", 6, "frequency" in keys)
    add("problem", "consequences verified from a source", 6, "consequences" in keys)
    add(
        "problem",
        "current practice / its limits verified",
        4,
        bool(keys & {"standard_of_care", "existing_solutions", "why_insufficient"}),
    )
    add("problem", "clinician feedback received", 4, clin > 0)
    # Solution (25)
    archs = data.get("solution_architectures") or []
    vids = {
        int(x)
        for r in ctx.db.all(
            "SELECT citation_ids FROM findings WHERE project_id=? AND evidence_level='verified_source'", (pid,)
        )
        for x in (loads(r["citation_ids"], []) or [])
    }
    alt_cids = {a.get("citation_id") for a in data.get("closest_alternatives", []) or [] if a.get("citation_id")}
    alt_verified = bool(alt_cids) and bool(
        ctx.db.scalar(
            f"SELECT count(*) FROM citations WHERE verified=1 AND id IN ({','.join('?' * len(alt_cids))})",
            tuple(alt_cids),
            0,
        )
    )
    review = ctx.db.one(
        "SELECT result FROM tasks WHERE kind='cross_review' AND project_id=? AND status='succeeded' "
        "ORDER BY finished_at DESC LIMIT 1",
        (pid,),
    )
    rverdict = (loads(review["result"], {}) or {}).get("verdict") if review else None
    add("solution", "dossier with engineering requirements", 3, bool(data.get("engineering_requirements")))
    add("solution", "a selected architecture", 4, any(a.get("status") == "selected" for a in archs))
    add("solution", ">=3 distinct architectures compared", 3, len({a.get("principle") for a in archs}) >= 3)
    add("solution", "closest alternatives backed by a retrieved record", 5, alt_verified)
    add("solution", "independent review completed without rejection", 5, rverdict in ("accept", "accept_with_changes"))
    add(
        "solution",
        "latest dossier verdict is not terminate",
        5,
        bool(data) and (data.get("overall_assessment") or {}).get("verdict") != "terminate",
    )
    # Reduction to practice (25): demonstrated results only
    n_comp = ctx.db.scalar(
        "SELECT count(*) FROM experiments WHERE project_id=? AND validated=1 AND name LIKE 'Computational%'", (pid,), 0
    )
    n_bench = ctx.db.scalar(
        "SELECT count(*) FROM experiments WHERE project_id=? AND validated=1 AND name NOT LIKE 'Computational%'",
        (pid,),
        0,
    )
    n_proto = ctx.db.scalar(
        "SELECT count(*) FROM prototype_versions WHERE project_id=? AND COALESCE(test_results,'')!=''", (pid,), 0
    )
    add("reduction_to_practice", "validated computational experiment", 5, n_comp >= 1)
    add("reduction_to_practice", "second validated computational experiment", 2, n_comp >= 2)
    add("reduction_to_practice", "prototype with recorded test results", 8, n_proto >= 1)
    add("reduction_to_practice", "validated bench experiment", 10, n_bench >= 1)
    n_sup = ctx.db.scalar(
        "SELECT count(*) FROM experiments WHERE project_id=? AND validated=1 AND outcome='supported' "
        "AND preregistration IS NOT NULL",
        (pid,),
        0,
    )
    add("reduction_to_practice", "preregistered experiment supported its hypothesis", 3, n_sup >= 1)
    n_crit = ctx.db.scalar(
        "SELECT count(*) FROM assumptions WHERE project_id=? AND importance>=4 AND status='validated'", (pid,), 0
    )
    add("solution", "critical assumption validated by experiment (not by argument)", 3, n_crit >= 1)
    # Pathway (25)
    k510 = bool(vids) and bool(
        ctx.db.scalar(
            f"SELECT count(*) FROM citations WHERE source='openfda_510k' AND id IN ({','.join('?' * len(vids))})",
            tuple(vids),
            0,
        )
    )
    k510 = k510 or any(
        ctx.db.scalar("SELECT source FROM citations WHERE id=?", (c,)) == "openfda_510k" for c in alt_cids
    )
    sponsor = ctx.db.scalar(
        "SELECT count(*) FROM communications m JOIN contacts c ON c.id=m.contact_id WHERE c.project_id=? "
        "AND m.direction='inbound' AND m.status='received'",
        (pid,),
        0,
    )
    add("pathway", "candidate predicate / regulatory record retrieved (510(k))", 10, k510)
    add("pathway", "buyer or adoption evidence verified", 8, bool(keys & {"buyer_and_user", "adoption_justification"}))
    add("pathway", "clinician sponsor has responded", 7, sponsor > 0)
    comps = {k: {"score": min(25, sum(p for _, p in v)), "evidence": [lbl for lbl, _ in v]} for k, v in items.items()}
    return {
        "method": READINESS_METHOD,
        "score": float(sum(c["score"] for c in comps.values())),
        "components": comps,
        "dossier_version": v,
        "note": "demonstrated evidence only; planned experiments earn no credit",
    }


def update_readiness(ctx, pid: int, trigger: str, task_id: str | None = None) -> dict:
    """Recompute after a substantive milestone (new evidence, dossier revision, experiment, prototype); stores a new
    row only when the result changed, so the history shows real movement."""
    res = readiness_v1(ctx, pid)
    prev = latest_assessment(ctx, pid, "readiness")
    if (
        prev is None
        or prev["score"] != res["score"]
        or prev["method"] != res["method"]
        or prev["detail"].get("components") != res["components"]
    ):
        record_assessment(ctx, pid, "readiness", res, trigger, task_id)
    return res


def score_line(ctx, pid: int, legacy: float | None = None) -> str:
    """One report line that keeps the two scores (and the legacy score) visibly separate."""
    o, r = latest_assessment(ctx, pid, "opportunity"), latest_assessment(ctx, pid, "readiness")
    opp = (
        f"{o['score']} ({o['method']}, {o['detail'].get('uncertain_criteria', '?')} uncertain criteria)"
        if o
        else "not yet assessed"
    )
    rd = f"{r['score']} ({r['method']})" if r else "not yet assessed"
    return f"Research opportunity {opp} · competition readiness {rd}" + (
        f" · legacy evaluation score {legacy}" if legacy is not None else ""
    )


# --- reviewer evidence pack ----------------------------------------------------------------------------
PACK_MARKER = "EVIDENCE PACK v2"
PACK_HOWTO = (
    f"{PACK_MARKER} (built deterministically from the evidence database; not written by a model).\n"
    "HOW TO USE IT: 'MACHINE CHECK: quote found verbatim' proves only that the quoted words exist in the stored source "
    "text. It does NOT prove that the claim interprets them correctly: judging interpretation is your job. Each "
    "passage is marked COMPLETE (the whole stored abstract/record) or EXCERPT (a window; the quote is always fully "
    "included). If a passage is an EXCERPT, a source is missing, or a passage was omitted for length, and you cannot "
    "check a point, classify the issue as context_unavailable. Never call a quotation fabricated because the excerpt "
    "you were given is incomplete. fabricated_quote is only for quotes whose machine check FAILED (listed below) or "
    "that contradict a COMPLETE passage. unsupported_interpretation = the quote exists but does not support the claim."
)


def _window(text: str, spans: list[tuple[int, int]], pad: int) -> tuple[str, str]:
    if len(text) <= 2400 or not spans:
        return ("COMPLETE", text) if len(text) <= 2400 else (f"EXCERPT chars 0-1200 of {len(text)}", text[:1200])
    a, b = max(0, min(s for s, _ in spans) - pad), min(len(text), max(e for _, e in spans) + pad)
    if b - a > 3600:  # quotes far apart: one window per quote
        parts = [
            f"[chars {max(0, s - pad)}-{min(len(text), e + pad)}] {text[max(0, s - pad) : min(len(text), e + pad)]}"
            for s, e in spans
        ]
        return f"EXCERPTS of {len(text)} chars", " ... ".join(parts)
    return f"EXCERPT chars {a}-{b} of {len(text)}", text[a:b]


def _locate(quote: str, text: str) -> tuple[int, int] | None:
    q, t = normalize_ws(quote), normalize_ws(text)
    i = t.find(q) if len(q) >= 12 else -1
    if i < 0:
        return None
    ratio = len(text) / max(1, len(t))  # map normalized offsets back approximately (whitespace collapse only)
    return int(i * ratio), int((i + len(q)) * ratio) + 1


def review_evidence_pack(
    ctx, data: dict, max_chars: int = 60000, pid: int | None = None
) -> tuple[str, dict[int, list[str]]]:
    """Exact quotes, surrounding passages, source ids and URLs, machine-verification results and evidence that may
    contradict or limit the claims, for every cited claim in a dossier version. Returns (text, machine_verified)."""
    claims: list[dict] = []
    for key in NEED_KEYS:
        for c in (data.get("need_validation") or {}).get(key, []) or []:
            if c.get("citation_id"):
                claims.append(
                    {
                        "where": f"need_validation.{key}",
                        "statement": c.get("statement", ""),
                        "cid": c["citation_id"],
                        "status": c.get("status"),
                        "quote": c.get("quote", ""),
                        "verification": c.get("verification"),
                    }
                )
    for k, crit in (data.get("opportunity_assessment") or {}).items():
        for ev in (crit or {}).get("evidence") or []:
            if ev.get("citation_id"):
                claims.append(
                    {
                        "where": f"opportunity_assessment.{k}",
                        "statement": ev.get("supports", ""),
                        "cid": ev["citation_id"],
                        "status": "opportunity_evidence",
                        "quote": ev.get("quote", ""),
                        "verification": None,
                    }
                )
    if pid is not None:  # verified findings (e.g. from earlier versions) that this version repeats in free text
        body = normalize_ws(dumps(data))
        have = {normalize_ws(c["quote"]) for c in claims}
        for f in ctx.db.all(
            "SELECT statement, quantitative, citation_ids FROM findings WHERE project_id=? AND "
            "evidence_level='verified_source'",
            (pid,),
        ):
            q = (loads(f["quantitative"], {}) or {}).get("quote", "")
            cid = (loads(f["citation_ids"], []) or [None])[0]
            if q and cid and normalize_ws(q) not in have and normalize_ws(q) in body:
                have.add(normalize_ws(q))
                claims.append(
                    {
                        "where": "dossier text (verified finding on file)",
                        "statement": f["statement"],
                        "cid": cid,
                        "status": "verified",
                        "quote": q,
                        "verification": None,
                    }
                )
    alts = [a for a in data.get("closest_alternatives", []) or [] if a.get("citation_id")]
    ids = list(dict.fromkeys([c["cid"] for c in claims] + [a["citation_id"] for a in alts]))
    rows = (
        {
            r["id"]: r
            for r in ctx.db.all(
                f"SELECT id, source, pmid, external_id, title, abstract, year, url, verified FROM citations WHERE id IN "
                f"({','.join('?' * len(ids))})",
                tuple(ids),
            )
        }
        if ids
        else {}
    )
    machine: dict[int, list[str]] = {}
    by_cit: dict[int, list[dict]] = {}
    failed = []
    for c in claims:
        src = rows.get(c["cid"])
        text = f"{src['title']} {src['abstract'] or ''}" if src else ""
        span = _locate(c["quote"], src["abstract"] or "") if src else None
        c["found"] = bool(src) and quote_supported(c["quote"], text)
        c["span"] = span
        if c["found"]:
            machine.setdefault(c["cid"], []).append(c["quote"])
        elif c["status"] != "opportunity_evidence" or src is None:
            failed.append(c)
        by_cit.setdefault(c["cid"], []).append(c)
    out = [PACK_HOWTO, "", "== CLAIMS GROUPED BY SOURCE =="]
    size = sum(len(x) for x in out)
    for cid, cl in by_cit.items():
        src = rows.get(cid)
        head = f"\nSOURCE cit {cid}: " + (
            f"{('PMID ' + src['pmid']) if src['pmid'] else src['source'] + ' ' + src['external_id']} "
            f"({src['year']}) {src['title'][:200]} | URL: {src['url'] or 'n/a'} | retrieved from "
            f"source of record: {'yes' if src['verified'] else 'no'}"
            if src
            else "NOT IN THE EVIDENCE DATABASE"
        )
        lines = [head]
        for c in cl:
            stmt = c["statement"] if c["status"] == "verified" else clean_claim_label(c["statement"])
            chk = (
                "MACHINE CHECK: quote found verbatim"
                + (f" (abstract chars {c['span'][0]}-{c['span'][1]})" if c["span"] else " (in title)")
                if c["found"]
                else "MACHINE CHECK FAILED: quote not found verbatim in the stored source text"
            )
            lines.append(
                f'  - claim [{c["where"]}] (status: {c["status"]}): {stmt[:400]}\n    quote: "{c["quote"][:600]}"\n    {chk}'
            )
        if src:
            spans = [c["span"] for c in cl if c["span"]]
            remaining = max_chars - size
            pad = 600 if remaining > 20000 else 250
            label, passage = _window(src["abstract"] or "", spans, pad)
            if remaining < 3000:
                lines.append(
                    "  PASSAGE OMITTED FOR LENGTH: treat anything you cannot check here as context_unavailable."
                )
            else:
                lines.append(f"  PASSAGE ({label}): {passage}")
        block = "\n".join(lines)
        out.append(block)
        size += len(block)
    unresolved = [
        (k, c)
        for k in NEED_KEYS
        for c in (data.get("need_validation") or {}).get(k, []) or []
        if c.get("status") != "verified"
    ]
    out += [
        "",
        f"== UNRESOLVED CLAIMS ({len(unresolved)}; not verified against a source: hypotheses, inferences, unknowns, "
        "downgraded quotes) ==",
    ]
    out += [
        f"- [need_validation.{k}] {c.get('status')}: {clean_claim_label(c.get('statement', ''))[:240]}"
        for k, c in unresolved
    ] or ["- none"]
    out += ["", "== EVIDENCE THAT MAY CONTRADICT OR LIMIT THE CLAIMS =="]
    out += [
        f"- claim [{c['where']}] cites cit {c['cid']}: MACHINE CHECK FAILED; the claim was downgraded to a hypothesis "
        f"and its wording no longer carries a verified label: {clean_claim_label(c['statement'])[:300]}"
        for c in failed
    ] or ["- no failed quote checks"]
    for a in alts:
        src = rows.get(a["citation_id"])
        if src and size < max_chars:
            line = (
                f"- existing alternative / prior art '{a.get('name')}' ({a.get('kind')}), cit {a['citation_id']} "
                f"[{src['source']} {src['external_id']}] URL {src['url'] or 'n/a'}: dossier says clinically meaningful "
                f"difference = {a.get('clinically_meaningful')}. Record text: {(src['abstract'] or '')[:700]}"
            )
            out.append(line)
            size += len(line)
    return "\n".join(out), machine  # bounded by claim count; passages, not claims, give way to the size budget
