"""
Keyword Service
Per-record keyword access, backfill, and keyword-driven discovery.

The corpus-wide keyword cloud already lived in the analytics engine, but
there was nothing serving keywords for a *single* record: Item.ai_keywords is
written once at insert time by the ingestion pipeline and never touched
again, so any record that predates keyword extraction (or whose title and
abstract arrived empty and were filled in later) stays blank forever. This
module is the read/repair layer over that column, plus the two lookups a
partner integration actually needs: which records share a record's keywords,
and which records carry a given keyword.
"""

import logging
import math
import re
import threading
import time
from typing import Any, Dict, List, Optional, Set, Tuple

from sqlalchemy import and_, func, or_

from uraas.config import config
from uraas.database import Item, SessionLocal
from uraas.services.sc_engine import SC_FILTER
from uraas.utils.ai_classifier import extract_keywords

logger = logging.getLogger(__name__)

# Keywords are stored as a single comma-separated string on the item. The
# pipeline writes them already normalised; older rows and hand-edited ones
# are not, so every read goes through _split().
SEPARATOR = ", "

# extract_keywords() is corpus-aware and returns up to top_n terms ranked by
# TF-IDF. Per record we want a tight, human-readable set, not the long tail.
PER_ITEM_TOP_N = 15


def _split(raw: Optional[str]) -> List[str]:
    """Parse the stored comma-separated column into a clean keyword list."""
    if not raw:
        return []
    seen = set()
    out = []
    for part in raw.split(","):
        kw = " ".join(part.split()).strip(" .;:-")
        if not kw:
            continue
        low = kw.lower()
        if low in seen:
            continue
        seen.add(low)
        out.append(kw)
    return out


def _extract_for_item(item: Item, top_n: int = PER_ITEM_TOP_N) -> List[str]:
    """Run extraction over one record's own text.

    No corpus is passed: extract_keywords() falls back to a log-frequency
    proxy for IDF, which is the right trade for a single record. The
    corpus-level ranking is what get_keyword_cloud() is for.
    """
    try:
        results = extract_keywords(item.title or "", item.abstract or "", top_n=top_n)
    except Exception as exc:
        logger.error("keyword extraction failed for item %s: %s", item.id, exc)
        return []
    return [r["word"] for r in results if r.get("word")]


def get_item_keywords(item_id: int, extract_if_missing: bool = True) -> Dict:
    """Keywords for one record.

    Falls back to extracting from title and abstract when the stored column
    is empty, and persists what it extracts so the next read is a plain
    column fetch. `source` tells the caller which path produced the answer.
    """
    session = SessionLocal()
    try:
        item = session.query(Item).filter_by(id=item_id).first()
        if not item:
            return {"item_id": item_id, "keywords": [], "source": "not_found"}

        stored = _split(item.ai_keywords)
        if stored:
            return {
                "item_id": item_id,
                "keywords": stored,
                "subjects": _split(item.dc_subject),
                "source": "stored",
            }

        if not extract_if_missing:
            return {
                "item_id": item_id,
                "keywords": [],
                "subjects": _split(item.dc_subject),
                "source": "empty",
            }

        extracted = _extract_for_item(item)
        subjects = _split(item.dc_subject)
        if extracted:
            item.ai_keywords = SEPARATOR.join(extracted)
            try:
                session.commit()
            except Exception as exc:
                session.rollback()
                logger.error("could not persist keywords for item %s: %s", item_id, exc)
        return {
            "item_id": item_id,
            "keywords": extracted,
            "subjects": subjects,
            "source": "extracted",
        }
    finally:
        session.close()


_KW_DF_TTL_S = 600
_kw_df_lock = threading.Lock()
_kw_df_cache: Dict[str, Any] = {
    "expires_at": 0.0,
    "item_count": -1,
    "total_docs": 0,
    "df": {},
}


def invalidate_keyword_df_cache() -> None:
    """Clear cached keyword document frequencies after corpus mutations."""
    with _kw_df_lock:
        _kw_df_cache["expires_at"] = 0.0
        _kw_df_cache["item_count"] = -1
        _kw_df_cache["total_docs"] = 0
        _kw_df_cache["df"] = {}


