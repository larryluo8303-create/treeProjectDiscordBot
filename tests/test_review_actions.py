"""Tests for review actions: fallback, persistent buttons, digest, double-post guard."""

import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bot.review_actions as ra
from bot.review_queue import ReviewQueue

_real_owner_already_replied = ra.owner_already_replied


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
    monkeypatch.setattr(ra, "owner_already_replied", AsyncMock(return_value=False))
    return q


def _add(q, *, question="大盘怎么看?", draft="偏强震荡", confidence=6,
         reason="confidence 6 < threshold 7", age=0.0):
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
        # at the direct-reply bar (CONFIDENCE_THRESHOLD=7) a plain answer is posted
        item = _add(queue, confidence=7, reason="confidence 7 < threshold 8")
        assert ra.fallback_kind(item, min_confidence=5) == "auto_posted"

    def test_low_confidence_gets_holding(self, queue):
        assert ra.fallback_kind(_add(queue, confidence=3), min_confidence=5) == "holding"

    def test_signal_question_gets_holding(self, queue):
        item = _add(queue, question="现在可以买入吗", confidence=9)
        assert ra.fallback_kind(item, min_confidence=5) == "holding"

    def test_guardrail_reason_gets_holding(self, queue):
        item = _add(queue, confidence=9, reason="high-risk signal detected by guardrails")
        assert ra.fallback_kind(item, min_confidence=5) == "holding"

    def test_below_direct_reply_threshold_gets_holding(self, queue):
        # forwarded for "confidence 7 < threshold 8": must never be auto-posted
        item = _add(queue, confidence=7, reason="confidence 7 < threshold 8")
        assert ra.fallback_kind(item, min_confidence=8) == "holding"

    def test_low_min_confidence_override_cannot_bypass_threshold(self, queue, monkeypatch):
        # review-flagged bypass: caller passes a floor below CONFIDENCE_THRESHOLD
        monkeypatch.setattr(ra, "CONFIDENCE_THRESHOLD", 8)
        item = _add(queue, confidence=7, reason="confidence 7 < threshold 8")
        assert ra.fallback_kind(item, min_confidence=5) == "holding"

    def test_default_min_confidence_follows_direct_reply_threshold(self):
        from bot.config import CONFIDENCE_THRESHOLD, REVIEW_FALLBACK_MIN_CONFIDENCE
        assert REVIEW_FALLBACK_MIN_CONFIDENCE >= CONFIDENCE_THRESHOLD

    @pytest.mark.parametrize("reason", [
        "no relevant context found",
        "best context distance too high",
    ])
    def test_context_problem_gets_holding_even_if_confident(self, queue, reason):
        item = _add(queue, confidence=9, reason=reason)
        assert ra.fallback_kind(item, min_confidence=5) == "holding"

    def test_at_threshold_confidence_reason_is_posted(self, queue):
        item = _add(queue, confidence=8, reason="confidence 8 < threshold 9")
        assert ra.fallback_kind(item, min_confidence=8) == "auto_posted"

    def test_empty_draft_gets_holding(self, queue):
        assert ra.fallback_kind(_add(queue, draft="", confidence=9)) == "holding"


