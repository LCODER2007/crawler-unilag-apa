"""LLM-powered citation, mention, and online scholarly discovery for Related DOCiDs.

Replaces pure keyword overlap with a grounded hybrid pipeline:
  1. Direct OpenAlex citation & reference graph resolution (`cited_by`, `cites`,
     and co-citation `openalex_related`).
  2. Full-text mention discovery across Europe PMC and OpenAlex.
  3. Context-aware online scholarly search (query generation via Groq fast
     model, skipping broad web search for sparse archival scan items).
  4. Local DOCiD corpus shortlist with full abstract snippets so Groq judges
     actual contextual relevance instead of boilerplate tags.
  5. Groq contextual editor (`openai/gpt-oss-120b`, fallback chain to
     `openai/gpt-oss-20b` and `qwen/qwen3.8-27b`) selecting strictly from
     grounded candidate indices with natural-language explanations.
  6. Persistence of newly discovered online papers into URAAS's `items` table
     (plus `citations` edges for verified citation links, opt-in push to
     DOCiD via `URAAS_PUSH_RELATED_TO_DOCID`, and TTL-cached recommendations).
"""

import json
import logging
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional, Set, Tuple
from urllib.parse import quote

import requests
from sqlalchemy import func, or_

from uraas.config import config
from uraas.database import (
    Author,
    Item,
    RelatedDiscoveryState,
    RelatedRecommendation,
    SessionLocal,
)
from uraas.services.citation_tracker import (
    Citation,
    edge_key,
    normalise_doi,
    short_openalex_id,
)
from uraas.services.docid_ingest import classify_special_collection, keywords_for
from uraas.services.keyword_service import _docid_publication_id, _normalize_title
from uraas.utils.ai_classifier import sanitize_text

logger = logging.getLogger(__name__)

OPENALEX_WORKS_URL = "https://api.openalex.org/works"
CROSSREF_WORKS_URL = "https://api.crossref.org/works"
EUROPEPMC_SEARCH_URL = "https://www.ebi.ac.uk/europepmc/webservices/rest/search"
USER_AGENT = f"URAAS/1.0 (mailto:{config.OPENALEX_MAILTO or 'library@unilag.edu.ng'})"
OPENALEX_SELECT = (
    "id,doi,title,display_name,publication_year,authorships,"
    "abstract_inverted_index,cited_by_count,primary_location,open_access"
)

VALID_RELATION_TYPES = {"cited_by", "cites", "mentions", "related_work"}

_in_flight_guard = threading.Lock()
_in_flight_locks: Dict[int, threading.Lock] = {}


def _item_lock(item_id: int) -> threading.Lock:
    with _in_flight_guard:
        lock = _in_flight_locks.get(item_id)
        if lock is None:
            lock = threading.Lock()
            _in_flight_locks[item_id] = lock
        return lock


def _openalex_params(extra: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    params: Dict[str, Any] = {}
    if config.OPENALEX_MAILTO:
        params["mailto"] = config.OPENALEX_MAILTO
    if config.OPENALEX_API_KEY:
        params["api_key"] = config.OPENALEX_API_KEY
    if extra:
        params.update(extra)
    return params


def _strip_json_fences(raw: str) -> str:
    txt = (raw or "").strip()
    if txt.startswith("```"):
        txt = re.sub(r"^```(?:json)?\s*", "", txt, flags=re.IGNORECASE)
        txt = re.sub(r"\s*```$", "", txt)
    return txt.strip()


def _parse_json_object(raw: str) -> Dict[str, Any]:
    cleaned = _strip_json_fences(raw)
    try:
        parsed = json.loads(cleaned)
        return parsed if isinstance(parsed, dict) else {}
    except ValueError:
        match = re.search(r"\{.*\}", cleaned, flags=re.DOTALL)
        if not match:
            return {}
        try:
            parsed = json.loads(match.group(0))
            return parsed if isinstance(parsed, dict) else {}
        except ValueError:
            return {}


class GroqClient:
    """Thin HTTP client for Groq's OpenAI-compatible chat completions API."""

    def __init__(
        self,
        api_key: Optional[str] = None,
        api_url: Optional[str] = None,
        primary_model: Optional[str] = None,
        fallback_models: Optional[List[str]] = None,
    ):
        self.api_key = api_key if api_key is not None else config.GROQ_API_KEY
        self.api_url = api_url or config.GROQ_API_URL
        self.primary_model = primary_model or config.GROQ_MODEL
        self.fallback_models = (
            fallback_models
            if fallback_models is not None
            else list(config.GROQ_FALLBACK_MODELS)
        )

    def _model_chain(self, model: Optional[str]) -> List[str]:
        chain: List[str] = []
        for m in [model or self.primary_model, *self.fallback_models]:
            if m and m not in chain:
                chain.append(m)
        return chain

    def chat_json(
        self,
        system_prompt: str,
        user_prompt: str,
        model: Optional[str] = None,
        max_tokens: int = 1800,
        timeout: int = 25,
    ) -> Tuple[Dict[str, Any], str]:
        """Return `(parsed_json, model_used)` trying fallback models on error."""
        if not self.api_key:
            raise RuntimeError("GROQ_API_KEY is not configured")

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        }
        last_err: Optional[Exception] = None
        for m in self._model_chain(model):
            payload = {
                "model": m,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "response_format": {"type": "json_object"},
                "temperature": 0.1,
                "max_tokens": max_tokens,
            }
            try:
                r = requests.post(
                    self.api_url,
                    headers=headers,
                    json=payload,
                    timeout=timeout,
                )
                if r.status_code in (429, 500, 502, 503, 504):
                    last_err = RuntimeError(f"Groq {m} -> HTTP {r.status_code}")
                    logger.warning("Groq model %s returned %s", m, r.status_code)
                    continue
                if r.status_code != 200:
                    last_err = RuntimeError(
                        f"Groq {m} -> HTTP {r.status_code}: {r.text[:200]}"
                    )
                    logger.warning(
                        "Groq model %s non-200 (%s): %s", m, r.status_code, r.text[:160]
                    )
                    continue
                data = r.json()
                content = ((data.get("choices") or [{}])[0].get("message") or {}).get(
                    "content"
                ) or ""
                parsed = _parse_json_object(content)
                if parsed:
                    return parsed, m
                last_err = RuntimeError(f"Groq {m} returned non-JSON content")
            except requests.RequestException as exc:
                last_err = exc
                logger.warning("Groq model %s request failed: %s", m, exc)
        raise RuntimeError(f"All Groq models failed: {last_err}")


