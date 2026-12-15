"""DM mirror: pure logic for forwarding member<->bot DM conversations to the owner.

Kept free of Discord objects where reasonable so it is unit-testable. The listener
wires it (``MessageListener.on_message``) and ``/dm_history`` renders with it.
"""

from __future__ import annotations

import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Iterable
from zoneinfo import ZoneInfo

TORONTO = ZoneInfo("America/Toronto")

# A bot DM counts as a conversational reply only if the same DM channel had a
# forwarded member message within this window.
REPLY_WINDOW_SECONDS = 30 * 60
SEEN_MAX = 2000
LAST_MEMBER_MAX = 5000

# Whole-message opt-out words (shared meaning with the trial / renewal STOP list).
OPT_OUT_WORDS = frozenset({"stop", "退订", "取消", "unsubscribe", "td"})

MAX_FORWARD_CONTENT = 1500


def is_opt_out(content: str | None) -> bool:
    return (content or "").strip().casefold() in OPT_OUT_WORDS


def has_text_content(content: str | None) -> bool:
    """True if the text has at least one letter or digit (any script)."""
    return any(unicodedata.category(ch)[0] in ("L", "N") for ch in (content or ""))


def is_noise(content: str | None, has_attachments: bool = False) -> bool:
    """Messages not worth forwarding: opt-out words, or only emoji/punctuation."""
    if has_attachments:
        # Opt-out words are whole-message; an attachment makes it real content.
        return False
    if is_opt_out(content):
        return True
    return not has_text_content(content)


def to_toronto(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(TORONTO)


def format_ts(dt: datetime) -> str:
    return to_toronto(dt).strftime("%Y-%m-%d %H:%M:%S %Z")


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


# (title, description, [(field_name, field_value), ...])
EmbedParts = tuple[str | None, str | None, Iterable[tuple[str | None, str | None]]]


def embed_text(embeds: Iterable[EmbedParts]) -> str:
    """Flatten embeds to text: title, description, then 'name: value' per field."""
    lines: list[str] = []
    for title, desc, fields in embeds:
        if title and title.strip():
            lines.append(title.strip())
        if desc and desc.strip():
            lines.append(desc.strip())
        for name, value in fields or ():
            bits = [b.strip() for b in (name, value) if b and b.strip()]
            if bits:
                lines.append(": ".join(bits))
    return "\n".join(lines)


def format_mirror(
    *,
    direction: str,
    display_name: str,
    username: str,
    content: str | None,
    attachment_urls: Iterable[str],
    created_at: datetime,
    embeds: Iterable[EmbedParts] = (),
) -> str:
    """Build the owner-facing copy. direction is 'member' or 'bot'.

    If the text body is empty or has no letters/digits (e.g. an embed-only bot reply),
    the embed text is included instead so the owner does not get an empty copy.
    """
    if direction == "member":
        head = f"📩 私信 · {display_name} (@{username})"
    else:
        head = f"🤖 机器人回复 → {display_name} (@{username})"
    lines = [head, f"🕒 {format_ts(created_at)}"]
    body = (content or "").strip()
    if not has_text_content(body):
        extra = embed_text(embeds).strip()
        if extra:
            body = f"{body}\n{extra}".strip()
    if body:
        lines.append(_clip(body, MAX_FORWARD_CONTENT))
    urls = [u for u in attachment_urls if u]
    if urls:
        lines.append("📎 " + "\n📎 ".join(urls))
    return _clip("\n".join(lines), 1990)


class DMMirrorState:
    """In-memory per-process state: dedupe set + last member message per DM channel."""

    def __init__(self, window: int = REPLY_WINDOW_SECONDS):
        self.window = window
        self._seen: OrderedDict[int, None] = OrderedDict()
        self._last_member: OrderedDict[int, float] = OrderedDict()

    def seen_before(self, message_id: int) -> bool:
        """Record message_id; return True if it was already seen."""
        if message_id in self._seen:
            return True
        self._seen[message_id] = None
        while len(self._seen) > SEEN_MAX:
            self._seen.popitem(last=False)
        return False

    def note_member_message(self, channel_id: int, now: float | None = None) -> None:
        self._last_member[channel_id] = time.monotonic() if now is None else now
        self._last_member.move_to_end(channel_id)
        while len(self._last_member) > LAST_MEMBER_MAX:
            self._last_member.popitem(last=False)

    def in_reply_window(self, channel_id: int, now: float | None = None) -> bool:
        ts = self._last_member.get(channel_id)
        if ts is None:
            return False
        now = time.monotonic() if now is None else now
        return 0 <= now - ts <= self.window

    def decide(
        self,
        *,
        message_id: int,
        channel_id: int,
        author_id: int,
        author_is_bot: bool,
        bot_id: int,
        owner_id: int,
        recipient_id: int | None,
        content: str | None,
        has_attachments: bool,
        now: float | None = None,
    ) -> str | None:
        """Return 'member', 'bot' or None (do not forward)."""
        # Owner<->bot DMs are never mirrored (also excludes our own forwarded copies).
        if owner_id and (author_id == owner_id or recipient_id == owner_id):
            return None
        if self.seen_before(message_id):
            return None
        if author_is_bot:
            if author_id != bot_id:
                return None
            return "bot" if self.in_reply_window(channel_id, now) else None
        # Any member message opens the reply window, noise included; the noise
        # filter only suppresses forwarding of that message itself.
        self.note_member_message(channel_id, now)
        if is_noise(content, has_attachments):
            return None
        return "member"


# ── /dm_history rendering ────────────────────────────────────────────────

INLINE_LIMIT = 1800


def render_history_line(
    *,
    created_at: datetime,
    sender: str,
    content: str | None,
    embeds: Iterable[tuple[str | None, str | None]] = (),
    attachment_urls: Iterable[str] = (),
) -> str:
    parts = [f"[{format_ts(created_at)}] {sender}:"]
    if content and content.strip():
        parts.append(content.strip())
    for title, desc in embeds:
        bits = [b for b in (title, desc) if b]
        if bits:
            parts.append("[embed] " + " — ".join(bits))
    for url in attachment_urls:
        if url:
            parts.append(f"[附件] {url}")
    return "\n".join(parts)


def summarize_range(first: datetime, last: datetime, count: int) -> str:
    return f"共 {count} 条消息，{format_ts(first)} ~ {format_ts(last)}"
