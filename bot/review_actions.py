"""Review actions shared by Discord DM buttons, the admin API and the scheduler.

* ``approve`` / ``edit`` / ``reject`` act on a ``ReviewItem`` by id. The queue's
  status check makes each item answerable once, whichever surface acts first.
* ``ReviewButton`` is a persistent (restart-proof) DM button keyed by item id.
* ``run_fallbacks`` answers questions the owner has not reviewed in time.
* ``send_review_digest`` DMs the owner a daily batch of still-open reviews.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import discord

from bot.config import (
    EMBEDDING_MODEL,
    OWNER_USER_ID,
    REVIEW_DIGEST_ENABLED,
    REVIEW_DIGEST_HOUR_ET,
    REVIEW_FALLBACK_AI_LABEL,
    REVIEW_FALLBACK_ENABLED,
    REVIEW_FALLBACK_HOLDING_TEXT,
    REVIEW_FALLBACK_MIN_CONFIDENCE,
    REVIEW_FALLBACK_MINUTES,
)
from bot.confidence import is_signal_query
from bot.review_queue import ReviewItem, review_queue
from bot.utils import atomic_json_write, data_path, resolve_channel

logger = logging.getLogger(__name__)

DISCORD_MAX_LENGTH = 2000
MODAL_TEXT_MAX = 4000
_ET = ZoneInfo("America/New_York")
_DIGEST_STATE_FILE = data_path("data/review_digest_state.json")
_DIGEST_MAX_ITEMS = 15  # 3 messages × 5 items (Discord: 5 button rows per message)

_collection = None
_openai_client = None


def configure(collection, openai_client) -> None:
    """Inject the knowledge-base collection and OpenAI client (from main.py)."""
    global _collection, _openai_client
    _collection = collection
    _openai_client = openai_client


# ── Posting and learning ─────────────────────────────────────────────────────


async def post_reply(bot, channel_id: int, message_id: int, text: str) -> bool:
    """Reply to the original question; fall back to a plain channel message."""
    channel = await resolve_channel(bot, channel_id)
    if channel is None:
        return False
    text = text[:DISCORD_MAX_LENGTH]
    try:
        original = await channel.fetch_message(message_id)
        await original.reply(
            text, mention_author=False, allowed_mentions=discord.AllowedMentions.none(),
        )
        return True
    except discord.NotFound:
        pass
    except Exception as exc:
        logger.warning("Reply to %s failed (%s), sending to channel instead", message_id, exc)
    try:
        await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        return True
    except Exception as exc:
        logger.error("Failed to post review answer to channel %s: %s", channel_id, exc)
        return False


async def learn_qa(item: ReviewItem, answer: str, source: str) -> None:
    """Store the question + owner-approved answer as a Q&A pair in ChromaDB."""
    if _collection is None or _openai_client is None:
        return
    question = (item.question or "").strip()
    answer = (answer or "").strip()
    if not question or not answer:
        return
    qa_text = f"Q: {question}\nA: {answer}"
    doc_id = f"review_{item.message_id}"
    try:
        existing = await _collection.get(ids=[doc_id], include=[])
        if existing["ids"]:
            return
        resp = await _openai_client.embeddings.create(model=EMBEDDING_MODEL, input=[qa_text])
        await _collection.add(
            ids=[doc_id],
            embeddings=[resp.data[0].embedding],
            documents=[qa_text],
            metadatas=[{
                "type": "qa_pair",
                "source": source,
                "channel_id": str(item.channel_id),
                "message_id": str(item.message_id),
                "author_id": str(item.author_id),
                "timestamp": datetime.fromtimestamp(time.time(), tz=_ET).isoformat(),
            }],
        )
        logger.info("Learned reviewed Q&A for message %s (%s)", item.message_id, source)
    except Exception as exc:
        logger.warning("Failed to learn reviewed Q&A for message %s: %s", item.message_id, exc)


async def _broadcast(item_id: str, action: str) -> None:
    try:
        from bot.api.ws import ws_manager
        await ws_manager.broadcast({"type": "review_resolved", "item_id": item_id, "action": action})
    except Exception as exc:
        logger.debug("Review broadcast failed: %s", exc)


# ── Actions ──────────────────────────────────────────────────────────────────


async def approve(bot, item_id: str, source: str = "owner_review") -> ReviewItem | None:
    """Post the draft as-is. Returns None if the item is gone or already handled."""
    item = review_queue.approve(item_id)
    if item is None:
        return None
    if not await post_reply(bot, item.channel_id, item.message_id, item.final_answer):
        review_queue.reopen(item_id)
        raise RuntimeError("could not post the answer to Discord")
    await learn_qa(item, item.final_answer, source)
    await _broadcast(item_id, "approved")
    return item


async def edit(bot, item_id: str, answer: str, source: str = "owner_review") -> ReviewItem | None:
    """Post an owner-edited answer; the original draft becomes a negative sample."""
    answer = (answer or "").strip()
    if not answer:
        raise ValueError("answer is empty")
    item = review_queue.edit(item_id, answer)
    if item is None:
        return None
    if not await post_reply(bot, item.channel_id, item.message_id, answer):
        review_queue.reopen(item_id)
        raise RuntimeError("could not post the answer to Discord")
    await learn_qa(item, answer, source)
    from bot.review import _store_negative_sample
    _store_negative_sample(item.question, item.draft_answer)
    try:
        from bot.feedback_learning import record_gap_question
        record_gap_question(item.question, source="owner_edited_reply")
    except Exception:
        pass
    await _broadcast(item_id, "edited")
    return item


async def reject(item_id: str) -> ReviewItem | None:
    """Discard the draft without replying; store it as a negative sample."""
    item = review_queue.reject(item_id)
    if item is None:
        return None
    from bot.review import _store_negative_sample
    _store_negative_sample(item.question, item.draft_answer)
    await _broadcast(item_id, "rejected")
    return item


# ── Fallback for unreviewed questions ────────────────────────────────────────


def fallback_kind(item: ReviewItem, min_confidence: int = REVIEW_FALLBACK_MIN_CONFIDENCE) -> str:
    """Decide what to post for an unreviewed item: ``auto_posted`` or ``holding``.

    The draft is only posted when it is reasonably confident and nothing marks
    it as risky: signal questions, signal-like answers and guardrail hits get a
    holding reply instead.
    """
    reason = (item.reason or "").lower()
    if not (item.draft_answer or "").strip():
        return "holding"
    if is_signal_query(item.question) or is_signal_query(item.draft_answer):
        return "holding"
    if "signal" in reason or "guardrail" in reason:
        return "holding"
    if item.confidence < min_confidence:
        return "holding"
    return "auto_posted"


async def run_fallbacks(bot, now: float | None = None) -> int:
    """Post fallbacks for pending reviews older than REVIEW_FALLBACK_MINUTES."""
    if not REVIEW_FALLBACK_ENABLED:
        return 0
    done = 0
    for item in review_queue.due_for_fallback(REVIEW_FALLBACK_MINUTES * 60, now):
        kind = fallback_kind(item)
        if kind == "auto_posted":
            text = f"{REVIEW_FALLBACK_AI_LABEL}\n{item.draft_answer}"
        else:
            text = REVIEW_FALLBACK_HOLDING_TEXT
        # Claim first so a concurrent owner action cannot double-post.
        if review_queue.mark_fallback(item.id, kind, final_answer=text) is None:
            continue
        if not await post_reply(bot, item.channel_id, item.message_id, text):
            review_queue.undo_fallback(item.id)  # retry on the next tick
            continue
        done += 1
        logger.info("Review fallback (%s) posted for item %s", kind, item.id)
        try:
            from bot.feedback_learning import record_gap_question
            record_gap_question(item.question, source="review_fallback")
        except Exception:
            pass
        if kind == "auto_posted":
            await _broadcast(item.id, "auto_posted")
    return done


# ── Persistent DM buttons ────────────────────────────────────────────────────

_BUTTON_STYLE = {
    "approve": ("通过", discord.ButtonStyle.green, "✅"),
    "edit": ("修改", discord.ButtonStyle.blurple, "✏️"),
    "reject": ("拒绝", discord.ButtonStyle.red, "❌"),
}

_HANDLED_TEXT = {
    "approved": "已通过并发布",
    "edited": "已修改并发布",
    "rejected": "已拒绝",
    "expired": "已过期",
    "auto_posted": "超时未审核，已由 AI 自动回复",
}


def _handled_message(item: ReviewItem | None) -> str:
    if item is None:
        return "这条审核已不存在。"
    return f"这条已经处理过了：{_HANDLED_TEXT.get(item.status, item.status)}。"


class ReviewEditModal(discord.ui.Modal, title="修改回答"):
    answer = discord.ui.TextInput(
        label="回答", style=discord.TextStyle.paragraph, required=True, max_length=MODAL_TEXT_MAX,
    )

    def __init__(self, item: ReviewItem):
        super().__init__()
        self.item_id = item.id
        self.answer.default = (item.draft_answer or "")[:MODAL_TEXT_MAX]

    async def on_submit(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer()
        try:
            item = await edit(interaction.client, self.item_id, self.answer.value)
        except Exception as exc:
            logger.error("Edit review %s failed: %s", self.item_id, exc)
            await interaction.followup.send(f"发布失败：{exc}", ephemeral=True)
            return
        if item is None:
            await interaction.followup.send(
                _handled_message(review_queue.get(self.item_id)), ephemeral=True,
            )
            return
        await _mark_dm_done(interaction, "✏️ **已修改并发布。**")


async def _mark_dm_done(interaction: discord.Interaction, text: str) -> None:
    """Replace the review DM's buttons with a status line, if this was a button DM."""
    try:
        await interaction.edit_original_response(content=text, view=None)
    except Exception as exc:
        logger.debug("Could not update review DM: %s", exc)


