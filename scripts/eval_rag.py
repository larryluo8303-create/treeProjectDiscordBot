"""Evaluate the RAG pipeline against the golden question set.

Usage (from the project root, with .env configured):

    python scripts/eval_rag.py --offline          # signal detection only, no API calls
    python scripts/eval_rag.py                    # + retrieval (embeddings only, cheap)
    python scripts/eval_rag.py --generate         # + answers and routing (calls the LLM)
    python scripts/eval_rag.py --baseline eval/reports/<earlier>.json

Each run writes a JSON report to eval/reports/ so you can compare before and
after changing prompts, thresholds or retrieval settings.
"""

import argparse
import asyncio
import json
import os
import sys
from datetime import datetime

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from bot.evaluation import compare, load_cases, run_case, summarize  # noqa: E402
from bot.utils import data_path  # noqa: E402


async def _main(args: argparse.Namespace) -> int:
    cases = load_cases(args.cases)
    collection = openai_client = None
    if not args.offline:
        import chromadb
        import openai

        from bot.chromadb_async import AsyncCollection
        from bot.config import CHROMADB_COLLECTION, CHROMADB_PATH, OPENAI_API_KEY

        if not OPENAI_API_KEY:
            print("OPENAI_API_KEY is not set — use --offline or configure .env")
            return 2
        client = chromadb.PersistentClient(path=CHROMADB_PATH)
        collection = AsyncCollection(client.get_collection(CHROMADB_COLLECTION))
        openai_client = openai.AsyncOpenAI(api_key=OPENAI_API_KEY, timeout=60.0)

    results = []
    for case in cases:
        r = await run_case(
            case, collection, openai_client,
            retrieve=not args.offline, generate=args.generate,
        )
        results.append(r)
        mark = {True: "✓", False: "✗", None: "·"}[r["passed"]]
        failed = [k for k, v in r["checks"].items() if not v]
        extra = f"  failed: {', '.join(failed)}" if failed else ""
        dist = f"  d={r['best_distance']}" if r.get("best_distance") is not None else ""
        print(f"{mark} {r['id']}: {r['question'][:40]}{dist}{extra}")

    summary = summarize(results)
    print("\n── Summary ──")
    for name, s in summary["checks"].items():
        print(f"{name:18s} {s['passed']}/{s['total']}  ({s['rate']:.0%})")
    if summary.get("overall_rate") is not None:
        print(f"{'overall':18s} {summary['overall_rate']:.0%}")
    if "mean_best_distance" in summary:
        print(f"{'mean best dist':18s} {summary['mean_best_distance']}")

    if args.baseline:
        with open(args.baseline, "r", encoding="utf-8") as f:
            baseline = json.load(f).get("summary", {})
        print("\n── vs baseline ──")
        for line in compare(summary, baseline) or ["no change"]:
            print(line)

    os.makedirs(args.out_dir, exist_ok=True)
    mode = "offline" if args.offline else ("generate" if args.generate else "retrieval")
    out = os.path.join(args.out_dir, f"{datetime.now():%Y%m%d-%H%M%S}-{mode}.json")
    with open(out, "w", encoding="utf-8") as f:
        json.dump({"mode": mode, "summary": summary, "results": results}, f,
                  ensure_ascii=False, indent=2)
    print(f"\nReport: {out}")
    return 0 if summary.get("overall_rate") in (None, 1.0) else 1


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--cases", default=data_path("eval/golden_set.json"))
    parser.add_argument("--offline", action="store_true", help="no API calls")
    parser.add_argument("--generate", action="store_true", help="also generate answers (LLM cost)")
    parser.add_argument("--baseline", help="earlier report JSON to compare against")
    parser.add_argument("--out-dir", default=data_path("eval/reports"))
    args = parser.parse_args()
    sys.exit(asyncio.run(_main(args)))


if __name__ == "__main__":
    main()