@pytest.mark.asyncio
class TestRunFallbacks:
    async def test_posts_ai_labelled_draft_and_resolves(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        item = _add(queue, confidence=10, age=3600)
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
        item = _add(queue, confidence=10, age=3600)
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

    async def test_fetch_user_failure_does_not_mark_day(self, queue):
        _add(queue)
        bot = MagicMock()
        bot.fetch_user = AsyncMock(side_effect=RuntimeError("discord down"))
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        with patch.object(ra, "REVIEW_DIGEST_ENABLED", True), \
             patch.object(ra, "REVIEW_DIGEST_HOUR_ET", 20):
            assert await ra.send_review_digest(bot, now) == 0
            assert ra.digest_due(now) is True  # retried on next scheduler tick
        assert not os.path.exists(ra._DIGEST_STATE_FILE)

    async def test_send_failure_does_not_mark_day_then_retry_succeeds(self, queue):
        _add(queue)
        owner = MagicMock()
        owner.send = AsyncMock(side_effect=[None, RuntimeError("boom")])
        bot = MagicMock()
        bot.fetch_user = AsyncMock(return_value=owner)
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        with patch.object(ra, "REVIEW_DIGEST_ENABLED", True), \
             patch.object(ra, "REVIEW_DIGEST_HOUR_ET", 20):
            assert await ra.send_review_digest(bot, now) == 0
            assert not os.path.exists(ra._DIGEST_STATE_FILE)
            owner.send = AsyncMock()
            assert await ra.send_review_digest(bot, now) == 1
        with open(ra._DIGEST_STATE_FILE, encoding="utf-8") as f:
            assert json.load(f)["last_day"] == "2026-12-06"

    async def test_nothing_pending_still_marks_day(self, queue):
        bot = MagicMock()
        now = datetime(2026, 12, 7, 2, 0, tzinfo=timezone.utc)
        with patch.object(ra, "REVIEW_DIGEST_ENABLED", True), \
             patch.object(ra, "REVIEW_DIGEST_HOUR_ET", 20):
            assert await ra.send_review_digest(bot, now) == 0
            assert ra.digest_due(now) is False


# ── Regression tests for code-review findings ────────────────────────────────


class TestFallbackSafety:
    def test_legacy_item_without_reason_never_posts_draft(self, queue):
        item = _add(queue, confidence=9, reason="")
        assert ra.fallback_kind(item) == "holding"

    def test_guardrail_hit_in_draft_is_holding_even_without_reason_text(self, queue):
        item = _add(queue, confidence=9, reason="confidence 6 < threshold 7",
                    draft="满仓梭哈，稳赚不赔")
        assert ra.fallback_kind(item) == "holding"


@pytest.mark.asyncio
class TestFallbackSkips:
    async def test_too_old_items_are_skipped(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        monkeypatch.setattr(ra, "owner_already_replied", AsyncMock(return_value=False))
        _add(queue, reason="confidence 6 < threshold 7", age=10 * 3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True), \
             patch.object(ra, "REVIEW_FALLBACK_MAX_AGE_HOURS", 6):
            assert await ra.run_fallbacks(MagicMock()) == 0
        post.assert_not_awaited()

    async def test_owner_reply_in_channel_closes_item(self, queue, monkeypatch):
        post = AsyncMock(return_value=True)
        monkeypatch.setattr(ra, "post_reply", post)
        monkeypatch.setattr(ra, "owner_already_replied", AsyncMock(return_value=True))
        item = _add(queue, reason="confidence 6 < threshold 7", age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            assert await ra.run_fallbacks(MagicMock()) == 0
        post.assert_not_awaited()
        assert queue.get(item.id).status == "owner_answered"

    async def test_raising_post_is_undone(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "post_reply", AsyncMock(side_effect=RuntimeError("boom")))
        monkeypatch.setattr(ra, "owner_already_replied", AsyncMock(return_value=False))
        item = _add(queue, reason="confidence 6 < threshold 7", age=3600)
        with patch.object(ra, "REVIEW_FALLBACK_ENABLED", True):
            assert await ra.run_fallbacks(MagicMock()) == 0
        stored = queue.get(item.id)
        assert stored.status == "pending" and stored.fallback == ""


def _history_channel(messages):
    channel = MagicMock()

    async def history(**kwargs):
        for m in messages:
            yield m

    channel.history = history
    return channel


def _ts(item, offset):
    return datetime.fromtimestamp(item.created_at + offset, tz=timezone.utc)


def _owner_msg(*, reply_to=None, mentions=(), created_at=None):
    return SimpleNamespace(
        author=SimpleNamespace(id=42, bot=False),
        reference=SimpleNamespace(message_id=reply_to) if reply_to else None,
        mentions=[SimpleNamespace(id=m) for m in mentions],
        created_at=created_at or datetime.fromtimestamp(0, tz=timezone.utc),
    )


def _member_msg(author_id, created_at):
    return SimpleNamespace(
        author=SimpleNamespace(id=author_id, bot=False), reference=None,
        mentions=[], created_at=created_at,
    )


@pytest.mark.asyncio
class TestOwnerAlreadyReplied:
    async def _run(self, queue, monkeypatch, build):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)  # author_id=5
        item.created_at = 1_000_000.0
        monkeypatch.setattr(ra, "resolve_channel", AsyncMock(
            return_value=_history_channel(build(item))))
        return await _real_owner_already_replied(MagicMock(), item)

    async def test_reply_reference_counts(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        monkeypatch.setattr(ra, "resolve_channel", AsyncMock(
            return_value=_history_channel([_owner_msg(reply_to=item.message_id)])))
        assert await _real_owner_already_replied(MagicMock(), item) is True

    async def test_reply_to_other_message_does_not_count(self, queue, monkeypatch):
        assert await self._run(
            queue, monkeypatch,
            lambda i: [_owner_msg(reply_to=i.message_id + 999, created_at=_ts(i, 60))]) is False

    async def test_mention_of_asker_counts(self, queue, monkeypatch):
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(mentions=(5,), created_at=_ts(i, 60))]) is True

    async def test_reference_counts_outside_window_and_after_other_member(self, queue, monkeypatch):
        # explicit reply is not subject to the plain-reply time window / intermediates
        def build(i):
            return [_member_msg(9, _ts(i, 30)),
                    _owner_msg(reply_to=i.message_id, created_at=_ts(i, 3600))]
        assert await self._run(queue, monkeypatch, build) is True

    async def test_plain_owner_message_within_window_counts(self, queue, monkeypatch):
        # the 2026-12-14 ally scenario: owner answers 1 minute later, no reference
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(created_at=_ts(i, 60))]) is True

    async def test_asker_followup_does_not_block(self, queue, monkeypatch):
        def build(i):
            return [_member_msg(5, _ts(i, 20)), _owner_msg(created_at=_ts(i, 60))]
        assert await self._run(queue, monkeypatch, build) is True

    async def test_plain_owner_message_outside_window_does_not_count(self, queue, monkeypatch):
        offset = ra.OWNER_PLAIN_REPLY_WINDOW_SECONDS + 60
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(created_at=_ts(i, offset))]) is False

    async def test_other_member_in_between_blocks_plain_reply(self, queue, monkeypatch):
        # Replaces the old "unrelated owner post" case: an owner post with no
        # reference/mention now counts only when no other member spoke in between.
        def build(i):
            return [_member_msg(9, _ts(i, 20)), _owner_msg(created_at=_ts(i, 60))]
        assert await self._run(queue, monkeypatch, build) is False

    async def test_mention_of_other_member_does_not_count(self, queue, monkeypatch):
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(mentions=(9,), created_at=_ts(i, 60))]) is False

    async def test_mention_of_asker_among_others_still_counts(self, queue, monkeypatch):
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(mentions=(9, 5), created_at=_ts(i, 60))]) is True

    async def test_boundary_900_counts_901_does_not(self, queue, monkeypatch):
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(created_at=_ts(i, 900))]) is True
        assert await self._run(queue, monkeypatch,
                               lambda i: [_owner_msg(created_at=_ts(i, 901))]) is False

    async def test_other_member_after_owner_message_does_not_matter(self, queue, monkeypatch):
        def build(i):
            return [_owner_msg(created_at=_ts(i, 60)), _member_msg(9, _ts(i, 90))]
        assert await self._run(queue, monkeypatch, build) is True


