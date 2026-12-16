"""Real, verifiable scientific source retrieval (no LLM involved).

Sources: PubMed (NCBI E-utilities), Europe PMC, Crossref, ClinicalTrials.gov v2, openFDA.
All responses are treated as untrusted data. Requests are rate-limited and use a generic
User-Agent (no personal contact details are sent unless the director configures NCBI_EMAIL).
"""

from __future__ import annotations

import base64
import json
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from ..db import Database, dumps, now

Fetcher = Callable[[str, dict], tuple[int, bytes]]


class SourceError(RuntimeError):
    pass


MAX_RESPONSE_BYTES = 5_000_000


class ResponseTooLarge(SourceError):
    """The response exceeded the client's size cap. Never truncated silently, never cached: the caller must
    request less (smaller page, fewer ids)."""


class IncompleteResponse(SourceError):
    """Fewer bytes arrived than the server announced (Content-Length): retried, never cached."""


def urllib_fetch(
    url: str, headers: dict, timeout: float = 45, max_bytes: int = MAX_RESPONSE_BYTES
) -> tuple[int, bytes]:
    if urllib.parse.urlsplit(url).scheme not in ("https", "http"):
        raise SourceError(f"refusing non-HTTP(S) URL scheme: {url[:40]}")  # no file:, ftp: or data: reads
    req = urllib.request.Request(url, headers=headers)  # noqa: S310 - scheme checked above
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
            body = resp.read(max_bytes + 1)  # one extra byte detects overflow instead of truncating silently
            if len(body) > max_bytes:
                raise ResponseTooLarge(
                    f"response from {url.split('?')[0]} exceeds {max_bytes} bytes; request a smaller page"
                )
            declared = resp.headers.get("Content-Length") if resp.headers is not None else None
            if (
                declared
                and str(declared).isdigit()
                and int(declared) != len(body)
                and not (resp.headers.get("Content-Encoding") or "")
            ):
                raise IncompleteResponse(
                    f"incomplete response from {url.split('?')[0]}: {len(body)} of {declared} bytes"
                )
            return resp.status, body
    except urllib.error.HTTPError as e:
        return e.code, e.read(100_000) if e.fp else b""


def json_body_ok(body: bytes) -> bool:
    try:
        json.loads(body)
        return True
    except (json.JSONDecodeError, UnicodeDecodeError):
        return False


def xml_body_ok(body: bytes) -> bool:
    try:
        ET.fromstring(body)  # noqa: S314 - expat >= 2.4.1 limits entity expansion; external entities are not resolved
        return True
    except ET.ParseError:
        return False


