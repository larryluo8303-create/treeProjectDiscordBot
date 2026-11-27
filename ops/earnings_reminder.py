#!/usr/bin/env python3
"""Earnings / ex-dividend date reminder DM for the BigTree Discord bot (MVP).

数据源：api.nasdaq.com/api/calendar/{earnings,dividends}?date=YYYY-MM-DD
  - 无需 API key；每个请求返回该日期的全部公司行（date-keyed，非 ticker-keyed）。
  - 实测字段（2026-10-10）：
      earnings:  data.rows[] -> symbol, name, time(time-after-hours/before-hours),
                 fiscalQuarterEnding, epsForecast, noOfEsts
      dividends: data.calendar.rows[] -> symbol, companyName, dividend_Ex_Date
                 (MM/DD/YYYY), dividend_Rate, payment_Date
  - 需要 UA 头 + 适度限速（每请求间隔 ~1.5s），否则可能被限流。

运行方式（设计为 cron 每日调用）：
  python3 earnings_reminder.py --dry-run     # 试运行：只打印将要发的内容，不发 DM
  EARNINGS_REMINDER_ENABLED=1 python3 earnings_reminder.py   # 真实发送

cron 示例（每天 08:30 美东）：
  30 8 * * * TZ=America/Toronto EARNINGS_REMINDER_ENABLED=1 \
      /usr/bin/python3 /home/hatch/workspace/bot-ops/earnings_reminder.py \
      >> /home/hatch/workspace/bot-ops/logs/earnings_reminder.log 2>&1

提醒规则：
  - 财报：T-3 天、T 当天 -> DM
  - 除息日：T-3 天 -> DM
  - 订阅关系：data/subscriptions.json（功能1 产出）。文件缺失/格式异常时只记日志，
    不发任何 DM、不报错退出。

默认覆盖标的：与 ai_agents_daily.py 的 ETFS + STOCKS 保持一致（见 DEFAULT_TICKERS）。

开关：
  - EARNINGS_REMINDER_ENABLED=1（环境变量）开启真实发送；默认关闭。
  - --dry-run 时不读 token、不发 DM、不写 reminder_sent.json。

缓存：data/calendar_cache.json，TTL 7 天（日历是 date-keyed，一次拉取覆盖窗口内
所有日期，避免每天重复请求源站）。源站超时/失败时降级用缓存（即使过期），
完全无数据则记日志跳过发送。
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import time
from datetime import date, datetime, timedelta
from urllib.parse import urlencode

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None

# --------------------------------------------------------------------------
# 配置
# --------------------------------------------------------------------------

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
LOG_DIR = os.path.join(BASE_DIR, "logs")

NASDAQ_EARNINGS_URL = "https://api.nasdaq.com/api/calendar/earnings"
NASDAQ_DIVIDENDS_URL = "https://api.nasdaq.com/api/calendar/dividends"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"

LOOKAHEAD_DAYS = 7          # 拉取未来 N 天的窗口（提醒需要 T-3）
CACHE_TTL_SECONDS = 7 * 86400
REQUEST_GAP_SECONDS = 1.5
MAX_DM_PER_USER_PER_RUN = 3
SENT_RECORD_KEEP_DAYS = 60

# 与 ai_agents_daily.py 的 ETFS + STOCKS 一致（2026-10-10 快照）
DEFAULT_TICKERS = [
    "SPY", "QQQ", "DIA", "IWM", "TLT",
    "NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META",
    "TSLA", "AMD", "AVGO", "MU", "COIN", "MSTR",
]

ENV_FLAG = "EARNINGS_REMINDER_ENABLED"
ENV_FILE = os.path.expanduser("~/workspace/user/files/env.txt")
CALENDAR_CACHE_FILE = os.path.join(DATA_DIR, "calendar_cache.json")
SUBSCRIPTIONS_FILE = os.path.join(DATA_DIR, "subscriptions.json")
SENT_RECORD_FILE = os.path.join(DATA_DIR, "reminder_sent.json")

# --------------------------------------------------------------------------
# 日志
# --------------------------------------------------------------------------

os.makedirs(LOG_DIR, exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[
        logging.FileHandler(os.path.join(LOG_DIR, "earnings_reminder.log"), encoding="utf-8"),
        logging.StreamHandler(sys.stdout),
    ],
)
logger = logging.getLogger("earnings_reminder")


def _today_et() -> date:
    if ZoneInfo is not None:
        return datetime.now(ZoneInfo("America/Toronto")).date()
    logger.warning("zoneinfo unavailable, falling back to local date")
    return date.today()


# --------------------------------------------------------------------------
# 数据抓取
# --------------------------------------------------------------------------

def _fetch_nasdaq(kind: str, day: date):
    """Fetch one calendar day from Nasdaq. Returns list of raw row dicts."""
    import urllib.request

    url = (NASDAQ_EARNINGS_URL if kind == "earnings" else NASDAQ_DIVIDENDS_URL) \
        + "?" + urlencode({"date": day.strftime("%Y-%m-%d")})
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        payload = json.load(resp)
    data = payload.get("data") or {}
    if kind == "earnings":
        return data.get("rows") or []
    return (data.get("calendar") or {}).get("rows") or []


def _parse_mdy(s: str):
    """Parse 'MM/DD/YYYY' -> date; None on failure."""
    try:
        return datetime.strptime(s, "%m/%d/%Y").date()
    except (TypeError, ValueError):
        return None


def _normalize_events(kind: str, day: date, rows: list, universe: set) -> list:
    """Filter rows to universe; normalize to {'ticker','type','date',meta}."""
    events = []
    for r in rows:
        symbol = str(r.get("symbol") or "").upper()
        if symbol not in universe:
            continue
        if kind == "earnings":
            events.append({
                "ticker": symbol,
                "type": "earnings",
                "date": day.strftime("%Y-%m-%d"),  # date-keyed 端点：请求日即财报日
                "name": r.get("name") or symbol,
                "time": r.get("time") or "",
                "fiscal_quarter_ending": r.get("fiscalQuarterEnding") or "",
                "eps_forecast": (r.get("epsForecast") or "").replace("$", ""),
                "no_of_ests": r.get("noOfEsts") or "",
            })
        else:
            ex_date = _parse_mdy(r.get("dividend_Ex_Date"))
            if not ex_date:
                continue
            events.append({
                "ticker": symbol,
                "type": "exdiv",
                "date": ex_date.strftime("%Y-%m-%d"),
                "name": r.get("companyName") or symbol,
                "dividend_rate": r.get("dividend_Rate"),
            })
    return events


def _read_cache() -> dict:
    try:
        with open(CALENDAR_CACHE_FILE, "r", encoding="utf-8") as f:
            blob = json.load(f)
        return blob if isinstance(blob, dict) else {}
    except (OSError, ValueError):
        return {}


def _atomic_write(path: str, obj: dict):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def refresh_calendar(today: date, universe: set, force: bool = False) -> list:
    """Refresh cache if stale or window not covered; degrade gracefully.

    返回事件列表（新鲜缓存 / 陈旧缓存 / []）。
    """
    cached = _read_cache()
    fetched_at = cached.get("fetched_at", 0) or 0
    win_from = cached.get("window_from") or ""
    win_to = cached.get("window_to") or ""
    today_s = today.strftime("%Y-%m-%d")
    window_end = (today + timedelta(days=LOOKAHEAD_DAYS)).strftime("%Y-%m-%d")
    cached_events = cached.get("events") or []

    covers = bool(cached_events) and win_from <= today_s and win_to >= window_end
    fresh = covers and (time.time() - fetched_at) < CACHE_TTL_SECONDS
    if not force and fresh:
        logger.info("日历缓存命中（%d 事件，覆盖至 %s），跳过源站请求", len(cached_events), win_to)
        return cached_events

    events, ok = [], True
    for i in range(LOOKAHEAD_DAYS + 1):
        day = today + timedelta(days=i)
        try:
            rows = _fetch_nasdaq("earnings", day)
            events.extend(_normalize_events("earnings", day, rows, universe))
            time.sleep(REQUEST_GAP_SECONDS)
            rows = _fetch_nasdaq("dividends", day)
            events.extend(_normalize_events("dividends", day, rows, universe))
        except Exception as exc:  # noqa: BLE001 — 降级用缓存，不中断
            logger.warning("源站请求失败（%s）：%s，降级用缓存", day, exc)
            ok = False
            break
        time.sleep(REQUEST_GAP_SECONDS)

    if not ok:
        if cached_events:
            logger.warning("使用陈旧缓存（%d 事件）", len(cached_events))
            return cached_events
        logger.error("源站失败且无缓存，本次无数据")
        return []

    try:
        _atomic_write(CALENDAR_CACHE_FILE, {
            "fetched_at": int(time.time()),
            "window_from": today_s,
            "window_to": window_end,
            "events": events,
        })
    except OSError as exc:
        logger.warning("缓存写入失败：%s", exc)
    logger.info("日历已刷新：%d 事件（%s ~ %s）", len(events), today_s, window_end)
    return events


# --------------------------------------------------------------------------
# 订阅 / 去重
# --------------------------------------------------------------------------

def load_subscriptions() -> dict:
    """Return {TICKER: [user_id(int), ...]}. Missing/bad file -> {} (log & skip).

    兼容两种格式（功能1 的格式尚未定稿，两种都支持）：
      A. {"NVDA": [123456], "SPY": [123456, 789]}
      B. [{"user_id": 123456, "tickers": ["NVDA", "SPY"]}]
    """
    try:
        with open(SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            blob = json.load(f)
    except FileNotFoundError:
        logger.info("订阅文件不存在（%s），功能1 尚未接入；本次不发送 DM", SUBSCRIPTIONS_FILE)
        return {}
    except (ValueError, OSError) as exc:
        logger.warning("订阅文件读取失败：%s；本次不发送 DM", exc)
        return {}

    if isinstance(blob, dict) and "subscriptions" in blob:
        blob = blob["subscriptions"]

    out: dict = {}
    try:
        if isinstance(blob, dict):
            for ticker, uids in blob.items():
                if not isinstance(uids, (list, tuple)):
                    continue
                ids = [int(u) for u in uids if str(u).isdigit()]
                if ids:
                    out[str(ticker).upper()] = sorted(set(ids))
        elif isinstance(blob, list):
            for entry in blob:
                if not isinstance(entry, dict):
                    continue
                uid = entry.get("user_id")
                if not (isinstance(uid, int) or (isinstance(uid, str) and uid.isdigit())):
                    continue
                for t in entry.get("tickers") or []:
                    out.setdefault(str(t).upper(), [])
                    if int(uid) not in out[str(t).upper()]:
                        out[str(t).upper()].append(int(uid))
    except Exception as exc:  # noqa: BLE001
        logger.warning("订阅文件格式异常：%s；本次不发送 DM", exc)
        return {}
    total = sum(len(v) for v in out.values())
    logger.info("订阅加载：%d 个标的、%d 人次", len(out), total)
    return out


def _read_sent() -> dict:
    try:
        with open(SENT_RECORD_FILE, "r", encoding="utf-8") as f:
            blob = json.load(f)
        return blob if isinstance(blob, dict) else {}
    except (OSError, ValueError):
        return {}


def prune_sent(blob: dict) -> dict:
    cutoff = time.time() - SENT_RECORD_KEEP_DAYS * 86400
    return {k: v for k, v in blob.items() if isinstance(v, (int, float)) and v >= cutoff}


def sent_key(user_id: int, ticker: str, event_type: str, event_date: str) -> str:
    return "%s|%s|%s|%s" % (user_id, ticker, event_type, event_date)


# --------------------------------------------------------------------------
# 提醒判定
# --------------------------------------------------------------------------

SESSION_CN = {
    "time-after-hours": "盘后",
    "time-before-hours": "盘前",
    "time-not-supplied": "时间未公布",
}


def due_events(events: list, today: date) -> list:
    """按规则挑出今天要提醒的事件（附 trigger 与 days_to）。"""
    due = []
    for e in events:
        try:
            ev_date = datetime.strptime(e["date"], "%Y-%m-%d").date()
        except (KeyError, ValueError):
            continue
        days_to = (ev_date - today).days
        if days_to < 0:
            continue  # 过去的事件（数据滞后），不发
        if e["type"] == "earnings" and days_to in (0, 3):
            due.append(dict(e, days_to=days_to))
        elif e["type"] == "exdiv" and days_to == 3:
            due.append(dict(e, days_to=days_to))
    return due


def build_dm(event: dict) -> str:
    t, days_to = event["ticker"], event["days_to"]
    when = "今天" if days_to == 0 else "%d 天后" % days_to
    date_s = datetime.strptime(event["date"], "%Y-%m-%d").strftime("%m/%d")
    if event["type"] == "earnings":
        session = SESSION_CN.get(event.get("time", ""), "")
        session_s = "，预计%s发布" % session if session and "未公布" not in session else ""
        eps = event.get("eps_forecast") or ""
        ests = event.get("no_of_ests") or ""
        eps_s = "，EPS 预期 $%s" % eps if eps else ""
        ests_s = "（%s 家分析师）" % ests if ests else ""
        return ("📅【财报提醒】%s 将于%s（%s）公布财报%s"
                "%s%s。仅供参考，不构成投资建议。" % (t, when, date_s, session_s, eps_s, ests_s))
    rate = event.get("dividend_rate")
    rate_s = "，现金分红 $%s/股" % rate if rate else ""
    return ("📅【除息提醒】%s 除息日为%s（%s）%s。"
            "除息日及之后买入不再享受本次分红。仅供参考。" % (t, when, date_s, rate_s))


# --------------------------------------------------------------------------
# DM 发送（REST only，不连 gateway）
# --------------------------------------------------------------------------

def _load_token() -> str:
    token = ""
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                if k.strip() in ("DISCORD_BOT_TOKEN", "BOT_TOKEN"):
                    token = v.strip()
                    break
    except OSError:
        pass
    return token


async def _send_dms(plan: list, dry_run: bool):
    """plan: [(user_id, dm_text, sent_key)]。返回实际发送成功的 sent_key 列表。
    每个发送单独 try/except，不中断后续。"""
    if dry_run:
        for uid, text, key in plan:
            logger.info("[DRY-RUN] -> user %d: %s", uid, text)
        return [k for _, _, k in plan]
    if not plan:
        return []

    import aiohttp
    import discord

    token = _load_token()
    if not token:
        logger.error("未找到 DISCORD_BOT_TOKEN，本次无法发送 DM")
        return []

    # 与 create_news_channel.py 相同的 REST 代理补丁（从当前环境取最新代理凭证）
    _orig = discord.http.HTTPClient.static_login

    async def _patched(self, token_, *, bot=True):  # noqa: N803
        if self.connector is None or self.connector is discord.http.MISSING:
            self.connector = aiohttp.TCPConnector(limit=0)
        self._HTTPClient__session = aiohttp.ClientSession(
            connector=self.connector,
            ws_response_class=discord.http.DiscordClientWebSocketResponse,
            trace_configs=None,
            cookie_jar=aiohttp.DummyCookieJar(),
            trust_env=True,  # 从当前 HTTPS_PROXY 环境取凭证
        )
        self._global_over = asyncio.Event()
        self._global_over.set()
        old_token = self.token
        self.token = token_
        data = await self.request(discord.http.Route("GET", "/users/@me"))
        return data

    discord.http.HTTPClient.static_login = _patched
    sent_keys = []
    try:
        client = discord.Client(intents=discord.Intents.default())
        await client.login(token)
        for uid, text, key in plan:
            try:
                user = await client.fetch_user(uid)
                dm = await user.create_dm()
                await dm.send(text)
                sent_keys.append(key)
                logger.info("DM 已发送 -> user %d: %s", uid, text[:40])
            except Exception as exc:  # noqa: BLE001
                logger.warning("DM 发送失败 (user %d)：%s: %s", uid, type(exc).__name__, exc)
        await client.close()
    except Exception as exc:  # noqa: BLE001
        logger.error("Discord 会话失败：%s: %s", type(exc).__name__, exc)
    finally:
        discord.http.HTTPClient.static_login = _orig
    return sent_keys


# --------------------------------------------------------------------------
# 主流程
# --------------------------------------------------------------------------

def build_plan(events: list, today: date, subs: dict, sent_blob: dict):
    """组装发送计划：[(user_id, dm_text, key)]，含去重与每用户 3 条上限。"""
    plan = []
    per_user = {}
    for e in sorted(due_events(events, today), key=lambda x: (x["date"], x["ticker"])):
        users = subs.get(e["ticker"], [])
        if not users:
            continue
        text = build_dm(e)
        for uid in users:
            key = sent_key(uid, e["ticker"], e["type"], e["date"])
            if key in sent_blob:
                logger.info("去重跳过：%s", key)
                continue
            if per_user.get(uid, 0) >= MAX_DM_PER_USER_PER_RUN:
                logger.info("用户 %d 达到本次上限（%d 条），跳过 %s", uid, MAX_DM_PER_USER_PER_RUN, key)
                continue
            plan.append((uid, text, key))
            per_user[uid] = per_user.get(uid, 0) + 1
    return plan


def main() -> int:
    ap = argparse.ArgumentParser(description="Earnings / ex-div reminder DM")
    ap.add_argument("--dry-run", action="store_true", help="只打印，不发 DM、不写去重记录")
    ap.add_argument("--no-refresh", action="store_true", help="不请求源站，只用缓存")
    ap.add_argument("--force-refresh", action="store_true", help="忽略缓存 TTL，强制刷新")
    ap.add_argument("--tickers", default=None, help="覆盖标的，逗号分隔（默认名单见 DEFAULT_TICKERS）")
    args = ap.parse_args()

    enabled = os.getenv(ENV_FLAG, "0") == "1"
    if not enabled and not args.dry_run:
        logger.info("%s 未开启，退出（--dry-run 可试运行）", ENV_FLAG)
        return 0

    today = _today_et()
    universe = {t.strip().upper() for t in (args.tickers.split(",") if args.tickers else DEFAULT_TICKERS) if t.strip()}

    if args.no_refresh:
        events = _read_cache().get("events") or []
        logger.info("使用本地缓存（--no-refresh）：%d 事件", len(events))
    else:
        events = refresh_calendar(today, universe, force=args.force_refresh)

    subs = load_subscriptions()  # 缺失/异常 -> {}，只记日志
    sent_blob = prune_sent(_read_sent())

    plan = build_plan(events, today, subs, sent_blob)
    logger.info("本次计划发送 %d 条（每用户上限 %d 条）", len(plan), MAX_DM_PER_USER_PER_RUN)

    sent_keys = asyncio.run(_send_dms(plan, dry_run=args.dry_run))

    if not args.dry_run:
        # 只记录实际发送成功的 key（发送失败的不计，下次重试）
        for key in sent_keys:
            sent_blob[key] = time.time()
        try:
            _atomic_write(SENT_RECORD_FILE, sent_blob)
        except OSError as exc:
            logger.warning("去重记录写入失败：%s", exc)

    logger.info("完成：事件 %d / 计划 %d / 已发送 %d", len(events), len(plan), len(sent_keys))
    return 0


if __name__ == "__main__":
    sys.exit(main())