class TestSolePendingInWindow:
    def _item(self, q, channel_id, age, mid):
        item = q.add(channel_id=channel_id, channel_name="c", message_id=mid,
                     author_name="m", author_id=5, question="q", draft_answer="d",
                     confidence=5)
        item.created_at = 10_000 - age
        return item

    def test_single_candidate_returned_without_mutation(self, queue):
        item = self._item(queue, 1, 60, 1)
        assert queue.sole_pending_in_window(1, 10_000, 900) is item
        assert item.status == "pending"

    def test_multiple_candidates_returns_none(self, queue):
        a = self._item(queue, 1, 600, 1)
        b = self._item(queue, 1, 60, 2)
        assert queue.sole_pending_in_window(1, 10_000, 900) is None
        assert a.status == b.status == "pending"

    def test_old_item_outside_window_not_counted_as_second(self, queue):
        self._item(queue, 1, 2000, 1)
        new = self._item(queue, 1, 60, 2)
        assert queue.sole_pending_in_window(1, 10_000, 900) is new

    def test_boundary_exactly_900_seconds_included(self, queue):
        item = self._item(queue, 1, 900, 1)
        assert queue.sole_pending_in_window(1, 10_000, 900) is item

    def test_901_seconds_excluded(self, queue):
        self._item(queue, 1, 901, 1)
        assert queue.sole_pending_in_window(1, 10_000, 900) is None

    def test_other_channel_returns_none(self, queue):
        self._item(queue, 2, 60, 1)
        assert queue.sole_pending_in_window(1, 10_000, 900) is None

    def test_non_pending_returns_none(self, queue):
        item = self._item(queue, 1, 60, 1)
        item.status = "approved"
        assert queue.sole_pending_in_window(1, 10_000, 900) is None

    def test_item_created_after_message_not_counted(self, queue):
        self._item(queue, 1, -60, 1)
        assert queue.sole_pending_in_window(1, 10_000, 900) is None


