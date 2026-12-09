"""会员到期续订提醒 — 纯逻辑层（不依赖 discord，可离线测试）。

数据流：
- ``data/member_subscriptions.json``：会员订阅快照，由
  ``ops/sync_member_subscriptions.py`` 从记账 App 的会员列表生成。
  每条：``{"tv_username", "discord_id", "version", "end_date", "name"}``。
- ``data/renewal_reminders_sent.json``：已发送台账，防重复打扰。
  key = ``"<discord_id>|<end_date>|<threshold>"``，
  value = ``{"sent_at": iso, "status": "sent"|"failed"}``。
  同一门槛无论成功失败都只尝试一次（failed 不重试，避免对关私信的
  用户每天重试轰炸）。

提醒门槛：到期前 30 天 / 7 天 / 1 天各一次。每次运行每位会员最多
生成一条（取命中的最大门槛），漏跑几天不会补发轰炸。

促销期（按月/日判断）：黑五 11/20–11/30 返 10% credit、
圣诞 12/1–12/26 返 5% credit；促销期文案带全价格表，
平时只报 1 年价（ETF $420/年、Full $1,250/年）。
"""

from __future__ import annotations

import json
import logging
import os
from datetime import date

from bot.utils import atomic_json_write, data_path

logger = logging.getLogger(__name__)

SUBSCRIPTIONS_FILE = data_path(
    os.getenv("RENEWAL_SUBSCRIPTIONS_FILE", "data/member_subscriptions.json")
)
SENT_FILE = data_path(
    os.getenv("RENEWAL_REMINDERS_SENT_FILE", "data/renewal_reminders_sent.json")
)

# (剩余天数门槛, 中文标签)，从大到小
THRESHOLDS: list[tuple[int, str]] = [(30, "约 1 个月"), (7, "1 周"), (1, "1 天")]

# 促销期：start/end 为 (月, 日)，含首尾；不跨年。
PROMO_PERIODS: list[dict] = [
    {"key": "black_friday", "name": "黑五大促",
     "start": (11, 20), "end": (11, 30), "credit_back": 10},
    {"key": "christmas", "name": "圣诞大促",
     "start": (12, 1), "end": (12, 26), "credit_back": 5},
]

# 续订价格（美元总额，与促销海报一致）：{年数: 总价}
ETF_PRICES: dict[int, int] = {1: 420, 2: 780, 3: 1050}
FULL_PRICES: dict[int, int] = {1: 1250, 2: 2180, 3: 2670}

VERSION_NAMES: dict[str, str] = {
    "etf": "ETF 版",
    "full": "Full 版（个股+ETF）",
}


# ── 数据加载 ──────────────────────────────────────────────────────────────

def load_subscriptions(path: str | None = None) -> list[dict]:
    """读会员订阅快照；文件不存在/损坏返回 []。"""
    try:
        with open(path or SUBSCRIPTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, OSError):
        return []
    except Exception as exc:
        logger.warning("renewal: subscriptions file unreadable: %s", exc)
        return []
    if isinstance(data, dict):  # 容忍 {"members": [...]} 包装
        data = data.get("members", [])
    if not isinstance(data, list):
        logger.warning("renewal: subscriptions file malformed (not a list)")
        return []
    return [s for s in data if isinstance(s, dict)]


def load_sent(path: str | None = None) -> dict:
    """读已发送台账；文件不存在/损坏返回 {}。"""
    try:
        with open(path or SENT_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, OSError):
        return {}
    except Exception as exc:
        logger.warning("renewal: sent-state file unreadable: %s", exc)
        return {}
    return data if isinstance(data, dict) else {}


def sent_key(sub: dict, threshold: int) -> str:
    return f"{sub.get('discord_id')}|{sub.get('end_date')}|{threshold}"


def mark_sent(
    state: dict,
    sub: dict,
    threshold: int,
    status: str,
    when_iso: str,
    path: str | None = None,
) -> dict:
    """记录一条发送结果并立即落盘（防进程中途退出丢台账）。"""
    state[sent_key(sub, threshold)] = {"sent_at": when_iso, "status": status}
    atomic_json_write(path or SENT_FILE, state, ensure_ascii=False, indent=2)
    return state