def _get_keyword_df(session) -> Tuple[int, Dict[str, int]]:
    """Return (total_docs_with_keywords, {keyword: doc_freq}), cached briefly."""
    now = time.monotonic()
    item_count = session.query(func.count(Item.id)).scalar() or 0
    with _kw_df_lock:
        if (
            _kw_df_cache["expires_at"] > now
            and _kw_df_cache["item_count"] == item_count
        ):
            return _kw_df_cache["total_docs"], _kw_df_cache["df"]

    rows = (
        session.query(Item.ai_keywords)
        .filter(Item.ai_keywords.isnot(None), Item.ai_keywords != "")
        .all()
    )
    df: Dict[str, int] = {}
    for (raw_kw,) in rows:
        for w in {part.lower() for part in _split(raw_kw)}:
            df[w] = df.get(w, 0) + 1
    total_docs = len(rows)

    with _kw_df_lock:
        _kw_df_cache["expires_at"] = time.monotonic() + _KW_DF_TTL_S
        _kw_df_cache["item_count"] = item_count
        _kw_df_cache["total_docs"] = total_docs
        _kw_df_cache["df"] = df
    return total_docs, df


def _normalize_title(title: Optional[str]) -> str:
    """Normalise a record title for duplicate detection."""
    raw = (title or "").strip().lower()
    if not raw:
        return ""
    norm = " ".join(re.sub(r"[^\w\s]", "", raw).split())
    if not norm or norm == "untitled":
        return ""
    return norm


def backfill_keywords(limit: int = 500, force: bool = False, offset: int = 0) -> Dict:
    """Fill ai_keywords for records that have none.

    `force` re-extracts records that already have keywords, which is only
    worth doing after a change to the extractor itself.
    """
    session = SessionLocal()
    safe_offset = max(0, int(offset or 0))
    stats: Dict[str, Any] = {
        "scanned": 0,
        "updated": 0,
        "no_text": 0,
        "skipped": 0,
        "offset": safe_offset,
        "total": 0,
    }
    try:
        q = session.query(Item).order_by(Item.id.asc())
        if not force:
            q = q.filter(or_(Item.ai_keywords.is_(None), Item.ai_keywords == ""))
        stats["total"] = q.count()
        items = q.offset(safe_offset).limit(limit).all()

        for item in items:
            stats["scanned"] += 1
            if not (item.title or item.abstract):
                stats["no_text"] += 1
                continue
            words = _extract_for_item(item)
            if not words:
                stats["skipped"] += 1
                continue
            item.ai_keywords = SEPARATOR.join(words)
            stats["updated"] += 1

        if stats["updated"]:
            session.commit()
            invalidate_keyword_df_cache()
        logger.info("keyword backfill: %s", stats)
        return stats
    except Exception as exc:
        session.rollback()
        logger.error("keyword backfill failed: %s", exc)
        stats["error"] = str(exc)
        return stats
    finally:
        session.close()


def search_by_keyword(
    keyword: str, limit: int = 50, sc_only: bool = False
) -> List[Dict]:
    """Records carrying a keyword, matched against ai_keywords and dc_subject."""
    kw = (keyword or "").strip()
    if not kw:
        return []

    session = SessionLocal()
    try:
        pattern = f"%{kw}%"
        q = session.query(Item).filter(
            or_(Item.ai_keywords.ilike(pattern), Item.dc_subject.ilike(pattern))
        )
        if sc_only:
            q = q.filter(SC_FILTER)
        rows = q.limit(limit).all()

        low = kw.lower()
        out = []
        for item in rows:
            words = _split(item.ai_keywords)
            # ilike matched anywhere in the string, including the middle of a
            # longer term. Report whether the keyword is a term in its own
            # right so the caller can tell an exact hit from a substring one.
            exact = any(w.lower() == low for w in words)
            out.append(
                {
                    "id": item.id,
                    "title": item.title,
                    "doi": item.doi or "",
                    "year": (
                        item.publication_date.year if item.publication_date else None
                    ),
                    "keywords": words[:10],
                    "exact_match": exact,
                }
            )
        out.sort(key=lambda r: (not r["exact_match"], -(r["year"] or 0)))
        return out
    except Exception as exc:
        logger.error("search_by_keyword(%s): %s", kw, exc)
        return []
    finally:
        session.close()