class TestPlainOwnerMessageAnswers:
    @pytest.fixture(autouse=True)
    def _owner(self, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)

    def test_within_window_counts(self, queue):
        item = _add(queue)
        assert ra.plain_owner_message_answers(item, _owner_msg(created_at=_ts(item, 60)), [])

    def test_exactly_900_seconds_counts(self, queue):
        item = _add(queue)
        item.created_at = 1_000_000.0  # avoid float/microsecond rounding at the edge
        assert ra.plain_owner_message_answers(item, _owner_msg(created_at=_ts(item, 900)), [])

    def test_901_seconds_does_not(self, queue):
        item = _add(queue)
        item.created_at = 1_000_000.0
        assert not ra.plain_owner_message_answers(item, _owner_msg(created_at=_ts(item, 901)), [])

    def test_other_member_earlier_blocks(self, queue):
        item = _add(queue)
        assert not ra.plain_owner_message_answers(
            item, _owner_msg(created_at=_ts(item, 60)), [_member_msg(9, _ts(item, 20))])

    def test_asker_and_bot_earlier_do_not_block(self, queue):
        item = _add(queue)
        bot_msg = SimpleNamespace(author=SimpleNamespace(id=7, bot=True))
        assert ra.plain_owner_message_answers(
            item, _owner_msg(created_at=_ts(item, 60)),
            [_member_msg(5, _ts(item, 20)), bot_msg])

    def test_mention_of_other_member_does_not_count(self, queue):
        item = _add(queue)
        assert not ra.plain_owner_message_answers(
            item, _owner_msg(mentions=(9,), created_at=_ts(item, 60)), [])

    def test_reply_to_other_message_does_not_count(self, queue):
        item = _add(queue)
        assert not ra.plain_owner_message_answers(
            item, _owner_msg(reply_to=item.message_id + 999, created_at=_ts(item, 60)), [])

    def test_reply_to_item_itself_not_broken(self, queue):
        item = _add(queue)
        assert ra.plain_owner_message_answers(
            item, _owner_msg(reply_to=item.message_id, created_at=_ts(item, 60)), [])


