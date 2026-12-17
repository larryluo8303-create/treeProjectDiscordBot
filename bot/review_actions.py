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
    CONFIDENCE_THRESHOLD,
    EMBEDDING_MODEL,
    OWNER_USER_ID,
    REVIEW_DIGEST_ENABLED,
    REVIEW_DIGEST_HOUR_ET,
    REVIEW_FALLBACK_AI_LABEL,
    REVIEW_FALLBACK_ENABLED,
    REVIEW_FALLBACK_HOLDING_TEXT,
    REVIEW_FALLBACK_MAX_AGE_HOURS,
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
    """Reply to the original question; fall back to a plain channel message.

    Returns False (never raises) when the answer could not be posted.
    """
    if bot is None:
        logger.warning("Cannot post review answer — bot reference not set")
        return False
    try:
        channel = await resolve_channel(bot, channel_id)
    except Exception as exc:
        logger.error("Could not resolve channel %s: %s", channel_id, exc)
        return False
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
                # The member's question, not an owner post: kept out of
                # "message_id" so citations never link it as a source.
                "question_message_id": str(item.message_id),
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


async def _post_or_reopen(bot, item: ReviewItem, text: str) -> None:
    """Post *text*; if that fails in any way, put the item back to pending."""
    try:
        ok = await post_reply(bot, item.channel_id, item.message_id, text)
    except Exception as exc:
        logger.error("Posting review answer for %s raised: %s", item.id, exc)
        ok = False
    if not ok:
        review_queue.reopen(item.id)
        raise RuntimeError("could not post the answer to Discord")


