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
    assert all(s.note == "" for s in r.signals if "3" not in s.kind)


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