@pytest.mark.asyncio
class TestListenerPlainReplyClose:
    """MessageListener._maybe_close_review_for_plain_reply (integration)."""

    @pytest.fixture
    def setup(self, queue, monkeypatch):
        from bot import review_queue as rq
        from bot.listener import MessageListener
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        monkeypatch.setattr(rq, "review_queue", queue)
        item = _add(queue)
        item.created_at = 1_000_000.0
        listener = MessageListener.__new__(MessageListener)

        def make(earlier, offset=60, mentions=(), raises=False):
            msg = _owner_msg(mentions=mentions, created_at=_ts(item, offset))
            msg.channel = SimpleNamespace(id=item.channel_id)
            if raises:
                def history(**kw):
                    raise RuntimeError("boom")
                msg.channel.history = history
            else:
                msg.channel.history = _history_channel(earlier).history
            return msg
        return listener, item, make

    async def test_closes_when_clean(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make([]))
        assert queue.get(item.id).status == "owner_answered"

    async def test_other_member_between_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(
            make([_member_msg(9, _ts(item, 20))]))
        assert queue.get(item.id).status == "pending"

    async def test_mention_of_other_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make([], mentions=(9,)))
        assert queue.get(item.id).status == "pending"

    async def test_history_error_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make([], raises=True))
        assert queue.get(item.id).status == "pending"

    async def test_full_history_page_keeps_pending(self, setup, queue):
        listener, item, make = setup
        earlier = [_member_msg(5, _ts(item, 10)) for _ in range(100)]  # asker only
        await listener._maybe_close_review_for_plain_reply(make(earlier))
        assert queue.get(item.id).status == "pending"

    async def test_multiple_pending_closes_none(self, setup, queue):
        listener, item, make = setup
        other = _add(queue)
        other.message_id = item.message_id + 1
        other.created_at = item.created_at + 10
        await listener._maybe_close_review_for_plain_reply(make([]))
        assert queue.get(item.id).status == "pending"
        assert queue.get(other.id).status == "pending"

    async def test_boundary_900_closes_901_does_not(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make([], offset=901))
        assert queue.get(item.id).status == "pending"
        await listener._maybe_close_review_for_plain_reply(make([], offset=900))
        assert queue.get(item.id).status == "owner_answered"


@pytest.mark.asyncio
class TestPostFailures:
    async def test_raising_post_reopens_item(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "post_reply", AsyncMock(side_effect=AttributeError("no bot")))
        item = _add(queue)
        with pytest.raises(RuntimeError):
            await ra.approve(None, item.id)
        assert queue.get(item.id).status == "pending"

    async def test_post_reply_without_bot_returns_false(self):
        assert await ra.post_reply(None, 1, 2, "x") is False


class TestDigestLength:
    def test_long_items_split_so_nothing_is_cut(self, queue):
        items = [
            _add(queue, question="问" * 300, draft="答" * 500) for _ in range(5)
        ]
        for i in items:
            i.jump_url = "https://discord.com/channels/123456789012345678/123456789012345678/123456789012345678"
        messages = ra.build_digest_messages(items)
        assert all(len(text) <= 1900 for text, _ in messages)
        rows = sum(len({c.row for c in view.children}) for _, view in messages)
        assert rows == 5
        # Every item's number appears in exactly one message text.
        joined = "\n".join(text for text, _ in messages)
        for n in range(1, 6):
            assert f"**{n}.**" in joined


def _digest_message(items):
    text, view = ra.build_digest_messages(items)[0]
    rows = {}
    for child in view.children:
        rows.setdefault(child.row, []).append(SimpleNamespace(
            custom_id=child.item.custom_id, label=child.item.label,
        ))
    components = [SimpleNamespace(children=rows[r]) for r in sorted(rows)]
    return SimpleNamespace(content=text, components=components)


