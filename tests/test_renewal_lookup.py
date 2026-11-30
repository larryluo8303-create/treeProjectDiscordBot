"""会员自查到期时间（/my_membership）纯逻辑测试。"""
from datetime import date

from bot.renewal_reminders import (
    build_my_membership_message,
    find_subscriptions,
    format_membership_status,
)

SUBS = [
    {"tv_username": "Alice", "discord_id": "111", "version": "full",
     "end_date": "2027-01-15", "name": ""},
    {"tv_username": "bob", "discord_id": "222", "version": "etf",
     "end_date": "2026-11-20", "name": ""},
    {"tv_username": "carol", "discord_id": None, "version": "etf",
     "end_date": "2027-03-01", "name": ""},
]

TODAY = date(2026, 11, 30)


def test_find_by_discord_id_int_and_str():
    assert find_subscriptions(SUBS, discord_id=111)[0]["tv_username"] == "Alice"
    assert find_subscriptions(SUBS, discord_id="222")[0]["tv_username"] == "bob"


def test_find_fallback_by_tv_case_insensitive():
    assert find_subscriptions(SUBS, discord_id=999, tv_username="CAROL")
    assert find_subscriptions(SUBS, tv_username="carol")[0]["end_date"] == "2027-03-01"


def test_find_none():
    assert find_subscriptions(SUBS, discord_id=999) == []
    assert find_subscriptions(SUBS) == []


def test_status_future_today_expired():
    sub = {"tv_username": "x", "version": "etf", "end_date": "2026-12-05"}
    assert "还有 **5 天**" in format_membership_status(sub, TODAY)
    sub["end_date"] = "2026-11-30"
    assert "今天到期" in format_membership_status(sub, TODAY)
    sub["end_date"] = "2026-11-20"
    assert "已过期 **10 天**" in format_membership_status(sub, TODAY)


def test_message_not_found_and_found():
    assert "未找到你的会员记录" in build_my_membership_message([], TODAY)
    mine = find_subscriptions(SUBS, discord_id=111)
    msg = build_my_membership_message(mine, TODAY, credit_balance=42.0)
    assert "Full 版" in msg and "2027-01-15" in msg and "$42.00" in msg
