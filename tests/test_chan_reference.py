"""缠论 Python 参考实现的结构性检查（随机行情，只验证几何规则，不验证交易效果）"""

import importlib.util
import pathlib
import random
import sys

import pytest

_PATH = pathlib.Path(__file__).resolve().parents[1] / "pine" / "chan_reference.py"
_spec = importlib.util.spec_from_file_location("chan_reference", _PATH)
chan = importlib.util.module_from_spec(_spec)
sys.modules["chan_reference"] = chan  # dataclass 需要能在 sys.modules 中找到模块
_spec.loader.exec_module(chan)


def _random_walk(n, seed, drift=0.0):
    rnd = random.Random(seed)
    x, H, L, C = 100.0, [], [], []
    for i in range(n):
        x += rnd.gauss(0, 1) + (drift if (i // 400) % 2 else -drift)
        H.append(x + abs(rnd.gauss(0, 0.7)))
        L.append(x - abs(rnd.gauss(0, 0.7)))
        C.append(x)
    return H, L, C


CASES = [(seed, drift) for seed in range(4) for drift in (0.0, 0.3)]


@pytest.mark.parametrize("seed,drift", CASES)
def test_strokes_alternate_and_respect_gap(seed, drift):
    r = chan.analyze(*_random_walk(3000, seed, drift))
    pts = r.strokes
    assert len(pts) > 20
    for a, b in zip(pts, pts[1:]):
        assert a.is_top != b.is_top
        assert (b.p > a.p) == b.is_top  # 向上笔终于顶，顶高于底
        assert b.k - a.k >= 4  # 严格笔：中间至少一根独立K线


@pytest.mark.parametrize("seed,drift", CASES)
def test_peak_end_strokes_end_at_their_extreme(seed, drift):
    # 打开“笔的终点须是这一笔的最高/最低点”：每一笔中间都没有越过终点的合并K线
    H, L, C = _random_walk(3000, seed, drift)
    eng = chan.BiEngine(peak_end=True)
    for i, (h, l) in enumerate(zip(H, L)):
        eng.update(i, h, l)
    pts = eng.pts
    assert len(pts) > 20
    for a, b in zip(pts, pts[1:]):
        inner = range(a.k + 1, b.k)
        assert b.k - a.k >= 4 and a.is_top != b.is_top
        if b.is_top:
            assert max(eng.kh[j] for j in inner) <= b.p
        else:
            assert min(eng.kl[j] for j in inner) >= b.p


@pytest.mark.parametrize("seed,drift", CASES)
def test_segments_are_odd_strokes_and_alternate(seed, drift):
    H, L, C = _random_walk(3000, seed, drift)
    eng = chan.BiEngine()
    seg = chan.SegmentBuilder()
    last_ps = 0
    for i, (h, l) in enumerate(zip(H, L)):
        eng.update(i, h, l)
        last_ps -= eng.rolled  # 第77课回退删掉的端点
        if len(eng.pts) > last_ps:
            last_ps = len(eng.pts)
            seg.update(eng.pts, last_ps - 2)
        eng.lock = seg.ends[-1] if seg.ends else -1  # 已划入线段的端点不能再回退
    ends = seg.ends
    assert len(ends) >= 3
    for a, b in zip(ends, ends[1:]):
        assert b - a >= 3 and (b - a) % 2 == 1  # 线段至少三笔、笔数为奇数
        assert eng.pts[a].is_top != eng.pts[b].is_top
    # 线段不会长期卡住
    assert len(eng.pts) - 1 - ends[-1] < 60


@pytest.mark.parametrize("seed,drift", CASES)
def test_centers_are_valid_overlaps(seed, drift):
    r = chan.analyze(*_random_walk(3000, seed, drift))
    for lv, z in ((r.bi_level, r.strokes), (r.seg_level, r.segments)):
        for c in lv.zss:
            assert c.zg > c.zd
            assert c.gg >= c.zg and c.dd <= c.zd
            assert c.cnt == c.i1 - c.i0 + 1 >= 3
            for i in range(c.i0, c.i1 + 1):  # 每段次级别走势都与中枢区间重叠
                lo, hi = sorted((z[i].p, z[i + 1].p))
                assert hi > c.zd and lo < c.zg


def test_signals_sit_on_matching_endpoints():
    r = chan.analyze(*_random_walk(6000, 3, 0.15))
    assert r.signals
    tops = {p.b for p in r.strokes if p.is_top}
    bottoms = {p.b for p in r.strokes if not p.is_top}
    for s in r.signals:
        assert s.bar in (bottoms if s.kind.endswith("买") else tops)


def test_inclusion_merge_up_and_down():
    eng = chan.BiEngine()
    for i, (h, l) in enumerate([(10, 9), (12, 10), (11.5, 10.5), (11, 8), (9, 7)]):
        eng.update(i, h, l)
    # 第3根被第2根包含（向上）→ 合并为 [10.5, 12]；之后出现顶分型
    assert eng.last_fx is not None and eng.last_fx.is_top
    assert eng.last_fx.p == 12 and eng.last_fx.b == 1


def test_third_class_signals_carry_reference_center():
    h, l, c = chan.synthetic(6000, seed=3)
    r = chan.analyze(h, l, c)
    threes = [s for s in r.signals if "3" in s.kind]
    assert threes
    for s in threes:
        assert s.note.startswith("参考 ")
        zd, zg = (float(x) for x in s.note.split()[1].split("–"))
        assert zd < zg
        # 买点回抽低点在 ZG 之上，卖点反抽高点在 ZD 之下
        assert s.price > zg if s.kind.endswith("买") else s.price < zd
    assert all("参考" not in s.note for s in r.signals if "3" not in s.kind)


def test_signals_carry_theoretical_stop():
    h, l, c = chan.synthetic(6000, seed=3)
    r = chan.analyze(h, l, c)
    for s in r.signals:
        buy = s.kind.endswith("买")
        assert s.stop == s.stop  # 不是 NaN
        # 止损在买点下方（含等于：1买/盘背买止损就是买点本身）
        assert s.stop <= s.price if buy else s.stop >= s.price
        if s.kind in ("1买", "1卖", "盘背买", "盘背卖"):
            assert s.stop == s.price
        if s.kind in ("3买", "3卖"):
            zd, zg = (float(x) for x in s.note.split()[1].split("–"))
            assert s.stop == pytest.approx(zg if buy else zd, abs=0.01)


def test_dif_mode_only_adds_first_class_points():
    h, l, c = chan.synthetic(6000, seed=2)
    pick = lambda r: {(s.level, s.kind, s.bar) for s in r.signals if s.kind in ("1买", "1卖")}
    only_area = pick(chan.analyze(h, l, c, div_mode="area"))
    either = pick(chan.analyze(h, l, c, div_mode="area_or_dif"))
    assert only_area and only_area <= either


def test_stroke_price_rule_uses_whole_fractal_bar():
    h, l, c = chan.synthetic(4000, seed=4)
    pts = chan.analyze(h, l, c).strokes
    for a, b in zip(pts, pts[1:]):
        # 第77课：顶分型最高K线的区间要有一部分高于底分型最低K线的区间
        top, bot = (b, a) if b.is_top else (a, b)
        assert top.p > bot.o and bot.p < top.o


def test_trend_centers_start_against_trend_direction():
    # 第18、20课：下跌中的中枢从向上那段开始（起点是底），上涨中的中枢从向下那段开始
    for seed in range(1, 4):
        h, l, c = chan.synthetic(6000, seed=seed)
        r = chan.analyze(h, l, c)
        z = r.strokes
        for zs in r.bi_level.zss:
            if zs.rel == -1:
                assert not z[zs.i0].is_top
            elif zs.rel == 1:
                assert z[zs.i0].is_top


def test_optional_filters_only_remove_first_class_points():
    h, l, c = chan.synthetic(6000, seed=2)
    pick = lambda r: {(s.level, s.bar) for s in r.signals if s.kind in ("1买", "1卖")}
    loose = pick(chan.analyze(h, l, c))  # 默认：第37课的两项检查都关闭
    strict = pick(chan.analyze(h, l, c, need3=True, same_lvl=True))
    assert strict and strict <= pick(chan.analyze(h, l, c, need3=True)) <= loose
    assert strict <= pick(chan.analyze(h, l, c, same_lvl=True)) <= loose
    assert pick(chan.analyze(h, l, c, zero_axis=True)) <= loose


def test_first_class_target_and_small_to_big_second_class():
    found_small = False
    for seed in range(1, 4):
        h, l, c = chan.synthetic(6000, seed=seed)
        for s in chan.analyze(h, l, c).signals:
            buy = s.kind.endswith("买")
            if s.kind in ("1买", "1卖"):
                # 第29课：背驰后至少触及最后中枢的 DD（1卖：GG）；目标在买点上方 / 卖点下方
                assert s.target > s.price if buy else s.target < s.price
            if s.kind.startswith("小转大"):
                found_small = True
                assert s.stop < s.price if buy else s.stop > s.price
    assert found_small


def test_ma_kisses_and_gaps():
    h, l, c = chan.synthetic(3000, seed=1)
    kinds = {k.split("·")[0] for _, k in chan.ma_kisses(h, l, c)}
    assert {"湿吻", "唇吻", "飞吻"} <= kinds
    H = [10, 11, 13.5, 14, 12, 11, 15]
    L = [9, 10, 12.5, 12, 10.5, 10, 14]
    C = [9.5, 10.5, 13, 13, 11, 10.5, 14.5]
    g = chan.gaps(H, L, C, min_atr=0.0, wait=10)
    assert g[0].up and g[0].lo == 11 and g[0].hi == 12.5
    assert g[0].fill_bar == 4 and g[0].kind.startswith("平势")


def test_upgraded_center_third_class():
    seen = 0
    for seed in range(1, 6):
        h, l, c = chan.synthetic(6000, seed=seed)
        r = chan.analyze(h, l, c)
        for s in r.signals:
            if s.kind.startswith("升级中枢3"):
                seen += 1
                zd, zg = (float(x) for x in s.note.split()[1].split("–"))
                if s.kind.endswith("买"):
                    assert s.price > zg and s.stop == pytest.approx(zg, abs=0.01)
                else:
                    assert s.price < zd and s.stop == pytest.approx(zd, abs=0.01)
    assert seen


def test_small_to_big_ratio_only_adds_points():
    h, l, c = chan.synthetic(6000, seed=3)
    pick = lambda r: {(s.level, s.bar) for s in r.signals if s.kind.startswith("小转大")}
    strict = pick(chan.analyze(h, l, c, small_ratio=1.0))
    loose = pick(chan.analyze(h, l, c, small_ratio=0.5))
    assert strict and strict <= loose


# ─────────── 手工构造的走势（z 为走势端点，价格与 K 线序号；面积按经过的K线数计）───────────


def _zz(first_top, pts):
    return [chan.Pt((i % 2 == 0) == first_top, p, b, b) for i, (p, b) in enumerate(pts)]


def _bars_area(b1, b2, up):
    return float(b2 - b1)


# a + A + b + B + c：A=[91,94]，B=[81,84] 下跌；c 段 84→70→75→65，75 是对 B 的第三类卖点
_DOWN = [(100, 0), (90, 10), (95, 15), (91, 20), (94, 25), (80, 60), (85, 65), (81, 70), (84, 75), (70, 78), (75, 81), (65, 95)]


def _run(pts, first_top=True, **kw):
    z = _zz(first_top, pts)
    lv = chan.Level("t", _bars_area, **kw)
    lv.process(z, len(z) - 1)
    return z, lv


def test_trend_first_buy_needs_third_sell_inside_c():
    # 第37课：c 段含对 B 的第三类卖点才算趋势背驰；1买目标是最后中枢的 DD（第29课）
    z, lv = _run(_DOWN, need3=True)
    one = [s for s in lv.signals if s.kind == "1买"]
    assert [(s.bar, s.target) for s in one] == [(95, 80)]
    # c 段只有离开 B 的那一笔（B 仍在延续，没有 3卖）：按盘整背驰判断
    z = _zz(True, _DOWN[:9] + [(65, 85)])
    for need3, kind in ((True, "盘背"), (False, "1")):
        lv = chan.Level("t", _bars_area, need3=need3)
        lv.process(z, len(z) - 2)
        k, note, _ = lv.first_class(z, len(z) - 2, z[-1])
        assert k == kind
        assert ("未含对B的3卖" in note) == need3


# A 延伸到 9 段（高一级中枢）
_NINE = [(100, 0), (90, 10), (95, 12), (91, 14), (94, 16), (91.5, 18), (94.5, 20), (91.2, 22), (94.2, 24), (91.1, 26), (94.1, 28)]


def test_centers_of_different_levels_give_consolidation_divergence():
    # 第37课：A 延伸到 9 段（高一级），B 只有 3 段：不是同级别中枢，不算趋势背驰
    z, lv = _run(_NINE + _DOWN[5:], need3=True, same_lvl=True)
    assert [c.cnt for c in lv.zss] == [9, 3]
    assert not [s for s in lv.signals if s.kind == "1买"]
    pan = [s for s in lv.signals if s.kind == "盘背买" and s.bar == 95]
    assert pan and "级别不同" in pan[0].note
    # 关掉“A、B 须同级别”：同一处标回 1买
    z, lv = _run(_NINE + _DOWN[5:], need3=True, same_lvl=False)
    one = [s for s in lv.signals if s.bar == 95]
    assert [s.kind for s in one] == ["1买"] and "级别不同" not in one[0].note


def test_both_lesson37_switches_off_restore_first_and_second_buy():
    # A 是 9 段的中枢、c 段只有离开 B 的一笔：两项第37课检查都不满足。
    # 只要打开其中一项，就是盘背买、类2买；两项都关（默认），同一处标 1买，其后的回调标 2买
    pts = _NINE + _DOWN[5:9] + [(65, 85), (72, 90), (68, 95)]
    cases = [
        (dict(need3=True, same_lvl=True), "盘背买", "类2买", "级别不同"),
        (dict(same_lvl=True), "盘背买", "类2买", "级别不同"),
        (dict(need3=True), "盘背买", "类2买", "未含对B的3卖"),
        (dict(), "1买", "2买", ""),
    ]
    for kw, k1, k2, why in cases:
        z, lv = _run(pts, **kw)
        got = {s.bar: s for s in lv.signals}
        assert got[85].kind == k1 and got[95].kind == k2, kw
        assert (why in got[85].note) if why else ("第37课" not in got[85].note), kw


def test_second_buy_new_low_with_consolidation_divergence():
    # 第53课：1买后第一次回调创了新低，但力度比 1买前最后一段小（盘整背驰），仍是 2买，止损放在新低
    # 补查盘整背驰打开时也一样：末笔背驰比较的正是这两段，但这里按第53课是 2买，补查让位
    for extra in (False, True):
        z, lv = _run(_DOWN + [(72, 100), (63, 110)], extra_div=extra)
        two = [s for s in lv.signals if s.bar == 110]
        assert [(s.kind, s.stop) for s in two] == [("2买", 63)], extra
        assert "创新低·盘整背驰" in two[0].note


# 中枢 [56,59] 从下方进入；向下离开 58→45，回抽 52 不回中枢（3卖），再一笔跌到 40（第47课的“第二波”）
_BREAK = [(50, 0), (60, 10), (55, 20), (59, 30), (56, 40), (58, 45), (45, 75), (52, 80), (40, 90), (50, 100), (44, 110)]


def test_last_stroke_divergence_after_breaking_center_lesson47():
    # 中枢是从下方进入的，向下离开时没有同向的进入段可比，原来只是小转大候选；
    # 末笔 52→40（10 根）比前一向下笔 58→45（30 根）力度小：盘背买，目标是最后反弹处 52，其后回调标类2买
    z = _zz(False, _BREAK)
    on = chan.Level("t", _bars_area, extra_div=True)
    on.process(z, len(z) - 1)
    got = {s.bar: s for s in on.signals}
    assert got[90].kind == "盘背买" and "第47课" in got[90].note
    assert (got[90].stop, got[90].target) == (40, 52)
    assert got[110].kind == "类2买"
    # 关掉补查：只剩小转大
    off = chan.Level("t", _bars_area)
    off.process(z, len(z) - 1)
    got = {s.bar: s for s in off.signals}
    assert 90 not in got and got[110].kind == "小转大2买"


# 中枢 [62,68] 从下方进入，一直延伸；从 72（线段起点）向下：进入笔 72→61（30 根），
# 段内中枢 [63,65]，离开笔 65→50（20 根）跌破中枢 DD
_INNER = [(50, 0), (70, 10), (60, 20), (68, 30), (62, 40), (72, 50), (61, 80), (66, 85), (63, 90), (65, 95), (50, 115)]


def test_divergence_around_center_inside_current_segment_lesson61():
    z = _zz(False, _INNER)
    lv = chan.Level("t", _bars_area, extra_div=True)
    lv.seg_start = 5
    lv.process(z, len(z) - 2)
    k, note, cand = lv.first_class(z, len(z) - 2, z[-1])
    assert (k, cand) == ("盘背", False) and "段内中枢" in note
    # 不知道线段起点时只看末笔：65→50 比 66→63 力度大，没有背驰
    lv.seg_start = -1
    assert lv.first_class(z, len(z) - 2, z[-1]) == ("", "", True)


def test_lesson44_third_buy_of_center_before_first_buy():
    # 第44课：1买之前的最后一个中枢 B=[81,84]，之后回到 84 之上且回调不破 84 → 大转折的必要条件
    z, lv = _run(_DOWN + [(72, 100), (68, 105), (88, 115), (86, 120)])
    s = [x for x in lv.signals if x.bar == 120]
    assert s and s[0].kind == "3买"
    assert "第44课" in s[0].note and "81.00–84.00" in s[0].note


def test_regular_third_buy_on_upgraded_center_is_a_switch():
    # 第33课：延伸到 9 段的中枢已升级。默认仍按笔级别标单笔离开、单笔回抽的 3买，小字注明“≥9段”；
    # 关掉 plain3 则只按升级中枢3买判断，这里不标
    up9 = [(90, 10), (95, 12), (91, 14), (94, 16), (91.5, 18), (94.5, 20), (91.2, 22), (94.2, 24), (91.1, 26), (94.1, 28), (91.3, 30), (99, 40), (96, 45)]
    z, lv = _run(up9, first_top=False, plain3=False)
    assert lv.zss[0].cnt >= 9
    assert not [s for s in lv.signals if s.kind == "3买"]
    z, lv = _run(up9, first_top=False)
    three = [s for s in lv.signals if s.kind == "3买"]
    assert [s.bar for s in three] == [45]
    assert "≥9段" in three[0].note and three[0].stop == lv.zss[0].zg


def test_leaving_move_removed_recomputes_expansion_and_trend():
    # 离开段 82→92 曾把 B 的 GG 抬到 92（与 A 的 [DD,GG] 重叠）；它被移出中枢后，扩张标记与趋势关系按新的 GG 重算
    pts = _DOWN[:9] + [(82, 80), (92, 85), (86, 90)]
    z, lv = _run(pts, strict=True)
    b = lv.zss[1]
    assert (b.cnt, b.gg, b.ex, b.rel, b.done) == (4, 85, False, -1, True)


def _bars(mids):
    return [m + 0.5 for m in mids], [m - 0.5 for m in mids], list(mids)


# x=15.5 顶 → pp=9.5 底 → lp=15 顶 → 离 lp 只有两根K线就出现比 pp 更低的底 8.5 → 再出比 lp 更高的顶 16.5
_ROLL = [10, 11, 12, 13, 14, 15, 14, 13, 12, 11, 10, 11, 12, 13, 14, 14.5, 12, 9, 10, 11, 12, 13, 14, 16, 15]


def test_stroke_rolls_back_to_lower_bottom_lesson77():
    # 第77课：“一个底不经过一个顶后就有一个更低的底，这是最典型的笔没完成的情况。”
    H, L, C = _bars(_ROLL)
    r = chan.analyze(H, L, C)
    assert [(p.b, p.p) for p in r.strokes] == [(5, 15.5), (17, 8.5), (23, 16.5)]
    assert r.bi_level.next_move == 1  # 撤回 x→pp 后，按 x→8.5 重新处理


# 底 8.5 之后两根K线就冲到 13.5（离底太近，不成笔），回落后再涨到 13.0 才够间隔；之后跌到 9.0、再涨到 15.0
_SPIKE = [12, 13, 14, 13, 12, 11, 10, 9, 10, 13, 11, 10.5, 11, 12, 12.5, 11.5, 11, 10, 9.5, 10.5, 11.5, 12.5, 13.5, 14.5, 13.5]


def test_stroke_end_must_be_extreme_switch():
    H, L, C = _bars(_SPIKE)
    # 默认（按原文）：8.5 → 13.0 成笔，尽管笔中间有更高的 13.5
    off = chan.analyze(H, L, C)
    assert [(p.b, p.p) for p in off.strokes] == [(2, 14.5), (7, 8.5), (14, 13.0), (18, 9.0), (23, 15.0)]
    # 打开“笔的终点须是这一笔的最高/最低点”：13.0 不是这一笔的最高点，不成笔，9.0 也就不是端点；到 15.0 才成笔
    on = chan.analyze(H, L, C, peak_end=True)
    assert [(p.b, p.p) for p in on.strokes] == [(2, 14.5), (7, 8.5), (23, 15.0)]


def test_pen_state_follows_price_beyond_last_point():
    # 第91课：价格已越过最后的顶、新的顶分型还没出现 → 仍是向上笔延伸
    H, L, C = _bars(_ROLL + [17])
    r = chan.analyze(H, L, C)
    assert r.strokes[-1].is_top and r.state == (1, 1)


@pytest.mark.parametrize("peak_end", [False, True])
@pytest.mark.parametrize("seed", [1, 2, 3, 13, 25])
def test_incremental_levels_match_batch_after_rollbacks(seed, peak_end, monkeypatch):
    # 回退撤回之后，笔层级的中枢与买卖点、线段端点、线段层级的中枢与买卖点，
    # 都应与按最终笔一次性重算的结果完全一致（种子 13：回退改掉了线段划分看过的笔端点；
    # 种子 25：线段被延续撤销后，已交给线段层级的那段又成了最后一段）
    h, l, c = chan.synthetic(8000, seed=seed)
    # “当前线段起点”是笔层级的外部输入（段内中枢补查用）：记下主流程里每段走势最后一次判断时用的值。
    # 回退时线段划分也撤回了最近一次更新，所以它等于把最终的笔逐个交给线段划分、到这段走势起点时的线段起点
    used = {}
    step = chan.Level.step

    def rec(self, z, m):
        if self.track:
            used[m] = self.seg_start
        return step(self, z, m)

    monkeypatch.setattr(chan.Level, "step", rec)
    r = chan.analyze(h, l, c, peak_end=peak_end)
    seg = chan.SegmentBuilder()
    start = {}
    for last in range(len(r.strokes) - 1):
        seg.update(r.strokes, last)
        start[last] = seg.ends[-1]
    assert [r.strokes[k].b for k in seg.ends] == [p.b for p in r.segments]
    lv = chan.Level("笔", chan.macd_area_fn(c), extra_div=True)
    for m in range(len(r.strokes) - 2):
        assert used[m] == start[m]
        lv.seg_start = start[m]
        lv.process(r.strokes, m + 1)
    strip = lambda n: n.replace(" 区间套·段背驰", "").replace("区间套·段背驰", "")
    key = lambda s: (s.kind, s.bar, s.price, s.stop, strip(s.note), s.target if s.target == s.target else None)
    assert [key(s) for s in r.bi_level.signals] == [key(s) for s in lv.signals]
    assert any("第47课" in s.note for s in lv.signals) and any("第61课" in s.note for s in lv.signals)
    zkey = lambda z: (z.i0, z.i1, z.cnt, z.rel, z.ex, z.done)
    assert [zkey(z) for z in r.bi_level.zss] == [zkey(z) for z in lv.zss]
    # 线段层级只处理不会再被撤销的线段（SegmentBuilder.locked）；区间套的试算不改变它的状态
    ls = chan.Level("段", chan.macd_area_fn(c))
    ls.process(r.segments, seg.locked())
    assert [key(s) for s in r.seg_level.signals] == [key(s) for s in ls.signals]
    assert [zkey(z) for z in r.seg_level.zss] == [zkey(z) for z in ls.zss]


def test_segment_builder_undo_and_locked_ends():
    # undo 撤回最近一次 update；locked() 只增不减，它之前（含）的线段端点不再变化：
    # 交给线段层级的线段不会因延续（第78课）而被撤销
    h, l, c = chan.synthetic(8000, seed=13)
    pts = chan.analyze(h, l, c).strokes
    seg = chan.SegmentBuilder()
    k0, pops = -1, 0
    for last in range(len(pts) - 1):
        before = (list(seg.ends), seg.min_h)
        seg.update(pts, last)
        after = (list(seg.ends), seg.min_h)
        seg.undo()
        assert (seg.ends, seg.min_h) == before
        seg.update(pts, last)
        assert (seg.ends, seg.min_h) == after
        pops += len(seg.ends) < len(before[0])
        k = seg.locked()
        assert k >= k0 and seg.ends[: k0 + 1] == before[0][: k0 + 1]
        k0 = k
    assert pops  # 确实出现过线段被延续撤销
