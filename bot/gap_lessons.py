"""Knowledge-gap lessons — turn unanswered questions into knowledge-base entries.

Once a week the owner gets a DM per question the bot could not answer well
(from the learning queue: review fallbacks, owner edits, 👎). Replying to one
of those DMs — by voice or text — stores the answer as a Q&A pair, so the bot
can answer it next time.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import discord
import openai
from discord.ext import commands, tasks

from bot.config import (
    EMBEDDING_MODEL,
    GAP_LESSON_COUNT,
    GAP_LESSON_ENABLED,
    GAP_LESSON_HOUR_ET,
    GAP_LESSON_WEEKDAY,
    OWNER_USER_ID,
)
from bot.utils import atomic_json_write, data_path
from bot.voice import get_voice_attachment, transcribe_voice_attachment

logger = logging.getLogger(__name__)

GAP_LESSONS_FILE = data_path("data/gap_lessons.json")
_ET = ZoneInfo("America/New_York")
_REASK_AFTER_DAYS = 28  # don't ask the same question again within four weeks
_MAX_ANSWER_CHARS = 3000


# ── State ────────────────────────────────────────────────────────────────────


def _empty_state() -> dict:
    return {"last_week": "", "requests": {}, "answered": []}


def load_state(path: str | None = None) -> dict:
    path = path or GAP_LESSONS_FILE
    try:
        with open(path, "r", encoding="utf-8") as f:
            state = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return _empty_state()
    for key, value in _empty_state().items():
        state.setdefault(key, value)
    return state


def save_state(state: dict, path: str | None = None) -> None:
    # Keep the request map bounded.
    requests = state.get("requests", {})
    if len(requests) > 500:
        keep = sorted(requests.items(), key=lambda kv: kv[1].get("sent_at", 0))[-500:]
        state["requests"] = dict(keep)
    state["answered"] = state.get("answered", [])[-2000:]
    atomic_json_write(path or GAP_LESSONS_FILE, state, ensure_ascii=False, indent=2)


def week_key(now: datetime) -> str:
    year, week, _ = now.astimezone(_ET).isocalendar()
    return f"{year}-W{week:02d}"


def lesson_due(now: datetime, state: dict) -> bool:
    """True once per ET week, on GAP_LESSON_WEEKDAY at/after GAP_LESSON_HOUR_ET."""
    if not GAP_LESSON_ENABLED:
        return False
    local = now.astimezone(_ET)
    return (
        local.weekday() == GAP_LESSON_WEEKDAY
        and local.hour >= GAP_LESSON_HOUR_ET
        and state.get("last_week") != week_key(now)
    )


def pick_questions(state: dict, count: int, now_ts: float | None = None) -> list[dict]:
    """Top gap questions of the past week, minus answered or recently asked ones."""
    from bot.feedback_learning import _normalize_question, top_gap_questions

    now_ts = now_ts if now_ts is not None else time.time()
    answered = set(state.get("answered", []))
    recently_asked = {
        _normalize_question(r.get("question", ""))
        for r in state.get("requests", {}).values()
        if now_ts - float(r.get("sent_at", 0)) < _REASK_AFTER_DAYS * 86400
    }
    picked: list[dict] = []
    for item in top_gap_questions(days=7, limit=50):
        q = item["question"]
        if q in answered or q in recently_asked:
            continue
        picked.append(item)
        if len(picked) >= count:
            break
    return picked


# ── Knowledge base ───────────────────────────────────────────────────────────


async def store_answer(collection, openai_client, question: str, answer: str, doc_id: str) -> None:
    """Embed and store the owner's answer as a dated Q&A pair."""
    qa_text = f"Q: {question}\nA: {answer}"
    resp = await openai_client.embeddings.create(model=EMBEDDING_MODEL, input=[qa_text])
    await collection.upsert(
        ids=[doc_id],
        embeddings=[resp.data[0].embedding],
        documents=[qa_text],
        metadatas=[{
            "type": "qa_pair",
            "source": "owner_gap_lesson",
            "author_id": str(OWNER_USER_ID),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }],
    )


# ── Cog ──────────────────────────────────────────────────────────────────────


