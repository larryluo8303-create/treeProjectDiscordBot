"""过期会员召回 DM（winback）测试：纯逻辑层 + cog run_once 汇总。"""
import json
from datetime import date, timedelta
from types import SimpleNamespace

import pytest

from bot import renewal_reminder_cog as cog_mod
from bot import renewal_reminders as rr
from bot.renewal_reminders import (
    OPTOUT_LINE,
    add_optout,
    build_message,
    build_winback_message,
    due_winbacks,
    is_optout_command,
    load_optout,
    mark_sent,
    sent_key,
)

TODAY = date(2026, 6, 30)


def _sub(days_expired, did="111", version="etf"):
    end = TODAY - timedelta(days=days_expired)
    return {"tv_username": "u", "discord_id": did, "version": version,
            "end_date": end.isoformat()}


# ── due_winbacks ──────────────────────────────────────────────────────────

def test_two_days_expired_not_due():
    assert due_winbacks([_sub(2)], {}, TODAY) == []


def test_not_expired_or_renewed_not_due():
    assert due_winbacks([_sub(-5), _sub(0)], {}, TODAY) == []


@pytest.mark.parametrize("days,stage", [(3, 3), (13, 3), (14, 14), (29, 14),
                                        (30, 30), (400, 30)])
def test_stage_by_days(days, stage):
    out = due_winbacks([_sub(days)], {}, TODAY)
    assert len(out) == 1
    assert out[0]["stage"] == stage and out[0]["days_expired"] == days


def test_already_sent_stage_not_repeated():
    sub = _sub(20)
    state = {sent_key(sub, -14): {"status": "sent"}}
    assert due_winbacks([sub], state, TODAY) == []


def test_failed_stage_not_retried():
    sub = _sub(5)
    state = {sent_key(sub, -3): {"status": "failed"}}
    assert due_winbacks([sub], state, TODAY) == []


def test_next_stage_after_earlier_sent():
    sub = _sub(31)
    state = {sent_key(sub, -3): {"status": "sent"}, sent_key(sub, -14): {"status": "sent"}}
    assert due_winbacks([sub], state, TODAY)[0]["stage"] == 30


def test_one_item_per_member_largest_unsent_stage():
    # 漏跑：第 40 天才第一次跑，只发 30，不补 3/14
    out = due_winbacks([_sub(40)], {}, TODAY)
    assert [i["stage"] for i in out] == [30]


def test_positive_threshold_ledger_does_not_block():
    sub = _sub(5)
    state = {sent_key(sub, 3): {"status": "sent"}}  # 到期前提醒的正数门槛
    assert len(due_winbacks([sub], state, TODAY)) == 1


def test_skip_no_discord_bad_date_and_optout():
    subs = [_sub(5, did=None), _sub(5, did=""),
            {"discord_id": "9", "end_date": "garbage"},
            {"discord_id": "9"}]
    assert due_winbacks(subs, {}, TODAY) == []
    assert due_winbacks([_sub(5, did="333")], {}, TODAY, opted_out={"333"}) == []
    assert len(due_winbacks([_sub(5, did="333")], {}, TODAY, opted_out={"1"})) == 1


# ── build_winback_message ─────────────────────────────────────────────────

def test_full_member_has_no_etf_price():
    sub = _sub(3, version="full")
    for promo in (None, rr.PROMO_PERIODS[1]):
        msg = build_winback_message(sub, 3, 3, promo, 0)
        assert "ETF" not in msg.replace("Full 版（个股+ETF）", "")
        assert "1,250" in msg


def test_etf_member_gets_both_versions():
    msg = build_winback_message(_sub(3), 3, 3, None, 0)
    assert "$420" in msg and "$1,250" in msg
    promo_msg = build_winback_message(_sub(3), 3, 3, rr.PROMO_PERIODS[1], 0)
    assert "$780" in promo_msg and "$2,180" in promo_msg


def test_credit_line_only_when_positive():
    assert "$12.50" in build_winback_message(_sub(14), 14, 14, None, 12.5)
    assert "credit 余额" not in build_winback_message(_sub(14), 14, 14, None, 0)


def test_promo_line_has_credit_back():
    promo = rr.PROMO_PERIODS[0]
    msg = build_winback_message(_sub(3), 3, 3, promo, 0)
    assert promo["name"] in msg and "返 10% credit" in msg
    assert "返" not in build_winback_message(_sub(3), 3, 3, None, 0)


def test_last_reminder_only_in_stage_30():
    assert "最后一次提醒" in build_winback_message(_sub(30), 30, 30, None, 0)
    assert "最后一次" not in build_winback_message(_sub(3), 3, 3, None, 0)
    assert "最后一次" not in build_winback_message(_sub(14), 14, 14, None, 0)


@pytest.mark.parametrize("stage", [3, 14, 30])
def test_every_stage_has_optout_line_and_end_date(stage):
    sub = _sub(stage)
    msg = build_winback_message(sub, stage, stage, None, 0)
    assert msg.endswith(OPTOUT_LINE)
    assert sub["end_date"] in msg and "🌳" in msg


def test_build_message_unchanged_by_helper_refactor():
    sub = {"version": "etf", "end_date": "2026-07-05"}
    assert build_message(sub, 5, None, 0).splitlines()[3] == (
        "📌 续订价格：ETF 版 $420/年 · Full 版 $1,250/年。"
    )
    msg = build_message({"version": "full", "end_date": "2026-07-05"}, 5, None, 3)
    assert "💰 你现有 credit 余额 **$3.00**，续费时可直接抵扣（用 /my_credit 可随时查询）。" in msg


