# ops/ — production operations scripts

These scripts previously lived only in `~/workspace/bot-ops/` on the Muse VM
(the bot's temporary host). They were moved into the repo on 2026-11-27 at the
owner's request so the production tooling is versioned with the bot code.

Highlights:

- `run_bot_live.py` — the live bot launcher (SAFE_OVERRIDES, env loading).
- `restart-under-lock.sh` — the only supported restart path (flock + close all fd>2).
- `gh_push_api.py` — pushes local commits to GitHub via the Git Data API
  (plain `git push` does not work from the VM).
- `import_credits.py` — Black Friday credit batch import (dry-run / DM notify).
- `setup_promo_notify.py` — one-time setup of the 🔔活动通知 role.
- `manual_youtube_ingest.py` — manual RAG ingest for YouTube videos when the
  automatic transcript pipeline is blocked (see `youtube_sources/`).
- Daily pipelines: `funds_flow_daily.py`, `six_dim_compass.py`,
  `options_scan.py`, `ai_agents_daily.py`, `earnings_reminder.py`,
  `subscription_check.py`, `score_signals.py` / `signal_dashboard.py`.

## What deliberately stays OUT of git

- `chromadb_store/` (the RAG database, ~48 MB of binary vectors) — gitignored.
  It is rebuilt from sources; the YouTube source texts that were manually
  ingested on 2026-11-27 are kept in `youtube_sources/` so those entries can
  be reproduced with `manual_youtube_ingest.py`.
- `data/*.json` runtime state (review queue, credits ledger, invites, …).
- Logs, env files, and any credentials. Scripts load secrets from the env
  file at runtime; none are hardcoded (verified by secret scan before commit).