@pytest.mark.asyncio
class TestDigestPerItemUpdate:
    async def test_acting_on_one_item_keeps_the_others(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=True))
        items = [_add(queue, question=f"问题{i}?") for i in range(3)]
        interaction = _interaction(42)
        interaction.message = _digest_message(items)
        await ra.ReviewButton("approve", items[0].id).callback(interaction)
        kwargs = interaction.edit_original_response.call_args.kwargs
        remaining = {c.item_id for c in kwargs["view"].children}
        assert remaining == {items[1].id, items[2].id}
        assert len(kwargs["view"].children) == 6
        assert "问题1" in kwargs["content"] and "1. ✅" in kwargs["content"]

    async def test_single_review_dm_is_replaced(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        monkeypatch.setattr(ra, "post_reply", AsyncMock(return_value=True))
        item = _add(queue)
        view = ra.build_review_view(item.id)
        interaction = _interaction(42)
        interaction.message = SimpleNamespace(content=None, components=[SimpleNamespace(
            children=[SimpleNamespace(custom_id=c.item.custom_id, label=c.item.label)
                      for c in view.children])])
        await ra.ReviewButton("approve", item.id).callback(interaction)
        assert interaction.edit_original_response.call_args.kwargs["view"] is None


class TestListenerOwnerReplyHook:
    def test_owner_reply_closes_pending_review(self, queue, monkeypatch):
        from bot.listener import MessageListener
        monkeypatch.setattr("bot.review_queue.review_queue", queue)
        item = _add(queue)
        MessageListener._resolve_review_answered_by_owner(item.message_id)
        assert queue.get(item.id).status == "owner_answered"


# ── Owner replies quoting the owner's own older message (Issue #27) ──────────

OLD_OWNER_MSG_ID = 7777


def _fetchable(channel, *, author_id=42, bot=False, raises=False):
    async def fetch_message(mid):
        if raises:
            raise RuntimeError("deleted")
        return SimpleNamespace(id=mid, author=SimpleNamespace(id=author_id, bot=bot))
    channel.fetch_message = fetch_message
    return channel


@pytest.mark.asyncio
class TestOwnerSelfReference:
    async def _fallback(self, queue, monkeypatch, build, *, extra_pending=False, **fetch_kw):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        item.created_at = 1_000_000.0
        if extra_pending:
            other = _add(queue)
            other.created_at = item.created_at + 10
        channel = _fetchable(_history_channel(build(item)), **fetch_kw)
        monkeypatch.setattr(ra, "resolve_channel", AsyncMock(return_value=channel))
        return await _real_owner_already_replied(MagicMock(), item)

    @staticmethod
    def _self_ref(i, offset=60, mentions=()):
        return _owner_msg(reply_to=OLD_OWNER_MSG_ID, mentions=mentions, created_at=_ts(i, offset))

    async def test_fallback_self_reference_counts(self, queue, monkeypatch):
        assert await self._fallback(queue, monkeypatch, lambda i: [self._self_ref(i)]) is True

    async def test_fallback_reference_to_other_member_does_not_count(self, queue, monkeypatch):
        assert await self._fallback(queue, monkeypatch, lambda i: [self._self_ref(i)],
                                    author_id=9) is False

    async def test_fallback_reference_to_bot_does_not_count(self, queue, monkeypatch):
        assert await self._fallback(queue, monkeypatch, lambda i: [self._self_ref(i)],
                                    author_id=42, bot=True) is False

    async def test_fallback_fetch_failure_does_not_count(self, queue, monkeypatch):
        assert await self._fallback(queue, monkeypatch, lambda i: [self._self_ref(i)],
                                    raises=True) is False

    async def test_fallback_multiple_pending_does_not_guess(self, queue, monkeypatch):
        assert await self._fallback(queue, monkeypatch, lambda i: [self._self_ref(i)],
                                    extra_pending=True) is False

    async def test_fallback_other_member_in_between_does_not_count(self, queue, monkeypatch):
        build = lambda i: [_member_msg(9, _ts(i, 20)), self._self_ref(i)]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is False

    async def test_fallback_outside_window_does_not_count(self, queue, monkeypatch):
        build = lambda i: [self._self_ref(i, offset=901)]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is False

    async def test_fallback_mention_of_other_does_not_count(self, queue, monkeypatch):
        build = lambda i: [self._self_ref(i, mentions=(9,))]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is False

    async def test_fallback_boundary_900_counts(self, queue, monkeypatch):
        build = lambda i: [self._self_ref(i, offset=900)]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is True

    async def test_fallback_mention_of_owner_counts(self, queue, monkeypatch):
        build = lambda i: [self._self_ref(i, mentions=(42,))]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is True

    async def test_fallback_mention_of_asker_counts(self, queue, monkeypatch):
        build = lambda i: [self._self_ref(i, mentions=(5,))]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is True

    async def test_fallback_mention_of_owner_and_other_does_not_count(self, queue, monkeypatch):
        build = lambda i: [self._self_ref(i, mentions=(42, 9))]  # noqa: E731
        assert await self._fallback(queue, monkeypatch, build) is False

    async def test_other_pending_outside_window_still_closes(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        item.created_at = 1_000_000.0
        old = _add(queue)
        old.created_at = item.created_at - 2 * ra.OWNER_PLAIN_REPLY_WINDOW_SECONDS
        channel = _fetchable(_history_channel([self._self_ref(item)]))
        monkeypatch.setattr(ra, "resolve_channel", AsyncMock(return_value=channel))
        assert await _real_owner_already_replied(MagicMock(), item) is True

    async def test_no_fetch_when_not_sole_pending(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        item.created_at = 1_000_000.0
        other = _add(queue)
        other.created_at = item.created_at + 10
        channel = SimpleNamespace(fetch_message=AsyncMock())
        owner_msg = self._self_ref(item)
        assert await ra.owner_self_reference_answers(channel, item, owner_msg, []) is False
        channel.fetch_message.assert_not_called()

    async def test_plain_path_allows_owner_mention(self, queue, monkeypatch):
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        item = _add(queue)
        item.created_at = 1_000_000.0
        msg = _owner_msg(mentions=(42,), created_at=_ts(item, 60))
        assert ra.plain_owner_message_answers(item, msg, []) is True


@pytest.mark.asyncio
class TestListenerSelfReferenceClose:
    @pytest.fixture
    def setup(self, queue, monkeypatch):
        from bot import review_queue as rq
        from bot.listener import MessageListener
        monkeypatch.setattr(ra, "OWNER_USER_ID", 42)
        monkeypatch.setattr(rq, "review_queue", queue)
        item = _add(queue)
        item.created_at = 1_000_000.0
        listener = MessageListener.__new__(MessageListener)

        def make(earlier=(), offset=60, mentions=(), ref_id=OLD_OWNER_MSG_ID, **fetch_kw):
            msg = _owner_msg(reply_to=ref_id, mentions=mentions, created_at=_ts(item, offset))
            msg.channel = _fetchable(SimpleNamespace(id=item.channel_id), **fetch_kw)
            msg.channel.history = _history_channel(list(earlier)).history
            return msg
        return listener, item, make

    async def test_closes_on_own_old_message_reference(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make())
        assert queue.get(item.id).status == "owner_answered"

    async def test_other_member_reference_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make(author_id=9))
        assert queue.get(item.id).status == "pending"

    async def test_fetch_failure_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make(raises=True))
        assert queue.get(item.id).status == "pending"

    async def test_multiple_pending_closes_none(self, setup, queue):
        listener, item, make = setup
        other = _add(queue)
        other.created_at = item.created_at + 10
        await listener._maybe_close_review_for_plain_reply(make())
        assert queue.get(item.id).status == "pending"
        assert queue.get(other.id).status == "pending"

    async def test_other_member_between_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(
            make([_member_msg(9, _ts(item, 20))]))
        assert queue.get(item.id).status == "pending"

    async def test_outside_window_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make(offset=901))
        assert queue.get(item.id).status == "pending"

    async def test_mention_of_other_keeps_pending(self, setup, queue):
        listener, item, make = setup
        await listener._maybe_close_review_for_plain_reply(make(mentions=(9,)))
        assert queue.get(item.id).status == "pending"

    async def test_resolve_hook_reports_whether_closed(self, queue, monkeypatch):
        from bot.listener import MessageListener
        monkeypatch.setattr("bot.review_queue.review_queue", queue)
        item = _add(queue)
        assert MessageListener._resolve_review_answered_by_owner(item.message_id) is True
        assert MessageListener._resolve_review_answered_by_owner(item.message_id) is False
