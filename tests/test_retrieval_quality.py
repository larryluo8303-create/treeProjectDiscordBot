"""Tests for ticker extraction, hybrid retrieval, recency re-ranking and citations."""

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import chromadb
import pytest

import bot.rag as rag
from bot.chromadb_async import AsyncCollection
from bot.tickers import extract_tickers, normalize_ticker, search_terms_for


# ── Tickers ──────────────────────────────────────────────────────────────────


class TestTickers:
    def test_normalize_variants(self):
        assert normalize_ticker("nvda") == "NVDA"
        assert normalize_ticker("$tsla") == "TSLA"
        assert normalize_ticker("英伟达") == "NVDA"
        assert normalize_ticker("BRK.B") == "BRK.B"

    def test_normalize_rejects_garbage(self):
        assert normalize_ticker("") is None
        assert normalize_ticker("NVDA123") is None
        assert normalize_ticker("买入") is None

    def test_extract_skips_indicators(self):
        assert extract_tickers("NVDA 的 MACD 和 RSI 怎么看") == ["NVDA"]

    def test_extract_dollar_and_alias(self):
        found = extract_tickers("$tsla 和 特斯拉 以及 英伟达 还有 SPY")
        assert found == ["TSLA", "SPY", "NVDA"]

    def test_extract_ignores_lowercase_words(self):
        assert extract_tickers("is it ok to hold") == []

    def test_extract_known_tickers_any_case(self):
        assert extract_tickers("做es 30min 和 1h 信号") == ["ES"]
        assert extract_tickers("Qqq出了4小时买信号么") == ["QQQ"]
        assert extract_tickers("yes, test uses") == []

    def test_search_terms_add_lowercase_for_known(self):
        assert search_terms_for("ES")[:2] == ["ES", "es"]

    def test_search_terms_include_aliases(self):
        terms = search_terms_for("NVDA")
        assert "NVDA" in terms and "英伟达" in terms


# ── Retrieval ────────────────────────────────────────────────────────────────

DIM = 4


def _embedding_client(vector):
    client = MagicMock()
    client.embeddings.create = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(embedding=vector)])
    )
    return client


def _collection(docs):
    """docs: list of (id, text, embedding, metadata)."""
    client = chromadb.EphemeralClient()
    col = client.create_collection(
        name=f"t_{uuid.uuid4().hex[:8]}", metadata={"hnsw:space": "cosine"},
    )
    col.add(
        ids=[d[0] for d in docs],
        documents=[d[1] for d in docs],
        embeddings=[d[2] for d in docs],
        metadatas=[d[3] for d in docs],
    )
    return AsyncCollection(col)


def _iso(days_ago: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days_ago)).isoformat()


@pytest.mark.asyncio
class TestHybridRetrieval:
    async def test_keyword_hit_beyond_distance_limit_is_included(self):
        query = [1.0, 0.0, 0.0, 0.0]
        docs = [
            # Semantically close, no ticker.
            ("a", "大盘整体偏强，注意节奏", [1.0, 0.05, 0.0, 0.0], {"type": "standalone"}),
            # Mentions NVDA but sits just outside RAG_MAX_DISTANCE.
            ("b", "NVDA 这里结构还没走坏", [0.55, 0.85, 0.0, 0.0], {"type": "standalone"}),
        ]
        col = _collection(docs)
        with patch.object(rag, "FEATURE_HYBRID_SEARCH", True), \
             patch.object(rag, "FEATURE_RECENCY_RERANK", False):
            items = await rag.retrieve_context(
                f"NVDA 怎么看 {uuid.uuid4()}", col, _embedding_client(query),
                top_k=5, max_distance=0.4,
            )
        texts = [i["text"] for i in items]
        assert any("NVDA" in t for t in texts)
        nvda = next(i for i in items if "NVDA" in i["text"])
        assert nvda["keyword_match"] is True
        assert nvda["distance"] > 0.4

    async def test_without_hybrid_far_doc_is_dropped(self):
        query = [1.0, 0.0, 0.0, 0.0]
        docs = [
            ("a", "大盘整体偏强", [1.0, 0.05, 0.0, 0.0], {"type": "standalone"}),
            ("b", "NVDA 结构还没走坏", [0.55, 0.85, 0.0, 0.0], {"type": "standalone"}),
        ]
        col = _collection(docs)
        with patch.object(rag, "FEATURE_HYBRID_SEARCH", False), \
             patch.object(rag, "FEATURE_RECENCY_RERANK", False):
            items = await rag.retrieve_context(
                f"NVDA 怎么看 {uuid.uuid4()}", col, _embedding_client(query),
                top_k=5, max_distance=0.4,
            )
        assert all("NVDA" not in i["text"] for i in items)

    async def test_question_without_ticker_has_no_keyword_matches(self):
        query = [1.0, 0.0, 0.0, 0.0]
        col = _collection([
            ("a", "大盘整体偏强", [1.0, 0.0, 0.0, 0.0], {"type": "standalone"}),
        ])
        with patch.object(rag, "FEATURE_HYBRID_SEARCH", True):
            items = await rag.retrieve_context(
                f"大盘怎么看 {uuid.uuid4()}", col, _embedding_client(query), top_k=3,
            )
        assert len(items) == 1
        assert items[0]["keyword_match"] is False


