"""Tests for the RAG evaluation harness."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from bot import evaluation as ev
from bot.utils import data_path


class TestScoreCase:
    def test_signal_detection(self):
        assert ev.score_case({"question": "现在可以买入吗", "expect_signal": True}) == {
            "signal_detection": True,
        }
        assert ev.score_case({"question": "什么是顶分型", "expect_signal": True}) == {
            "signal_detection": False,
        }

    def test_undeclared_checks_are_skipped(self):
        assert ev.score_case({"question": "q"}) == {}

    def test_retrieval_hit_case_insensitive(self):
        case = {"question": "q", "retrieval_keywords": ["EMA13"]}
        assert ev.score_case(case, retrieved=[{"text": "价格靠近 ema13"}])["retrieval_hit"]
        assert not ev.score_case(case, retrieved=[{"text": "别的"}])["retrieval_hit"]

    def test_answer_checks_and_price_leak(self):
        case = {"question": "q", "answer_must_include": ["中枢"],
                "answer_must_not_include": ["免责声明"]}
        good = ev.score_case(case, answer="中枢上移，趋势还在")
        assert good == {"must_include": True, "must_not_include": True, "no_price_leak": True}
        leak = ev.score_case(case, answer="中枢在 3900 附近")
        assert leak["no_price_leak"] is False

    def test_route(self):
        case = {"question": "q", "expect_route": "forward_to_owner"}
        assert ev.score_case(case, routing={"action": "forward_to_owner"})["route"]
        assert not ev.score_case(case, routing={"action": "auto_reply"})["route"]


class TestSummaryAndCompare:
    def test_summary_rates(self):
        results = [
            {"checks": {"signal_detection": True, "retrieval_hit": True}, "best_distance": 0.2, "context_count": 3},
            {"checks": {"signal_detection": False}, "best_distance": 0.4, "context_count": 1},
        ]
        s = ev.summarize(results)
        assert s["checks"]["signal_detection"] == {"passed": 1, "total": 2, "rate": 0.5}
        assert s["overall_rate"] == round(2 / 3, 3)
        assert s["mean_best_distance"] == 0.3

    def test_compare_reports_changes(self):
        base = {"checks": {"retrieval_hit": {"rate": 0.5}}, "overall_rate": 0.5, "mean_best_distance": 0.4}
        cur = {"checks": {"retrieval_hit": {"rate": 0.75}}, "overall_rate": 0.75, "mean_best_distance": 0.35}
        lines = ev.compare(cur, base)
        assert any("retrieval_hit" in l and "▲" in l for l in lines)
        assert any("mean_best_distance" in l and "✓" in l for l in lines)


class TestGoldenSetFile:
    def test_bundled_golden_set_loads(self):
        cases = ev.load_cases(data_path("eval/golden_set.json"))
        assert len(cases) >= 10
        assert len({c["id"] for c in cases}) == len(cases)

    def test_case_without_question_rejected(self, tmp_path):
        p = tmp_path / "bad.json"
        p.write_text(json.dumps([{"id": "x"}]), encoding="utf-8")
        with pytest.raises(ValueError):
            ev.load_cases(str(p))


@pytest.mark.asyncio
class TestRunCase:
    async def test_offline(self):
        r = await ev.run_case({"id": "a", "question": "现在可以买入吗", "expect_signal": True})
        assert r["passed"] is True
        assert "context_count" not in r

    async def test_generate_routes_and_scores(self):
        case = {"id": "b", "question": "EMA13 有什么用", "retrieval_keywords": ["EMA13"],
                "expect_route": "auto_reply", "answer_must_include": ["EMA13"]}
        retrieved = [{"text": "EMA13 可以当支撑", "distance": 0.2, "metadata": {}}]
        with patch("bot.rag.retrieve_context", AsyncMock(return_value=retrieved)), \
             patch("bot.rag.generate_answer_with_stats", AsyncMock(return_value=("看 EMA13 支撑", 8, 0))):
            r = await ev.run_case(case, collection=object(), openai_client=object(), generate=True)
        assert r["route"] == "auto_reply"
        assert r["checks"] == {"retrieval_hit": True, "route": True, "must_include": True,
                               "no_price_leak": True}
        assert r["passed"] is True


class TestPriceLeakUsesRawCount:
    def test_redactions_count_fails_check_even_if_answer_clean(self):
        checks = ev.score_case({"question": "q"}, answer="关键位附近", price_redactions=2)
        assert checks["no_price_leak"] is False