class ReviewButton(
    discord.ui.DynamicItem[discord.ui.Button],
    template=r"review:(?P<action>approve|edit|reject):(?P<item_id>[0-9a-f]{8})",
):
    """Approve / Edit / Reject button that keeps working after restarts."""

    def __init__(self, action: str, item_id: str):
        label, style, emoji = _BUTTON_STYLE[action]
        super().__init__(
            discord.ui.Button(
                label=label, style=style, emoji=emoji, custom_id=f"review:{action}:{item_id}",
            )
        )
        self.action = action
        self.item_id = item_id

    @classmethod
    async def from_custom_id(cls, interaction, item, match) -> "ReviewButton":
        return cls(match["action"], match["item_id"])

    async def callback(self, interaction: discord.Interaction) -> None:
        if interaction.user.id != OWNER_USER_ID:
            await interaction.response.send_message("只有频道主可以审核。", ephemeral=True)
            return
        item = review_queue.get(self.item_id)
        if item is None or item.status != "pending":
            await interaction.response.send_message(_handled_message(item), ephemeral=True)
            return

        if self.action == "edit":
            await interaction.response.send_modal(ReviewEditModal(item))
            return

        await interaction.response.defer()
        try:
            if self.action == "approve":
                result = await approve(interaction.client, self.item_id)
                done_text = "✅ **已通过并发布。**"
            else:
                result = await reject(self.item_id)
                done_text = "❌ **已拒绝，不回复。**"
        except Exception as exc:
            logger.error("Review %s on %s failed: %s", self.action, self.item_id, exc)
            await interaction.followup.send(f"操作失败：{exc}", ephemeral=True)
            return
        if result is None:
            await interaction.followup.send(
                _handled_message(review_queue.get(self.item_id)), ephemeral=True,
            )
            return
        await _mark_dm_done(interaction, done_text)