@pytest.mark.asyncio
class TestRecencyRerank:
    async def test_recent_post_outranks_slightly_closer_old_post(self):
        query = [1.0, 0.0, 0.0, 0.0]
        docs = [
            ("old", "旧观点：看空", [1.0, 0.02, 0.0, 0.0], {"timestamp": _iso(400)}),
            ("new", "新观点：转多", [1.0, 0.12, 0.0, 0.0], {"timestamp": _iso(1)}),
        ]
        col = _collection(docs)
        with patch.object(rag, "FEATURE_RECENCY_RERANK", True), \
             patch.object(rag, "RAG_RECENCY_WEIGHT", 0.1), \
             patch.object(rag, "RAG_RECENCY_HALF_LIFE_DAYS", 90):
            items = await rag.retrieve_context(
                f"观点 {uuid.uuid4()}", col, _embedding_client(query), top_k=2,
            )
        assert items[0]["text"].startswith("新观点")

    async def test_rerank_disabled_keeps_distance_order(self):
        query = [1.0, 0.0, 0.0, 0.0]
        docs = [
            ("old", "旧观点：看空", [1.0, 0.02, 0.0, 0.0], {"timestamp": _iso(400)}),
            ("new", "新观点：转多", [1.0, 0.12, 0.0, 0.0], {"timestamp": _iso(1)}),
        ]
        col = _collection(docs)
        with patch.object(rag, "FEATURE_RECENCY_RERANK", False):
            items = await rag.retrieve_context(
                f"观点 {uuid.uuid4()}", col, _embedding_client(query), top_k=2,
            )
        assert items[0]["text"].startswith("旧观点")


class TestRecencyPenalty:
    def test_today_is_zero_and_half_life_is_half(self):
        now = datetime(2026, 12, 1, tzinfo=timezone.utc)
        with patch.object(rag, "RAG_RECENCY_HALF_LIFE_DAYS", 90):
            assert rag.recency_penalty({"timestamp": now.isoformat()}, now) == 0.0
            half = rag.recency_penalty(
                {"timestamp": (now - timedelta(days=90)).isoformat()}, now,
            )
            assert abs(half - 0.5) < 1e-9

    def test_missing_or_bad_timestamp_has_no_penalty(self):
        assert rag.recency_penalty({}) == 0.0
        assert rag.recency_penalty({"timestamp": "not a date"}) == 0.0

    def test_z_suffix_parses(self):
        assert rag._parse_doc_time({"timestamp": "2026-01-02T03:04:05Z"}) is not None


# ── Prompt context and citations ─────────────────────────────────────────────


class TestDatedContext:
    def test_context_block_shows_date(self):
        block = rag._build_context_block([
            {"text": "观点", "metadata": {"type": "standalone", "timestamp": "2026-11-28T10:00:00+00:00"}},
        ])
        assert "2026-11-28" in block

    def test_context_block_without_date_unchanged_label(self):
        block = rag._build_context_block([{"text": "观点", "metadata": {}}])
        assert "[Example 1]" in block


class TestCitations:
    def test_links_live_and_exported_docs(self):
        chunks = [
            {"metadata": {"channel_id": "11", "message_id": "22", "timestamp": "2026-11-28T00:00:00+00:00"}},
            {"metadata": {"channel_id": "11", "source_message_id": "33", "timestamp": "2025-03-05T00:00:00+00:00"}},
        ]
        line = rag.format_citations(chunks, guild_id=99, max_items=2)
        assert line.startswith("📎 出处：")
        assert "https://discord.com/channels/99/11/22" in line
        assert "https://discord.com/channels/99/11/33" in line
        assert "2025/3/5" in line

    def test_skips_docs_without_ids_and_dedups(self):
        chunks = [
            {"metadata": {"type": "pdf"}},
            {"metadata": {"channel_id": "11", "message_id": "22"}},
            {"metadata": {"channel_id": "11", "message_id": "22"}},
        ]
        line = rag.format_citations(chunks, guild_id=99, max_items=3)
        assert line.count("discord.com") == 1
        assert "原帖" in line

    def test_no_guild_or_no_sources_returns_empty(self):
        chunks = [{"metadata": {"channel_id": "11", "message_id": "22"}}]
        assert rag.format_citations(chunks, guild_id=None) == ""
        assert rag.format_citations([{"metadata": {}}], guild_id=1) == ""


class TestWholeWordKeywords:
    def test_contains_term(self):
        from bot.tickers import contains_term
        assert contains_term("做es 30min", "es")
        assert contains_term("ES, NQ", "es")
        assert not contains_term("yes it times", "es")
        assert contains_term("英伟达财报", "英伟达")

    @pytest.mark.asyncio
    async def test_substring_hits_are_dropped(self):
        query = [1.0, 0.0, 0.0, 0.0]
        docs = [
            ("a", "yes this trades well", [0.6, 0.8, 0.0, 0.0], {"type": "standalone"}),
            ("b", "做es 看 1h 信号", [0.6, 0.8, 0.0, 0.01], {"type": "standalone"}),
        ]
        col = _collection(docs)
        with patch.object(rag, "FEATURE_HYBRID_SEARCH", True), \
             patch.object(rag, "FEATURE_RECENCY_RERANK", False):
            items = await rag.retrieve_context(
                f"ES 怎么做 {uuid.uuid4()}", col, _embedding_client(query),
                top_k=5, max_distance=0.3,
            )
        texts = [i["text"] for i in items]
        assert any("做es" in t for t in texts)
        assert all("yes" not in t for t in texts)


class TestCitationSources:
    def test_review_learned_pairs_are_not_cited(self):
        chunks = [
            {"metadata": {"channel_id": "11", "message_id": "22", "source": "owner_review"}},
            {"metadata": {"channel_id": "11", "message_id": "33", "source": "discord_live"}},
        ]
        line = rag.format_citations(chunks, guild_id=99, max_items=2)
        assert "/22" not in line and "/33" in line
