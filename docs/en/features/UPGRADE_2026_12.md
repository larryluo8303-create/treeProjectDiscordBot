# 2026-12 upgrade: no more unanswered questions, watchlist alerts, voice gap lessons

Every feature has a switch; settings are at the end of `.env.example`.

## 1. Fallback for unreviewed questions

Before: 77% of questions forwarded to the owner expired unreviewed and the member got nothing.

Now:
- **Timeout fallback** after `REVIEW_FALLBACK_MINUTES` (default 30):
  - draft confidence ≥ `REVIEW_FALLBACK_MIN_CONFIDENCE` (default = `CONFIDENCE_THRESHOLD`, the direct auto-reply bar), not a signal question, no guardrail hit, not a context problem → the draft is posted with an "AI answer, not yet reviewed" label
  - otherwise (including any draft below the direct auto-reply bar) → a short holding reply; the review **stays open**, so a later approval still posts the real answer
  - The fallback threshold is enforced in code to never be lower than `CONFIDENCE_THRESHOLD`; a lower `REVIEW_FALLBACK_MIN_CONFIDENCE` is clamped up.
- **Daily batch digest** at `REVIEW_DIGEST_HOUR_ET` (default 20:00 ET): one DM listing open reviews, each with Approve / Edit / Reject buttons.
- **Persistent buttons**: review buttons keep working after restarts and after an hour (`bot/review_actions.py`, `ReviewButton`).
- **No double replies**: Discord DM, the admin app and the fallback all act through the review queue's status check.
- Fallback questions feed the knowledge-gap queue (section 7).

## 2. Recency and citations

- Retrieval re-ranks by distance plus an age penalty (`RAG_RECENCY_WEIGHT`, half-life `RAG_RECENCY_HALF_LIFE_DAYS`, default 90 days).
- Context examples carry their post date; the prompt asks the model to prefer the newest view and to say when an older view was given.
- Auto-replies end with **📎 出处** links (date + jump link) to up to `SOURCE_CITATIONS_MAX` source posts.

## 3. Image questions

Image-only questions no longer go to review just because the knowledge base has no match. Image analysis is routed by its own confidence; an answer that reads like a buy/sell call is still reviewed.

## 4. Hybrid retrieval

Tickers in the question (`ES`, `qqq`, `NVDA`, `$tsla`, `英伟达` …) also trigger a search restricted to documents that contain them (`bot/tickers.py`). Community tickers match in any case.

## 5. Evaluation set

`eval/golden_set.json` holds golden questions (12 to start, taken from real member questions). Run `python scripts/eval_rag.py` with `--offline`, nothing, or `--generate`, and compare with `--baseline`.

## 6. Watchlist `/watch`

- Members: `/watch NVDA`, `/unwatch NVDA`, `/watchlist`.
- Owner posts in `WATCHLIST_SOURCE_CHANNEL_IDS` (default: target channels) that mention a ticker DM its subscribers: views go to everyone; signal-like posts go in full to `WATCHLIST_PREMIUM_ROLE_IDS` and as a product teaser to others. Per-ticker cooldown, DM cap and delay are configurable. `/funnel` shows teaser counts.

## 7. Knowledge-gap lessons

Weekly (default Sunday 19:00 ET) the owner gets one DM per unanswered question. Replying to one by voice or text stores a dated Q&A pair in the knowledge base. Answered questions are not asked again; unanswered ones not within four weeks.

## Open question for the owner

The evaluation shows method questions such as 「怎么在5分钟图里找卖点」 are classified as signal questions and always reviewed. Whether to relax `_SIGNAL_QUERY_PATTERN` in `bot/confidence.py` is a product decision.