# ── 退订 ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("text", ["STOP", " stop ", "Unsubscribe", "退订", "取消订阅\n"])
def test_optout_command_positive(text):
    assert is_optout_command(text)


@pytest.mark.parametrize("text", ["stop asking 价格", "请退订我", "", None, "不要停", "stops"])
def test_optout_command_negative(text):
    assert not is_optout_command(text)


def test_optout_roundtrip(tmp_path):
    p = str(tmp_path / "optout.json")
    assert load_optout(p) == set()
    add_optout(123, p)
    assert add_optout("456", p) == {"123", "456"}
    assert load_optout(p) == {"123", "456"}
    assert json.loads((tmp_path / "optout.json").read_text())["discord_ids"] == ["123", "456"]


def test_optout_corrupt_file_is_empty(tmp_path):
    p = tmp_path / "optout.json"
    p.write_text("{not json")
    assert load_optout(str(p)) == set()
    p.write_text('["a"]')
    assert load_optout(str(p)) == set()


# ── cog 层 ────────────────────────────────────────────────────────────────

class _FakeUser:
    def __init__(self, uid, sink, fail=False):
        self.id, self._sink, self._fail = uid, sink, fail

    async def send(self, text):
        if self._fail:
            raise RuntimeError("boom")
        self._sink.append((self.id, text))


class _FakeBot:
    def __init__(self, sink, fail_ids=()):
        self.sink, self.fail_ids = sink, set(fail_ids)

    async def fetch_user(self, uid):
        return _FakeUser(uid, self.sink, fail=uid in self.fail_ids)


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(rr, "SENT_FILE", str(tmp_path / "sent.json"))
    monkeypatch.setattr(rr, "OPTOUT_FILE", str(tmp_path / "optout.json"))
    monkeypatch.setattr(rr, "SUBSCRIPTIONS_FILE", str(tmp_path / "subs.json"))
    monkeypatch.setattr(cog_mod, "_SEND_INTERVAL", 0)
    monkeypatch.setattr(cog_mod, "_credit_balance", lambda sub: 0.0)
    monkeypatch.delenv("RENEWAL_REMINDERS_ENABLED", raising=False)
    monkeypatch.delenv("WINBACK_REMINDERS_ENABLED", raising=False)
    today = cog_mod.datetime.now(cog_mod._TORONTO).date()

    def write_subs(subs):
        (tmp_path / "subs.json").write_text(json.dumps(subs))

    return SimpleNamespace(tmp=tmp_path, today=today, write_subs=write_subs)


def _s(today, days_expired, did):
    return {"tv_username": f"t{did}", "discord_id": did, "version": "etf",
            "end_date": (today - timedelta(days=days_expired)).isoformat()}


async def test_run_once_winback_summary(env):
    sink = []
    env.write_subs([
        _s(env.today, 5, "1"),    # 召回 stage 3，成功
        _s(env.today, 20, "2"),   # 召回 stage 14，发送失败
        _s(env.today, 40, "3"),   # 已退订，跳过
        _s(env.today, -5, "4"),   # 到期前提醒（门槛 7），也成功
    ])
    (env.tmp / "optout.json").write_text('{"discord_ids": ["3"]}')
    cog = cog_mod.RenewalReminderCog(_FakeBot(sink, fail_ids={2}))
    summary = await cog.run_once()
    assert summary["winback_due"] == 2
    assert summary["winback_sent"] == 1 and summary["winback_failed"] == 1
    assert summary["due"] == 1 and summary["sent"] == 1 and summary["failed"] == 0
    assert sorted(uid for uid, _ in sink) == [1, 4]
    ledger = json.loads((env.tmp / "sent.json").read_text())
    assert any(k.endswith("|-3") and v["status"] == "sent" for k, v in ledger.items())
    assert any(k.endswith("|-14") and v["status"] == "failed" for k, v in ledger.items())
    # 第二轮：台账生效，不重复
    again = await cog.run_once()
    assert again["winback_due"] == 0


async def test_run_once_renewal_respects_optout(env):
    sink = []
    env.write_subs([_s(env.today, -5, "4")])
    (env.tmp / "optout.json").write_text('{"discord_ids": ["4"]}')
    summary = await cog_mod.RenewalReminderCog(_FakeBot(sink)).run_once()
    assert summary["due"] == 0 and sink == []


async def test_winback_flag_off(env, monkeypatch):
    monkeypatch.setenv("WINBACK_REMINDERS_ENABLED", "false")
    env.write_subs([_s(env.today, 5, "1")])
    sink = []
    summary = await cog_mod.RenewalReminderCog(_FakeBot(sink)).run_once()
    assert summary["winback_due"] == 0 and sink == []


async def test_dm_optout_listener(env):
    sent = []

    class _Author:
        id, bot = 77, False

        async def send(self, text):
            sent.append(text)

    def msg(content, guild=None, author=None):
        return SimpleNamespace(content=content, guild=guild, author=author or _Author())

    cog = cog_mod.RenewalReminderCog(_FakeBot([]))
    await cog.on_message(msg("你好"))                    # 普通 DM：放行
    await cog.on_message(msg("STOP", guild=object()))    # 群消息：忽略
    assert sent == [] and load_optout() == set()
    await cog.on_message(msg("stop"))
    assert load_optout() == {"77"} and sent == [cog_mod.OPTOUT_CONFIRM]
    await cog.on_message(msg("退订"))                    # 幂等：不再回复
    assert sent == [cog_mod.OPTOUT_CONFIRM]
    botauthor = SimpleNamespace(id=5, bot=True)
    await cog.on_message(msg("STOP", author=botauthor))
    assert load_optout() == {"77"}
