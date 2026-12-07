"""Tests for weekly knowledge-gap lessons and owner voice/text answers."""

import time
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot.gap_lessons as gl
from bot.feedback_learning import record_gap_question

# Sunday 2026-12-06 20:00 ET == Monday 01:00 UTC
SUNDAY_EVENING = datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc)
SUNDAY_MORNING = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    monkeypatch.setattr("bot.feedback_learning.LEARNING_QUEUE_FILE", str(tmp_path / "lq.json"))
    monkeypatch.setattr(gl, "GAP_LESSONS_FILE", str(tmp_path / "gap.json"))
    monkeypatch.setattr(gl, "OWNER_USER_ID", 42)
    monkeypatch.setattr(gl, "GAP_LESSON_ENABLED", True)
    monkeypatch.setattr(gl, "GAP_LESSON_WEEKDAY", 6)
    monkeypatch.setattr(gl, "GAP_LESSON_HOUR_ET", 19)
    monkeypatch.setattr(gl, "GAP_LESSON_COUNT", 2)


class TestScheduling:
    def test_due_on_weekday_after_hour_once_per_week(self):
        state = gl._empty_state()
        assert gl.lesson_due(SUNDAY_MORNING, state) is False
        assert gl.lesson_due(SUNDAY_EVENING, state) is True
        state["last_week"] = gl.week_key(SUNDAY_EVENING)
        assert gl.lesson_due(SUNDAY_EVENING, state) is False

    def test_disabled(self, monkeypatch):
        monkeypatch.setattr(gl, "GAP_LESSON_ENABLED", False)
        assert gl.lesson_due(SUNDAY_EVENING, gl._empty_state()) is False


class TestPickQuestions:
    def test_ranked_and_filters_answered_and_recent(self):
        for _ in range(3):
            record_gap_question("ES 中枢怎么画", "review_fallback")
        for _ in range(2):
            record_gap_question("什么是背驰", "review_fallback")
        record_gap_question("仓位怎么分配", "thumbs_down_feedback")
        state = gl._empty_state()
        picked = [p["question"] for p in gl.pick_questions(state, 5)]
        assert picked[0] == "es 中枢怎么画"

        state["answered"].append("es 中枢怎么画")
        state["requests"]["1"] = {"question": "什么是背驰", "sent_at": time.time()}
        assert [p["question"] for p in gl.pick_questions(state, 5)] == ["仓位怎么分配"]

    def test_old_request_can_be_asked_again(self):
        record_gap_question("什么是背驰", "x")
        state = gl._empty_state()
        state["requests"]["1"] = {"question": "什么是背驰", "sent_at": time.time() - 40 * 86400}
        assert gl.pick_questions(state, 5)[0]["question"] == "什么是背驰"


def _cog():
    collection = MagicMock()
    collection.upsert = AsyncMock()
    openai_client = MagicMock()
    openai_client.embeddings.create = AsyncMock(
        return_value=SimpleNamespace(data=[SimpleNamespace(embedding=[0.1, 0.2])])
    )
    owner = MagicMock()
    counter = iter(range(1000, 2000))
    owner.send = AsyncMock(side_effect=lambda *a, **k: SimpleNamespace(id=next(counter)))
    bot = MagicMock()
    bot.fetch_user = AsyncMock(return_value=owner)
    return gl.GapLessonCog(bot, collection, openai_client), owner


@pytest.mark.asyncio
class TestWeeklySend:
    async def test_sends_header_and_one_dm_per_question(self):
        record_gap_question("ES 中枢怎么画", "x")
        record_gap_question("什么是背驰", "x")
        record_gap_question("仓位怎么分配", "x")
        cog, owner = _cog()
        assert await cog.send_weekly_lesson(SUNDAY_EVENING) == 2
        assert owner.send.await_count == 3  # header + 2 questions
        state = gl.load_state()
        assert len(state["requests"]) == 2
        assert state["last_week"] == gl.week_key(SUNDAY_EVENING)
        # Not again the same week.
        assert await cog.send_weekly_lesson(SUNDAY_EVENING) == 0

    async def test_no_questions_sends_nothing_but_marks_week(self):
        cog, owner = _cog()
        assert await cog.send_weekly_lesson(SUNDAY_EVENING) == 0
        owner.send.assert_not_awaited()
        assert gl.load_state()["last_week"] == gl.week_key(SUNDAY_EVENING)