# ── 促销 ──────────────────────────────────────────────────────────────────

def active_promo(today: date) -> dict | None:
    """返回 today 命中的促销 dict，未命中返回 None。"""
    md = (today.month, today.day)
    for promo in PROMO_PERIODS:
        if promo["start"] <= md <= promo["end"]:
            return promo
    return None


# ── 到期判定 ──────────────────────────────────────────────────────────────

def due_reminders(
    subs: list[dict], sent_state: dict, today: date
) -> list[dict]:
    """算出本次应发的提醒：[{sub, threshold, days_left}]。

    - 已过期（days_left < 0）跳过；
    - 没有 discord_id 的跳过（无处可发）；
    - 每条 sub 只取从大到小第一个命中且未发过的门槛，最多一条。
    """
    due: list[dict] = []
    for sub in subs:
        if not sub.get("discord_id"):
            continue
        try:
            end = date.fromisoformat(str(sub.get("end_date") or ""))
        except ValueError:
            continue
        days_left = (end - today).days
        if days_left < 0:
            continue
        for threshold, _label in THRESHOLDS:
            if days_left <= threshold and sent_key(sub, threshold) not in sent_state:
                due.append(
                    {"sub": sub, "threshold": threshold, "days_left": days_left}
                )
                break
    return due


# ── 文案 ──────────────────────────────────────────────────────────────────

def _fmt(amount: float) -> str:
    return f"{amount:,.0f}" if float(amount) == int(amount) else f"{amount:,.2f}"


def build_message(
    sub: dict, days_left: int, promo: dict | None, credit_balance: float
) -> str:
    """生成续订提醒 DM 文案（纯文本）。"""
    version_name = VERSION_NAMES.get(sub.get("version") or "", "ETF 版")
    lines = [
        "🌳 **bigTreeSignal 续订提醒**",
        f"你好，你的 bigTreeSignal {version_name} 信号订阅将于 "
        f"**{sub.get('end_date')}** 到期（还有 {days_left} 天）。",
        "续订从原到期日顺延，不会浪费已付的时间。",
    ]
    lines += _price_lines(
        sub, promo, credit_balance, "续费时可直接抵扣（用 /my_credit 可随时查询）。"
    )
    lines.append("续订方式：直接回复这条私信，或私信群主，支持 PayPal / 微信 / 支付宝。")
    return "\n".join(lines)


# ── 过期召回（winback） ───────────────────────────────────────────────────

# (stage 起点天数, 窗口上界天数, 中文标签)，窗口含首尾、互不重叠。
# 台账里用负数 threshold 记（sent_key(sub, -stage)），与到期前提醒的正数门槛互不冲突。
# 为什么有上界：功能首次上线时名单里有大量早已过期很久的会员（60/200/400 天），
# 若 stage 30 无上界，他们会在首轮全部收到「最后一次提醒」，等于一次性群发骚扰。
# 超过窗口上界的会员直接跳过，不再召回。
WINBACK_STAGES: list[tuple[int, int, str]] = [
    (3, 13, "刚过期"),
    (14, 29, "两周"),
    (30, 37, "最后提醒"),
]

OPTOUT_FILE = data_path(os.getenv("RENEWAL_OPTOUT_FILE", "data/renewal_optout.json"))
OPTOUT_LINE = "如不想再收到会员提醒，回复 STOP 或「退订」即可，之后不会再发。"
# 试用系统（trial_cog）的全域 DM STOP 名单；只读，退订回复由 trial_cog 统一处理。
TRIAL30_STATE_FILE = data_path(os.getenv("TRIAL30_STATE_FILE", "data/trial30.json"))


