"""Tests for review actions: fallback, persistent buttons, digest, double-post guard."""

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot.review_actions as ra
from bot.review_queue import ReviewQueue


@pytest.fixture
def queue(tmp_path, monkeypatch):
    monkeypatch.setattr("bot.review_queue.REVIEW_QUEUE_FILE", str(tmp_path / "rq.json"))
    q = ReviewQueue()
    monkeypatch.setattr(ra, "review_queue", q)
    monkeypatch.setattr("bot.review.NEGATIVE_SAMPLES_FILE", str(tmp_path / "neg.json"))
    monkeypatch.setattr("bot.feedback_learning.LEARNING_QUEUE_FILE", str(tmp_path / "lq.json"))
    monkeypatch.setattr(ra, "_DIGEST_STATE_FILE", str(tmp_path / "digest.json"))
    monkeypatch.setattr(ra, "_broadcast", AsyncMock())
    monkeypatch.setattr(ra, "learn_qa", AsyncMock())
    return q


def _add(q, *, question="大盘怎么看?", draft="偏强震荡", confidence=6, reason="", age=0.0):
    item = q.add(
        channel_id=1, channel_name="general", message_id=100 + len(q._items),
        author_name="m", author_id=5, question=question, draft_answer=draft,
        confidence=confidence, reason=reason,
    )
    item.created_at -= age
    return item


# ── fallback decision ────────────────────────────────────────────────────────


class TestFallbackKind:
    def test_confident_plain_answer_is_posted(self, queue):
        assert ra.fallback_kind(_add(queue, confidence=6), min_confidence=5) == "auto_posted"

    def test_low_confidence_gets_holding(self, queue):
        assert ra.fallback_kind(_add(queue, confidence=3), min_confidence=5) == "holding"

    def test_signal_question_gets_holding(self, queue):
        item = _add(queue, question="现在可以买入吗", confidence=9)
        assert ra.fallback_kind(item, min_confidence=5) == "holding"

    def test_guardrail_reason_gets_holding(self, queue):
        item = _add(queue, confidence=9, reason="high-risk signal detected by guardrails")
        assert ra.fallback_kind(item, min_confidence=5) == "holding"

    def test_empty_draft_gets_holding(self, queue):
        assert ra.fallback_kind(_add(queue, draft="", confidence=9)) == "holding"


