#!/usr/bin/env python3
"""批量导入 bigTreeSignal credit 到台账（调用 bot/credit.py）。

主键是 **TradingView 用户名**（大小写不敏感）；Discord ID 只用于建立反向索引。

CSV 格式（UTF-8，含表头），列不变：
    discord_id,tv_username,amount,reason

- discord_id：用户的 Discord 数字 ID（必填，用于绑定反向索引）
- tv_username：TradingView 用户名（可空；为空则退化为 discord:<id> 主键）
- amount：发放金额 USD，必须 > 0（必填）
- reason：发放原因，如 "black friday"、"loyalty-3yr"（可空）

行为：
- 逐行 grant；同一 TV（大小写不敏感）出现多次则金额累加。
- 幂等性：脚本本身不去重，重复跑同一文件会重复发放。
  导入前请先用 --dry-run 检查。
- 每行失败（ID 非法/金额非法/TV 冲突）只记 log 跳过，不中断。
- 正式导入后默认给每位用户发一条 DM 到账通知（同一人多行合并成
  一条：总额 + 最终余额）；对方关闭私信时只记录、不影响导入。
  --no-notify 可关掉；--dry-run 从不发 DM。

用法：
    python3 import_credits.py --dry-run credits.csv   # 预览，不写盘、不发 DM
    python3 import_credits.py credits.csv            # 正式导入 + DM 通知
    python3 import_credits.py --no-notify credits.csv # 正式导入，不发 DM
    python3 import_credits.py --test-dm <discord_id>  # 只发一条测试 DM，不动台账

示例 CSV：
    discord_id,tv_username,amount,reason
    123456789012345678,trader_joe,41.40,black friday
    987654321098765432,,99.00,loyalty-3yr
"""

import argparse
import asyncio
import csv
import os
import sys

sys.path.insert(0, os.path.expanduser("~/workspace/treeProjectDiscordBot"))

from bot.credit import get_balance, grant  # noqa: E402

GRANT_CONFIRM_DM = (
    "💰 你的 bigTreeSignal credit 账户（TradingView：`{tv}`）收到 "
    "**${amount:.2f}**{reason}，当前余额 **${balance:.2f}**。\n"
    "credit 可积累、不过期，可在 ETF / 个股版之间互转，用于将来续费或升级。"
)

TEST_DM = (
    "🧪 这是 bigTreeSignal credit 通知通道的测试消息，无需回复。\n"
    "以后你的 credit 到账或抵扣时，会通过这条 DM 通知你金额和余额。"
)


def _tv_key_or_fallback(tv: str, discord_id: int) -> str:
    """dry-run 显示用的主键：TV lower 或 discord:<id>。"""
    return tv.lower() if tv else f"discord:{discord_id}"


