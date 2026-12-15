"""DM mirror: pure logic for forwarding member<->bot DM conversations to the owner.

Kept free of Discord objects where reasonable so it is unit-testable. The listener
wires it (``MessageListener.on_message``) and ``/dm_history`` renders with it.
"""

from __future__ import annotations

import re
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


# ── /dm_history member lookup (autocomplete + manual input) ──────────────

_MENTION_RE = re.compile(r"<@!?(\d+)>")
AUTOCOMPLETE_MAX = 25  # Discord limit
CHOICE_NAME_MAX = 100  # Discord limit for Choice.name


def _display(member) -> str:
    return str(getattr(member, "display_name", None) or getattr(member, "name", "") or member.id)


def _search_names(member) -> list[str]:
    names = [
        getattr(member, "display_name", None),
        getattr(member, "nick", None),
        getattr(member, "global_name", None),
        getattr(member, "name", None),
    ]
    return [n.casefold() for n in names if isinstance(n, str) and n]


def member_choice_label(member) -> str:
    """'显示名 (@username)', truncated to Discord's 100-char Choice name limit."""
    label = f"{_display(member)} (@{getattr(member, 'name', '')})"
    return label if len(label) <= CHOICE_NAME_MAX else label[: CHOICE_NAME_MAX - 1] + "…"


def _unique_members(guilds: Iterable) -> list:
    seen: set[int] = set()
    out = []
    for g in guilds:
        for m in getattr(g, "members", None) or ():
            if m.id not in seen:
                seen.add(m.id)
                out.append(m)
    return out


def search_members(guilds: Iterable, current: str, limit: int = AUTOCOMPLETE_MAX) -> list[tuple[str, str]]:
    """Cache-only fuzzy search -> [(label, user_id_str)].

    Case-insensitive; name-prefix matches rank first, then (for all-digit input)
    user-id prefix matches, then substring matches. Bot accounts are excluded.
    Empty input returns [] (no arbitrary slice of the member list is exposed).
    """
    q = (current or "").strip().lstrip("@").casefold()
    if not q:
        return []
    ranked = []
    numeric = q.isdigit()
    for m in _unique_members(guilds):
        if getattr(m, "bot", False) is True:
            continue
        names = _search_names(m)
        if any(n.startswith(q) for n in names):
            rank = 0
        elif numeric and str(m.id).startswith(q):
            rank = 1
        elif any(q in n for n in names):
            rank = 2
        else:
            continue
        ranked.append((rank, _display(m).casefold(), m))
    ranked.sort(key=lambda t: (t[0], t[1], t[2].id))
    return [(member_choice_label(m), str(m.id)) for _, _, m in ranked[: min(limit, AUTOCOMPLETE_MAX)]]


async def resolve_member(bot, text: str):
    """Resolve /dm_history's ``user`` string to a user object, or None.

    Order: numeric id (cache, bot.get_user, fetch_user) -> exact @username ->
    unique exact display name. Ambiguous display names resolve to None.
    """
    raw = (text or "").strip()
    mention = _MENTION_RE.fullmatch(raw)
    if mention:
        raw = mention.group(1)
    if not raw:
        return None
    guilds = list(getattr(bot, "guilds", None) or ())
    members = _unique_members(guilds)
    if raw.isdigit():
        uid = int(raw)
        for m in members:
            if m.id == uid:
                return m
        user = bot.get_user(uid)
        if user is not None:
            return user
        try:
            return await bot.fetch_user(uid)
        except Exception:
            return None
    q = raw.lstrip("@").strip().casefold()
    if not q:
        return None
    by_username = [m for m in members if str(getattr(m, "name", "")).casefold() == q]
    if len(by_username) == 1:
        return by_username[0]
    if by_username:
        return None
    by_display = [
        m for m in members
        if q in {n.casefold() for n in (getattr(m, "display_name", None), getattr(m, "nick", None),
                                         getattr(m, "global_name", None)) if isinstance(n, str)}
    ]
    return by_display[0] if len(by_display) == 1 else None