class GapLessonCog(commands.Cog):
    """Weekly gap-question DMs and ingestion of the owner's replies."""

    def __init__(
        self,
        bot: commands.Bot,
        collection,
        openai_client: openai.AsyncOpenAI,
        state_path: str | None = None,
    ):
        self.bot = bot
        self.collection = collection
        self.openai_client = openai_client
        self.state_path = state_path or GAP_LESSONS_FILE

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        if GAP_LESSON_ENABLED and not self._weekly_check.is_running():
            self._weekly_check.start()

    async def cog_unload(self) -> None:
        self._weekly_check.cancel()

    @tasks.loop(minutes=10)
    async def _weekly_check(self) -> None:
        try:
            await self.send_weekly_lesson(datetime.now(timezone.utc))
        except Exception as exc:
            logger.warning("Gap lesson check failed: %s", exc)

    async def send_weekly_lesson(self, now: datetime) -> int:
        """DM this week's gap questions to the owner if due. Returns questions sent."""
        state = load_state(self.state_path)
        if not lesson_due(now, state):
            return 0
        # Mark the week first so a failure part-way never re-sends the batch.
        state["last_week"] = week_key(now)
        save_state(state, self.state_path)
        questions = pick_questions(state, GAP_LESSON_COUNT, now.timestamp())
        if not questions:
            logger.info("Gap lesson: no open questions this week")
            return 0

        owner = await self.bot.fetch_user(OWNER_USER_ID)
        await owner.send(
            f"📘 **本周补课：{len(questions)} 个机器人没答好的问题**\n"
            "对着某一条**点“回复”**，发语音或打字都行。我会转写后存进知识库，"
            "下次有人问就能答上来。不想答的直接跳过。"
        )
        sent = 0
        for n, item in enumerate(questions, 1):
            times = f"（被问了 {item['count']} 次）" if item.get("count", 1) > 1 else ""
            try:
                msg = await owner.send(f"**补课 {n}/{len(questions)}**{times}\n{item['question']}")
            except Exception as exc:
                logger.warning("Gap lesson: failed to send question %d: %s", n, exc)
                continue
            state["requests"][str(msg.id)] = {
                "question": item["question"],
                "sent_at": now.timestamp(),
                "answered": False,
            }
            save_state(state, self.state_path)  # so replies to it are recognized
            sent += 1
        logger.info("Gap lesson: sent %d question(s)", sent)
        return sent

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.guild is not None or message.author.bot or message.author.id != OWNER_USER_ID:
            return
        ref = message.reference
        if ref is None or not ref.message_id:
            return
        state = load_state(self.state_path)
        request = state["requests"].get(str(ref.message_id))
        if request is None:
            return
        await self.handle_answer(message, request, state)

    async def handle_answer(self, message: discord.Message, request: dict, state: dict) -> bool:
        """Transcribe/collect the owner's reply and store it. Returns True if stored."""
        parts: list[str] = []
        if (message.content or "").strip():
            parts.append(message.content.strip())
        voice = get_voice_attachment(message)
        if voice is not None:
            try:
                transcript = await transcribe_voice_attachment(
                    self.openai_client, voice, language="zh",
                )
            except Exception as exc:
                logger.warning("Gap lesson transcription failed: %s", exc)
                transcript = ""
            if transcript:
                parts.append(transcript)
            elif not parts:
                await message.reply("没听清这条语音，可以再发一次，或者直接打字。")
                return False
        answer = "\n".join(parts).strip()[:_MAX_ANSWER_CHARS]
        if not answer:
            await message.reply("没收到内容。发语音或文字回复这条问题就行。")
            return False

        question = request["question"]
        try:
            await store_answer(
                self.collection, self.openai_client, question, answer, f"gap_{message.id}",
            )
        except Exception as exc:
            logger.error("Gap lesson: failed to store answer: %s", exc)
            await message.reply(f"存入知识库失败：{exc}")
            return False

        request["answered"] = True
        request["answered_at"] = time.time()
        if question not in state["answered"]:
            state["answered"].append(question)
        save_state(state, self.state_path)
        preview = answer if len(answer) <= 200 else answer[:200] + "…"
        await message.reply(f"✅ 已存进知识库：\n> {preview}")
        logger.info("Gap lesson: stored answer for %r (%d chars)", question[:60], len(answer))
        return True
