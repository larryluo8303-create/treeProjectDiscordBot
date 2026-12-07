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
def test_segments_are_odd_strokes_and_alternate(seed, drift):
    H, L, C = _random_walk(3000, seed, drift)
    eng = chan.BiEngine()
    seg = chan.SegmentBuilder()
    last_ps = 0
    for i, (h, l) in enumerate(zip(H, L)):
        eng.update(i, h, l)
        if len(eng.pts) > last_ps:
            last_ps = len(eng.pts)
            seg.update(eng.pts, last_ps - 2)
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
    base = pick(chan.analyze(h, l, c))
    assert pick(chan.analyze(h, l, c, need3=True)) <= base
    assert pick(chan.analyze(h, l, c, zero_axis=True)) <= base


def test_first_class_target_and_small_to_big_second_class():
    found_small = False
    for seed in range(1, 4):
        h, l, c = chan.synthetic(6000, seed=seed)
        for s in chan.analyze(h, l, c).signals:
            buy = s.kind.endswith("买")
            if s.kind in ("1买", "1卖"):
                # 第29课：背驰后至少回到最后中枢；目标在买点上方 / 卖点下方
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
