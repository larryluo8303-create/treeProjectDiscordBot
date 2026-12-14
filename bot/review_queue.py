"""In-memory review queue with JSON persistence.

Stores pending review items that can be accessed from the mobile/web app
as an alternative to (or alongside) the Discord DM review flow.
"""

import json
import logging
import os
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any

from bot.utils import atomic_json_write, data_path

logger = logging.getLogger(__name__)

REVIEW_QUEUE_FILE = data_path(os.getenv("REVIEW_QUEUE_FILE", "data/review_queue.json"))


@dataclass
class ReviewItem:
    id: str
    channel_id: int
    channel_name: str
    message_id: int
    author_name: str
    author_id: int
    question: str
    draft_answer: str
    confidence: int
    context_snippets: list[dict]
    created_at: float
    status: str = "pending"  # pending | approved | edited | rejected | expired | auto_posted
    final_answer: str = ""
    reviewed_at: float = 0.0
    jump_url: str = ""
    reason: str = ""  # why the question was routed to review
    # Fallback taken when the owner did not review in time: "" | "auto_posted" | "holding".
    # "holding" items stay pending so the owner can still answer later.
    fallback: str = ""
    fallback_at: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "ReviewItem":
        return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})


class ReviewQueue:
    """Thread-safe review queue with persistence."""

    def __init__(self) -> None:
        self._items: dict[str, ReviewItem] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(REVIEW_QUEUE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
            for item_dict in data:
                item = ReviewItem.from_dict(item_dict)
                self._items[item.id] = item
            logger.info("Loaded %d review queue items", len(self._items))
        except (FileNotFoundError, json.JSONDecodeError):
            pass

    def _save(self) -> None:
        try:
            items = [item.to_dict() for item in self._items.values()]
            atomic_json_write(REVIEW_QUEUE_FILE, items, ensure_ascii=False, indent=2)
        except OSError as exc:
            logger.warning("Failed to save review queue: %s", exc)

    def add(
        self,
        channel_id: int,
        channel_name: str,
        message_id: int,
        author_name: str,
        author_id: int,
        question: str,
        draft_answer: str,
        confidence: int,
        context_snippets: list[dict] | None = None,
        jump_url: str = "",
        reason: str = "",
    ) -> ReviewItem:
        """Add a new item to the review queue."""
        item = ReviewItem(
            id=str(uuid.uuid4())[:8],
            channel_id=channel_id,
            channel_name=channel_name,
            message_id=message_id,
            author_name=author_name,
            author_id=author_id,
            question=question[:2000],
            draft_answer=draft_answer[:4000],
            confidence=confidence,
            context_snippets=context_snippets[:3] if context_snippets else [],
            created_at=time.time(),
            jump_url=jump_url,
            reason=reason[:200],
        )
        self._items[item.id] = item
        self._save()
        logger.info("Review queue: added item %s (confidence=%d)", item.id, confidence)
        return item

    def get_pending(self) -> list[ReviewItem]:
        """Return all pending items, newest first."""
        return sorted(
            [i for i in self._items.values() if i.status == "pending"],
            key=lambda i: i.created_at,
            reverse=True,
        )

    def get_all(self, limit: int = 50) -> list[ReviewItem]:
        """Return all items (any status), newest first."""
        items = sorted(self._items.values(), key=lambda i: i.created_at, reverse=True)
        return items[:limit]

    def get(self, item_id: str) -> ReviewItem | None:
        return self._items.get(item_id)

    def approve(self, item_id: str) -> ReviewItem | None:
        item = self._items.get(item_id)
        if item and item.status == "pending":
            item.status = "approved"
            item.final_answer = item.draft_answer
            item.reviewed_at = time.time()
            self._save()
            return item
        return None

    def edit(self, item_id: str, edited_answer: str) -> ReviewItem | None:
        item = self._items.get(item_id)
        if item and item.status == "pending":
            item.status = "edited"
            item.final_answer = edited_answer
            item.reviewed_at = time.time()
            self._save()
            return item
        return None

    def reject(self, item_id: str) -> ReviewItem | None:
        item = self._items.get(item_id)
        if item and item.status == "pending":
            item.status = "rejected"
            item.reviewed_at = time.time()
            self._save()
            return item
        return None

    def reopen(self, item_id: str) -> ReviewItem | None:
        """Put an item back to pending (e.g. posting the approved answer failed)."""
        item = self._items.get(item_id)
        if item and item.status in ("approved", "edited"):
            item.status = "pending"
            item.final_answer = ""
            item.reviewed_at = 0.0
            self._save()
            return item
        return None

    def undo_fallback(self, item_id: str) -> ReviewItem | None:
        """Revert a fallback whose Discord post failed, so it is retried."""
        item = self._items.get(item_id)
        if not item or not item.fallback:
            return None
        if item.fallback == "auto_posted" and item.status == "auto_posted":
            item.status = "pending"
            item.final_answer = ""
            item.reviewed_at = 0.0
        item.fallback = ""
        item.fallback_at = 0.0
        self._save()
        return item

    def get_by_message_id(self, message_id: int) -> ReviewItem | None:
        """Return the newest item for a Discord message, any status."""
        matches = [i for i in self._items.values() if i.message_id == message_id]
        return max(matches, key=lambda i: i.created_at) if matches else None

    def due_for_fallback(self, min_age_seconds: float, now: float | None = None) -> list[ReviewItem]:
        """Pending items older than *min_age_seconds* that have had no fallback yet."""
        now = now if now is not None else time.time()
        return sorted(
            (
                i for i in self._items.values()
                if i.status == "pending"
                and not i.fallback
                and now - i.created_at >= min_age_seconds
            ),
            key=lambda i: i.created_at,
        )

    def mark_fallback(self, item_id: str, kind: str, final_answer: str = "") -> ReviewItem | None:
        """Record the fallback taken for a pending item.

        ``auto_posted`` resolves the item; ``holding`` keeps it pending.
        """
        item = self._items.get(item_id)
        if not item or item.status != "pending" or item.fallback:
            return None
        now = time.time()
        item.fallback = kind
        item.fallback_at = now
        if kind == "auto_posted":
            item.status = "auto_posted"
            item.final_answer = final_answer
            item.reviewed_at = now
        self._save()
        return item

    def resolve_by_message_id(
        self,
        message_id: int,
        status: str,
        final_answer: str = "",
    ) -> ReviewItem | None:
        """Mark the pending item for a Discord message as reviewed.

        Used to keep the app queue in sync when the owner acts on the
        Discord DM review buttons.
        """
        for item in self._items.values():
            if item.message_id == message_id and item.status == "pending":
                item.status = status
                item.final_answer = final_answer
                item.reviewed_at = time.time()
                self._save()
                return item
        return None

    def resolve_recent_pending_in_channel(
        self,
        channel_id: int,
        before_epoch: float,
        window_seconds: float,
        status: str = "owner_answered",
    ) -> ReviewItem | None:
        """Close the most recent pending item in a channel created within
        ``window_seconds`` before ``before_epoch``. Returns it, or None."""
        candidates = [
            i for i in self._items.values()
            if i.status == "pending"
            and i.channel_id == channel_id
            and before_epoch - window_seconds <= i.created_at <= before_epoch
        ]
        if not candidates:
            return None
        item = max(candidates, key=lambda i: i.created_at)
        item.status = status
        item.final_answer = ""
        item.reviewed_at = time.time()
        self._save()
        logger.info("Review queue: item %s closed as %s (owner plain reply in channel %s)",
                    item.id, status, channel_id)
        return item

    def expire_stale(self, max_age_seconds: float, now: float | None = None) -> int:
        """Mark pending items older than ``max_age_seconds`` as expired.

        Returns the number of items expired.
        """
        now = now if now is not None else time.time()
        n = 0
        for item in self._items.values():
            if item.status == "pending" and now - item.created_at > max_age_seconds:
                item.status = "expired"
                item.reviewed_at = now
                n += 1
        if n:
            self._save()
            logger.info("Expired %d stale review queue item(s)", n)
        return n

    @property
    def pending_count(self) -> int:
        return sum(1 for i in self._items.values() if i.status == "pending")


# Singleton
review_queue = ReviewQueue()