def reconstruct_openalex_abstract(
    inverted_index: Optional[Dict[str, List[int]]],
) -> str:
    """Reconstruct sanitized plain text from OpenAlex's inverted index."""
    if not inverted_index or not isinstance(inverted_index, dict):
        return ""
    pos_map: Dict[int, str] = {}
    for word, positions in inverted_index.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int) and pos >= 0:
                pos_map[pos] = str(word)
    if not pos_map:
        return ""
    raw = " ".join(pos_map[idx] for idx in sorted(pos_map))
    return (sanitize_text(raw) or "").strip()


def _title_similarity(a: str, b: str) -> float:
    na = _normalize_title(a)
    nb = _normalize_title(b)
    if not na or not nb:
        return 0.0
    return SequenceMatcher(None, na, nb).ratio()


def _title_words(title: str) -> List[str]:
    return [w for w in re.findall(r"[A-Za-z0-9]+", title or "") if len(w) >= 2]


def _distinctive_phrase(title: str, max_words: int = 8) -> str:
    words = _title_words(title)
    if len(words) < 5:
        return ""
    return " ".join(words[:max_words])


def _openalex_get(
    url: str, params: Optional[Dict[str, Any]] = None, timeout: int = 10
) -> Optional[Dict[str, Any]]:
    try:
        r = requests.get(
            url,
            params=_openalex_params(params),
            headers={"User-Agent": USER_AGENT},
            timeout=timeout,
        )
        if r.status_code != 200:
            logger.debug("OpenAlex GET %s -> %s", url, r.status_code)
            return None
        data = r.json()
        return data if isinstance(data, dict) else None
    except Exception as exc:
        logger.debug("OpenAlex GET %s failed: %s", url, exc)
        return None