@pytest.mark.asyncio
class TestRunFallbacks:
    async def test_posts_ai_labelled_draft_and_resolves(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue, confidence=6, age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True), \
             patch.object(ra, "REVIEW_FALLBACK_MINUTES", 30):
            assert await ra.run_fallbacks(MagicMock()) == 1
        text = post.call_args.args[3]
        assert text.startswith(ra.REVIEW_FALLBACK_AI_LABEL)
        assert "偏强震荡" in text
        assert queue.get(item.id).status == "auto_posted"

    async def test_holding_reply_keeps_item_open(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue, question="现在可以买吗", confidence=9, age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            await ra.run_fallbacks(MagicMock())
        assert post.call_args.args[3] == ra.REVIEW_FALLBACK_HOLDING_TEXT
        stored = queue.get(item.id)
        assert stored.status == "pending" and stored.fallback == "holding"

    async def test_runs_once_per_item(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        _add(queue, question="现在可以买吗", age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            await ra.run_fallbacks(MagicMock())
            await ra.run_fallbacks(MagicMock())
        assert post.await_count == 1

    async def test_young_items_are_left_alone(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        _add(queue, age=60)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True), \
             patch.object(ra, "REVIEW_FALLBACK_MINUTES", 30):
            assert await ra.run_fallbacks(MagicMock()) == 0
        post.assert_not_awaited()

    async def test_failed_post_is_retried_next_tick(self, queue, monkeypatch):
        post = AsyncMock(side_effect=[False, True])
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue, age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            assert await ra.run_fallbacks(MagicMock()) == 0
            assert queue.get(item.id).status == "pending"
            assert await ra.run_fallbacks(MagicMock()) == 1

    async def test_disabled_does_nothing(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=True))
        _add(queue, age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", False):
            assert await ra.run_fallbacks(MagicMock()) == 0

    async def test_records_gap_question(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=True))
        _add(queue, question="ES 的中枢怎么画?", age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            await ra.run_fallbacks(MagicMock())
        from bot.feedback_learning import top_gap_questions
        assert top_gap_questions(days=1)[0]["question"].startswith("es 的中枢")


# ── approve / edit / reject ──────────────────────────────────────────────────


@pytest.mark.asyncio
class TestActions:
    async def test_approve_only_posts_once(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue)
        assert await ra.approve(MagicMock(), item.id) is not None
        assert await ra.approve(MagicMock(), item.id) is None
        assert post.await_count == 1

    async def test_approve_after_auto_fallback_is_refused(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=True))
        item = _add(queue, age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            await ra.run_fallbacks(MagicMock())
        assert await ra.approve(MagicMock(), item.id) is None

    async def test_approve_after_holding_still_works(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue, question="现在可以买吗", age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            await ra.run_fallbacks(MagicMock())
        assert await ra.approve(MagicMock(), item.id) is not None
        assert post.await_count == 2

    async def test_failed_post_reopens_item(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=False))
        item = _add(queue)
        with pytest.raises(RuntimeError):
            await ra.approve(MagicMock(), item.id)
        assert queue.get(item.id).status == "pending"

    async def test_edit_posts_new_text_and_stores_negative(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue)
        await ra.edit(MagicMock(), item.id, "  改过的回答  ")
        assert post.call_args.args[3] == "改过的回答"
        from bot.review import load_negative_samples
        assert load_negative_samples()[0]["bad_answer"] == "偏强震荡"

    async def test_edit_rejects_empty(self, queue):
        item = _add(queue)
        with pytest.raises(ValueError):
            await ra.edit(MagicMock(), item.id, "   ")

    async def test_reject(self, queue):
        item = _add(queue)
        assert (await ra.reject(item.id)).status == "rejected"
        assert await ra.reject(item.id) is None


# ── persistent buttons ───────────────────────────────────────────────────────


def _interaction(user_id):
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.response.send_message = AsyncMock()
    interaction.response.send_modal = AsyncMock()
    interaction.response.defer = AsyncMock()
    interaction.followup.send = AsyncMock()
    interaction.edit_original_response = AsyncMock()
    return interaction


@pytest.mark.asyncio
class TestReviewButton:
    async def test_custom_id_round_trip(self, queue):
        item = _add(queue)
        button = ra.ReviewButton("approve", item.id)
        assert button.item.custom_id == f"review:approve:{item.id}"
        match = ra.ReviewButton.__discord_ui_compiled_template__.fullmatch(button.item.custom_id)
        restored = await ra.ReviewButton.from_custom_id(None, None, match)
        assert (restored.action, restored.item_id) == ("approve", item.id)

    async def test_non_owner_is_refused(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        interaction = _interaction(7)
        await ra.ReviewButton("approve", item.id).callback(interaction)
        interaction.response.send_message.assert_awaited_once()
        assert queue.get(item.id).status == "pending"

    async def test_owner_approve_posts_and_updates_dm(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=True))
        item = _add(queue)
        interaction = _interaction(42)
        await ra.ReviewButton("approve", item.id).callback(interaction)
        assert queue.get(item.id).status == "approved"
        interaction.edit_original_response.assert_awaited_once()

    async def test_already_handled_item_is_reported(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        queue.reject(item.id)
        interaction = _interaction(42)
        await ra.ReviewButton("approve", item.id).callback(interaction)
        msg = interaction.response.send_message.call_args.args[0]
        assert "已拒绝" in msg

    async def test_edit_opens_prefilled_modal(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        interaction = _interaction(42)
        await ra.ReviewButton("edit", item.id).callback(interaction)
        modal = interaction.response.send_modal.call_args.args[0]
        assert modal.answer.default == "偏强震荡"


# ── digest ───────────────────────────────────────────────────────────────────


class TestDigest:
    def test_groups_five_per_message_with_numbered_rows(self, queue):
        items = [_add(queue, question=f"问题{i}?") for i in range(7)]
        messages = ra.build_digest_messages(items)
        assert len(messages) == 2
        text, view = messages[0]
        assert "问题0" in text and "问题4" in text
        assert len(view.children) == 15
        assert {c.row for c in view.children} == {0, 1, 2, 3, 4}
        assert messages[1][1].children[0].item.label.startswith("6 ")

    def test_due_once_per_day_after_hour(self, queue):
        late = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)  # 21:00 ET on Dec 6
        early = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)  # 10:00 ET
        with patch.object(ra, "REVIEW_DIGEST_ENABLED", True), \
             patch.object(ra, "REVIEW_DIGEST_HOUR_ET", 20):
            assert ra.digest_due(early) is False
            assert ra.digest_due(late) is True


@pytest.mark.asyncio
class TestSendDigest:
    async def test_sends_header_and_batches_then_not_again(self, queue):
        for i in range(3):
            _add(queue, question=f"q{i}?")
        owner = MagicMock()
        owner.send = AsyncMock()
        bot = MagicMock()
        bot.fetch_user = AsyncMock(return_value=owner)
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        with patch.object(ra, "REVIEW_DIGEST_ENABLED", True), \
             patch.object(ra, "REVIEW_DIGEST_HOUR_ET", 20):
            assert await ra.send_review_digest(bot, now) == 3
            assert await ra.send_review_digest(bot, now) == 0
        assert owner.send.await_count == 2  # header + one batch

    async def test_nothing_pending_sends_nothing(self, queue):
        bot = MagicMock()
        bot.fetch_user = AsyncMock()
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        with patch.object(ra, "REVIEW_DIGEST_ENABLED", True), \
             patch.object(ra, "REVIEW_DIGEST_HOUR_ET", 20):
            assert await ra.send_review_digest(bot, now) == 0
        bot.fetch_user.assert_not_awaited()
