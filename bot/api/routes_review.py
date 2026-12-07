"""Review queue API routes — list, approve, edit, reject pending messages."""

import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from bot.api.auth import get_current_user
from bot import review_actions
from bot.api.server import get_bot
from bot.review_queue import review_queue

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/review", tags=["review"])


class EditBody(BaseModel):
    answer: str


@router.get("/pending")
async def get_pending(_user: str = Depends(get_current_user)) -> dict:
    """Return all pending review items."""
    items = review_queue.get_pending()
    return {"count": len(items), "items": [i.to_dict() for i in items]}


@router.get("/all")
async def get_all(limit: int = 50, _user: str = Depends(get_current_user)) -> dict:
    """Return all review items (any status)."""
    items = review_queue.get_all(limit=limit)
    return {"count": len(items), "items": [i.to_dict() for i in items]}


@router.get("/{item_id}")
async def get_item(item_id: str, _user: str = Depends(get_current_user)) -> dict:
    """Return a single review item."""
    item = review_queue.get(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Review item not found")
    return item.to_dict()


@router.post("/{item_id}/approve")
async def approve_item(item_id: str, _user: str = Depends(get_current_user)) -> dict:
    """Approve a pending review item and post the answer to Discord."""
    try:
        item = await review_actions.approve(get_bot(), item_id, source="app_review")
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not item:
        raise HTTPException(status_code=404, detail="Item not found or already reviewed")
    return {"status": "approved", "item": item.to_dict()}


@router.post("/{item_id}/edit")
async def edit_item(item_id: str, body: EditBody, _user: str = Depends(get_current_user)) -> dict:
    """Edit and approve a pending review item with a custom answer."""
    if not body.answer.strip():
        raise HTTPException(status_code=400, detail="Answer cannot be empty")
    try:
        item = await review_actions.edit(get_bot(), item_id, body.answer, source="app_review")
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc))
    if not item:
        raise HTTPException(status_code=404, detail="Item not found or already reviewed")
    return {"status": "edited", "item": item.to_dict()}


@router.post("/{item_id}/reject")
async def reject_item(item_id: str, _user: str = Depends(get_current_user)) -> dict:
    """Reject a pending review item."""
    item = await review_actions.reject(item_id)
    if not item:
        raise HTTPException(status_code=404, detail="Item not found or already reviewed")
    return {"status": "rejected", "item": item.to_dict()}