async def approve(bot, item_id: str, source: str = "owner_review") -> ReviewItem | None:
    """Post the draft as-is. Returns None if the item is gone or already handled."""
    item = review_queue.approve(item_id)
    if item is None:
        return None
    await _post_or_reopen(bot, item, item.final_answer)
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
    await _post_or_reopen(bot, item, answer)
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
    holding reply instead, as do items without a recorded routing reason.

    Defense in depth: items forwarded because of a context problem (reason
    mentions ``context`` or ``distance``, e.g. "no relevant context found")
    always get a holding reply, whatever the configured fallback threshold.

    The confidence floor is enforced here: ``min_confidence`` is clamped to at
    least ``CONFIDENCE_THRESHOLD`` inside the body, so no caller or default can
    auto-post a draft that fell below the direct auto-reply bar.
    """
    effective_min = max(min_confidence, CONFIDENCE_THRESHOLD)
    reason = (item.reason or "").lower()
    if not reason:
        # Queued before reasons were recorded: we cannot tell why it was
        # forwarded, so never post its draft.
        return "holding"
    if "context" in reason or "distance" in reason:
        return "holding"
    if not (item.draft_answer or "").strip():
        return "holding"
    from bot.guardrails import detect_high_risk_signals
    if detect_high_risk_signals(item.question, item.draft_answer):
        return "holding"
    if is_signal_query(item.question) or is_signal_query(item.draft_answer):
        return "holding"
    if "signal" in reason or "guardrail" in reason:
        return "holding"
    if item.confidence < effective_min:
        return "holding"
    return "auto_posted"


# A plain owner message (no reply reference, no @asker) counts as the answer when
# it lands within this window of the review item and no other member spoke in between.
OWNER_PLAIN_REPLY_WINDOW_SECONDS = 15 * 60


def is_other_member(msg, item: ReviewItem) -> bool:
    """True for a human who is neither the owner nor the asker."""
    return (
        not msg.author.bot
        and msg.author.id != OWNER_USER_ID
        and msg.author.id != item.author_id
    )


def plain_owner_message_answers(item: ReviewItem, owner_msg, earlier_msgs) -> bool:
    """Shared rule: does a plain owner message (no reply reference, no @asker)
    count as the answer to ``item``?

    Only if it is within OWNER_PLAIN_REPLY_WINDOW_SECONDS of the item, it does not
    @mention anyone other than the asker, and no other member (not owner/bot/asker)
    spoke in ``earlier_msgs`` (messages between the question and the owner message).
    A message that replies to some *other* message is not an answer to this item
    (a reference to the item itself is handled by the caller's own check).
    """
    ref = getattr(owner_msg, "reference", None)
    if ref is not None and getattr(ref, "message_id", None) != item.message_id:
        return False
    return _plain_window_ok(item, owner_msg, earlier_msgs)


def _plain_window_ok(item: ReviewItem, owner_msg, earlier_msgs) -> bool:
    """Window / mention / intermediate-member checks, ignoring any reference."""
    if owner_msg.created_at.timestamp() - item.created_at > OWNER_PLAIN_REPLY_WINDOW_SECONDS:
        return False
    # Mentioning the asker or the owner themself is fine (a Discord self-reply can
    # put the owner in mentions); mentioning anyone else is not an answer.
    allowed = {item.author_id, OWNER_USER_ID}
    if any(getattr(u, "id", None) not in allowed for u in owner_msg.mentions):
        return False
    return not any(is_other_member(m, item) for m in earlier_msgs)


async def owner_self_reference_answers(channel, item: ReviewItem, owner_msg, earlier_msgs) -> bool:
    """Does an owner reply that quotes the owner's *own older message* answer ``item``?

    Only when the referenced message is fetched and confirmed to be authored by the
    owner (``MessageReference.resolved`` is not trusted), the item is the sole pending
    one in the channel within the window, and the usual window / mention /
    no-other-member rules hold. A failed or deleted fetch means "no" (stay pending).
    """
    ref = getattr(owner_msg, "reference", None)
    ref_id = getattr(ref, "message_id", None)
    if not ref_id or ref_id == item.message_id:
        return False
    try:
        # Cheap in-memory check first; only then spend an API call.
        if review_queue.sole_pending_in_window(
                item.channel_id, owner_msg.created_at.timestamp(),
                OWNER_PLAIN_REPLY_WINDOW_SECONDS) is not item:
            return False
        ref_msg = await channel.fetch_message(ref_id)
        if ref_msg.author.bot or ref_msg.author.id != OWNER_USER_ID:
            return False
    except Exception as exc:
        logger.debug("Self-reference check for %s failed: %s", item.id, exc)
        return False
    return _plain_window_ok(item, owner_msg, earlier_msgs)


async def owner_already_replied(bot, item: ReviewItem) -> bool:
    """True if the owner answered in the channel after the question.

    Counts (a) a reply to the question or a message that @mentions the asker, at
    any time; or (b) a plain owner message per ``plain_owner_message_answers``.
    """
    try:
        channel = await resolve_channel(bot, item.channel_id)
        if channel is None:
            return False
        earlier: list = []
        async for msg in channel.history(
            after=discord.Object(id=item.message_id), limit=100, oldest_first=True,
        ):
            if msg.author.bot or msg.author.id != OWNER_USER_ID:
                earlier.append(msg)
                continue
            ref = msg.reference
            if ref is not None and ref.message_id == item.message_id:
                return True
            if any(getattr(u, "id", None) == item.author_id for u in msg.mentions):
                return True
            if plain_owner_message_answers(item, msg, earlier):
                return True
            if await owner_self_reference_answers(channel, item, msg, earlier):
                return True
            earlier.append(msg)
    except Exception as exc:
        logger.debug("Owner-reply check for %s failed: %s", item.id, exc)
    return False


async def run_fallbacks(bot, now: float | None = None) -> int:
    """Post fallbacks for pending reviews older than REVIEW_FALLBACK_MINUTES."""
    if not REVIEW_FALLBACK_ENABLED:
        return 0
    now = now if now is not None else time.time()
    done = 0
    for item in review_queue.due_for_fallback(REVIEW_FALLBACK_MINUTES * 60, now):
        if now - item.created_at > REVIEW_FALLBACK_MAX_AGE_HOURS * 3600:
            continue  # too late to be useful; leave it for the digest / expiry
        if await owner_already_replied(bot, item):
            review_queue.resolve_by_message_id(item.message_id, "owner_answered")
            logger.info("Review item %s: owner already replied in channel", item.id)
            continue
        kind = fallback_kind(item)
        if kind == "auto_posted":
            text = f"{REVIEW_FALLBACK_AI_LABEL}\n{item.draft_answer}"
        else:
            text = REVIEW_FALLBACK_HOLDING_TEXT
        # Claim first so a concurrent owner action cannot double-post.
        if review_queue.mark_fallback(item.id, kind, final_answer=text) is None:
            continue
        try:
            ok = await post_reply(bot, item.channel_id, item.message_id, text)
        except Exception as exc:
            logger.error("Fallback post for %s raised: %s", item.id, exc)
            ok = False
        if not ok:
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
    "owner_answered": "你已经在频道里回复过了",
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
        await _mark_dm_done(interaction, "✏️ **已修改并发布。**", self.item_id)


def _other_item_buttons(message, item_id: str) -> list[tuple[str, str, str, int]]:
    """Review buttons on *message* that belong to other items: (action, id, label, row)."""
    found: list[tuple[str, str, str, int]] = []
    for row, action_row in enumerate(getattr(message, "components", None) or []):
        for comp in getattr(action_row, "children", []) or []:
            custom_id = getattr(comp, "custom_id", None) or ""
            m = ReviewButton.__discord_ui_compiled_template__.fullmatch(custom_id)
            if m and m["item_id"] != item_id:
                found.append((m["action"], m["item_id"], comp.label or "", row))
    return found


def _item_number(message, item_id: str) -> str:
    """The "N" prefix of this item's buttons in a digest message, if any."""
    for action_row in getattr(message, "components", None) or []:
        for comp in getattr(action_row, "children", []) or []:
            if (getattr(comp, "custom_id", "") or "").endswith(f":{item_id}"):
                head = (comp.label or "").split(" ", 1)[0]
                return head if head.isdigit() else ""
    return ""


async def _mark_dm_done(interaction: discord.Interaction, text: str, item_id: str) -> None:
    """Update the review DM after an action.

    A single-item review DM is replaced by the status line. In a digest
    message only this item's buttons are removed and a status line is added,
    so the other items stay reviewable.
    """
    message = getattr(interaction, "message", None)
    others = _other_item_buttons(message, item_id) if message is not None else []
    try:
        if not others:
            await interaction.edit_original_response(content=text, view=None)
            return
        view = discord.ui.View(timeout=None)
        for action, other_id, label, row in others:
            button = ReviewButton(action, other_id)
            button.item.label = label
            button.item.row = row
            view.add_item(button)
        number = _item_number(message, item_id)
        status = f"\n{number}. {text}" if number else f"\n{text}"
        content = (message.content or "")[: DISCORD_MAX_LENGTH - len(status)] + status
        await interaction.edit_original_response(content=content, view=view)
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
        await _mark_dm_done(interaction, done_text, self.item_id)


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


_DIGEST_MESSAGE_BUDGET = 1900  # leave room under Discord's 2000 for status lines


def _digest_entry(n: int, item: ReviewItem) -> str:
    note = "（已回复“已转给频道主”）" if item.fallback == "holding" else ""
    question = (item.question or "(图片)").replace("\n", " ")[:120]
    draft = (item.draft_answer or "").replace("\n", " ")[:160]
    link = f" [原消息](<{item.jump_url}>)" if item.jump_url else ""
    return (
        f"**{n}.** #{item.channel_name} · {item.author_name[:32]}{note}{link}\n"
        f"问：{question}\n草稿（{item.confidence}/10）：{draft}"
    )


def build_digest_messages(items: list[ReviewItem]) -> list[tuple[str, discord.ui.View]]:
    """Pack pending items into DM messages: at most five (one button row each)
    and at most ~1900 characters per message, so no item is cut off."""
    messages: list[tuple[str, discord.ui.View]] = []
    lines: list[str] = []
    view = discord.ui.View(timeout=None)

    def _flush() -> None:
        nonlocal lines, view
        if lines:
            messages.append(("\n\n".join(lines), view))
        lines, view = [], discord.ui.View(timeout=None)

    for n, item in enumerate(items[:_DIGEST_MAX_ITEMS], 1):
        entry = _digest_entry(n, item)[:_DIGEST_MESSAGE_BUDGET]
        size = sum(len(x) + 2 for x in lines) + len(entry)
        if len(lines) == 5 or (lines and size > _DIGEST_MESSAGE_BUDGET):
            _flush()
        row = len(lines)
        lines.append(entry)
        for action in ("approve", "edit", "reject"):
            button = ReviewButton(action, item.id)
            button.item.label = f"{n} {button.item.label}"
            button.item.row = row
            view.add_item(button)
    _flush()
    return messages


async def send_review_digest(bot, now: datetime) -> int:
    """DM the owner today's still-open reviews with buttons. Returns items sent."""
    if not digest_due(now):
        return 0
    today = now.astimezone(_ET).date().isoformat()
    pending = sorted(review_queue.get_pending(), key=lambda i: i.created_at)
    if not pending:
        # Nothing to send: mark the day so the scheduler stops re-checking.
        atomic_json_write(_DIGEST_STATE_FILE, {"last_day": today})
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
        # No marker written: the scheduler retries on its next tick today.
        return 0
    atomic_json_write(_DIGEST_STATE_FILE, {"last_day": today})
    return min(len(pending), _DIGEST_MAX_ITEMS)
