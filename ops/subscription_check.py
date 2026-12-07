"""个股订阅提醒 —— 每日信号变化检查 + DM 推送。

用法：
    python3 subscription_check.py --dry-run            # 只打印推送计划，不发 DM
    python3 subscription_check.py                      # 真实推送（需要开关开 + token）
    python3 subscription_check.py --dry-run --date 2026-10-08  # 指定"今日"做 diff

调用时机：AI 共振日报产出后（日报脚本跑完调用本脚本，或独立 cron 调用）。

信号变化定义（基于 data/signals_ledger.jsonl，当日 vs 上一日）：
  consensus = 当日某标的各 agent 方向多数投票（平票 → neutral）
  - new:      前日 无/中性 → 当日 long|short（新信号出现）
  - reversal: 前日 long ↔ 当日 short（方向反转）
  其它（信号消失、变中性）不推送，防 spam。

开关：环境变量 SUBSCRIPTION_ALERTS_ENABLED=1（默认关闭）。
真实推送时仅在开关开时执行；--dry-run 不受开关影响、可随意验证。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sys
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import subscription_store as store  # noqa: E402

_LOG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                      "logs", "subscription_check.log")
os.makedirs(os.path.dirname(_LOG_FILE), exist_ok=True)
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    handlers=[logging.FileHandler(_LOG_FILE, encoding="utf-8"),
              logging.StreamHandler()],
)
logger = logging.getLogger("subscription_check")

LEDGER_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "data", "signals_ledger.jsonl"
)
SWITCH_ENV = "SUBSCRIPTION_ALERTS_ENABLED"

DIR_CN = {"long": "看多", "short": "看空", "neutral": "中性"}


def load_consensus(ledger_path: str) -> dict[tuple[str, str], str]:
    """{(date, symbol): consensus_direction}。平票或无数据 -> 'neutral'。"""
    votes: dict[tuple[str, str], list[str]] = defaultdict(list)
    try:
        with open(ledger_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    r = json.loads(line)
                except json.JSONDecodeError:
                    continue
                d = r.get("direction")
                if d in ("long", "short", "neutral"):
                    votes[(r.get("date"), r.get("symbol"))].append(d)
    except FileNotFoundError:
        logger.error("ledger 不存在: %s", ledger_path)
        return {}
    out = {}
    for key, ds in votes.items():
        counts = {d: ds.count(d) for d in ("long", "short", "neutral")}
        best = max(counts.values())
        winners = [d for d, c in counts.items() if c == best]
        out[key] = winners[0] if len(winners) == 1 else "neutral"
    return out


def detect_changes(consensus: dict[tuple[str, str], str], date: str) -> list[dict]:
    """对比 date 与其上一个有数据的日期，返回信号变化事件列表。"""
    dates = sorted({d for (d, _s) in consensus})
    if date not in dates or len(dates) < 2:
        return []
    prev = dates[dates.index(date) - 1]
    symbols = {s for (d, s) in consensus if d in (date, prev)}
    events = []
    for s in sorted(symbols):
        cur = consensus.get((date, s), "neutral")
        old = consensus.get((prev, s), "neutral")
        had_prev = (prev, s) in consensus
        if cur in ("long", "short") and (not had_prev or old == "neutral"):
            events.append({"symbol": s, "kind": "new", "old": old,
                           "new": cur, "date": date, "prev_date": prev})
        elif {old, cur} == {"long", "short"}:
            events.append({"symbol": s, "kind": "reversal", "old": old,
                           "new": cur, "date": date, "prev_date": prev})
    return events


def build_dm(event: dict) -> str:
    s, kind = event["symbol"], event["kind"]
    old_cn, new_cn = DIR_CN[event["old"]], DIR_CN[event["new"]]
    headline = "方向反转" if kind == "reversal" else "出现新信号"
    return (
        "[个股信号提醒]\n"
        f"{event['date']} AI 共振日报：{s} {headline}"
        f"（{event['prev_date']}: {old_cn} → {event['date']}: {new_cn}）。\n"
        "仅供参考，不构成投资建议。\n"
        f"回复 `!退订 {s}` 可取消该标的提醒。"
    )


def plan_dispatch(events: list[dict]) -> list[tuple[str, dict, str]]:
    """返回 [(user_id, event, dm_text)]，已应用 24h 去重。"""
    plan = []
    for ev in events:
        for uid in store.subscribers_of(ev["symbol"]):
            if not store.should_send(uid, ev["symbol"]):
                logger.info("跳过 %s -> %s（24h 内已推送）", uid, ev["symbol"])
                continue
            plan.append((uid, ev, build_dm(ev)))
    return plan


async def send_one(client, uid: str, dm_text: str) -> bool:
    """发一条 DM。失败（关 DM/拉黑/网络）只记日志，返回 False，绝不抛错。"""
    try:
        user = await client.fetch_user(int(uid))
        await user.send(dm_text)
        return True
    except Exception as exc:
        logger.warning("DM 发送失败 uid=%s: %s: %s",
                       uid, type(exc).__name__, exc)
        return False


async def dispatch_live(plan: list[tuple[str, dict, str]], token: str) -> None:
    import aiohttp
    import discord

    # 代理 patch（与 run_bot_live.py 同模式：discord.py 默认不读代理 env）。
    _orig = aiohttp.ClientSession.__init__

    def _patched(self, *a, **k):
        k.setdefault("trust_env", True)
        _orig(self, *a, **k)

    aiohttp.ClientSession.__init__ = _patched

    client = discord.Client(intents=discord.Intents.default())

    @client.event
    async def on_ready():
        try:
            ok = fail = 0
            for uid, ev, dm_text in plan:
                if await send_one(client, uid, dm_text):
                    ok += 1
                    store.record_sent(uid, ev["symbol"])
                else:
                    fail += 1
            logger.info("推送完成：成功 %d，失败 %d（共 %d）", ok, fail, len(plan))
        finally:
            await client.close()

    await client.start(token)


def _read_token() -> str:
    token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    if token:
        return token
    env_path = os.path.expanduser("~/workspace/user/files/env.txt")
    try:
        with open(env_path, "r", encoding="utf-8") as f:
            for raw in f:
                line = raw.strip()
                if line.startswith("DISCORD_BOT_TOKEN="):
                    return line.partition("=")[2].strip().strip('"').strip("'")
    except OSError:
        pass
    return ""


def main() -> int:
    ap = argparse.ArgumentParser(description="个股订阅提醒：每日信号变化 diff + DM 推送")
    ap.add_argument("--dry-run", action="store_true", help="只打印推送计划，不发 DM")
    ap.add_argument("--date", default="", help="指定'今日'（默认 ledger 中最新日期）")
    ap.add_argument("--ledger", default=LEDGER_PATH)
    args = ap.parse_args()

    consensus = load_consensus(args.ledger)
    if not consensus:
        print("ledger 为空或不存在，无可比信号。")
        return 1
    dates = sorted({d for (d, _s) in consensus})
    date = args.date or dates[-1]
    if date not in dates:
        print(f"指定日期 {date} 在 ledger 中无数据（可用: {dates[-3:]}）。")
        return 1

    events = detect_changes(consensus, date)
    prev_d = dates[dates.index(date) - 1] if len(dates) > 1 else "?"
    print(f"=== 信号变化 diff：{prev_d} → {date}，事件 {len(events)} 个 ===")
    for ev in events:
        print(f"  [{ev['kind']}] {ev['symbol']}: "
              f"{DIR_CN[ev['old']]} → {DIR_CN[ev['new']]}")

    plan = plan_dispatch(events)
    print(f"=== 推送计划：{len(plan)} 条（已应用 24h 去重） ===")
    for uid, ev, dm in plan:
        lines = dm.splitlines()
        first = lines[1] if len(lines) > 1 else dm
        print(f"  uid={uid} <- {ev['symbol']} [{ev['kind']}] {first}")

    if args.dry_run:
        print("dry-run：未发送任何 DM。")
        return 0

    if os.environ.get(SWITCH_ENV, "").strip().lower() not in ("1", "true", "yes"):
        print(f"开关未开（{SWITCH_ENV} 未设为 1），跳过真实推送。")
        return 2
    if not plan:
        print("无推送任务。")
        return 0
    token = _read_token()
    if not token:
        print("找不到 DISCORD_BOT_TOKEN，无法推送。")
        return 3
    asyncio.run(dispatch_live(plan, token))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
