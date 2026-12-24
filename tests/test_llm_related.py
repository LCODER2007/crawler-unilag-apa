"""Tests for the Groq LLM + citation/mention online discovery service."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from uraas.config import config  # noqa: E402
from uraas.database import (  # noqa: E402
    Item,
    RelatedDiscoveryState,
    RelatedRecommendation,
    SessionLocal,
    init_db,
)
from uraas.services import llm_related_service as lrs  # noqa: E402
from uraas.services.citation_tracker import Citation  # noqa: E402


def test_reconstruct_openalex_abstract():
    inv = {"African": [0], "AI": [1], "research": [2], "matters.": [3]}
    assert lrs.reconstruct_openalex_abstract(inv) == "African AI research matters."
    assert lrs.reconstruct_openalex_abstract(None) == ""
    assert lrs.reconstruct_openalex_abstract({}) == ""


def test_resolve_primary_on_openalex_rejects_mismatched_title(monkeypatch):
    def fake_oa_get(url, params=None, timeout=10):
        return {
            "results": [
                {
                    "id": "https://openalex.org/W999999",
                    "title": "Diagnosis-to-ablation time predicts AF recurrence",
                    "doi": "https://doi.org/10.1000/cardiology",
                }
            ]
        }

    monkeypatch.setattr(lrs, "_openalex_get", fake_oa_get)
    meta = {
        "title": "De Paarl Historical Newspaper Archive 1892",
        "doi": "",
        "openalex_id": "",
    }
    assert lrs._resolve_primary_on_openalex(meta) is None


def test_llm_discovery_ingests_online_citers_and_caches(monkeypatch):
    init_db()
    session = SessionLocal()
    created_item_ids = []
    try:
        src = Item(
            title="Zzllmtest From Spectators to Shapers: Africa AI Imperative",
            abstract="This article sets out four pillars for African AI governance and data.",
            url="https://example.org/synthetic/llm-src-9991",
            source_repository=config.DOCID_SOURCE_LABEL,
            source_record_id="999101",
            docid="20.500.14351/testllmsrc999101",
            institution="Openscholar",
            ai_keywords="africa ai governance, public services",
        )
        local_neighbor = Item(
            title="Zzllmtest Local African Data Governance Policy",
            abstract="Policy frameworks for harmonised African data governance.",
            url="https://example.org/synthetic/llm-local-9992",
            source_repository=config.DOCID_SOURCE_LABEL,
            source_record_id="999102",
            docid="20.500.14351/testllmlocal999102",
            institution="University of Nairobi",
            ai_keywords="africa ai governance, data governance",
        )
        session.add_all([src, local_neighbor])
        session.commit()
        src_id = src.id
        local_id = local_neighbor.id
        created_item_ids.extend([src_id, local_id])
    finally:
        session.close()

    monkeypatch.setattr(config, "GROQ_API_KEY", "fake-test-key")
    monkeypatch.setattr(config, "PUSH_RELATED_TO_DOCID", False)

    monkeypatch.setattr(
        lrs,
        "_resolve_primary_on_openalex",
        lambda _meta: {
            "id": "https://openalex.org/W1111111",
            "doi": "https://doi.org/10.5555/zzllm-src",
            "referenced_works": [],
            "related_works": [],
        },
    )
    monkeypatch.setattr(
        lrs,
        "_fetch_citation_candidates",
        lambda _oa: [
            {
                "signal": "cited_by",
                "discovery_source": "OpenAlex Citations",
                "openalex_id": "W2222222",
                "doi": "10.5555/zzllm-citer",
                "title": "Zzllmtest Citing Paper on African AI Sovereignty",
                "abstract": "Cites Africa AI Imperative and evaluates data sovereignty.",
                "year": 2026,
                "authors": [
                    {"name": "Ada Okafor", "orcid": None, "affiliation": "UNILAG"}
                ],
                "institution": "University of Lagos",
                "ror": "https://ror.org/05rk03822",
                "url": "https://doi.org/10.5555/zzllm-citer",
                "pdf_url": None,
                "cited_by_count": 4,
                "is_oa": True,
                "in_docid": False,
                "docid_publication_id": None,
                "docid": "",
                "existing_item_id": None,
            }
        ],
    )
    monkeypatch.setattr(lrs, "_fetch_mention_candidates", lambda _meta: [])
    monkeypatch.setattr(
        lrs,
        "_generate_search_queries",
        lambda _g, _meta: (False, ["African AI governance policy"]),
    )
    monkeypatch.setattr(
        lrs,
        "_fetch_online_search_candidates",
        lambda _qs: [
            {
                "signal": "online_search",
                "discovery_source": "OpenAlex Search",
                "openalex_id": "W3333333",
                "doi": "10.5555/zzllm-online",
                "title": "Zzllmtest Sovereign Compute Infrastructure for Africa",
                "abstract": "Shared regional compute and procurement models for AI in Africa.",
                "year": 2025,
                "authors": [
                    {"name": "Kofi Mensah", "orcid": None, "affiliation": "UG"}
                ],
                "institution": "University of Ghana",
                "ror": None,
                "url": "https://doi.org/10.5555/zzllm-online",
                "pdf_url": None,
                "cited_by_count": 12,
                "is_oa": True,
                "in_docid": False,
                "docid_publication_id": None,
                "docid": "",
                "existing_item_id": None,
            }
        ],
    )
    monkeypatch.setattr(
        lrs,
        "_fetch_local_docid_candidates",
        lambda _item_id, _label=None: [
            {
                "signal": "local_docid",
                "discovery_source": "DOCiD Corpus",
                "openalex_id": None,
                "doi": None,
                "title": "Zzllmtest Local African Data Governance Policy",
                "abstract": "Policy frameworks for harmonised African data governance.",
                "year": 2024,
                "authors": [],
                "institution": "University of Nairobi",
                "ror": None,
                "url": "https://example.org/synthetic/llm-local-9992",
                "pdf_url": None,
                "cited_by_count": 0,
                "is_oa": False,
                "in_docid": True,
                "docid_publication_id": "999102",
                "docid": "20.500.14351/testllmlocal999102",
                "existing_item_id": local_id,
            }
        ],
    )

    llm_calls = {"count": 0}

    def fake_chat_json(
        self, system_prompt, user_prompt, model=None, max_tokens=1800, timeout=25
    ):
        llm_calls["count"] += 1
        # Include out-of-range bogus idx=999 to confirm grounding check drops it
        return (
            {
                "selected": [
                    {
                        "idx": 0,
                        "relation_type": "related_work",  # must be upgraded to cited_by
                        "relevance_score": 0.95,
                        "reason": "Directly cites this paper on African AI sovereignty.",
                    },
                    {
                        "idx": 1,
                        "relation_type": "related_work",
                        "relevance_score": 0.85,
                        "reason": "Addresses harmonised African data governance.",
                    },
                    {
                        "idx": 2,
                        "relation_type": "related_work",
                        "relevance_score": 0.82,
                        "reason": "Covers shared regional AI infrastructure in Africa.",
                    },
                    {
                        "idx": 999,
                        "relation_type": "related_work",
                        "relevance_score": 0.99,
                        "reason": "Hallucinated index must be ignored.",
                    },
                ]
            },
            "openai/gpt-oss-120b",
        )

    monkeypatch.setattr(lrs.GroqClient, "chat_json", fake_chat_json)

    try:
        res1 = lrs.related_by_llm_and_citations(src_id, limit=5, docid_only=False)
        assert res1["mode"] == "llm_citation_discovery"
        assert res1["cached"] is False
        assert res1["ingested_new_count"] == 2
        assert len(res1["related"]) == 3
        assert llm_calls["count"] == 1

        rel_by_title = {r["title"]: r for r in res1["related"]}
        assert (
            rel_by_title["Zzllmtest Citing Paper on African AI Sovereignty"][
                "relation_type"
            ]
            == "cited_by"
        )
        assert (
            rel_by_title["Zzllmtest Local African Data Governance Policy"]["in_docid"]
            is True
        )
        assert (
            rel_by_title["Zzllmtest Sovereign Compute Infrastructure for Africa"][
                "in_docid"
            ]
            is False
        )

        created_item_ids.extend(
            r["id"] for r in res1["related"] if r["id"] not in created_item_ids
        )

        # Second call serves from cache with zero Groq calls
        res2 = lrs.related_by_llm_and_citations(src_id, limit=5, docid_only=False)
        assert res2["cached"] is True
        assert llm_calls["count"] == 1

        # docid_only=True filters cached results cleanly
        res_docid = lrs.related_by_llm_and_citations(src_id, limit=5, docid_only=True)
        assert res_docid["cached"] is True
        assert len(res_docid["related"]) == 1
        assert res_docid["related"][0]["docid_publication_id"] == "999102"

        # refresh=True bypasses cache
        res3 = lrs.related_by_llm_and_citations(src_id, limit=5, refresh=True)
        assert res3["cached"] is False
        assert llm_calls["count"] == 2

        # Verify Citation edge persisted for cited_by
        check = SessionLocal()
        try:
            edges = check.query(Citation).filter_by(cited_item_id=src_id).all()
            assert len(edges) == 1
            assert edges[0].citing_doi == "10.5555/zzllm-citer"
        finally:
            check.close()
    finally:
        cleanup = SessionLocal()
        try:
            cleanup.query(RelatedRecommendation).filter_by(
                source_item_id=src_id
            ).delete(synchronize_session=False)
            cleanup.query(RelatedDiscoveryState).filter_by(item_id=src_id).delete(
                synchronize_session=False
            )
            cleanup.query(Citation).filter(
                (Citation.cited_item_id == src_id) | (Citation.citing_item_id == src_id)
            ).delete(synchronize_session=False)
            if created_item_ids:
                cleanup.query(Item).filter(Item.id.in_(created_item_ids)).delete(
                    synchronize_session=False
                )
            cleanup.commit()
        finally:
            cleanup.close()


def test_llm_discovery_falls_back_gracefully_without_groq_key(monkeypatch):
    monkeypatch.setattr(config, "GROQ_API_KEY", "")
    res = lrs.related_by_llm_and_citations(99999999, limit=5, docid_only=True)
    assert res["mode"] == "keywords_fallback"
    assert res["related"] == []
    assert res["cached"] is False


def test_admin_docid_related_discover_requires_admin(viewer_client):
    from uraas.dashboard.app import ADMIN_ENDPOINTS, PARTNER_ENDPOINTS

    assert "admin_docid_related_discover" in ADMIN_ENDPOINTS
    assert "admin_docid_related_discover" not in PARTNER_ENDPOINTS
    resp = viewer_client.post(
        "/api/admin/docid/related/discover",
        json={"publication_ids": ["6836"], "limit": 5},
    )
    assert resp.status_code == 403


def test_select_balanced_preserves_in_docid_alongside_external():
    entries = [
        {"id": i, "in_docid": False, "relevance_score": 0.95 - (i * 0.01)}
        for i in range(6)
    ] + [
        {"id": 100, "in_docid": True, "relevance_score": 0.80},
        {"id": 101, "in_docid": True, "relevance_score": 0.75},
    ]
    selected = lrs._select_balanced(entries, limit=6)
    assert len(selected) == 6
    assert {e["id"] for e in selected if e["in_docid"]} == {100, 101}
    assert {e["id"] for e in selected if not e["in_docid"]} == {0, 1, 2, 3}
    scores = [e["relevance_score"] for e in selected]
    assert scores == sorted(scores, reverse=True)


def test_fetch_local_docid_candidates_includes_small_owner_companion(monkeypatch):
    init_db()
    session = SessionLocal()
    created_ids = []
    small_owner = "ZZTEST SMALL OWNER OGWANG"
    large_owner = "ZZTEST LARGE INST UNIV"
    try:
        a = Item(
            title="Zztest COVIDEX",
            abstract="Short proprietary product note alpha.",
            url="https://example.org/synthetic/small-owner-a",
            source_repository=config.DOCID_SOURCE_LABEL,
            source_record_id="888001",
            docid="20.500.14351/testsmall001",
            institution=small_owner,
            ai_keywords="covidex, viral",
        )
        b = Item(
            title="Zztest Botanical Pharmacology Summary",
            abstract="Laboratory assays of plant extracts.",
            url="https://example.org/synthetic/small-owner-b",
            source_repository=config.DOCID_SOURCE_LABEL,
            source_record_id="888002",
            docid="20.500.14351/testsmall002",
            institution=small_owner,
            ai_keywords="botanical, pharmacology",
        )
        large_items = [
            Item(
                title=f"Zztest Large Inst Paper {i}",
                abstract="Unrelated large institution work.",
                url=f"https://example.org/synthetic/large-owner-{i}",
                source_repository=config.DOCID_SOURCE_LABEL,
                source_record_id=f"8881{i:02d}",
                docid=f"20.500.14351/testlarge{i:02d}",
                institution=large_owner,
                ai_keywords=f"unique_kw_{i}",
            )
            for i in range(17)
        ]
        session.add_all([a, b, *large_items])
        session.commit()
        a_id, b_id = a.id, b.id
        large_first_id = large_items[0].id
        created_ids = [a_id, b_id, *[x.id for x in large_items]]
    finally:
        session.close()

    from uraas.services import keyword_service

    monkeypatch.setattr(
        keyword_service, "related_by_keywords", lambda *args, **kwargs: []
    )

    try:
        small_hits = lrs._fetch_local_docid_candidates(
            a_id, source_label=config.DOCID_SOURCE_LABEL
        )
        assert [c["existing_item_id"] for c in small_hits] == [b_id]
        assert small_hits[0]["in_docid"] is True
        assert small_hits[0]["docid_publication_id"] == "888002"

        large_hits = lrs._fetch_local_docid_candidates(
            large_first_id, source_label=config.DOCID_SOURCE_LABEL
        )
        assert large_hits == []
    finally:
        cleanup = SessionLocal()
        try:
            cleanup.query(Item).filter(Item.id.in_(created_ids)).delete(
                synchronize_session=False
            )
            cleanup.commit()
        finally:
            cleanup.close()


def test_fetch_local_query_docid_candidates_matches_query_tokens():
    init_db()
    session = SessionLocal()
    created_ids = []
    try:
        src = Item(
            title="Zztestq COVIDEX",
            abstract="Approved herbal product in Uganda.",
            url="https://example.org/synthetic/query-src-1",
            source_repository=config.DOCID_SOURCE_LABEL,
            source_record_id="887001",
            docid="20.500.14351/testq001",
            institution="ZZTEST Q OWNER",
        )
        docid_match = Item(
            title="Zztestq Herbal Extracts Evaluation",
            abstract="Medicinal herb studies conducted in Uganda.",
            url="https://example.org/synthetic/query-docid-match",
            source_repository=config.DOCID_SOURCE_LABEL,
            source_record_id="887002",
            docid="20.500.14351/testq002",
            institution="University of Nairobi",
        )
        non_docid_match = Item(
            title="Zztestq Herbal Medicine in Uganda Non-DOCiD",
            abstract="Should be ignored because not in DOCiD.",
            url="https://example.org/synthetic/query-nondocid",
            source_repository="OpenAlex (Related Discovery)",
            source_record_id="W887003",
            institution="Other University",
        )
        session.add_all([src, docid_match, non_docid_match])
        session.commit()
        src_id, match_id = src.id, docid_match.id
        created_ids = [src_id, match_id, non_docid_match.id]
    finally:
        session.close()

    try:
        hits = lrs._fetch_local_query_docid_candidates(
            src_id,
            ["COVIDEX herbal medicine Uganda"],
            source_label=config.DOCID_SOURCE_LABEL,
        )
        assert [c["existing_item_id"] for c in hits] == [match_id]
        assert hits[0]["in_docid"] is True
        assert hits[0]["docid_publication_id"] == "887002"
    finally:
        cleanup = SessionLocal()
        try:
            cleanup.query(Item).filter(Item.id.in_(created_ids)).delete(
                synchronize_session=False
            )
            cleanup.commit()
        finally:
            cleanup.close()