class HttpClient:
    """Rate-limited GET client. `fetcher` is injectable for tests."""

    def __init__(
        self,
        user_agent: str,
        min_interval_s: float = 0.4,
        timeout_s: float = 45,
        fetcher: Fetcher | None = None,
        db: Database | None = None,
        retries: int = 2,
        cache: Any = None,
        ttls: dict[str, int] | None = None,
    ):
        self.user_agent = user_agent
        self.min_interval_s = min_interval_s
        self.timeout_s = timeout_s
        self.fetcher = fetcher
        self.db = db
        self.retries = retries
        self._lock = threading.Lock()
        self._last = 0.0
        self.cache = cache  # cbid_rnd.gateway.Cache (persistent, policy TTLs)
        self.ttls = ttls or {}

    def _ttl(self, url: str) -> int:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or "").lower()
        if host == "api.crossref.org" or parts.path.endswith("/esummary.fcgi"):
            return int(self.ttls.get("citation_metadata", 0))
        if host == "cbid.bme.jhu.edu":
            return int(self.ttls.get("competition_page", 0))
        return int(self.ttls.get("source_retrieval", 0))

    def get(
        self, url: str, params: dict | None = None, validate: Callable[[bytes], bool] | None = None
    ) -> tuple[int, bytes]:
        """GET with rate limiting, retries and the persistent cache. Only complete, well-formed 200 responses are
        cached: `validate` (e.g. JSON/XML parse) must accept the body first; a malformed fresh body is retried and
        then raised, and a malformed cached body (written before this check existed) is discarded and refetched."""
        if params:
            url = f"{url}?{urllib.parse.urlencode(params, doseq=True)}"
        if not url.startswith("https://"):
            raise SourceError("only https URLs are allowed")
        headers = {"User-Agent": self.user_agent, "Accept": "application/json, text/xml, text/html;q=0.8"}
        ttl = self._ttl(url) if self.cache is not None else 0
        if ttl > 0:
            from ..gateway import cache_key

            key = cache_key("source", url=url)
            hit = self.cache.get("source", key)
            if hit is not None:
                body = base64.b64decode(hit)
                if validate is None or validate(body):
                    if self.db is not None:
                        self.db.execute(
                            "INSERT INTO gateway_events(ts,event,detail) VALUES(?,?,?)",
                            (now(), "http_cache_hit", url.split("?")[0]),
                        )
                    return 200, body
                self._drop_cache(key, url)
        last_err: Exception | None = None
        for attempt in range(self.retries + 1):
            with self._lock:
                wait_s = self._last + self.min_interval_s - time.monotonic()
                if wait_s > 0:
                    time.sleep(wait_s)
                self._last = time.monotonic()
            try:
                status, body = (
                    self.fetcher(url, headers) if self.fetcher else urllib_fetch(url, headers, self.timeout_s)
                )
            except ResponseTooLarge:
                raise  # deterministic: retrying the same request cannot help
            except (IncompleteResponse, urllib.error.URLError, TimeoutError, OSError) as e:
                last_err = e
                time.sleep(min(8, 2**attempt))
                continue
            if self.db is not None:
                self.db.record_usage("http_request", 1)
            if status in (429, 500, 502, 503, 504) and attempt < self.retries:
                time.sleep(min(8, 2 ** (attempt + 1)))
                continue
            if status == 200 and validate is not None and not validate(body):
                last_err = IncompleteResponse(
                    f"malformed or incomplete body from {url.split('?')[0]} ({len(body)} bytes)"
                )
                if self.db is not None:
                    self.db.execute(
                        "INSERT INTO gateway_events(ts,event,detail) VALUES(?,?,?)",
                        (now(), "http_malformed_not_cached", url.split("?")[0]),
                    )
                continue
            if status == 200 and ttl > 0:
                self.cache.put("source", key, base64.b64encode(body).decode(), ttl)
            return status, body
        raise SourceError(f"request failed after retries: {last_err}")

    def _drop_cache(self, key: str, url: str) -> None:
        try:
            self.cache.db.execute("DELETE FROM cache_entries WHERE namespace='source' AND key=?", (key,))
        except Exception:
            pass
        if self.db is not None:
            self.db.execute(
                "INSERT INTO gateway_events(ts,event,detail) VALUES(?,?,?)",
                (now(), "http_cache_malformed_dropped", url.split("?")[0]),
            )

    def get_json(self, url: str, params: dict | None = None) -> Any:
        status, body = self.get(url, params, validate=json_body_ok)
        if status != 200:
            raise SourceError(f"HTTP {status} from {url.split('?')[0]}")
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:
            raise SourceError(f"invalid JSON from {url.split('?')[0]}: {e}") from e


@dataclass
class Citation:
    source: str
    external_id: str
    title: str
    doi: str | None = None
    pmid: str | None = None
    authors: str | None = None
    journal: str | None = None
    year: int | None = None
    url: str | None = None
    abstract: str | None = None
    raw: dict = field(default_factory=dict)


def _year(text: Any) -> int | None:
    m = re.search(r"(19|20)\d{2}", str(text or ""))
    return int(m.group(0)) if m else None


def normalize_doi(doi: str | None) -> str | None:
    if not doi:
        return None
    doi = doi.strip().lower()
    doi = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:)", "", doi)
    return doi or None


def title_similarity(a: str, b: str) -> float:
    norm = lambda s: re.sub(r"[^a-z0-9 ]", "", (s or "").lower())
    return SequenceMatcher(None, norm(a), norm(b)).ratio()


