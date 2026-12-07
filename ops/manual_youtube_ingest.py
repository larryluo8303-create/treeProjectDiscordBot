"""Manually ingest a YouTube video's text into the RAG (ChromaDB) store.

Use when the automatic pipeline cannot fetch the transcript (no subtitles,
YouTube blocking the host's IP for media download, etc.) but the text is
available another way: an owner-approved final summary, or a Whisper
transcript produced offline.

The documents use the exact same schema as ingestion.ingest_youtube
(ids ``yt_<video_id>_<i>``, type ``youtube_transcript``), and any previous
chunks for the video are removed first, so re-running is idempotent.

Usage (run from the repo root, with the project venv):

    python ops/manual_youtube_ingest.py \
        --video-id 7_Z61o0xb54 \
        --title "bigtreesignal 美股交易信号（Nov 21）..." \
        --text-file ops/youtube_sources/7_Z61o0xb54_final_summary.md \
        --lang zh-manual-summary --note manual_final_summary

    python ops/manual_youtube_ingest.py \
        --video-id uykQwiDW55k \
        --title "干货：bigtreesignal交易信号基础使用教程" \
        --segments-file /path/to/segments.json \
        --lang whisper-zh --note manual_whisper

``--segments-file`` is a JSON list of {"text", "start", "duration"} dicts
(the Whisper verbose_json segment shape). Credentials are read from the
env file used by run_bot_live.py (~/workspace/user/files/env.txt).
"""
import argparse
import json
import os
import sys

ENV_FILE = os.path.expanduser("~/workspace/user/files/env.txt")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_env_file(path: str) -> None:
    with open(path, encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            value = value.split(" #", 1)[0].strip().strip('"').strip("'")
            if key.strip():
                os.environ[key.strip()] = value


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--video-id", required=True)
    ap.add_argument("--title", default="")
    ap.add_argument("--text-file", help="Plain-text/Markdown source (e.g. an approved summary)")
    ap.add_argument("--segments-file", help="JSON list of Whisper-style segments")
    ap.add_argument("--lang", default="zh-manual")
    ap.add_argument("--note", default="manual")
    ap.add_argument("--header", default="", help="Extra header line(s) prepended in text-file mode")
    args = ap.parse_args()
    if bool(args.text_file) == bool(args.segments_file):
        ap.error("exactly one of --text-file / --segments-file is required")

    # The egress proxy's default NO_PROXY contains "[::1]", which breaks httpx.
    os.environ["NO_PROXY"] = "localhost,127.0.0.1"
    os.environ["no_proxy"] = "localhost,127.0.0.1"
    load_env_file(ENV_FILE)

    sys.path.insert(0, REPO)
    os.chdir(REPO)

    import openai
    from bot.config import CHROMADB_COLLECTION, CHROMADB_PATH
    from ingestion.ingest import _get_chromadb_collection, ingest_to_chromadb
    from ingestion.ingest_youtube import _remove_video_chunks, transcript_to_documents

    if args.segments_file:
        segments = json.load(open(args.segments_file, encoding="utf-8"))
    else:
        text = open(args.text_file, encoding="utf-8").read().strip()
        if args.header:
            text = args.header.rstrip() + "\n\n" + text
        segments = [{"text": text, "start": 0.0, "duration": 0.0}]

    docs = transcript_to_documents(
        video_id=args.video_id, segments=segments, lang=args.lang, video_title=args.title
    )
    for d in docs:
        d["metadata"]["ingest_note"] = args.note
    print(f"docs prepared: {len(docs)}")

    client = openai.OpenAI()
    collection = _get_chromadb_collection(CHROMADB_PATH, CHROMADB_COLLECTION)
    before = collection.count()
    removed = _remove_video_chunks(collection, args.video_id)
    inserted = ingest_to_chromadb(docs, collection, client)
    after = collection.count()
    print(f"before={before} removed_old={removed} inserted={inserted} after={after}")

    res = collection.get(where={"video_id": args.video_id}, include=[])
    print(f"verify: {len(res['ids'])} chunk(s) stored for {args.video_id}")
    return 0 if len(res["ids"]) == inserted else 1


if __name__ == "__main__":
    raise SystemExit(main())
