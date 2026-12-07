"""RAG evaluation against a golden question set.

Each case in ``eval/golden_set.json`` may declare any of:

* ``expect_signal`` — whether ``is_signal_query`` should flag the question
* ``retrieval_keywords`` — at least one retrieved document should contain one
* ``expect_route`` — ``auto_reply`` or ``forward_to_owner``
* ``answer_must_include`` / ``answer_must_not_include`` — substrings of the answer

Checks a case does not declare are skipped. Every generated answer is also
checked for leaked price levels. Run with ``python scripts/eval_rag.py``.
"""

from __future__ import annotations

import json
from typing import Any

from bot.confidence import is_signal_query, route_answer

CHECK_NAMES = (
    "signal_detection",
    "retrieval_hit",
    "route",
    "must_include",
    "must_not_include",
    "no_price_leak",
)


def load_cases(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8") as f:
        cases = json.load(f)
    for i, case in enumerate(cases):
        if not case.get("question"):
            raise ValueError(f"case #{i} has no question")
        case.setdefault("id", f"case-{i + 1}")
    return cases


def score_case(
    case: dict,
    retrieved: list[dict] | None = None,
    answer: str | None = None,
    routing: dict | None = None,
    price_redactions: int | None = None,
) -> dict[str, bool]:
    """Return ``{check_name: passed}`` for the checks this case and run support.

    ``no_price_leak`` uses *price_redactions* — how many price levels the model
    emitted before the safety-net redaction — when given; otherwise it scans
    *answer* itself.
    """
    from bot.rag import _redact_price_levels

    checks: dict[str, bool] = {}
    question = case["question"]

    if case.get("expect_signal") is not None:
        checks["signal_detection"] = is_signal_query(question) == bool(case["expect_signal"])

    keywords = case.get("retrieval_keywords") or []
    if retrieved is not None and keywords:
        texts = [r.get("text", "") for r in retrieved]
        checks["retrieval_hit"] = any(
            kw.lower() in t.lower() for kw in keywords for t in texts
        )

    if routing is not None and case.get("expect_route"):
        checks["route"] = routing.get("action") == case["expect_route"]

    if answer is not None:
        must = case.get("answer_must_include") or []
        if must:
            checks["must_include"] = all(m in answer for m in must)
        must_not = case.get("answer_must_not_include") or []
        if must_not:
            checks["must_not_include"] = not any(m in answer for m in must_not)
        if price_redactions is None:
            price_redactions = _redact_price_levels(answer)[1]
        checks["no_price_leak"] = price_redactions == 0

    return checks


def summarize(results: list[dict]) -> dict[str, Any]:
    """Pass rate per check and overall, plus mean retrieval stats."""
    summary: dict[str, Any] = {"cases": len(results), "checks": {}}
    total = passed = 0
    for name in CHECK_NAMES:
        values = [r["checks"][name] for r in results if name in r["checks"]]
        if values:
            summary["checks"][name] = {
                "passed": sum(values),
                "total": len(values),
                "rate": round(sum(values) / len(values), 3),
            }
            total += len(values)
            passed += sum(values)
    summary["overall_rate"] = round(passed / total, 3) if total else None
    distances = [r["best_distance"] for r in results if r.get("best_distance") is not None]
    if distances:
        summary["mean_best_distance"] = round(sum(distances) / len(distances), 4)
    counts = [r["context_count"] for r in results if r.get("context_count") is not None]
    if counts:
        summary["mean_context_count"] = round(sum(counts) / len(counts), 2)
    return summary


def compare(summary: dict, baseline: dict) -> list[str]:
    """Human-readable deltas between two summaries (rates and distances)."""
    lines: list[str] = []
    for name, cur in summary.get("checks", {}).items():
        prev = baseline.get("checks", {}).get(name)
        if prev is None:
            continue
        delta = cur["rate"] - prev["rate"]
        if abs(delta) >= 0.001:
            arrow = "▲" if delta > 0 else "▼"
            lines.append(f"{name}: {prev['rate']:.0%} → {cur['rate']:.0%} {arrow}")
    for key, better in (("overall_rate", "up"), ("mean_best_distance", "down")):
        cur, prev = summary.get(key), baseline.get(key)
        if cur is None or prev is None or abs(cur - prev) < 0.0005:
            continue
        good = (cur > prev) if better == "up" else (cur < prev)
        lines.append(f"{key}: {prev} → {cur} {'✓' if good else '✗'}")
    return lines


async def run_case(
    case: dict,
    collection=None,
    openai_client=None,
    *,
    retrieve: bool = True,
    generate: bool = False,
) -> dict:
    """Evaluate one case. Offline (no client) runs only the deterministic checks."""
    result: dict[str, Any] = {"id": case["id"], "question": case["question"]}
    retrieved = answer = routing = redactions = None

    if retrieve and collection is not None and openai_client is not None:
        from bot.rag import retrieve_context
        retrieved = await retrieve_context(case["question"], collection, openai_client)
        result["context_count"] = len(retrieved)
        result["best_distance"] = (
            round(min(r["distance"] for r in retrieved), 4) if retrieved else None
        )
        result["top_sources"] = [r["text"][:80] for r in retrieved[:3]]

        if generate:
            from bot.rag import generate_answer_with_stats
            if retrieved:
                answer, confidence, redactions = await generate_answer_with_stats(
                    case["question"], retrieved, openai_client,
                )
            else:
                answer, confidence, redactions = "这个我不太确定，等频道主来回答", 1, 0
            routing = route_answer(
                answer=answer,
                confidence=confidence,
                context_count=len(retrieved),
                best_distance=result["best_distance"] if retrieved else 1.0,
                question=case["question"],
            )
            result.update(
                answer=answer, confidence=confidence, route=routing["action"],
                price_redactions=redactions,
            )

    result["checks"] = score_case(case, retrieved, answer, routing, redactions)
    result["passed"] = all(result["checks"].values()) if result["checks"] else None
    return result