def build_review_view(item_id: str) -> discord.ui.View:
    """A view with the three persistent review buttons for one item."""
    view = discord.ui.View(timeout=None)
    for action in ("approve", "edit", "reject"):
        view.add_item(ReviewButton(action, item_id))
    return view


# ── Daily batch digest ───────────────────────────────────────────────────────


def _load_digest_day() -> str:
    try:
        with open(_DIGEST_STATE_FILE, "r", encoding="utf-8") as f:
            return json.load(f).get("last_day", "")
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return ""


def digest_due(now: datetime) -> bool:
    """True once per ET day, at or after REVIEW_DIGEST_HOUR_ET."""
    if not REVIEW_DIGEST_ENABLED:
        return False
    local = now.astimezone(_ET)
    return local.hour >= REVIEW_DIGEST_HOUR_ET and _load_digest_day() != local.date().isoformat()


def build_digest_messages(items: list[ReviewItem]) -> list[tuple[str, discord.ui.View]]:
    """Group pending items into DM messages of up to five, each with a button row."""
    messages: list[tuple[str, discord.ui.View]] = []
    items = items[:_DIGEST_MAX_ITEMS]
    for start in range(0, len(items), 5):
        chunk = items[start:start + 5]
        lines: list[str] = []
        view = discord.ui.View(timeout=None)
        for n, item in enumerate(chunk, start + 1):
            note = "（已回复“已转给频道主”）" if item.fallback == "holding" else ""
            question = (item.question or "(图片)").replace("\n", " ")[:150]
            draft = (item.draft_answer or "").replace("\n", " ")[:200]
            link = f" [原消息](<{item.jump_url}>)" if item.jump_url else ""
            lines.append(
                f"**{n}.** #{item.channel_name} · {item.author_name}{note}{link}\n"
                f"问：{question}\n草稿（{item.confidence}/10）：{draft}"
            )
            for action in ("approve", "edit", "reject"):
                button = ReviewButton(action, item.id)
                button.item.label = f"{n} {button.item.label}"
                button.item.row = n - start - 1
                view.add_item(button)
        messages.append(("\n\n".join(lines), view))
    return messages


async def send_review_digest(bot, now: datetime) -> int:
    """DM the owner today's still-open reviews with buttons. Returns items sent."""
    if not digest_due(now):
        return 0
    atomic_json_write(_DIGEST_STATE_FILE, {"last_day": now.astimezone(_ET).date().isoformat()})
    pending = sorted(review_queue.get_pending(), key=lambda i: i.created_at)
    if not pending:
        return 0
    try:
        owner = await bot.fetch_user(OWNER_USER_ID)
        header = f"📋 **今日待审核：{len(pending)} 条**"
        if len(pending) > _DIGEST_MAX_ITEMS:
            header += f"（先列最早的 {_DIGEST_MAX_ITEMS} 条）"
        await owner.send(header)
        for text, view in build_digest_messages(pending):
            await owner.send(text[:DISCORD_MAX_LENGTH], view=view)
    except Exception as exc:
        logger.warning("Failed to send review digest: %s", exc)
        return 0
    return min(len(pending), _DIGEST_MAX_ITEMS)
