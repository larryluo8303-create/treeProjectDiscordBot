"""DM mirror: pure logic for forwarding member<->bot DM conversations to the owner.

Kept free of Discord objects where reasonable so it is unit-testable. The listener
wires it (``MessageListener.on_message``) and ``/dm_history`` renders with it.
"""

from __future__ import annotations

import json
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from datetime import datetime, timezone
from typing import Callable, Iterable, Sequence
from zoneinfo import ZoneInfo

from bot.utils import atomic_json_write, data_path

logger = logging.getLogger(__name__)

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


PAID_MARK = "🌲会员"
QUERIED_MARK = "🕘查过"
ID_LIST_MAX = 50  # persisted list size (both lists)
DM_RECENT_FILE = data_path("data/dm_recent.json")  # members who DMed the bot
DM_QUERIED_FILE = data_path("data/dm_history_queried.json")  # members the owner looked up


def member_choice_label(member, paid: bool = False, queried: bool = False) -> str:
    """'显示名 (@username) 🕘查过 🌲会员' within Discord's 100-char Choice limit.

    Markers are only added when applicable. When too long, the name part is
    truncated first so the markers survive intact.
    """
    suffix = "".join(f" {m}" for m, on in ((QUERIED_MARK, queried), (PAID_MARK, paid)) if on)
    label = f"{_display(member)} (@{getattr(member, 'name', '')})"
    room = CHOICE_NAME_MAX - len(suffix)
    if len(label) > room:
        label = label[: room - 1] + "…"
    return label + suffix


def _unique_members(guilds: Iterable) -> list:
    seen: set[int] = set()
    out = []
    for g in guilds:
        for m in getattr(g, "members", None) or ():
            if m.id not in seen:
                seen.add(m.id)
                out.append(m)
    return out


# ── persisted id lists (ids + timestamps only, no message content) ──


def _load_ids(path: str) -> list[int]:
    """Ids most recent first. Missing/corrupt file or bad entries degrade to []/skipped."""
    try:
        with open(path, encoding="utf-8") as f:
            raw = json.load(f)
        out: list[int] = []
        for e in raw:
            try:
                uid = int(e["id"])
            except Exception:
                continue
            if uid not in out:
                out.append(uid)
        return out[:ID_LIST_MAX]
    except Exception:
        return []


def _record_id(path: str, user_id: int, now: float | None) -> None:
    """Move user_id to the front (cap 50), persisting atomically. Never raises."""
    try:
        try:
            with open(path, encoding="utf-8") as f:
                entries = [e for e in json.load(f) if isinstance(e, dict) and "id" in e]
        except Exception:
            entries = []
        entries = [e for e in entries if str(e["id"]) != str(user_id)]
        entries.insert(0, {"id": int(user_id), "ts": time.time() if now is None else now})
        atomic_json_write(path, entries[:ID_LIST_MAX])
    except Exception as e:  # persistence is best-effort
        logger.warning("id list write failed (%s): %s", path, e)


def load_recent_dm() -> list[int]:
    """Members who recently DMed the bot, most recent first. Never raises."""
    return _load_ids(DM_RECENT_FILE)


def record_recent_dm(user_id: int, now: float | None = None) -> None:
    _record_id(DM_RECENT_FILE, user_id, now)


def load_queried() -> list[int]:
    """Members the owner has looked up with /dm_history, most recent first. Never raises."""
    return _load_ids(DM_QUERIED_FILE)


def record_queried(user_id: int, now: float | None = None) -> None:
    _record_id(DM_QUERIED_FILE, user_id, now)


def search_members(
    guilds: Iterable,
    current: str,
    limit: int = AUTOCOMPLETE_MAX,
    is_paid: Callable[[object], bool] | None = None,
    recent_ids: Sequence[int] = (),
    queried_ids: Sequence[int] = (),
) -> list[tuple[str, str]]:
    """Cache-only search -> [(label, user_id_str)].

    Three groups: previously queried (0) > paid (1) > strangers (2); a queried paid
    member is group 0. With input (any length >= 1): group first, then match tier
    (name prefix, all-digit id prefix, substring); within a tier the queried group
    orders by most recent query, the others by display name then id.

    Empty input: queried (most recent first) -> recent DMers not queried (most
    recent first) -> paid members alphabetically, de-duplicated up to the limit.
    Bot accounts and ids missing from the cache are skipped.
    """
    paid_fn = is_paid or (lambda _m: False)
    cap = min(limit, AUTOCOMPLETE_MAX)
    q = (current or "").strip().lstrip("@").casefold()
    members = [m for m in _unique_members(guilds) if getattr(m, "bot", False) is not True]
    qpos: dict[int, int] = {}
    for i, uid in enumerate(queried_ids):
        qpos.setdefault(uid, i)

    def label(m, paid=None):
        p = bool(paid_fn(m)) if paid is None else paid
        return (member_choice_label(m, p, m.id in qpos), str(m.id))

    if not q:
        by_id = {m.id: m for m in members}
        out: list[tuple[str, str]] = []
        used: set[int] = set()
        for uid in [*queried_ids, *recent_ids]:
            if len(out) >= cap:
                break
            m = by_id.get(uid)
            if m is None or uid in used:
                continue
            used.add(uid)
            out.append(label(m))
        paid = sorted(
            (m for m in members if m.id not in used and paid_fn(m)),
            key=lambda m: (_display(m).casefold(), m.id),
        )
        for m in paid[: max(0, cap - len(out))]:
            out.append(label(m, True))
        return out
    ranked = []
    numeric = q.isdigit()
    for m in members:
        names = _search_names(m)
        if any(n.startswith(q) for n in names):
            rank = 0
        elif numeric and str(m.id).startswith(q):
            rank = 1
        elif any(q in n for n in names) or (numeric and q in str(m.id)):
            rank = 2
        else:
            continue
        paid = bool(paid_fn(m))
        if m.id in qpos:
            key = (0, rank, qpos[m.id], "", m.id)
        else:
            key = (1 if paid else 2, rank, 0, _display(m).casefold(), m.id)
        ranked.append((key, m, paid))
    ranked.sort(key=lambda t: t[0])
    return [label(m, paid) for _, m, paid in ranked[:cap]]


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