def due_winbacks(
    subs: list[dict],
    sent_state: dict,
    today: date,
    opted_out: set[str] | None = None,
) -> list[dict]:
    """算出本次应发的过期召回：[{sub, stage, days_expired}]。

    - 只在 stage 窗口内发：过期天数落入某 stage 的 [起点, 上界]（含首尾）才出一条；
      不满 3 天或超过 37 天（不在任何窗口）跳过，防上线首日对存量久过期会员群发；
    - 每位会员每轮最多一条；该 stage 已在台账（sent/failed 都算）则跳过，不回头补小 stage；
    - 无 discord_id / 在退订名单 / end_date 无法解析的跳过。
    """
    opted_out = opted_out or set()
    due: list[dict] = []
    for sub in subs:
        did = sub.get("discord_id")
        if not did or str(did) in opted_out:
            continue
        try:
            end = date.fromisoformat(str(sub.get("end_date") or ""))
        except ValueError:
            continue
        days_expired = (today - end).days
        stage = next(
            (s for s, end_day, _label in WINBACK_STAGES if s <= days_expired <= end_day),
            None,
        )
        if stage is None:
            continue
        if sent_key(sub, -stage) not in sent_state:
            due.append({"sub": sub, "stage": stage, "days_expired": days_expired})
    return due


def _price_lines(
    sub: dict, promo: dict | None, credit_balance: float, credit_hint: str
) -> list[str]:
    """价格 / 促销 / credit 余额行。口径同 build_message（Full 只发 Full 价，
    ETF 发两版；促销期带全价表 + 返 credit；平时只报 1 年价）。"""
    lines: list[str] = []
    is_full = (sub.get("version") or "").strip().lower() == "full"
    full_price_str = (
        f"Full 版 1年 ${_fmt(FULL_PRICES[1])} / 2年 ${_fmt(FULL_PRICES[2])} / "
        f"3年 ${_fmt(FULL_PRICES[3])}"
    )
    etf_price_str = (
        f"ETF 版 1年 ${_fmt(ETF_PRICES[1])} / 2年 ${_fmt(ETF_PRICES[2])} / "
        f"3年 ${_fmt(ETF_PRICES[3])}"
    )
    if promo:
        price_part = full_price_str if is_full else f"{etf_price_str}；{full_price_str}"
        lines.append(
            f"🎄 {promo['name']}进行中：{price_part}。"
            f"现在续订返 {promo['credit_back']}% credit"
            "（可积累、不过期，可用于续费/升级）。"
        )
    elif is_full:
        lines.append(f"📌 续订价格：Full 版 ${_fmt(FULL_PRICES[1])}/年。")
    else:
        lines.append(
            f"📌 续订价格：ETF 版 ${_fmt(ETF_PRICES[1])}/年 · "
            f"Full 版 ${_fmt(FULL_PRICES[1])}/年。"
        )
    if credit_balance and credit_balance > 0:
        lines.append(
            f"💰 你现有 credit 余额 **${credit_balance:.2f}**，{credit_hint}"
        )
    return lines


def build_winback_message(
    sub: dict,
    stage: int,
    days_expired: int,
    promo: dict | None,
    credit_balance: float,
) -> str:
    """生成过期召回 DM 文案（纯文本）。stage ∈ WINBACK_STAGES。"""
    version_name = VERSION_NAMES.get((sub.get("version") or "").strip().lower(), "ETF 版")
    end_date = sub.get("end_date")
    renew_how = "续订方式：直接回复这条私信，或私信群主，支持 PayPal / 微信 / 支付宝。"
    lines = ["🌳 **bigTreeSignal 会员提醒**"]
    if stage >= 30:
        lines += [
            f"你好，你的 bigTreeSignal {version_name} 信号订阅已于 "
            f"**{end_date}** 到期（{days_expired} 天前）。",
            "⚠️ 这是最后一次提醒，之后不会再为此事打扰你。",
            "续订从原到期日顺延，不会浪费已付的时间。",
        ]
        credit_hint = "续费时可直接抵扣。"
    elif stage >= 14:
        lines += [
            f"你好，你的 bigTreeSignal {version_name} 信号订阅已于 "
            f"**{end_date}** 到期（{days_expired} 天前）。",
            "这两周的信号与行情你都没能跟上，想继续跟进的话现在续订就行。",
            "续订从原到期日顺延，不会浪费已付的时间。",
        ]
        credit_hint = "续费时可直接抵扣（用 /my_credit 可随时查询）。"
    else:
        lines += [
            f"你好，你的 bigTreeSignal {version_name} 信号订阅已于 "
            f"**{end_date}** 到期（{days_expired} 天前），"
            "会员频道和信号权限已经停了。",
            "续订从原到期日顺延，不会浪费已付的时间；现在续上可以无缝衔接。",
        ]
        credit_hint = "续费时可直接抵扣。"
    lines += _price_lines(sub, promo, credit_balance, credit_hint)
    lines.append(renew_how)
    lines.append(OPTOUT_LINE)
    return "\n".join(lines)