def _docid_publication_id(item: Any) -> Optional[str]:
    """Return DOCiD's integer publication id (as str) if URAAS holds one."""
    if getattr(item, "docid_publication_id", None):
        return str(item.docid_publication_id)
    if item.source_record_id and (item.source_repository or "").startswith("DOCiD"):
        return str(item.source_record_id)
    return None


_INSTITUTION_ALIASES = {
    "unilag": "university of lagos",
    "uon": "university of nairobi",
}


def _institution_bucket(institution: Optional[str], ror: Optional[str]) -> str:
    """Normalise an item's repository/institution into a grouping key."""
    if ror and ror.strip():
        return ror.strip().lower()
    raw = (institution or "").strip().lower()
    if not raw:
        return ""
    cleaned = " ".join(re.sub(r"\s*\([^)]*\)\s*", " ", raw).split())
    return _INSTITUTION_ALIASES.get(cleaned, cleaned)


def _independent_terms(terms: Set[str]) -> Set[str]:
    """Drop unigrams that are sub-words of a multi-word phrase in `terms`."""
    phrase_tokens = {tok for t in terms if " " in t for tok in t.split()}
    return {t for t in terms if " " in t or t not in phrase_tokens}


def related_by_keywords(
    item_id: int,
    limit: int = 10,
    source_label: Optional[str] = None,
    docid_only: bool = False,
) -> List[Dict]:
    """Records sharing the most keywords with this one.

    Deliberately a keyword overlap, not a citation-graph neighbourhood - the
    two answer different questions, and the citation graph is served by
    uraas.services.citation_tracker. Scored by IDF-weighted Jaccard overlap
    with precision floors and duplicate-title suppression.
    """
    session = SessionLocal()
    try:
        item = session.query(Item).filter_by(id=item_id).first()
        if not item:
            return []
        source_words = {w.lower() for w in _split(item.ai_keywords)}
        if not source_words and (item.title or item.abstract):
            extracted = _extract_for_item(item)
            if extracted:
                item.ai_keywords = SEPARATOR.join(extracted)
                try:
                    session.commit()
                    invalidate_keyword_df_cache()
                except Exception as exc:
                    session.rollback()
                    logger.error(
                        "could not persist lazy keywords for item %s: %s",
                        item_id,
                        exc,
                    )
                source_words = {w.lower() for w in extracted}
        if not source_words:
            return []

        total_docs, df = _get_keyword_df(session)
        safe_total = max(total_docs, 1)

        def _idf(word: str) -> float:
            freq = min(df.get(word, 1), safe_total)
            return math.log((safe_total + 1) / (freq + 1)) + 1.0

        source_indep = _independent_terms(source_words)
        source_norm_sq = sum(_idf(w) ** 2 for w in source_indep)
        if source_norm_sq <= 0:
            return []

        ordered_source_words = sorted(source_words, key=lambda w: (-_idf(w), w))

        # Narrow the scan to records sharing at least one keyword rather than
        # loading the whole table. Project only the columns needed to score and
        # format results so we can safely scan the full DOCiD corpus without
        # truncating at 500 rows.
        clauses = [Item.ai_keywords.ilike(f"%{w}%") for w in ordered_source_words[:20]]
        q = session.query(
            Item.id,
            Item.title,
            Item.doi,
            Item.docid,
            Item.institution,
            Item.ror,
            Item.source_repository,
            Item.source_record_id,
            Item.docid_publication_id,
            Item.publication_date,
            Item.ai_keywords,
        ).filter(Item.id != item_id, Item.ai_keywords.isnot(None), or_(*clauses))
        if docid_only:
            effective_label = source_label or config.DOCID_SOURCE_LABEL
            q = q.filter(
                or_(
                    and_(
                        Item.source_repository == effective_label,
                        Item.source_record_id.isnot(None),
                    ),
                    Item.docid_publication_id.isnot(None),
                )
            )
        candidates = q.limit(10000).all()

        source_norm_title = _normalize_title(item.title)
        scored = []
        for cand in candidates:
            cand_norm_title = _normalize_title(cand.title)
            if not cand_norm_title:
                continue
            if source_norm_title and cand_norm_title == source_norm_title:
                continue

            words = {w.lower() for w in _split(cand.ai_keywords)}
            if not words:
                continue
            shared_raw = source_words & words
            if not shared_raw:
                continue
            shared_indep = _independent_terms(shared_raw)
            if not shared_indep:
                continue

            cand_indep = _independent_terms(words)
            cand_norm_sq = sum(_idf(w) ** 2 for w in cand_indep)
            if cand_norm_sq <= 0:
                continue
            score = min(
                1.0,
                sum(_idf(w) ** 2 for w in shared_indep)
                / math.sqrt(source_norm_sq * cand_norm_sq),
            )

            if len(shared_indep) >= 2:
                if score < 0.14:
                    continue
            else:
                only_term = next(iter(shared_indep))
                if score < 0.16:
                    continue
                term_df = df.get(only_term, 1)
                if not (
                    term_df / safe_total <= 0.02 or (total_docs < 100 and term_df <= 5)
                ):
                    continue

            scored.append(
                {
                    "id": cand.id,
                    "docid_publication_id": _docid_publication_id(cand),
                    "docid": cand.docid or "",
                    "title": cand.title,
                    "institution": cand.institution or "",
                    "doi": cand.doi or "",
                    "year": (
                        cand.publication_date.year if cand.publication_date else None
                    ),
                    "shared_keywords": sorted(shared_indep),
                    "overlap_score": round(score, 4),
                    "_norm_title": cand_norm_title,
                    "_inst_bucket": _institution_bucket(cand.institution, cand.ror),
                }
            )
        scored.sort(
            key=lambda r: (-r["overlap_score"], -len(r["shared_keywords"]), r["id"])
        )

        deduped_all = []
        seen_titles = set()
        for entry in scored:
            norm_title = entry.pop("_norm_title")
            if norm_title in seen_titles:
                continue
            seen_titles.add(norm_title)
            deduped_all.append(entry)

        buckets: Dict[str, List[Dict]] = {}
        for entry in deduped_all:
            bkey = entry.get("_inst_bucket", "")
            buckets.setdefault(bkey, []).append(entry)

        bucket_keys = sorted(
            buckets.keys(),
            key=lambda k: (-buckets[k][0]["overlap_score"], buckets[k][0]["id"]),
        )
        selected: List[Dict] = []
        round_idx = 0
        while len(selected) < limit:
            picked_any = False
            for bkey in bucket_keys:
                blist = buckets[bkey]
                if round_idx < len(blist):
                    entry = blist[round_idx]
                    entry.pop("_inst_bucket", None)
                    selected.append(entry)
                    picked_any = True
                    if len(selected) >= limit:
                        break
            if not picked_any:
                break
            round_idx += 1

        selected.sort(
            key=lambda r: (-r["overlap_score"], -len(r["shared_keywords"]), r["id"])
        )
        return selected
    except Exception as exc:
        logger.error("related_by_keywords(%s): %s", item_id, exc)
        return []
    finally:
        session.close()


def keyword_coverage() -> Dict:
    """How much of the corpus actually has keywords - the number that says
    whether a backfill is still outstanding."""
    session = SessionLocal()
    try:
        total = session.query(func.count(Item.id)).scalar() or 0
        with_kw = (
            session.query(func.count(Item.id))
            .filter(Item.ai_keywords.isnot(None), Item.ai_keywords != "")
            .scalar()
            or 0
        )
        sc_total = session.query(func.count(Item.id)).filter(SC_FILTER).scalar() or 0
        sc_with_kw = (
            session.query(func.count(Item.id))
            .filter(SC_FILTER, Item.ai_keywords.isnot(None), Item.ai_keywords != "")
            .scalar()
            or 0
        )
        return {
            "total_items": total,
            "items_with_keywords": with_kw,
            "coverage_pct": round(with_kw / total * 100, 1) if total else 0.0,
            "special_collections_items": sc_total,
            "special_collections_with_keywords": sc_with_kw,
        }
    finally:
        session.close()