def import_csv(path: str, dry_run: bool = False) -> dict:
    stats = {"ok": 0, "skipped": 0, "total_granted": 0.0, "granted": {}}
    with open(path, "r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {"discord_id", "tv_username", "amount", "reason"}
        missing = required - set(reader.fieldnames or [])
        if missing:
            raise SystemExit(f"CSV 缺少列: {sorted(missing)}")
        for i, row in enumerate(reader, start=2):
            raw_id = (row.get("discord_id") or "").strip()
            tv = (row.get("tv_username") or "").strip()
            raw_amount = (row.get("amount") or "").strip()
            reason = (row.get("reason") or "").strip()
            try:
                discord_id = int(raw_id)
                amount = round(float(raw_amount.replace("$", "").replace(",", "")), 2)
                if discord_id <= 0 or amount <= 0:
                    raise ValueError("id/amount must be positive")
                if len(tv) > 50:
                    raise ValueError("tv_username too long")
            except (TypeError, ValueError) as exc:
                print(f"[行{i}] 跳过：ID/金额非法 ({raw_id!r}, {raw_amount!r}): {exc}")
                stats["skipped"] += 1
                continue
            key = _tv_key_or_fallback(tv, discord_id)
            if dry_run:
                before = get_balance(key)
                print(
                    f"[行{i}] [dry-run] {key} +${amount:.2f} "
                    f"(余额 ${before:.2f} -> ${before + amount:.2f})"
                    + (f" discord={discord_id}" if tv else "")
                    + (f" reason={reason}" if reason else "")
                )
            else:
                try:
                    grant(tv or None, amount, reason=reason, by="import_script",
                          discord_id=discord_id)
                except (ValueError, OSError) as exc:
                    print(f"[行{i}] 跳过：发放失败 {key}: {exc}")
                    stats["skipped"] += 1
                    continue
                print(f"[行{i}] OK: {key} +${amount:.2f}"
                      + (f" discord={discord_id}" if tv else ""))
                entry = stats["granted"].setdefault(
                    discord_id,
                    {"key": key, "tv": tv, "amount": 0.0, "reasons": []},
                )
                entry["amount"] = round(entry["amount"] + amount, 2)
                if reason and reason not in entry["reasons"]:
                    entry["reasons"].append(reason)
            stats["ok"] += 1
            stats["total_granted"] = round(stats["total_granted"] + amount, 2)
    return stats


def _strip_inline_comment(value: str) -> str:
    out: list[str] = []
    in_single = in_double = False
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if out and out[-1] in (" ", "\t"):
                break
        out.append(ch)
        i += 1
    return "".join(out).rstrip()


def _load_env_file(path: str) -> None:
    """加载 bot 的 env 文件（token 等），值不打印。"""
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = _strip_inline_comment(value.strip()).strip('"').strip("'")
            if key:
                os.environ[key] = value


def _dm_text(entry: dict, balance: float) -> str:
    tv = entry.get("tv") or f"Discord:{entry['discord_id']}（未绑定 TV）"
    reasons = entry.get("reasons") or []
    reason_txt = f"（{' + '.join(reasons)}）" if reasons else ""
    return GRANT_CONFIRM_DM.format(
        tv=tv, amount=entry["amount"], balance=balance, reason=reason_txt
    )


async def _send_dms(messages: dict[int, str]) -> dict:
    """REST-only 登录逐个发 DM；失败（关私信等）只记录不抛。"""
    import aiohttp
    import discord

    _orig_init = aiohttp.ClientSession.__init__

    def _patched(self, *a, **kw):
        kw.setdefault("trust_env", True)
        _orig_init(self, *a, **kw)

    aiohttp.ClientSession.__init__ = _patched
    try:
        _load_env_file(os.path.expanduser("~/workspace/user/files/env.txt"))
        from bot.config import DISCORD_BOT_TOKEN

        client = discord.Client(intents=discord.Intents.default())
        result = {"sent": 0, "failed": []}
        try:
            await client.login(DISCORD_BOT_TOKEN)
            for uid, text in messages.items():
                try:
                    user = await client.fetch_user(uid)
                    await user.send(text)
                    result["sent"] += 1
                    print(f"[DM] 已通知 {uid}")
                except Exception as exc:  # 关私信/用户不存在等
                    result["failed"].append(uid)
                    print(f"[DM] 发送失败 {uid}: {type(exc).__name__}")
                await asyncio.sleep(1.5)
        finally:
            await client.close()
        return result
    finally:
        aiohttp.ClientSession.__init__ = _orig_init


def main() -> None:
    ap = argparse.ArgumentParser(description="批量导入 credit")
    ap.add_argument("csv", nargs="?", help="CSV 文件路径")
    ap.add_argument("--dry-run", action="store_true", help="只预览，不写盘")
    ap.add_argument("--no-notify", action="store_true",
                    help="正式导入但不发 DM 通知")
    ap.add_argument("--test-dm", type=int, metavar="DISCORD_ID",
                    help="只给该用户发一条测试 DM，不动台账")
    args = ap.parse_args()

    if args.test_dm:
        res = asyncio.run(_send_dms({args.test_dm: TEST_DM}))
        if res["sent"]:
            print(f"测试 DM 已发送给 {args.test_dm}")
            return
        raise SystemExit(f"测试 DM 发送失败：{args.test_dm}（可能关闭了私信）")
    if not args.csv:
        ap.error("需要 CSV 文件路径（或用 --test-dm）")

    stats = import_csv(args.csv, dry_run=args.dry_run)
    print(f"完成：成功 {stats['ok']} 行，跳过 {stats['skipped']} 行，"
          f"合计 ${stats['total_granted']:.2f}"
          + ("（dry-run，未写盘）" if args.dry_run else ""))

    if args.dry_run or args.no_notify or not stats["granted"]:
        if not args.dry_run and args.no_notify:
            print("已按 --no-notify 跳过 DM 通知")
        return
    messages = {}
    for uid, entry in stats["granted"].items():
        entry["discord_id"] = uid
        messages[uid] = _dm_text(entry, get_balance(entry["key"]))
    res = asyncio.run(_send_dms(messages))
    print(f"DM 通知：成功 {res['sent']} 人"
          + (f"，失败 {len(res['failed'])} 人：{res['failed']}"
             "（多为关闭私信，可 /my_credit 自查）" if res["failed"] else ""))


if __name__ == "__main__":
    main()