# ── 退订名单 ──────────────────────────────────────────────────────────────

def _read_ids(path: str, key: str) -> set[str]:
    """读 JSON 对象里的 id 列表；不存在/损坏/结构不对返回空集。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, OSError):
        return set()
    except Exception as exc:
        logger.error("renewal: optout source %s unreadable: %s", path, exc)
        return set()
    ids = data.get(key) if isinstance(data, dict) else None
    if not isinstance(ids, list):
        return set()
    return {str(i) for i in ids}


def load_optout(path: str | None = None) -> set[str]:
    """退订并集：自有名单 {"discord_ids": [...]}（管理员可手工添加）
    + 试用系统 data/trial30.json 的 opt_out（用户回复 STOP 写入）。"""
    return _read_ids(path or OPTOUT_FILE, "discord_ids") | _read_ids(
        TRIAL30_STATE_FILE, "opt_out"
    )


# ── 会员自查到期时间（/my_membership） ────────────────────────────────────

def find_subscriptions(
    subs: list[dict],
    discord_id: int | str | None = None,
    tv_username: str | None = None,
) -> list[dict]:
    """按 Discord ID 查订阅记录；查不到再按 TV 用户名（大小写不敏感）回退。

    一个会员在快照里通常只有一条；若有多条（同人双版本等），全返回，
    按到期日升序排列，由展示层逐条列出，不擅自合并。
    """
    out: list[dict] = []
    if discord_id is not None:
        did = str(discord_id)
        out = [s for s in subs if str(s.get("discord_id") or "") == did]
    if not out and tv_username:
        tv = tv_username.strip().casefold()
        if tv:
            out = [
                s for s in subs
                if (s.get("tv_username") or "").strip().casefold() == tv
            ]
    return sorted(out, key=lambda s: s.get("end_date") or "")


def format_membership_status(sub: dict, today: date) -> str:
    """一条订阅记录 → 自查展示文案（版本、到期日、剩余/过期天数）。"""
    version_name = VERSION_NAMES.get(
        (sub.get("version") or "").strip().lower(), "ETF 版"
    )
    end_raw = (sub.get("end_date") or "").strip()
    tv = (sub.get("tv_username") or "").strip()
    head = f"🌳 **bigTreeSignal {version_name}**"
    if tv:
        head += f"（TradingView：`{tv}`）"
    try:
        end = date.fromisoformat(end_raw)
    except ValueError:
        return f"{head}\n到期日：{end_raw or '未记录'}"
    days_left = (end - today).days
    if days_left > 0:
        status = f"还有 **{days_left} 天**"
    elif days_left == 0:
        status = "**今天到期**"
    else:
        status = f"已过期 **{-days_left} 天**"
    return f"{head}\n到期日：**{end.isoformat()}**（{status}）"


def build_my_membership_message(
    subs: list[dict], today: date, credit_balance: float = 0.0
) -> str:
    """/my_membership 的完整回复文案（subs 已由 find_subscriptions 筛好）。"""
    if not subs:
        return (
            "🌳 未找到你的会员记录。\n"
            "可能原因：你的 Discord 还没和会员记录绑定。\n"
            "请私信群主，告诉他你的 TradingView 用户名，绑定后就能在这里查到期时间。"
        )
    lines = [format_membership_status(s, today) for s in subs]
    lines.append("续订从原到期日顺延，不会浪费已付的时间；续订直接私信群主即可。")
    if credit_balance and credit_balance > 0:
        lines.append(
            f"💰 你现有 credit 余额 **${credit_balance:.2f}**，续费时可直接抵扣。"
        )
    return "\n".join(lines)