# --- PubMed ------------------------------------------------------------------------------
class PubMed:
    BASE = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils"

    def __init__(self, http: HttpClient, api_key: str | None = None, email: str | None = None):
        self.http = http
        self.common = {"tool": "cbid-rnd"}
        if api_key:
            self.common["api_key"] = api_key
        if email:
            self.common["email"] = email

    def search(self, query: str, retmax: int = 20, mindate: str | None = None) -> tuple[int, list[str]]:
        params = {
            **self.common,
            "db": "pubmed",
            "term": query,
            "retmax": retmax,
            "retmode": "json",
            "sort": "relevance",
        }
        if mindate:
            params.update({"mindate": mindate, "maxdate": "3000", "datetype": "pdat"})
        data = self.http.get_json(f"{self.BASE}/esearch.fcgi", params)
        res = data.get("esearchresult", {})
        return int(res.get("count", 0)), list(res.get("idlist", []))

    BATCH = 100  # bounded requests: large id lists are paged instead of risking oversized responses

    def summaries(self, pmids: list[str]) -> list[Citation]:
        if len(pmids) > self.BATCH:
            return [c for i in range(0, len(pmids), self.BATCH) for c in self.summaries(pmids[i : i + self.BATCH])]
        if not pmids:
            return []
        data = self.http.get_json(
            f"{self.BASE}/esummary.fcgi", {**self.common, "db": "pubmed", "id": ",".join(pmids), "retmode": "json"}
        )
        result = data.get("result", {})
        out = []
        for pmid in result.get("uids", []):
            r = result.get(pmid, {})
            doi = next((a.get("value") for a in r.get("articleids", []) if a.get("idtype") == "doi"), None)
            authors = ", ".join(a.get("name", "") for a in r.get("authors", [])[:6])
            if len(r.get("authors", [])) > 6:
                authors += ", et al."
            out.append(
                Citation(
                    "pubmed",
                    pmid,
                    r.get("title", "").strip(),
                    doi=normalize_doi(doi),
                    pmid=pmid,
                    authors=authors,
                    journal=r.get("fulljournalname") or r.get("source"),
                    year=_year(r.get("pubdate")),
                    url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
                    raw={"pubtype": r.get("pubtype", []), "pubdate": r.get("pubdate")},
                )
            )
        return out

    def abstracts(self, pmids: list[str]) -> dict[str, str]:
        if len(pmids) > self.BATCH:
            merged: dict[str, str] = {}
            for i in range(0, len(pmids), self.BATCH):
                merged.update(self.abstracts(pmids[i : i + self.BATCH]))
            return merged
        if not pmids:
            return {}
        status, body = self.http.get(
            f"{self.BASE}/efetch.fcgi",
            {**self.common, "db": "pubmed", "id": ",".join(pmids), "retmode": "xml"},
            validate=xml_body_ok,
        )
        if status != 200:
            raise SourceError(f"efetch HTTP {status}")
        out: dict[str, str] = {}
        root = ET.fromstring(body)  # noqa: S314 - see xml_body_ok
        for art in root.iter("PubmedArticle"):
            pmid = art.findtext(".//MedlineCitation/PMID")
            parts = []
            for at in art.iter("AbstractText"):
                label = at.get("Label")
                txt = "".join(at.itertext()).strip()
                parts.append(f"{label}: {txt}" if label else txt)
            if pmid and parts:
                out[pmid] = "\n".join(parts)
        return out


# --- Europe PMC -------------------------------------------------------------------------
class EuropePMC:
    BASE = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"

    def __init__(self, http: HttpClient):
        self.http = http

    def search(self, query: str, page_size: int = 20) -> tuple[int, list[Citation]]:
        data = self.http.get_json(
            self.BASE, {"query": query, "format": "json", "pageSize": page_size, "resultType": "core"}
        )
        out = []
        for r in data.get("resultList", {}).get("result", []):
            ext = r.get("pmid") or r.get("id")
            out.append(
                Citation(
                    "europepmc",
                    f"{r.get('source')}:{ext}",
                    (r.get("title") or "").strip(),
                    doi=normalize_doi(r.get("doi")),
                    pmid=r.get("pmid"),
                    authors=r.get("authorString"),
                    journal=(r.get("journalInfo") or {}).get("journal", {}).get("title"),
                    year=_year(r.get("pubYear")),
                    abstract=r.get("abstractText"),
                    url=f"https://europepmc.org/article/{r.get('source')}/{ext}",
                    raw={"citedByCount": r.get("citedByCount"), "pubType": r.get("pubType")},
                )
            )
        return int(data.get("hitCount", 0)), out


# --- Crossref ----------------------------------------------------------------------------
class Crossref:
    BASE = "https://api.crossref.org/works"

    def __init__(self, http: HttpClient):
        self.http = http

    def lookup(self, doi: str) -> dict | None:
        status, body = self.http.get(
            f"{self.BASE}/{urllib.parse.quote(normalize_doi(doi) or '', safe='/')}", validate=json_body_ok
        )
        if status == 404:
            return None
        if status != 200:
            raise SourceError(f"Crossref HTTP {status}")
        msg = json.loads(body).get("message", {})
        return {
            "title": (msg.get("title") or [""])[0],
            "year": _year((msg.get("issued") or {}).get("date-parts")),
            "journal": (msg.get("container-title") or [None])[0],
            "doi": normalize_doi(msg.get("DOI")),
        }


# --- ClinicalTrials.gov -----------------------------------------------------------------
class ClinicalTrials:
    BASE = "https://clinicaltrials.gov/api/v2/studies"

    def __init__(self, http: HttpClient):
        self.http = http

    def search(self, condition: str, term: str | None = None, page_size: int = 20) -> tuple[int, list[Citation]]:
        params = {"query.cond": condition, "pageSize": page_size, "countTotal": "true"}
        if term:
            params["query.term"] = term
        data = self.http.get_json(self.BASE, params)
        out = []
        for s in data.get("studies", []):
            p = s.get("protocolSection", {})
            ident, status = p.get("identificationModule", {}), p.get("statusModule", {})
            design = p.get("designModule", {})
            nct = ident.get("nctId", "")
            out.append(
                Citation(
                    "clinicaltrials",
                    nct,
                    ident.get("briefTitle", ""),
                    year=_year((status.get("startDateStruct") or {}).get("date")),
                    url=f"https://clinicaltrials.gov/study/{nct}",
                    raw={
                        "overallStatus": status.get("overallStatus"),
                        "phases": design.get("phases"),
                        "enrollment": (design.get("enrollmentInfo") or {}).get("count"),
                        "studyType": design.get("studyType"),
                    },
                )
            )
        return int(data.get("totalCount", len(out))), out


