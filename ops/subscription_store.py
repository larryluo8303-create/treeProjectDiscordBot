"""个股订阅提醒 —— 订阅关系存储与配额逻辑。

纯函数模块，无 discord 依赖，可被：
- subscription_cog.py  （Discord 命令 !订阅 / !退订 / !我的订阅）
- subscription_check.py （每日 diff + DM 推送）
公用。

数据文件（默认 ~/workspace/bot-ops/data/）：
- subscriptions.json        {"user_id": ["NVDA", "SPY"]}        订阅关系
- subscription_cooldown.json {"user_id": <epoch>}              命令冷却（30s）
- subscription_sent.json    {"user_id": {"NVDA": <epoch>}}     已推送记录（24h 去重）
"""
from __future__ import annotations

import json
import os
import re
import time

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data")
SUBS_FILE = os.path.join(DATA_DIR, "subscriptions.json")
COOLDOWN_FILE = os.path.join(DATA_DIR, "subscription_cooldown.json")
SENT_FILE = os.path.join(DATA_DIR, "subscription_sent.json")

TICKER_RE = re.compile(r"^[A-Z0-9]{1,6}$")
MAX_SUBS_PER_USER = 20
COMMAND_COOLDOWN_S = 30
RESEND_INTERVAL_S = 24 * 3600


# ── ticker 校验 ────────────────────────────────────────────────────────────
def validate_ticker(raw: str | None) -> str | None:
    """合法返回大写 ticker；非法返回 None。"""
    if not raw:
        return None
    t = raw.strip().upper()
    return t if TICKER_RE.match(t) else None


# ── 原子 JSON 读写 ─────────────────────────────────────────────────────────
def _read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else default
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return default


def _atomic_write(path: str, data) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _norm_uid(user_id) -> str:
    return str(user_id)


# ── 订阅关系 ───────────────────────────────────────────────────────────────
def get_subscriptions(user_id) -> list[str]:
    subs = _read_json(SUBS_FILE, {})
    items = subs.get(_norm_uid(user_id), [])
    return [t for t in items if isinstance(t, str)]


def subscribe(user_id, raw_ticker: str, now: float | None = None) -> dict:
    """返回 {"ok": bool, "code": str, "message": str, "ticker": str|None}。"""
    now = time.time() if now is None else now
    ticker = validate_ticker(raw_ticker)
    if not ticker:
        return {
            "ok": False,
            "code": "invalid_ticker",
            "ticker": None,
            "message": f"❌ 标的代码无效：`{raw_ticker}`（1–6 位字母/数字，如 NVDA）。用法：!订阅 NVDA",
        }
    cd = cooldown_remaining(user_id, now=now)
    if cd > 0:
        return {
            "ok": False,
            "code": "cooldown",
            "ticker": ticker,
            "message": f"⏳ 操作太频繁，请 {int(cd)} 秒后再试。",
        }
    subs = _read_json(SUBS_FILE, {})
    uid = _norm_uid(user_id)
    mine = [t for t in subs.get(uid, []) if isinstance(t, str)]
    if ticker in mine:
        return {
            "ok": False,
            "code": "duplicate",
            "ticker": ticker,
            "message": f"你已经订阅了 {ticker}。用 `!我的订阅` 查看全部。",
        }
    if len(mine) >= MAX_SUBS_PER_USER:
        return {
            "ok": False,
            "code": "limit_reached",
            "ticker": ticker,
            "message": f"❌ 每人最多订阅 {MAX_SUBS_PER_USER} 只，先 `!退订 <代码>` 腾出名额。",
        }
    mine.append(ticker)
    subs[uid] = mine
    _atomic_write(SUBS_FILE, subs)
    _record_cooldown(uid, now)
    return {
        "ok": True,
        "code": "ok",
        "ticker": ticker,
        "message": (
            f"✅ 已订阅 {ticker}（当前 {len(mine)}/{MAX_SUBS_PER_USER}）。\n"
            f"AI 共振日报出现信号变化（新信号/方向反转）时我会私信你。\n"
            f"退订请回复 `!退订 {ticker}`。"
        ),
    }


def unsubscribe(user_id, raw_ticker: str, now: float | None = None) -> dict:
    now = time.time() if now is None else now
    ticker = validate_ticker(raw_ticker)
    if not ticker:
        return {
            "ok": False,
            "code": "invalid_ticker",
            "ticker": None,
            "message": f"❌ 标的代码无效：`{raw_ticker}`。用法：!退订 NVDA",
        }
    cd = cooldown_remaining(user_id, now=now)
    if cd > 0:
        return {
            "ok": False,
            "code": "cooldown",
            "ticker": ticker,
            "message": f"⏳ 操作太频繁，请 {int(cd)} 秒后再试。",
        }
    subs = _read_json(SUBS_FILE, {})
    uid = _norm_uid(user_id)
    mine = [t for t in subs.get(uid, []) if isinstance(t, str)]
    if ticker not in mine:
        return {
            "ok": False,
            "code": "not_found",
            "ticker": ticker,
            "message": f"你没有订阅 {ticker}。用 `!我的订阅` 查看全部。",
        }
    mine.remove(ticker)
    if mine:
        subs[uid] = mine
    else:
        subs.pop(uid, None)
    _atomic_write(SUBS_FILE, subs)
    _record_cooldown(uid, now)
    return {
        "ok": True,
        "code": "ok",
        "ticker": ticker,
        "message": f"✅ 已退订 {ticker}。之后不再收到该标的的信号提醒。",
    }


def subscribers_of(ticker: str) -> list[str]:
    """返回订阅了该标的的所有 user_id（字符串）。"""
    subs = _read_json(SUBS_FILE, {})
    return [uid for uid, items in subs.items()
            if isinstance(items, list) and ticker in items]


# ── 冷却（30s，同用户共享） ────────────────────────────────────────────────
def cooldown_remaining(user_id, now: float | None = None) -> float:
    now = time.time() if now is None else now
    cd = _read_json(COOLDOWN_FILE, {})
    last = cd.get(_norm_uid(user_id), 0)
    return max(0.0, COMMAND_COOLDOWN_S - (now - float(last or 0)))


def _record_cooldown(uid: str, now: float) -> None:
    cd = _read_json(COOLDOWN_FILE, {})
    cd[uid] = now
    _atomic_write(COOLDOWN_FILE, cd)


# ── 24h 去重 ───────────────────────────────────────────────────────────────
def should_send(user_id, ticker: str, now: float | None = None) -> bool:
    """24h 内是否已给该用户推过该标的。只判断，不记录。"""
    now = time.time() if now is None else now
    sent = _read_json(SENT_FILE, {})
    last = (sent.get(_norm_uid(user_id)) or {}).get(ticker, 0)
    return (now - float(last or 0)) >= RESEND_INTERVAL_S


def record_sent(user_id, ticker: str, now: float | None = None) -> None:
    """推送成功后调用，记录发送时间（用于 24h 去重）。"""
    now = time.time() if now is None else now
    sent = _read_json(SENT_FILE, {})
    uid = _norm_uid(user_id)
    per_user = sent.get(uid) or {}
    per_user[ticker] = now
    sent[uid] = per_user
    _atomic_write(SENT_FILE, sent)
