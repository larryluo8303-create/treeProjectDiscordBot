# CLAUDE.md

Guidance for Claude Code working in this repository.

## What this is

BigTree Discord RAG Bot: a production Discord bot for a 5,000+ member Chinese-language
stock-discussion community. It answers member questions with RAG over the channel owner's
historical posts, sends low-confidence or high-risk answers to the owner for human review,
and runs ops automation (Jin10 news, daily/weekly summaries, YouTube lessons, promotions,
welcome flow, AutoMod). Optional admin and member clients sit on a FastAPI backend.

Deep dive: `docs/en/architecture/PROJECT_GUIDE.md`. Feature list: `docs/en/features/FEATURE_LIST.md`.
Chinese docs mirror the English ones under `docs/zh/`.

## Communication

- The owner prefers Chinese for conversation. Code, comments and commit messages stay in English.
- Bot-facing copy (replies, embeds, CTA text) is Chinese by default (`BOT_LANGUAGE=zh`).

## Layout

| Path | What |
|---|---|
| `bot/main.py` | Entry point: validates config, builds OpenAI + ChromaDB clients, loads Cogs in order, starts HTTP servers |
| `bot/listener.py` | `MessageListener` Cog: on_message, queue worker, offline backfill, learning from owner posts |
| `bot/rag.py` | `run_rag_pipeline`: embed → Chroma top_k → distance filter → GPT generate → parse CONFIDENCE |
| `bot/confidence.py` | `route_answer`: auto_reply vs forward_to_owner |
| `bot/review.py` | Owner review DM embed (`send_for_review`), legacy one-hour view used by `/ask` |
| `bot/review_actions.py` | Shared approve / edit / reject, persistent review buttons, timeout fallback, daily review digest |
| `bot/review_queue.py` | Review items (`data/review_queue.json`); the status check makes each item answerable once |
| `bot/tickers.py` | Ticker extraction / aliases, used by hybrid search and the watchlist |
| `bot/watchlist.py` | `/watch` `/unwatch` `/watchlist`, DM subscribers when the owner posts about a ticker |
| `bot/gap_lessons.py` | Weekly DM of unanswered questions; owner's voice/text replies are ingested |
| `bot/evaluation.py` + `scripts/eval_rag.py` | Golden-set evaluation (`eval/golden_set.json`) |
| `bot/commands.py` | Slash commands (ops + promotion) |
| `bot/config.py` | All settings, read from `.env` |
| `bot/api/` | FastAPI: admin routes (auth, review, kb, config, stats) and public client routes, WebSocket |
| `ingestion/` | Export ingest, PDF / YouTube ingest, style analysis (`data/style_profile.txt`) |
| `app/` | Expo admin mobile app |
| `app-client/` | Expo member app |
| `web-client/` | Vite + React + Tailwind member web app |
| `scripts/` | One-off tools (backtests, PDF guide, resend summaries) |
| `quant-lab/` | AI Quant Lab research, separate from the bot; `quant-lab/README.md` holds the phase status and research log |
| `tests/` | pytest suite (`asyncio_mode = auto`) |
| `data/` | JSON runtime state (queues, stats, summaries, promos) |

## Commands

```bash
# Python bot (Windows: .venv\Scripts\Activate.ps1)
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # set DISCORD_BOT_TOKEN, OPENAI_API_KEY, OWNER_USER_ID, TARGET_CHANNEL_IDS
python -m ingestion.ingest    # build the ChromaDB knowledge base
python -m bot.main            # run the bot
pytest                        # tests
python scripts/eval_rag.py --offline   # golden-set eval; drop --offline for retrieval, add --generate for answers

# Clients (each folder)
npm install && npm test       # vitest
npm run dev                   # web-client
npx expo start                # app / app-client
```

Docker: `docker compose up -d` (mounts `chromadb_store/`, `logs/`, `data/`).

## Rules

- Never commit secrets. Real values live only in `.env` (gitignored); add new settings to `.env.example` with placeholders and read them in `bot/config.py`.
- The repository is public. Do not commit member data: Discord user IDs, usernames, message text, review queues, feedback, stats.
- New features go behind a flag in `bot/feature_flags.py` or a `*_ENABLED` setting so they can be canaried.
- The bot must not give trading signals or concrete buy/sell prices: signal questions are routed to the owner and prices are redacted. Keep those guards when changing the RAG or routing code.
- Cog load order in `bot/main.py` matters; add new Cogs deliberately.
- Add or update tests in `tests/` for behaviour changes and run `pytest` before committing.
- After changing prompts, retrieval or routing, run `scripts/eval_rag.py` and compare with the previous report (`--baseline`).
- Tests must not write to real `data/` files: point module-level file paths at `tmp_path` with `monkeypatch`.
- Development workflow (roles, PR rules, review tiers, deploy checklist): see `docs/WORKFLOW.md`. PRs must follow `.github/pull_request_template.md`; config changes (e.g. new `.env` settings) must be called out in the PR's deploy notes.