def _resolve_primary_on_openalex(item_meta: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Resolve a primary Item onto OpenAlex by ID, DOI, or strict title match."""
    oa_id = short_openalex_id(item_meta.get("openalex_id"))
    if oa_id:
        work = _openalex_get(f"{OPENALEX_WORKS_URL}/{oa_id}", timeout=10)
        if work:
            return work

    doi = normalise_doi(item_meta.get("doi"))
    if doi:
        work = _openalex_get(
            f"{OPENALEX_WORKS_URL}/doi:{quote(doi, safe='/:')}", timeout=10
        )
        if work:
            return work

    title = (item_meta.get("title") or "").strip()
    t_words = _title_words(title)
    if len(t_words) < 4:
        return None
    norm_source = _normalize_title(title)
    if not norm_source or norm_source in {
        "final report",
        "capacity building report",
        "annual report",
        "letter",
        "notes",
        "programme",
        "speech",
    }:
        return None

    data = _openalex_get(
        OPENALEX_WORKS_URL,
        params={
            "filter": f"title.search:{' '.join(t_words[:12])}",
            "per-page": 5,
        },
        timeout=10,
    )
    if not data:
        return None

    best_work: Optional[Dict[str, Any]] = None
    best_sim = 0.0
    src_len = max(len(norm_source), 1)
    for w in data.get("results") or []:
        cand_title = w.get("title") or w.get("display_name") or ""
        norm_cand = _normalize_title(cand_title)
        if not norm_cand:
            continue
        ratio = len(norm_cand) / src_len
        if ratio < 0.75 or ratio > 1.35:
            continue
        sim = SequenceMatcher(None, norm_source, norm_cand).ratio()
        if sim >= 0.88 and sim > best_sim:
            best_sim = sim
            best_work = w
    return best_work


def _candidate_from_openalex_work(
    work: Dict[str, Any], signal: str, discovery_source: str = "OpenAlex"
) -> Optional[Dict[str, Any]]:
    title = (
        sanitize_text(work.get("title") or work.get("display_name") or "") or ""
    ).strip()
    if not title:
        return None
    oa_id = short_openalex_id(work.get("id"))
    doi = normalise_doi(work.get("doi"))
    abstract = reconstruct_openalex_abstract(work.get("abstract_inverted_index"))
    year = work.get("publication_year")
    authors: List[Dict[str, Optional[str]]] = []
    institution = ""
    ror: Optional[str] = None
    for auth in (work.get("authorships") or [])[:12]:
        a_obj = auth.get("author") or {}
        name = (a_obj.get("display_name") or "").strip()
        if not name:
            continue
        insts = auth.get("institutions") or []
        first_inst = insts[0] if insts else {}
        if not institution and first_inst.get("display_name"):
            institution = str(first_inst["display_name"]).strip()
        if not ror and first_inst.get("ror"):
            ror = str(first_inst["ror"]).strip()
        orcid_raw = a_obj.get("orcid") or ""
        orcid = orcid_raw.rsplit("/", 1)[-1].strip() if orcid_raw else None
        authors.append(
            {
                "name": name,
                "orcid": orcid,
                "affiliation": first_inst.get("display_name") or None,
            }
        )

    primary_loc = work.get("primary_location") or {}
    landing_url = primary_loc.get("landing_page_url") or (
        f"https://doi.org/{doi}"
        if doi
        else f"https://openalex.org/{oa_id}" if oa_id else ""
    )
    oa_info = work.get("open_access") or {}
    pdf_url = oa_info.get("oa_url") or primary_loc.get("pdf_url") or None
    is_oa = bool(oa_info.get("is_oa"))

    return {
        "signal": signal,
        "discovery_source": discovery_source,
        "openalex_id": oa_id or None,
        "doi": doi or None,
        "title": title[:512],
        "abstract": abstract,
        "year": int(year) if isinstance(year, int) else None,
        "authors": authors,
        "institution": institution,
        "ror": ror,
        "url": landing_url[:512] if landing_url else "",
        "pdf_url": pdf_url[:512] if pdf_url else None,
        "cited_by_count": int(work.get("cited_by_count") or 0),
        "is_oa": is_oa,
        "in_docid": False,
        "docid_publication_id": None,
        "docid": "",
        "existing_item_id": None,
    }


def _fetch_citation_candidates(oa_work: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Fetch verified citing papers, referenced papers, and co-citation neighbours."""
    oa_id = short_openalex_id(oa_work.get("id"))
    if not oa_id:
        return []
    out: List[Dict[str, Any]] = []

    # Inbound citations (works citing the primary paper)
    citing_data = _openalex_get(
        OPENALEX_WORKS_URL,
        params={
            "filter": f"cites:{oa_id}",
            "sort": "cited_by_count:desc",
            "per-page": 10,
            "select": OPENALEX_SELECT,
        },
        timeout=10,
    )
    for w in (citing_data or {}).get("results") or []:
        cand = _candidate_from_openalex_work(
            w, signal="cited_by", discovery_source="OpenAlex Citations"
        )
        if cand:
            out.append(cand)

    # Outbound references (works cited by the primary paper)
    ref_ids = [
        short_openalex_id(r) for r in (oa_work.get("referenced_works") or [])[:6] if r
    ]
    if ref_ids:
        ref_data = _openalex_get(
            OPENALEX_WORKS_URL,
            params={
                "filter": f"openalex_id:{'|'.join(ref_ids)}",
                "per-page": 6,
                "select": OPENALEX_SELECT,
            },
            timeout=10,
        )
        for w in (ref_data or {}).get("results") or []:
            cand = _candidate_from_openalex_work(
                w, signal="cites", discovery_source="OpenAlex References"
            )
            if cand:
                out.append(cand)

    # Co-citation / bibliographic-coupling related works from OpenAlex
    rel_ids = [
        short_openalex_id(r) for r in (oa_work.get("related_works") or [])[:5] if r
    ]
    if rel_ids:
        rel_data = _openalex_get(
            OPENALEX_WORKS_URL,
            params={
                "filter": f"openalex_id:{'|'.join(rel_ids)}",
                "per-page": 5,
                "select": OPENALEX_SELECT,
            },
            timeout=10,
        )
        for w in (rel_data or {}).get("results") or []:
            cand = _candidate_from_openalex_work(
                w, signal="related_work", discovery_source="OpenAlex Related Graph"
            )
            if cand:
                out.append(cand)

    return out


def _fetch_mention_candidates(item_meta: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Search Europe PMC and OpenAlex full-text for papers mentioning this title."""
    title = item_meta.get("title") or ""
    phrase = _distinctive_phrase(title, max_words=8)
    if not phrase:
        return []
    out: List[Dict[str, Any]] = []
    source_doi = normalise_doi(item_meta.get("doi"))
    source_oa = short_openalex_id(item_meta.get("openalex_id"))

    # Europe PMC full-text exact phrase mention search
    try:
        r = requests.get(
            EUROPEPMC_SEARCH_URL,
            params={
                "query": f'"{phrase}"',
                "format": "json",
                "pageSize": 5,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=9,
        )
        if r.status_code == 200:
            for rec in (r.json().get("resultList") or {}).get("result") or []:
                cand_title = (sanitize_text(rec.get("title") or "") or "").strip()
                if not cand_title or _title_similarity(title, cand_title) >= 0.90:
                    continue
                doi = normalise_doi(rec.get("doi"))
                if source_doi and doi == source_doi:
                    continue
                year_raw = rec.get("pubYear")
                year = int(year_raw) if str(year_raw or "").isdigit() else None
                author_str = (rec.get("authorString") or "").strip()
                authors = [
                    {"name": a.strip(), "orcid": None, "affiliation": None}
                    for a in author_str.split(",")[:8]
                    if a.strip()
                ]
                pmid = rec.get("pmid")
                url = (
                    f"https://doi.org/{doi}"
                    if doi
                    else f"https://europepmc.org/article/MED/{pmid}" if pmid else ""
                )
                out.append(
                    {
                        "signal": "mentions",
                        "discovery_source": "EuropePMC Mentions",
                        "openalex_id": None,
                        "doi": doi or None,
                        "title": cand_title[:512],
                        "abstract": (
                            sanitize_text(rec.get("abstractText") or "") or ""
                        ).strip(),
                        "year": year,
                        "authors": authors,
                        "institution": (rec.get("affiliation") or "")[:255],
                        "ror": None,
                        "url": url[:512],
                        "pdf_url": None,
                        "cited_by_count": int(rec.get("citedByCount") or 0),
                        "is_oa": (rec.get("isOpenAccess") or "").upper() == "Y",
                        "in_docid": False,
                        "docid_publication_id": None,
                        "docid": "",
                        "existing_item_id": None,
                    }
                )
    except Exception as exc:
        logger.debug("Europe PMC mention search failed: %s", exc)

    # OpenAlex full-text search
    oa_data = _openalex_get(
        OPENALEX_WORKS_URL,
        params={
            "filter": f'fulltext.search:"{phrase}"',
            "per-page": 5,
            "select": OPENALEX_SELECT,
        },
        timeout=9,
    )
    for w in (oa_data or {}).get("results") or []:
        oa_id = short_openalex_id(w.get("id"))
        doi = normalise_doi(w.get("doi"))
        cand_title = w.get("title") or w.get("display_name") or ""
        if source_oa and oa_id == source_oa:
            continue
        if source_doi and doi == source_doi:
            continue
        if _title_similarity(title, cand_title) >= 0.90:
            continue
        cand = _candidate_from_openalex_work(
            w, signal="mentions", discovery_source="OpenAlex Fulltext Mentions"
        )
        if cand:
            out.append(cand)

    return out


def _generate_search_queries(
    groq: GroqClient, item_meta: Dict[str, Any]
) -> Tuple[bool, List[str]]:
    """Ask the fast Groq model for 2 scholarly search queries or sparse-archive flag."""
    system_prompt = (
        "You help discover genuinely related scholarly papers online. "
        "Given a primary record, decide whether it is a sparse archival/heritage scan "
        "(e.g. a scanned letter, music manuscript/score, programme, photograph, or boilerplate "
        "library digitization blurb such as 'Digital copies were created from...' with NO "
        "substantive scientific, medical, technical, policy, or research-product context). "
        "IMPORTANT: Scientific outputs, drugs/herbal medicines, patents, datasets, software, "
        "and innovations with a descriptive abstract are NOT sparse archival items—even if "
        "their title is only 1-3 words (e.g. a product or drug name). "
        'Return JSON: {"is_sparse_archive": boolean, "queries": [string, ...]}. '
        "If is_sparse_archive is true, set queries to []. Otherwise return 1-2 concise "
        "academic search queries (3-7 words each) capturing the exact product/topic name, "
        "domain, and geography/author context so online search finds papers citing, "
        "evaluating, or mentioning it."
    )
    user_prompt = json.dumps(
        {
            "title": item_meta.get("title") or "",
            "abstract": (item_meta.get("abstract") or "")[:900],
            "institution": item_meta.get("institution") or "",
            "content_type": item_meta.get("content_type") or "",
        },
        ensure_ascii=False,
    )
    try:
        parsed, _ = groq.chat_json(
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            model=config.GROQ_FAST_MODEL,
            max_tokens=300,
            timeout=15,
        )
        is_sparse = bool(parsed.get("is_sparse_archive", False))
        queries = [
            str(q).strip()
            for q in (parsed.get("queries") or [])
            if isinstance(q, str) and len(q.strip()) >= 4
        ][:2]
        return is_sparse, ([] if is_sparse else queries)
    except Exception as exc:
        logger.warning("Query generation failed: %s", exc)
        return False, []


def _fetch_online_search_candidates(queries: List[str]) -> List[Dict[str, Any]]:
    """Query OpenAlex (with Crossref fallback) for contextually related online papers."""
    out: List[Dict[str, Any]] = []
    for q in queries[:2]:
        data = _openalex_get(
            OPENALEX_WORKS_URL,
            params={
                "search": q,
                "per-page": 6,
                "sort": "relevance_score:desc",
                "select": OPENALEX_SELECT,
            },
            timeout=10,
        )
        hits = (data or {}).get("results") or []
        for w in hits:
            cand = _candidate_from_openalex_work(
                w, signal="online_search", discovery_source="OpenAlex Search"
            )
            if cand:
                out.append(cand)
        if len(hits) < 2:
            try:
                r = requests.get(
                    CROSSREF_WORKS_URL,
                    params={"query": q, "rows": 4, "mailto": config.OPENALEX_MAILTO},
                    headers={"User-Agent": USER_AGENT},
                    timeout=9,
                )
                if r.status_code == 200:
                    for cr in (r.json().get("message") or {}).get("items") or []:
                        titles = cr.get("title") or []
                        t = (sanitize_text(titles[0] if titles else "") or "").strip()
                        if not t:
                            continue
                        doi = normalise_doi(cr.get("DOI"))
                        year = None
                        for dk in ("published-print", "published-online", "issued"):
                            parts = ((cr.get(dk) or {}).get("date-parts") or [[]])[0]
                            if parts and isinstance(parts[0], int):
                                year = parts[0]
                                break
                        authors = []
                        for a in (cr.get("author") or [])[:10]:
                            name = f"{a.get('given', '')} {a.get('family', '')}".strip()
                            if name:
                                authors.append(
                                    {"name": name, "orcid": None, "affiliation": None}
                                )
                        out.append(
                            {
                                "signal": "online_search",
                                "discovery_source": "Crossref Search",
                                "openalex_id": None,
                                "doi": doi or None,
                                "title": t[:512],
                                "abstract": (
                                    sanitize_text(cr.get("abstract") or "") or ""
                                ).strip(),
                                "year": year,
                                "authors": authors,
                                "institution": "",
                                "ror": None,
                                "url": (
                                    f"https://doi.org/{doi}"
                                    if doi
                                    else (cr.get("URL") or "")
                                )[:512],
                                "pdf_url": None,
                                "cited_by_count": int(
                                    cr.get("is-referenced-by-count") or 0
                                ),
                                "is_oa": False,
                                "in_docid": False,
                                "docid_publication_id": None,
                                "docid": "",
                                "existing_item_id": None,
                            }
                        )
            except Exception as exc:
                logger.debug("Crossref fallback search failed (%s): %s", q, exc)
    return out


_QUERY_STOPWORDS = {
    "study",
    "studies",
    "research",
    "paper",
    "papers",
    "review",
    "analysis",
    "using",
    "based",
    "africa",
    "african",
    "from",
    "with",
    "about",
    "into",
    "over",
    "under",
    "among",
    "between",
    "during",
    "through",
    "treatment",
    "effect",
    "effects",
    "model",
    "models",
    "system",
    "systems",
    "development",
}


def _local_item_to_candidate(
    row: Item,
    year: Optional[int] = None,
    shared_keywords: Optional[List[str]] = None,
) -> Dict[str, Any]:
    resolved_year = (
        year
        if year is not None
        else (row.publication_date.year if row.publication_date else None)
    )
    return {
        "signal": "local_docid",
        "discovery_source": "DOCiD Corpus",
        "openalex_id": short_openalex_id(row.openalex_id) or None,
        "doi": normalise_doi(row.doi) or None,
        "title": row.title or "",
        "abstract": row.abstract or "",
        "year": resolved_year,
        "authors": [
            {"name": a.name, "orcid": a.orcid, "affiliation": None}
            for a in row.authors[:8]
        ],
        "institution": row.institution or "",
        "ror": row.ror,
        "url": row.url or "",
        "pdf_url": row.pdf_url,
        "cited_by_count": int(row.cited_by_count or 0),
        "is_oa": "openaccess" in (row.dc_rights or "").lower(),
        "in_docid": True,
        "docid_publication_id": _docid_publication_id(row),
        "docid": row.docid or "",
        "existing_item_id": row.id,
        "shared_keywords": shared_keywords or [],
    }


def _fetch_local_docid_candidates(
    item_id: int, source_label: Optional[str] = None
) -> List[Dict[str, Any]]:
    """Fetch top local DOCiD corpus candidates enriched with abstract snippets."""
    from uraas.services.keyword_service import related_by_keywords

    kw_hits = related_by_keywords(
        item_id, limit=10, source_label=source_label, docid_only=True
    )
    session = SessionLocal()
    try:
        out: List[Dict[str, Any]] = []
        seen_ids: Set[int] = {item_id}

        ids = [h["id"] for h in kw_hits if h.get("id")]
        if ids:
            rows = session.query(Item).filter(Item.id.in_(ids)).all()
            by_id = {r.id: r for r in rows}
            for h in kw_hits:
                row = by_id.get(h["id"])
                if not row or row.id in seen_ids:
                    continue
                seen_ids.add(row.id)
                out.append(
                    _local_item_to_candidate(
                        row,
                        year=h.get("year"),
                        shared_keywords=h.get("shared_keywords") or [],
                    )
                )

        # Surface companion DOCiD items for small owners / individual researchers
        source_row = session.query(Item).filter_by(id=item_id).first()
        owner_inst = (source_row.institution or "").strip() if source_row else ""
        if owner_inst:
            owner_count = (
                session.query(func.count(Item.id))
                .filter(Item.institution == owner_inst)
                .scalar()
                or 0
            )
            if owner_count <= 15:
                q = session.query(Item).filter(
                    Item.institution == owner_inst,
                    Item.id != item_id,
                    or_(
                        Item.docid_publication_id.isnot(None),
                        Item.source_repository.ilike("DOCiD%"),
                    ),
                )
                if source_label:
                    q = q.filter(Item.source_repository == source_label)
                for row in q.limit(4).all():
                    if row.id in seen_ids or not _docid_publication_id(row):
                        continue
                    seen_ids.add(row.id)
                    out.append(_local_item_to_candidate(row))

        return out
    finally:
        session.close()


def _fetch_local_query_docid_candidates(
    item_id: int,
    queries: List[str],
    source_label: Optional[str] = None,
    exclude_ids: Optional[Set[int]] = None,
) -> List[Dict[str, Any]]:
    """Fallback local DOCiD search matching tokens from LLM-generated queries."""
    tokens: List[str] = []
    seen_tokens: Set[str] = set()
    for q in queries:
        for tok in re.findall(r"[A-Za-z0-9]+", (q or "").lower()):
            if len(tok) < 4 or tok in _QUERY_STOPWORDS or tok in seen_tokens:
                continue
            seen_tokens.add(tok)
            tokens.append(tok)
            if len(tokens) >= 6:
                break
        if len(tokens) >= 6:
            break

    if not tokens:
        return []

    excluded = set(exclude_ids or set())
    excluded.add(item_id)

    session = SessionLocal()
    try:
        token_clauses = [
            or_(Item.title.ilike(f"%{tok}%"), Item.abstract.ilike(f"%{tok}%"))
            for tok in tokens
        ]
        q = session.query(Item).filter(
            Item.id != item_id,
            or_(
                Item.docid_publication_id.isnot(None),
                Item.source_repository.ilike("DOCiD%"),
            ),
            or_(*token_clauses),
        )
        if source_label:
            q = q.filter(Item.source_repository == source_label)

        rows = q.limit(40).all()
        scored: List[Tuple[int, Item]] = []
        for row in rows:
            if row.id in excluded or not _docid_publication_id(row):
                continue
            title_low = (row.title or "").lower()
            abs_low = (row.abstract or "").lower()
            score = 0
            for tok in tokens:
                if tok in title_low:
                    score += 2
                if tok in abs_low:
                    score += 1
            if score > 0:
                scored.append((score, row))

        scored.sort(key=lambda pair: (-pair[0], pair[1].id))
        return [_local_item_to_candidate(row) for _, row in scored[:6]]
    finally:
        session.close()


def _deduplicate_and_tag_candidates(
    session,
    source_meta: Dict[str, Any],
    raw_candidates: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Deduplicate by DOI, OpenAlex ID, and normalized title; tag DB matches."""
    source_doi = normalise_doi(source_meta.get("doi"))
    source_oa = short_openalex_id(source_meta.get("openalex_id"))
    source_norm_title = _normalize_title(source_meta.get("title"))

    seen_dois: Set[str] = set()
    seen_oas: Set[str] = set()
    seen_titles: Set[str] = set()
    unique: List[Dict[str, Any]] = []

    priority = {
        "cited_by": 0,
        "cites": 1,
        "mentions": 2,
        "local_docid": 3,
        "related_work": 4,
        "online_search": 5,
    }
    ordered = sorted(raw_candidates, key=lambda c: priority.get(c.get("signal", ""), 9))

    for cand in ordered:
        title = (cand.get("title") or "").strip()
        norm_title = _normalize_title(title)
        if not norm_title:
            continue
        if source_norm_title and norm_title == source_norm_title:
            continue
        doi = normalise_doi(cand.get("doi"))
        oa_id = short_openalex_id(cand.get("openalex_id"))
        if source_doi and doi == source_doi:
            continue
        if source_oa and oa_id == source_oa:
            continue
        if doi and doi in seen_dois:
            continue
        if oa_id and oa_id in seen_oas:
            continue
        if norm_title in seen_titles:
            continue
        if doi:
            seen_dois.add(doi)
        if oa_id:
            seen_oas.add(oa_id)
        seen_titles.add(norm_title)
        unique.append(cand)

    # Batch-check existing Items for online candidates
    dois_to_check = [
        c["doi"] for c in unique if c.get("doi") and not c.get("existing_item_id")
    ]
    oas_to_check = [
        c["openalex_id"]
        for c in unique
        if c.get("openalex_id") and not c.get("existing_item_id")
    ]
    by_doi: Dict[str, Item] = {}
    by_oa: Dict[str, Item] = {}
    if dois_to_check:
        for row in (
            session.query(Item).filter(func.lower(Item.doi).in_(dois_to_check)).all()
        ):
            by_doi[normalise_doi(row.doi)] = row
    if oas_to_check:
        for row in session.query(Item).filter(Item.openalex_id.in_(oas_to_check)).all():
            by_oa[short_openalex_id(row.openalex_id)] = row

    for cand in unique:
        if cand.get("existing_item_id"):
            continue
        existing = by_doi.get(normalise_doi(cand.get("doi"))) or by_oa.get(
            short_openalex_id(cand.get("openalex_id"))
        )
        if existing:
            cand["existing_item_id"] = existing.id
            pub_id = _docid_publication_id(existing)
            if pub_id:
                cand["in_docid"] = True
                cand["docid_publication_id"] = pub_id
                cand["docid"] = existing.docid or ""

    return unique[:24]


def _llm_verify_and_rank(
    groq: GroqClient,
    item_meta: Dict[str, Any],
    candidates: List[Dict[str, Any]],
    limit: int,
) -> Tuple[List[Dict[str, Any]], str]:
    """Use Groq to verify actual contextual relevance and rank grounded candidates."""
    if not candidates:
        return [], config.GROQ_MODEL

    condensed = []
    for idx, c in enumerate(candidates):
        condensed.append(
            {
                "idx": idx,
                "signal": c.get("signal"),
                "in_docid": bool(c.get("in_docid")),
                "year": c.get("year"),
                "institution": (c.get("institution") or "")[:100],
                "title": (c.get("title") or "")[:200],
                "abstract_snippet": (c.get("abstract") or "")[:350],
            }
        )

    system_prompt = (
        "You are an expert scholarly editor curating Related DOCiDs for an African "
        "research repository. Select ONLY candidates from the supplied list using "
        "their integer `idx`—NEVER invent or modify papers.\n\n"
        "Rules:\n"
        "1. Prioritize verified direct citations (`cited_by`, `cites`) and direct "
        "mentions (`mentions`) unless clearly a false collision.\n"
        "2. Judge ACTUAL contextual/topical relatedness from titles and abstracts. "
        "Reject boilerplate/superficial matches (e.g. 'Staff Publications', generic "
        "library digitization blurbs with no real topical or collection relation).\n"
        "3. Whenever genuinely relevant `in_docid: true` candidates exist in the list, "
        "ALWAYS include them alongside top citing/online candidates (do not omit genuine "
        "`in_docid: true` matches just because external search returned many items).\n"
        "4. Return JSON strictly matching:\n"
        '{"selected": [{"idx": int, "relation_type": "cited_by"|"cites"|"mentions"|"related_work", '
        '"relevance_score": float (0.0-1.0), "reason": string (concise 1 sentence)}]}\n'
        'If none are genuinely related, return {"selected": []}.'
    )
    user_prompt = json.dumps(
        {
            "primary_paper": {
                "title": item_meta.get("title") or "",
                "abstract": (item_meta.get("abstract") or "")[:900],
                "institution": item_meta.get("institution") or "",
                "year": item_meta.get("year"),
            },
            "max_results": limit,
            "candidates": condensed,
        },
        ensure_ascii=False,
    )

    parsed, model_used = groq.chat_json(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        model=config.GROQ_MODEL,
        max_tokens=1800,
        timeout=25,
    )
    raw_selected = parsed.get("selected") or []
    if not isinstance(raw_selected, list):
        return [], model_used

    verified: List[Dict[str, Any]] = []
    seen_idx: Set[int] = set()
    seen_titles: Set[str] = set()
    for entry in raw_selected:
        if not isinstance(entry, dict):
            continue
        idx = entry.get("idx")
        if not isinstance(idx, int) or idx < 0 or idx >= len(candidates):
            continue
        if idx in seen_idx:
            continue
        cand = candidates[idx]
        norm_title = _normalize_title(cand.get("title"))
        if norm_title and norm_title in seen_titles:
            continue
        try:
            score = float(entry.get("relevance_score", 0.0))
        except (TypeError, ValueError):
            score = 0.0
        score = max(0.0, min(1.0, score))
        if score < 0.55:
            continue

        # Preserve ground-truth citation relationship types from OpenAlex graph
        signal = cand.get("signal")
        if signal in ("cited_by", "cites"):
            rel_type = signal
        else:
            proposed = str(entry.get("relation_type") or "related_work").strip().lower()
            rel_type = proposed if proposed in VALID_RELATION_TYPES else "related_work"

        seen_idx.add(idx)
        if norm_title:
            seen_titles.add(norm_title)
        verified.append(
            {
                "candidate": cand,
                "relation_type": rel_type,
                "relevance_score": round(score, 4),
                "reason": (str(entry.get("reason") or "").strip())[:400],
            }
        )
        if len(verified) >= limit:
            break

    verified.sort(key=lambda x: -x["relevance_score"])
    return verified, model_used


def _attach_authors(
    session, item: Item, authors: List[Dict[str, Optional[str]]], ror: Optional[str]
) -> None:
    if item.authors:
        return
    for entry in authors[:12]:
        name = (entry.get("name") or "").strip()
        if not name:
            continue
        norm = " ".join(name.lower().split())
        existing = session.query(Author).filter_by(normalized_name=norm).first()
        if not existing:
            existing = Author(
                name=name[:255],
                normalized_name=norm[:255],
                orcid=entry.get("orcid"),
                ror=ror,
            )
            session.add(existing)
            session.flush()
        if existing not in item.authors:
            item.authors.append(existing)


def _ingest_discovered_candidate(session, cand: Dict[str, Any]) -> Tuple[Item, bool]:
    """Find or persist a discovered online paper in URAAS's `items` table."""
    if cand.get("existing_item_id"):
        existing = session.query(Item).filter_by(id=cand["existing_item_id"]).first()
        if existing:
            return existing, False

    doi = normalise_doi(cand.get("doi")) or None
    oa_id = short_openalex_id(cand.get("openalex_id")) or None
    url = (cand.get("url") or "").strip()[:512] or None
    norm_title = _normalize_title(cand.get("title"))

    if doi:
        existing = session.query(Item).filter(func.lower(Item.doi) == doi).first()
        if existing:
            return existing, False
    if oa_id:
        existing = session.query(Item).filter(Item.openalex_id == oa_id).first()
        if existing:
            return existing, False
    if url:
        existing = session.query(Item).filter(Item.url == url).first()
        if existing:
            return existing, False
    if norm_title:
        title_hit = (
            session.query(Item)
            .filter(func.lower(Item.title) == (cand.get("title") or "").strip().lower())
            .first()
        )
        if title_hit:
            return title_hit, False

    # Construct guaranteed-unique fallback URL if upstream omitted one
    if not url:
        fallback_key = doi or oa_id or norm_title[:64].replace(" ", "-")
        url = f"https://uraas.local/discovered/{fallback_key}"
        url = url[:512]

    src_name = cand.get("discovery_source") or "OpenAlex"
    if "EuropePMC" in src_name:
        source_repo = "EuropePMC (Related Discovery)"
    elif "Crossref" in src_name:
        source_repo = "Crossref (Related Discovery)"
    else:
        source_repo = "OpenAlex (Related Discovery)"

    title = (
        sanitize_text(cand.get("title") or "") or cand.get("title") or "(untitled)"
    )[:512]
    abstract = sanitize_text(cand.get("abstract") or "")
    year = cand.get("year")
    pub_date = (
        datetime(year, 1, 1) if isinstance(year, int) and 1500 <= year <= 2100 else None
    )

    sc_info = classify_special_collection(
        {"title": title, "abstract": abstract, "dc_subject": ""}
    )
    new_item = Item(
        title=title,
        dc_title=title,
        abstract=abstract,
        doi=doi,
        dc_identifier_doi=doi,
        openalex_id=oa_id,
        url=url,
        dc_identifier_uri=url,
        pdf_url=cand.get("pdf_url"),
        publication_date=pub_date,
        dc_date_issued=str(year) if year else None,
        source_repository=source_repo,
        source_record_id=oa_id or doi,
        institution=(cand.get("institution") or "")[:255] or None,
        ror=cand.get("ror"),
        cited_by_count=int(cand.get("cited_by_count") or 0),
        dc_rights=(
            "info:eu-repo/semantics/openAccess"
            if cand.get("is_oa")
            else "info:eu-repo/semantics/restrictedAccess"
        ),
        ai_keywords=keywords_for(title, abstract),
        special_collection_score=sc_info.get("special_collection_score", 0.0),
        special_collection_categories=sc_info.get("special_collection_categories", ""),
    )
    session.add(new_item)
    session.flush()
    _attach_authors(session, new_item, cand.get("authors") or [], cand.get("ror"))

    if config.PUSH_RELATED_TO_DOCID and config.DOCID_EMAIL and config.DOCID_PASSWORD:
        try:
            from uraas.services.docid_client import DocIDClient

            res = DocIDClient().publish_item(new_item)
            if res.get("_assigned_docid"):
                new_item.docid = res["_assigned_docid"]
                new_item.docid_assigned_at = datetime.utcnow()
            if res.get("_publication_id"):
                new_item.docid_publication_id = str(res["_publication_id"])
        except Exception as exc:
            logger.warning("Opt-in DOCiD push failed for item %s: %s", new_item.id, exc)

    return new_item, True


def _upsert_citation_edge(
    session,
    source_item: Item,
    related_item: Item,
    relation_type: str,
) -> None:
    """Persist a directed citation edge for verified `cited_by` / `cites` links."""
    if relation_type not in ("cited_by", "cites"):
        return
    citing_item, cited_item = (
        (related_item, source_item)
        if relation_type == "cited_by"
        else (source_item, related_item)
    )
    citing_ident = {
        "item_id": citing_item.id,
        "doi": citing_item.doi,
        "openalex_id": citing_item.openalex_id,
        "title": citing_item.title,
    }
    cited_ident = {
        "item_id": cited_item.id,
        "doi": cited_item.doi,
        "openalex_id": cited_item.openalex_id,
        "title": cited_item.title,
    }
    ek = edge_key(citing_ident, cited_ident)
    existing = session.query(Citation).filter_by(edge_key=ek).first()
    if existing:
        if not existing.citing_item_id:
            existing.citing_item_id = citing_item.id
        if not existing.cited_item_id:
            existing.cited_item_id = cited_item.id
        return
    session.add(
        Citation(
            citing_item_id=citing_item.id,
            cited_item_id=cited_item.id,
            citation_date=datetime.utcnow(),
            source="openalex",
            citing_doi=normalise_doi(citing_item.doi) or None,
            citing_openalex_id=short_openalex_id(citing_item.openalex_id) or None,
            citing_title=citing_item.title,
            citing_year=(
                citing_item.publication_date.year
                if citing_item.publication_date
                else None
            ),
            cited_doi=normalise_doi(cited_item.doi) or None,
            cited_openalex_id=short_openalex_id(cited_item.openalex_id) or None,
            cited_title=cited_item.title,
            cited_year=(
                cited_item.publication_date.year
                if cited_item.publication_date
                else None
            ),
            edge_key=ek,
        )
    )


def _format_item_entry(
    rec: RelatedRecommendation,
    item: Item,
) -> Dict[str, Any]:
    pub_id = _docid_publication_id(item)
    return {
        "id": item.id,
        "docid_publication_id": pub_id,
        "docid": item.docid or "",
        "in_docid": bool(pub_id),
        "title": item.title,
        "authors": [a.name for a in item.authors[:6]],
        "institution": item.institution or "",
        "doi": item.doi or "",
        "url": item.url or "",
        "openalex_id": item.openalex_id or "",
        "year": item.publication_date.year if item.publication_date else None,
        "relation_type": rec.relation_type,
        "reason": rec.reason or "",
        "relevance_score": round(float(rec.relevance_score or 0.0), 4),
        "overlap_score": round(float(rec.relevance_score or 0.0), 4),
        "discovery_source": rec.discovery_source or "",
        "shared_keywords": [],
    }


def _select_balanced(entries: List[Dict[str, Any]], limit: int) -> List[Dict[str, Any]]:
    """Keep verified `in_docid` matches alongside top external discoveries."""
    if len(entries) <= limit:
        return list(entries)
    in_doc = [e for e in entries if e.get("in_docid")]
    ext = [e for e in entries if not e.get("in_docid")]
    if not in_doc or not ext:
        return list(entries[:limit])

    in_doc.sort(key=lambda r: -float(r.get("relevance_score", 0.0)))
    ext.sort(key=lambda r: -float(r.get("relevance_score", 0.0)))

    keep_in_doc = min(len(in_doc), max(2, limit // 2))
    chosen = list(in_doc[:keep_in_doc])
    rem_ext = ext[: max(0, limit - len(chosen))]
    chosen.extend(rem_ext)

    if len(chosen) < limit:
        for pool in (in_doc[keep_in_doc:], ext[len(rem_ext) :]):
            for entry in pool:
                if len(chosen) >= limit:
                    break
                chosen.append(entry)

    chosen.sort(key=lambda r: -float(r.get("relevance_score", 0.0)))
    return chosen


def _load_cached_response(
    session,
    item_id: int,
    limit: int,
    docid_only: bool,
) -> Optional[Dict[str, Any]]:
    state = session.query(RelatedDiscoveryState).filter_by(item_id=item_id).first()
    if not state or not state.last_checked_at or state.status != "ok":
        return None
    ttl = timedelta(hours=max(1, config.RELATED_CACHE_TTL_HOURS))
    if datetime.utcnow() - state.last_checked_at > ttl:
        return None

    rows = (
        session.query(RelatedRecommendation, Item)
        .join(Item, Item.id == RelatedRecommendation.related_item_id)
        .filter(RelatedRecommendation.source_item_id == item_id)
        .order_by(
            RelatedRecommendation.relevance_score.desc(), RelatedRecommendation.id.asc()
        )
        .all()
    )
    all_entries = [_format_item_entry(rec, it) for rec, it in rows]
    if docid_only:
        selected = [e for e in all_entries if e["in_docid"]][:limit]
    else:
        selected = _select_balanced(all_entries, limit)
    return {
        "related": selected,
        "mode": "llm_citation_discovery",
        "model": state.model_name or config.GROQ_MODEL,
        "cached": True,
        "ingested_new_count": 0,
        "in_docid_count": sum(1 for e in selected if e["in_docid"]),
        "external_count": sum(1 for e in selected if not e["in_docid"]),
    }


def _keyword_fallback_response(
    item_id: int,
    limit: int,
    source_label: Optional[str],
    docid_only: bool,
) -> Dict[str, Any]:
    from uraas.services.keyword_service import related_by_keywords

    kw_results = related_by_keywords(
        item_id, limit=limit, source_label=source_label, docid_only=docid_only
    )
    formatted = []
    for r in kw_results:
        pub_id = r.get("docid_publication_id")
        formatted.append(
            {
                **r,
                "in_docid": bool(pub_id),
                "authors": r.get("authors", []),
                "url": r.get("url", ""),
                "openalex_id": r.get("openalex_id", ""),
                "relation_type": "related_work",
                "reason": (
                    "Matched on shared concepts: "
                    + ", ".join(r.get("shared_keywords") or [])
                    if r.get("shared_keywords")
                    else "Thematic corpus match"
                ),
                "relevance_score": r.get("overlap_score", 0.0),
                "discovery_source": "Keyword Fallback",
            }
        )
    return {
        "related": formatted,
        "mode": "keywords_fallback",
        "model": None,
        "cached": False,
        "ingested_new_count": 0,
        "in_docid_count": sum(1 for e in formatted if e["in_docid"]),
        "external_count": sum(1 for e in formatted if not e["in_docid"]),
    }


def related_by_llm_and_citations(
    item_id: int,
    limit: int = 10,
    source_label: Optional[str] = None,
    docid_only: bool = False,
    refresh: bool = False,
) -> Dict[str, Any]:
    """Return LLM-verified, grounded citations, mentions, and online related papers."""
    if not config.GROQ_API_KEY:
        return _keyword_fallback_response(item_id, limit, source_label, docid_only)

    lock = _item_lock(item_id)
    with lock:
        session = SessionLocal()
        try:
            source_item = session.query(Item).filter_by(id=item_id).first()
            if not source_item:
                return {
                    "related": [],
                    "mode": "llm_citation_discovery",
                    "model": config.GROQ_MODEL,
                    "cached": False,
                    "ingested_new_count": 0,
                    "in_docid_count": 0,
                    "external_count": 0,
                }

            if not refresh:
                cached = _load_cached_response(session, item_id, limit, docid_only)
                if cached is not None:
                    return cached

            item_meta = {
                "id": source_item.id,
                "title": source_item.title or "",
                "abstract": source_item.abstract or "",
                "doi": source_item.doi or "",
                "openalex_id": source_item.openalex_id or "",
                "institution": source_item.institution or "",
                "content_type": source_item.content_type or "",
                "year": (
                    source_item.publication_date.year
                    if source_item.publication_date
                    else None
                ),
            }
        finally:
            session.close()

        try:
            groq = GroqClient()

            # Parallelize primary OpenAlex resolution, mentions, query gen, and local shortlist
            with ThreadPoolExecutor(max_workers=4) as pool:
                f_oa = pool.submit(_resolve_primary_on_openalex, item_meta)
                f_mentions = pool.submit(_fetch_mention_candidates, item_meta)
                f_queries = pool.submit(_generate_search_queries, groq, item_meta)
                f_local = pool.submit(
                    _fetch_local_docid_candidates, item_id, source_label
                )

                oa_work = f_oa.result()
                mention_cands = f_mentions.result()
                is_sparse_archive, search_queries = f_queries.result()
                local_cands = f_local.result()

            raw_candidates: List[Dict[str, Any]] = list(mention_cands) + list(
                local_cands
            )
            if not is_sparse_archive and search_queries and len(local_cands) < 6:
                raw_candidates.extend(
                    _fetch_local_query_docid_candidates(
                        item_id,
                        search_queries,
                        source_label=source_label,
                        exclude_ids={
                            c["existing_item_id"]
                            for c in local_cands
                            if c.get("existing_item_id")
                        },
                    )
                )
            with ThreadPoolExecutor(max_workers=2) as pool2:
                futures = []
                if oa_work:
                    futures.append(pool2.submit(_fetch_citation_candidates, oa_work))
                if not is_sparse_archive and search_queries:
                    futures.append(
                        pool2.submit(_fetch_online_search_candidates, search_queries)
                    )
                for fut in futures:
                    raw_candidates.extend(fut.result())

            persist_session = SessionLocal()
            try:
                source_db = persist_session.query(Item).filter_by(id=item_id).first()
                if not source_db:
                    return _keyword_fallback_response(
                        item_id, limit, source_label, docid_only
                    )

                # Persist resolved OpenAlex ID / DOI back onto primary Item
                if oa_work:
                    resolved_oa = short_openalex_id(oa_work.get("id"))
                    resolved_doi = normalise_doi(oa_work.get("doi"))
                    if resolved_oa and not source_db.openalex_id:
                        clash = (
                            persist_session.query(Item)
                            .filter(Item.openalex_id == resolved_oa, Item.id != item_id)
                            .first()
                        )
                        if not clash:
                            source_db.openalex_id = resolved_oa
                    if resolved_doi and not source_db.doi:
                        clash = (
                            persist_session.query(Item)
                            .filter(
                                func.lower(Item.doi) == resolved_doi, Item.id != item_id
                            )
                            .first()
                        )
                        if not clash:
                            source_db.doi = resolved_doi
                            source_db.dc_identifier_doi = resolved_doi

                candidates = _deduplicate_and_tag_candidates(
                    persist_session, item_meta, raw_candidates
                )
                # Rank up to max(limit + 6, 16) so both in-DOCiD and external hits persist
                verified, model_used = _llm_verify_and_rank(
                    groq, item_meta, candidates, limit=max(limit + 6, 16)
                )

                # Replace cached recommendations atomically
                persist_session.query(RelatedRecommendation).filter_by(
                    source_item_id=item_id
                ).delete(synchronize_session=False)

                ingested_new = 0
                persisted_entries: List[Dict[str, Any]] = []
                for v in verified:
                    cand = v["candidate"]
                    target_item, was_new = _ingest_discovered_candidate(
                        persist_session, cand
                    )
                    if target_item.id == item_id:
                        continue
                    if was_new:
                        ingested_new += 1

                    _upsert_citation_edge(
                        persist_session, source_db, target_item, v["relation_type"]
                    )
                    rec = RelatedRecommendation(
                        source_item_id=item_id,
                        related_item_id=target_item.id,
                        relation_type=v["relation_type"],
                        relevance_score=v["relevance_score"],
                        reason=v["reason"],
                        discovery_source=cand.get("discovery_source") or "OpenAlex",
                        model_name=model_used,
                        created_at=datetime.utcnow(),
                    )
                    persist_session.add(rec)
                    persist_session.flush()
                    persisted_entries.append(_format_item_entry(rec, target_item))

                state = (
                    persist_session.query(RelatedDiscoveryState)
                    .filter_by(item_id=item_id)
                    .first()
                )
                if not state:
                    state = RelatedDiscoveryState(item_id=item_id)
                    persist_session.add(state)
                state.last_checked_at = datetime.utcnow()
                state.status = "ok"
                state.candidate_count = len(candidates)
                state.selected_count = len(persisted_entries)
                state.ingested_new_count = ingested_new
                state.model_name = model_used
                state.error = None
                persist_session.commit()

                if docid_only:
                    selected = [e for e in persisted_entries if e["in_docid"]][:limit]
                else:
                    selected = _select_balanced(persisted_entries, limit)
                return {
                    "related": selected,
                    "mode": "llm_citation_discovery",
                    "model": model_used,
                    "cached": False,
                    "ingested_new_count": ingested_new,
                    "in_docid_count": sum(1 for e in selected if e["in_docid"]),
                    "external_count": sum(1 for e in selected if not e["in_docid"]),
                }
            except Exception:
                persist_session.rollback()
                raise
            finally:
                persist_session.close()
        except Exception as exc:
            logger.error(
                "LLM related discovery failed for item %s (%s); falling back to keywords",
                item_id,
                exc,
            )
            return _keyword_fallback_response(item_id, limit, source_label, docid_only)