def _dm_reply(content="", ref_id=1000, author_id=42, voice=None):
    message = MagicMock()
    message.id = 7777
    message.guild = None
    message.content = content
    message.author = SimpleNamespace(id=author_id, bot=False)
    message.reference = SimpleNamespace(message_id=ref_id)
    message.attachments = [voice] if voice else []
    message.reply = AsyncMock()
    return message


def _voice():
    att = MagicMock()
    att.is_voice_message = lambda: True
    att.filename = "voice-message.ogg"
    att.read = AsyncMock(return_value=b"audio")
    return att


@pytest.mark.asyncio
class TestOwnerAnswer:
    async def _setup_request(self):
        record_gap_question("什么是背驰", "x")
        cog, _ = _cog()
        await cog.send_weekly_lesson(SUNDAY_EVENING)
        ref_id = int(next(iter(gl.load_state()["requests"])))
        return cog, ref_id

    async def test_text_reply_is_stored(self):
        cog, ref_id = await self._setup_request()
        msg = _dm_reply("背驰就是价格创新高但力度减弱", ref_id=ref_id)
        await cog.on_message(msg)
        kwargs = cog.collection.upsert.call_args.kwargs
        assert kwargs["ids"] == ["gap_7777"]
        assert kwargs["documents"][0].startswith("Q: 什么是背驰\nA: 背驰就是")
        assert kwargs["metadatas"][0]["source"] == "owner_gap_lesson"
        state = gl.load_state()
        assert "什么是背驰" in state["answered"]
        assert "✅" in msg.reply.call_args.args[0]

    async def test_voice_reply_is_transcribed(self):
        cog, ref_id = await self._setup_request()
        with patch.object(gl, "transcribe_voice_attachment", AsyncMock(return_value="语音里的回答")):
            await cog.on_message(_dm_reply(ref_id=ref_id, voice=_voice()))
        assert "A: 语音里的回答" in cog.collection.upsert.call_args.kwargs["documents"][0]

    async def test_unrelated_dm_is_ignored(self):
        cog, _ = await self._setup_request()
        await cog.on_message(_dm_reply("随便聊聊", ref_id=999999))
        cog.collection.upsert.assert_not_awaited()

    async def test_non_owner_is_ignored(self):
        cog, ref_id = await self._setup_request()
        await cog.on_message(_dm_reply("我来答", ref_id=ref_id, author_id=5))
        cog.collection.upsert.assert_not_awaited()

    async def test_failed_transcription_without_text_asks_again(self):
        cog, ref_id = await self._setup_request()
        msg = _dm_reply(ref_id=ref_id, voice=_voice())
        with patch.object(gl, "transcribe_voice_attachment", AsyncMock(return_value="")):
            await cog.on_message(msg)
        cog.collection.upsert.assert_not_awaited()
        assert "没听清" in msg.reply.call_args.args[0]


@pytest.mark.asyncio
class TestPartialSendFailure:
    async def test_failed_question_does_not_resend_batch(self):
        record_gap_question("问题一", "x")
        record_gap_question("问题二", "x")
        cog, owner = _cog()
        calls = {"n": 0}

        async def flaky(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] == 2:  # first question fails
                raise RuntimeError("discord hiccup")
            return SimpleNamespace(id=5000 + calls["n"])

        owner.send = AsyncMock(side_effect=flaky)
        assert await cog.send_weekly_lesson(SUNDAY_EVENING) == 1
        assert len(gl.load_state()["requests"]) == 1
        assert await cog.send_weekly_lesson(SUNDAY_EVENING) == 0  # not re-sent