# --- openFDA device classification -----------------------------------------------------
class OpenFDA:
    """openFDA device endpoints: classification, recalls, MAUDE adverse events, 510(k). Public, no key."""

    BASE = "https://api.fda.gov/device/classification.json"
    ROOT = "https://api.fda.gov/device"

    def __init__(self, http: HttpClient):
        self.http = http

    def _query(self, endpoint: str, params: dict) -> dict:
        status, body = self.http.get(f"{self.ROOT}/{endpoint}.json", params, validate=json_body_ok)
        if status == 404:  # openFDA: no matches
            return {"meta": {"results": {"total": 0}}, "results": []}
        if status != 200:
            raise SourceError(f"openFDA {endpoint} HTTP {status}")
        try:
            return json.loads(body)
        except json.JSONDecodeError as e:  # e.g. response truncated at the client's size cap
            raise SourceError(f"openFDA {endpoint}: invalid/truncated JSON ({len(body)} bytes): {e}") from e

    def search(self, endpoint: str, search: str, limit: int = 10, sort: str | None = None) -> tuple[int, list[dict]]:
        params = {"search": search, "limit": limit}
        if sort:
            params["sort"] = sort
        d = self._query(endpoint, params)
        return int(d.get("meta", {}).get("results", {}).get("total", 0)), d.get("results", [])

    def count(self, endpoint: str, search: str, field: str, limit: int = 10) -> list[dict]:
        return self._query(endpoint, {"search": search, "count": field, "limit": limit}).get("results", [])

    def device_classification(self, device_name: str, limit: int = 10) -> list[dict]:
        status, body = self.http.get(
            self.BASE, {"search": f'device_name:"{device_name}"', "limit": limit}, validate=json_body_ok
        )
        if status == 404:
            return []
        if status != 200:
            raise SourceError(f"openFDA HTTP {status}")
        return [
            {
                k: r.get(k)
                for k in (
                    "device_name",
                    "device_class",
                    "product_code",
                    "regulation_number",
                    "medical_specialty_description",
                    "submission_type_id",
                )
            }
            for r in json.loads(body).get("results", [])
        ]


# --- persistence ----------------------------------------------------------------------------
def store_citation(db: Database, c: Citation, verified: bool, note: str) -> int:
    db.execute(
        "INSERT INTO citations(source,external_id,doi,pmid,title,authors,journal,year,url,abstract,verified,"
        "verified_at,verification_note,raw,retrieved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?) "
        "ON CONFLICT(source,external_id) DO UPDATE SET title=excluded.title, doi=excluded.doi, "
        "abstract=COALESCE(excluded.abstract, citations.abstract), raw=excluded.raw",
        (
            c.source,
            c.external_id,
            c.doi,
            c.pmid,
            c.title,
            c.authors,
            c.journal,
            c.year,
            c.url,
            c.abstract,
            int(verified),
            now() if verified else None,
            note,
            dumps(c.raw),
            now(),
        ),
    )
    return int(db.scalar("SELECT id FROM citations WHERE source=? AND external_id=?", (c.source, c.external_id)))


def log_search(
    db: Database, source: str, query: str, params: dict, count: int, ids: list[str], task_id: str | None = None
) -> None:
    db.execute(
        "INSERT INTO search_log(source,query,params,result_count,returned_ids,task_id,created_at) "
        "VALUES(?,?,?,?,?,?,?)",
        (source, query, dumps(params), count, dumps(ids), task_id, now()),
    )


def verify_doi_against_crossref(
    db: Database, crossref: Crossref, citation_id: int, threshold: float = 0.85
) -> tuple[bool, str]:
    row = db.one("SELECT title, doi FROM citations WHERE id=?", (citation_id,))
    if row is None or not row["doi"]:
        return False, "no DOI to verify"
    meta = crossref.lookup(row["doi"])
    if meta is None:
        note = "DOI not found in Crossref"
        ok = False
    else:
        sim = title_similarity(row["title"], meta["title"])
        ok = sim >= threshold
        note = f"Crossref title similarity {sim:.2f}"
    db.execute(
        "UPDATE citations SET verified=CASE WHEN ? THEN 1 ELSE verified END, verified_at=?, "
        "verification_note=? WHERE id=?",
        (int(ok), now(), note, citation_id),
    )
    return ok, note
