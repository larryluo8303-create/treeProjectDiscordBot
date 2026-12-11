"""缠论·递归结构 —— Python 参考实现（与 chan_theory.pine 的算法一一对应）

依据缠中说禅《教你炒股票108课》：
    K线包含处理 → 分型 → 笔 → 线段（特征序列）→ 中枢 → 走势类型 → 背驰 → 三类买卖点

递归（第35、84、101课）：
    f1(a0)=a1 ：K线 → 分型 → 笔 → 线段                     （启动规则）
    f2(an)=an+1：三段次级别走势重叠 → 中枢 → 走势类型        （递推规则）
    `Level.process` 就是 f2：先作用于笔序列（笔中枢/类中枢），
    再作用于线段序列（线段中枢/本级别中枢），
    再以线段级别第一类买卖点为走势类型端点作用一次（更高一级）。
另含：理论止损与第29课目标、小转大2买（第53课）、第44课大转折条件、区间套（第27、61课）、
均线吻（第11–15课）、缺口三分类（第77课）。

只依赖标准库。用法：
    python pine/chan_reference.py                 # 随机行情演示
    python pine/chan_reference.py data.csv        # CSV 需含 high, low, close 三列（不区分大小写）
"""

from __future__ import annotations

import copy
import csv
import random
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

# ═══════════════════════════ 数据结构 ═══════════════════════════


@dataclass
class KBar:
    """合并后的K线"""

    h: float
    l: float
    hb: int  # 高点所在原始K线序号
    lb: int  # 低点所在原始K线序号
    dir: int  # 相对前一根合并K线的方向：1 向上，-1 向下


@dataclass
class Pt:
    """分型 / 笔端点 / 线段端点"""

    is_top: bool
    p: float
    b: int  # 原始K线序号
    k: int  # 合并K线序号
    o: float = float("nan")  # 分型中间那根K线的另一端：顶分型为其低点，底分型为其高点


@dataclass
class ZS:
    """中枢：由走势 i0..i1 构成（走势 i 指 z[i] → z[i+1]）"""

    i0: int
    i1: int
    zg: float
    zd: float
    gg: float
    dd: float
    cnt: int = 3  # 构成中枢的次级别走势段数；≥9 即升级（第33课）
    rel: int = 0  # 与前一中枢关系：1 上涨，-1 下跌，0 扩展/首个（第20课）
    ex: bool = False  # 与前一中枢 [DD,GG] 重叠 → 中枢扩张（与趋势标准无关）
    done: bool = False


@dataclass
class Signal:
    kind: str  # 1买 2买 3买 2/3买 盘背买 / 卖点同理
    level: str  # "笔" 或 "段"
    bar: int
    price: float
    stop: float = float("nan")  # 理论止损位（见 Level._eval_signals）
    note: str = ""  # 小字说明：3买/3卖参考中枢、穿越、第44课条件、中枢扩张、区间套等
    target: float = float("nan")  # 第29课：背驰后的反弹一定触及最后中枢的 DD（1卖后的回落触及 GG）


# ═══════════════════════════ 笔：包含 → 分型 → 笔 ═══════════════════════════


class BiEngine:
    """逐根K线更新的笔引擎（第62、65、77课）"""

    def __init__(self, min_gap: int = 4, peak_end: bool = False):
        # min_gap=4：顶底分型之间至少 1 根独立K线（严格笔）；3：新笔
        self.min_gap = min_gap
        # 可选（默认关闭，书里没有这一条）：笔的终点须是这一笔的最高 / 最低点
        self.peak_end = peak_end
        self.ks: List[KBar] = []  # 只保留最近 3 根合并K线
        self.k_count = 0
        self.pts: List[Pt] = []  # 笔端点；最后一个可能继续延伸
        self.last_fx: Optional[Pt] = None
        # 全部合并K线的高低点及其所在原始K线：第77课回退时要用
        self.kh: List[float] = []
        self.kl: List[float] = []
        self.khb: List[int] = []
        self.klb: List[int] = []
        self.lock = -1  # 序号不超过 lock 的端点已交给中枢 / 线段，不能再回退
        self.rolled = 0  # 本根K线回退（删掉）的端点数

    def _ext(self, k0: int, k1: int, top: bool) -> Tuple[int, float]:
        """合并K线 (k0, k1) 之间（不含两端）的最高点(top)或最低点：(序号, 价格)；没有则 (-1, nan)"""
        best, bv = -1, float("nan")
        for j in range(k0 + 1, k1):
            v = self.kh[j] if top else self.kl[j]
            if best < 0 or (v > bv if top else v < bv):
                best, bv = j, v
        return best, bv

    def _end_ok(self, k0: int, k1: int, top: bool, p: float) -> bool:
        """peak_end 打开时：合并K线 k0、k1 之间没有越过终点 p 的K线（向上笔的终点是最高点，向下笔是最低点）"""
        if not self.peak_end:
            return True
        j, v = self._ext(k0, k1, top)
        return j < 0 or (v <= p if top else v >= p)

    def _try_push(self, f: Pt) -> None:
        """f 与最后一个端点异类：能成笔就作为新端点"""
        lp = self.pts[-1]
        # 间隔足够；顶分型最高K线的区间要有一部分高于底分型最低K线的区间（第77课）
        far_enough = f.k - lp.k >= self.min_gap
        price_ok = f.p > lp.o if f.is_top else f.p < lp.o
        if far_enough and price_ok and self._end_ok(lp.k, f.k, f.is_top, f.p):
            self.pts.append(f)

    def _add_fx(self, f: Pt) -> None:
        self.last_fx = f
        if not self.pts:
            self.pts.append(f)
            return
        lp = self.pts[-1]
        if f.is_top != lp.is_top:
            self._try_push(f)
            return
        if not (f.p > lp.p if f.is_top else f.p < lp.p):
            return
        # 同类分型更极端：这一笔要延伸到 f（顶取更高、底取更低）。
        # 第77课：“一个底不经过一个顶后就有一个更低的底，这是最典型的笔没完成的情况。”
        # 若 lp 之后出现过比这一笔起点 pp 更低的底，就不能直接延伸：上一笔其实没有完成，
        # 删掉 lp，把 pp 换成那个更低的底，f 再与它重新成笔
        n = len(self.pts)
        if n >= 3 and n - 2 > self.lock:
            pp, x = self.pts[-2], self.pts[-3]
            j, v = self._ext(lp.k, f.k, not f.is_top)
            if j >= 0 and (v < pp.p if f.is_top else v > pp.p):
                nb = Pt(not f.is_top, v, self.klb[j] if f.is_top else self.khb[j], j, self.kh[j] if f.is_top else self.kl[j])
                # 删掉 lp 后，x 仍须是 x→nb 这一笔起点处的极值（中间不能有越过 x 的K线），
                # 两端也仍要满足成笔的价格条件
                j2, v2 = self._ext(x.k, j, f.is_top)
                x_ok = j2 < 0 or (v2 <= x.p if f.is_top else v2 >= x.p)
                top, bot = (x, nb) if f.is_top else (nb, x)
                if x_ok and top.p > bot.o and bot.p < top.o and self._end_ok(x.k, j, not f.is_top, v):
                    self.pts.pop()
                    self.pts[-1] = nb
                    self.rolled += 1
                    self._try_push(f)
                    return
        self.pts[-1] = f

    def update(self, i: int, hi: float, lo: float) -> None:
        self.rolled = 0
        if not self.ks:
            self.ks.append(KBar(hi, lo, i, i, 1))
            self.k_count = 1
            self.kh.append(hi)
            self.kl.append(lo)
            self.khb.append(i)
            self.klb.append(i)
            return
        lk = self.ks[-1]
        if (hi <= lk.h and lo >= lk.l) or (hi >= lk.h and lo <= lk.l):
            # 包含：向上取高高，向下取低低；按顺序逐根合并
            if lk.dir == 1:
                if hi > lk.h:
                    lk.hb = i
                if lo > lk.l:
                    lk.lb = i
                lk.h, lk.l = max(lk.h, hi), max(lk.l, lo)
            else:
                if hi < lk.h:
                    lk.hb = i
                if lo < lk.l:
                    lk.lb = i
                lk.h, lk.l = min(lk.h, hi), min(lk.l, lo)
            self.kh[-1], self.kl[-1], self.khb[-1], self.klb[-1] = lk.h, lk.l, lk.hb, lk.lb
            return
        self.kh.append(hi)
        self.kl.append(lo)
        self.khb.append(i)
        self.klb.append(i)
        self.ks.append(KBar(hi, lo, i, i, 1 if hi > lk.h else -1))
        self.k_count += 1
        self.ks = self.ks[-3:]
        if len(self.ks) == 3:
            a, b, c = self.ks
            if b.h > a.h and b.h > c.h:
                self._add_fx(Pt(True, b.h, b.hb, self.k_count - 2, b.l))
            elif b.l < a.l and b.l < c.l:
                self._add_fx(Pt(False, b.l, b.lb, self.k_count - 2, b.h))

    def state(self) -> Tuple[int, int]:
        """笔定理（第91课）：当下状态 (方向, 0=分型构造中 / 1=延伸中)"""
        if not self.pts:
            return 0, 0
        lp = self.pts[-1]
        kc = self.ks[-1]
        # 价格已越过最后一个端点：这一笔还在延伸，只是新的分型还没出现
        if (kc.h > lp.p) if lp.is_top else (kc.l < lp.p):
            return (1 if lp.is_top else -1), 1
        age = self.k_count - 1 - lp.k
        opp_fx = (
            self.last_fx is not None
            and self.last_fx.is_top != lp.is_top
            and self.last_fx.k > lp.k
        )
        if lp.is_top:
            d = 1 if age <= 1 else -1
        else:
            d = -1 if age <= 1 else 1
        s = 0 if age <= 1 else (0 if opp_fx else 1)
        return d, s


# ═══════════════════════════ 线段：特征序列（第67、71、77、78课）═══════════════════════════


def _sv(p: Sequence[Pt], i: int, sg: float) -> float:
    """统一到“向上线段”的符号域：向下线段把价格取负"""
    return sg * p[i].p


def _bottom_fx(p: Sequence[Pt], h: int, limit: int, sg: float) -> bool:
    """第二种情况：h 之后反向线段的特征序列（向上笔）需出现底分型（严格包含处理）"""
    mh: List[float] = []
    ml: List[float] = []
    d = -1
    k = h + 1
    while k + 1 <= limit:
        el, eh = _sv(p, k, sg), _sv(p, k + 1, sg)
        if not mh:
            mh.append(eh)
            ml.append(el)
        else:
            lh, ll = mh[-1], ml[-1]
            if (eh <= lh and el >= ll) or (eh >= lh and el <= ll):
                if d == 1:
                    mh[-1], ml[-1] = max(lh, eh), max(ll, el)
                else:
                    mh[-1], ml[-1] = min(lh, eh), min(ll, el)
            else:
                d = 1 if eh > lh else -1
                mh.append(eh)
                ml.append(el)
                if len(mh) >= 3 and ml[-2] < ml[-3] and ml[-2] < ml[-1]:
                    return True
        k += 2
    return False


def _check_end(p: Sequence[Pt], start: int, h: int, limit: int, sg: float) -> bool:
    """以 start 为起点、h 为假设终点的线段是否被确认"""
    if not (h - start >= 3 and h + 1 <= limit):
        return False
    # 转折点前的特征序列（向下笔），按向上规则处理包含，取最后一个元素
    lh: Optional[float] = None
    ll: Optional[float] = None
    j = start + 1
    while j <= h - 2:
        eh, el = _sv(p, j, sg), _sv(p, j + 1, sg)
        if lh is None or not ((eh <= lh and el >= ll) or (eh >= lh and el <= ll)):
            lh, ll = eh, el
        else:
            lh, ll = max(lh, eh), max(ll, el)
        j += 2
    # 转折点后的第一个元素；与前一元素之间不做包含处理（第71课）
    rl = _sv(p, h + 1, sg)
    gap = rl > lh
    # 后续元素与它按向上规则包含；出现更低元素即形成特征序列顶分型
    fx = False
    k = h + 2
    while k + 1 <= limit and not fx:
        e = _sv(p, k + 1, sg)
        if e < rl:
            fx = True
        else:
            rl = e
        k += 2
    if not fx:
        return False
    # 第一种情况（无缺口）直接确认；第二种情况（有缺口）还需第二特征序列出现分型
    return _bottom_fx(p, h, limit, sg) if gap else True


def scan_segment(p: Sequence[Pt], start: int, last: int, min_h: int = -1) -> int:
    """从 start 寻找线段终点。

    返回终点序号；-1 = 未完成；-2 = 不足三笔即被反向突破。
    min_h：终点必须在此序号之后（前一线段被判定为延续时使用，第78课）。
    """
    if start + 1 > last:
        return -1
    sg = -1.0 if p[start].is_top else 1.0
    v0 = _sv(p, start, sg)
    h = start + 1
    while True:
        hv = _sv(p, h, sg)
        nxt = brk = -1
        k = h + 1
        while k <= last and nxt < 0:
            v = _sv(p, k, sg)
            if (k - start) % 2 == 1:
                if v > hv:
                    nxt = k
            elif v < v0 and brk < 0:
                brk = k
            k += 1
        limit = nxt - 1 if nxt >= 0 else last
        eligible = h > min_h
        if eligible and _check_end(p, start, h, limit, sg):
            return h
        if eligible and brk >= 0:
            return h if h - start >= 3 else -2
        if nxt < 0:
            return -1
        h = nxt


class SegmentBuilder:
    """增量划分线段；每确认一个新笔端点调用一次 update"""

    def __init__(self) -> None:
        self.ends: List[int] = []  # 线段端点在笔端点序列中的序号
        self.min_h = -1
        self.snap: Optional[Tuple[int, int, int]] = None  # 最近一次 update 之前的 (端点数, 最后一个端点, min_h)

    def update(self, pts: Sequence[Pt], last: int) -> None:
        if last < 0:
            self.snap = None
            return
        # 一次 update 最多撤销原有的最后一个端点（撤销后 min_h 已设定，前面的端点不会再被撤销），
        # 只剩起点时可能把起点后移：记下端点数、最后一个端点和 min_h 就能撤回
        self.snap = (len(self.ends), self.ends[-1] if self.ends else -1, self.min_h)
        if not self.ends:
            self.ends.append(0)
        for _ in range(10):
            r = scan_segment(pts, self.ends[-1], last, self.min_h)
            if r >= 0:
                self.ends.append(r)
                self.min_h = -1
            elif r == -2 and len(self.ends) == 1:
                self.ends[0] += 1
            elif r == -2:
                # 新线段不足三笔就突破起点 → 前一线段没有结束，继续延续（第78课）
                self.min_h = self.ends.pop()
            else:
                break

    def undo(self) -> None:
        """撤回最近一次 update：第77课回退改掉的，正是它看过的最后一个笔端点（更早的端点已锁定，见 BiEngine.lock），
        它据此确认或撤销的线段端点、记下的 min_h 都不再成立；等新端点确认后重新 update"""
        if self.snap is None:
            return
        n, e, mh = self.snap
        del self.ends[n:]
        if n:
            if len(self.ends) < n:
                self.ends.append(e)
            self.ends[-1] = e
        self.min_h = mh
        self.snap = None

    def locked(self) -> int:
        """不会再被撤销的最后一个线段端点在 ends 中的序号；线段层级只处理到这里。
        最后一个端点只在新线段不足三笔就突破它时被撤销（第78课）；撤销过一次之后（min_h 已设定），
        下一个终点必须在 min_h 之后，离它已不止三笔，它就不会再被撤销"""
        return len(self.ends) - (1 if self.min_h >= 0 else 2)


# ═══════════════════════════ 中枢 / 走势类型 / 买卖点（递推规则 f2）═══════════════════════════

AreaFn = Callable[[int, int, bool], Optional[float]]


def _lvl(cnt: int) -> int:
    """中枢相对本层的级别：延伸到 9 段升一级，27 段再升一级（第33课）"""
    lv = 0
    while cnt >= 9:
        cnt //= 3
        lv += 1
    return lv


def _inner_center(z: Sequence[Pt], st: int, j: int) -> Optional[Tuple[int, int, float, float]]:
    """线段 z[st] → z[j]（j 为当下终点）内部的最后一个笔中枢，返回 (i, e, ZD, ZG)：笔 i..e（笔 k 指 z[k]→z[k+1]）。

    第一笔是进入段，中枢从第二笔开始（与线段反向）；三笔重叠成中枢，之后有重叠就延伸；
    中枢必须在最后一笔之前结束（最后一笔是离开段）。离开后从回抽那笔起找下一个。没有则返回 None。
    """
    best = None
    i = st + 1
    while i + 2 <= j - 2:
        hi = [max(z[k].p, z[k + 1].p) for k in (i, i + 1, i + 2)]
        lo = [min(z[k].p, z[k + 1].p) for k in (i, i + 1, i + 2)]
        zg, zd = min(hi), max(lo)
        if zg > zd:
            e = i + 2
            while e + 1 <= j - 2 and max(z[e + 1].p, z[e + 2].p) > zd and min(z[e + 1].p, z[e + 2].p) < zg:
                e += 1
            best = (i, e, zd, zg)
            i = e + 2
        else:
            i += 2
    return best


class Level:
    """一个递归层级：对一条“次级别走势”折线计算中枢、走势类型与买卖点"""

    def __init__(
        self,
        tag: str,
        area: AreaFn,
        pan_bei: bool = True,
        strict: bool = False,
        div_mode: str = "area_or_dif",
        need3: bool = False,
        zero_axis: bool = False,
        small_ratio: float = 0.5,
        track: bool = False,
        same_lvl: bool = False,
        plain3: bool = True,
        extra_div: bool = False,
    ):
        # strict=True：前后中枢 [DD,GG] 都不重叠才算趋势（第20课 中枢中心定理二）；
        #       False：[ZD,ZG] 不重叠即可（宽松，常见于缠论软件），此时遇到 [DD,GG] 重叠会在1买上注明
        self.tag = tag
        self.strict = strict
        self.area = area
        # div_mode："area" 只比 MACD 柱面积；"area_or_dif" 面积缩小或 DIF（黄白线）不创新低/新高即可（第24、25课）
        self.div_mode = div_mode
        self.dif_ext = getattr(area, "dif_ext", None)
        self.dif_at = getattr(area, "dif_at", None)
        # 第37课（可选，默认关闭以多出 1买/2买）：c 段必须包含对 B 中枢的第三类买卖点，否则按 B 的盘整背驰处理
        self.need3 = need3
        # 第37课（可选，默认关闭）：A、B 须是同级别中枢，否则只是较大中枢的震荡，最多是盘整背驰
        self.same_lvl = same_lvl
        # 延伸 ≥9 段的中枢（第33课已升级）：True（默认）仍按笔级别标单笔离开、单笔回抽的 3买，小字注明“≥9段”；
        # False 只按升级中枢3买（线段大小的离开段、回调段）判断
        self.plain3 = plain3
        # 补查盘整背驰（笔层级默认打开）：已跌破最后中枢、创新低，却没有 1买/盘背买 时，
        # 再看当前线段内部的中枢（第61课）和末笔背驰（第47课）。seg_start = 当前线段起点（笔端点序号）
        self.extra_div = extra_div
        self.seg_start = -1
        self.x_target = float("nan")  # 末笔背驰的目标：下跌最后一个反弹处（第47课）
        self.zero_axis = zero_axis  # 第15、24课：B 中枢把黄白线拉回 0 轴附近，一买在 0 轴下形成
        self.pan_bei = pan_bei
        # 小转大：创新低后的第一笔反弹至少收回最后一段下跌的比例才算次级别已转折；1.0 = 必须越过那一段的起点
        self.small_ratio = small_ratio
        self.zss: List[ZS] = []
        self.next_move = 0
        # 中枢的第一段须与进入它的走势反向：下跌中的中枢从向上那段开始（第18、20课）
        # 第一段走势视为进入段，所以从走势 1 开始找；之后保持奇偶，每次跳 2
        self.search_from = 1
        self.has_cur = False
        self.b1 = -1  # 最近一次第一类买点（或盘整背驰买点）的端点序号
        self.s1 = -1
        self.b1_lei = False  # True = 来自盘整背驰，其后的二类点标“类2买”
        self.s1_lei = False
        self.b0 = -1  # 小转大候选：创新低但本级别没有背驰的端点（第53课）
        self.s0 = -1
        # 升级中枢（延伸 ≥9 段，第33课）的第三类买卖点：离开段、回调段都至少三段（线段大小）
        self.u_idx = -1  # 正在跟踪的升级中枢序号
        self.u_state = 0  # 0 等待回调，1 已标记（回调进行中），2 结束（已不是第一次回调或已跌回中枢）
        self.u_t = -1  # 已标记的那次回调起点（离开段的极值点）
        self.u_sig: Optional[Signal] = None
        self.signals: List[Signal] = []
        # 第44课：第一类买卖点之前的最后一个中枢 c`；它出现第三类买卖点，是小级别转折引发大级别转折的必要条件
        # (中枢序号, ZD, ZG, 1买低点 / 1卖高点)；再跌破 1买低点即停止跟踪
        self.b44: Optional[Tuple[int, float, float, float]] = None
        self.s44: Optional[Tuple[int, float, float, float]] = None
        # 第77课回退笔端点时，撤回最后一段走势的处理（只有笔层级需要）
        self.track = track
        self.snap = None

    # —— f2：依次处理已完成的次级别走势 ——
    def process(self, z: Sequence[Pt], last: int) -> None:
        while self.next_move <= last - 1:
            if self.track:
                self.snap = self.snapshot()
            self.step(z, self.next_move)

    def step(self, z: Sequence[Pt], m: int) -> None:
        self._eval_signals(z, m)  # 用处理该走势之前的中枢状态判断
        self._update_zs(z, m)
        self._upgraded_third(z, m)
        self.next_move += 1

    _NOT_SCALAR = ("zss", "signals", "area", "dif_ext", "dif_at", "snap")

    def snapshot(self):
        """记下处理下一段走势之前的状态，供 undo 撤回"""
        sc = {k: v for k, v in self.__dict__.items() if k not in self._NOT_SCALAR}
        cur = copy.copy(self.zss[-1]) if self.zss else None
        u = (self.u_sig, self.u_sig.bar, self.u_sig.price) if self.u_sig is not None else None
        return sc, len(self.zss), cur, len(self.signals), u

    def undo(self, snap=None) -> bool:
        """撤回到 snapshot 时的状态：删掉之后产生的中枢与买卖点，恢复被改动的中枢"""
        snap = snap if snap is not None else self.snap
        if snap is None:
            return False
        sc, n, cur, ns, u = snap
        del self.signals[ns:]
        del self.zss[n:]
        if cur is not None:
            self.zss[n - 1].__dict__.update(cur.__dict__)
        if u is not None:
            u[0].bar, u[0].price = u[1], u[2]
        self.__dict__.update(sc)
        self.snap = None
        return True

    def _upgraded_third(self, z: Sequence[Pt], m: int) -> None:
        """升级中枢的第三类买卖点（第20、33课）。

        中枢延伸到 9 段即升级为高一级中枢，它的三买要用高一级的次级别走势来判断：
        离开段、回调段都至少三段（线段大小）；回调低点不跌破 ZG；只认离开后的第一次回调。
        在线段被特征序列正式确认之前就给出提示；同一次回调继续创新低（仍在 ZG 之上）时，标记移到新低点。
        """
        k = next((i for i in range(len(self.zss) - 1, -1, -1) if self.zss[i].cnt >= 9 and self.zss[i].done), -1)
        if k < 0:
            return
        if k != self.u_idx:
            self.u_idx, self.u_state, self.u_t, self.u_sig = k, 0, -1, None
        if self.u_state == 2:
            return
        U = self.zss[k]
        e = U.i1 + 1  # 升级中枢最后一段的终点 = 离开段起点
        idx = m + 1
        P = z[idx]
        if idx <= e:
            return
        up = not z[e].is_top  # 中枢结束于底 → 向上离开
        q = 1.0 if up else -1.0  # q*价格 越大 = 离中枢越远
        edge = U.zg if up else U.zd
        # 离开后任何一次回抽回到中枢（跌破 ZG / 升破 ZD）→ 中枢没有被破坏，不再找三买
        if any(q * z[j].p <= q * edge for j in range(e + 1, idx + 1) if z[j].is_top != up):
            self.u_state = 2
            return
        if P.is_top == up:
            # 离开方向上的新极值：已标记的那次回调结束，后面的回调不是第一次
            if self.u_state == 1 and q * P.p > q * z[self.u_t].p:
                self.u_state = 2
            return
        far = [j for j in range(e + 1, idx) if z[j].is_top == up]
        if not far:
            return
        t = max(far, key=lambda j: q * z[j].p)  # 离开段的极值点
        if q * z[t].p <= q * edge or t - e < 3 or idx - t < 3:
            return  # 离开段、回调段都要至少三段
        if any(q * z[j].p < q * P.p for j in range(t + 1, idx) if z[j].is_top != up):
            return  # P 不是这次回调的最低点
        if self.u_state == 0:
            side = "买" if up else "卖"
            note = f"参考 {U.zd:.2f}–{U.zg:.2f} (≥9段升级中枢)"
            self.u_sig = Signal("升级中枢3" + side, self.tag, P.b, P.p, edge, note)
            self.signals.append(self.u_sig)
            self.u_state, self.u_t = 1, t
        elif self.u_state == 1 and t == self.u_t and self.u_sig is not None:
            self.u_sig.bar, self.u_sig.price = P.b, P.p  # 同一次回调创新低：标记移到新低点
        elif self.u_state == 1:
            self.u_state = 2

    def _rel(self, zg: float, zd: float, gg: float, dd: float, a: ZS) -> int:
        """与前一中枢的关系：1 上涨，-1 下跌，0 扩展（第20课 中枢中心定理二）"""
        if self.strict:
            return 1 if dd > a.gg else (-1 if gg < a.dd else 0)
        return 1 if zd > a.zg else (-1 if zg < a.zd else 0)

    def _update_zs(self, z: Sequence[Pt], m: int) -> None:
        lo = min(z[m].p, z[m + 1].p)
        hi = max(z[m].p, z[m + 1].p)
        if self.has_cur:
            c = self.zss[-1]
            if hi > c.zd and lo < c.zg:
                # 中枢延伸：任一 [dn, gn] 与 [ZD, ZG] 有重叠（第20课 中心定理一）
                c.i1 = m
                c.cnt += 1
                c.gg, c.dd = max(c.gg, hi), min(c.dd, lo)
                if len(self.zss) >= 2:
                    a = self.zss[-2]
                    c.ex = c.dd <= a.gg and c.gg >= a.dd
                if self.strict and len(self.zss) >= 2:
                    a = self.zss[-2]
                    if (c.rel == 1 and c.dd <= a.gg) or (c.rel == -1 and c.gg >= a.dd):
                        c.rel = 0  # 波动区间重叠 → 扩展为高级别中枢
            else:
                # 离开后回抽不回中枢 → 中枢破坏（第18课 定理三）；离开段不属于中枢
                if c.i1 == m - 1 and c.cnt > 3:
                    c.i1 -= 1
                    c.cnt -= 1
                    ps = [z[i].p for i in range(c.i0, c.i1 + 2)]
                    c.gg, c.dd = max(ps), min(ps)
                    # 去掉离开段后，扩张标记与趋势关系都要按新的 GG/DD 重算
                    if len(self.zss) >= 2:
                        a = self.zss[-2]
                        c.ex = c.dd <= a.gg and c.gg >= a.dd
                        c.rel = self._rel(c.zg, c.zd, c.gg, c.dd, a)
                c.done = True
                self.has_cur = False
                # 回抽段 m 与离开段反向，正是下一个中枢应有的第一段
                self.search_from = m
        s = m - 2
        if not self.has_cur and s >= self.search_from and (s - self.search_from) % 2 == 0:
            # 三段连续次级别走势的重叠 = 中枢 [max(低), min(高)]（第18课）
            hs = [max(z[i].p, z[i + 1].p) for i in range(s, m + 1)]
            ls = [min(z[i].p, z[i + 1].p) for i in range(s, m + 1)]
            zg, zd, gg, dd = min(hs), max(ls), max(hs), min(ls)
            if zg > zd:
                rel, ex = 0, False
                if self.zss:
                    a = self.zss[-1]
                    ex = dd <= a.gg and gg >= a.dd
                    rel = self._rel(zg, zd, gg, dd, a)
                self.zss.append(ZS(s, m, zg, zd, gg, dd, 3, rel, ex))
                self.has_cur = True
            else:
                self.search_from = s + 2  # 保持奇偶：中枢第一段的方向不变

    def _diverge(self, c0: int, c1: int, r0: int, r1: int, buy: bool) -> bool:
        """c 段 (c0, c1] 相对参照段 (r0, r1] 是否背驰"""
        ca, ra = self.area(c0, c1, not buy), self.area(r0, r1, not buy)
        if ca is None or ra is None:
            return False
        if ca < ra:
            return True  # MACD 柱面积缩小（第24课）
        if self.div_mode == "area_or_dif" and self.dif_ext is not None:
            dc, dr = self.dif_ext(c0, c1, buy), self.dif_ext(r0, r1, buy)
            if dc is not None and dr is not None:
                return dc > dr if buy else dc < dr  # 黄白线不创新低/新高（第25课）
        return False

    def _zero_ok(self, z: Sequence[Pt], c: ZS, bs: int, be: int, P: Pt, buy: bool) -> bool:
        """第15、24课：B 中枢把黄白线拉回 0 轴附近；一买在 0 轴下（一卖在 0 轴上）形成"""
        if self.dif_ext is None or self.dif_at is None:
            return True
        d = self.dif_at(P.b)
        if d is None or (d >= 0 if buy else d <= 0):
            return False
        ext_b = self.dif_ext(z[bs].b, z[be].b, buy)  # b 段黄白线的极值
        back = self.dif_ext(z[c.i0].b, z[c.i1 + 1].b, not buy)  # B 中枢期间回拉到的位置
        if ext_b is None or back is None:
            return False
        # 回拉到 b 段极值的 25% 以内（即收回了 75% 以上）算“回到 0 轴附近”
        return back >= 0.25 * ext_b if buy else back <= 0.25 * ext_b

    def first_class(self, z: Sequence[Pt], m: int, P: Pt) -> Tuple[str, str, bool]:
        """第一类买卖点（见 _first_class_base）；extra_div 打开时，小转大候选点再补查两种盘整背驰"""
        kind, note, cand = self._first_class_base(z, m, P)
        self.x_target = float("nan")
        if kind or not cand or not self.extra_div or self._new_low_second(z, m, P):
            return kind, note, cand
        k2, n2 = self._extra_divergence(z, m, P)
        if k2:
            return k2, n2, False
        return kind, note, cand

    def _new_low_second(self, z: Sequence[Pt], m: int, P: Pt) -> bool:
        """1买（或盘背买）后第一次回调创新低，但力度比 1买前的最后一段小：第53课“不创新低或盘整背驰”，
        这是二类买点（与 _eval_signals 的 two_pb 相同），补查的盘整背驰让位"""
        buy = not P.is_top
        s = -1.0 if buy else 1.0
        pv = self.b1 if buy else self.s1
        return pv >= 1 and m + 1 == pv + 2 and s * P.p >= s * z[pv].p and self._diverge(z[m].b, P.b, z[pv - 1].b, z[pv].b, buy)

    def _extra_divergence(self, z: Sequence[Pt], m: int, P: Pt) -> Tuple[str, str]:
        """已跌破最后一个中枢、创出新低，却没有 1买/盘背买（中枢是从下方进入的，或者不构成背驰）时：

        (a) 当前向下线段内部的最后一个笔中枢：离开它的那段与进入它的那一笔比较。
            第61课：“只要是围绕一中枢的两段走势都可以比较力度。”
        (b) 末笔背驰：最后一笔向下与前一笔向下比较（前一笔反弹没有越过上一个顶）。
            第47课：“在大幅度下跌后，一个分笔的背驰就足以引发盘中大幅回拉”，
            “反抽的最低位置……就是这下跌最后一个反弹处”——目标即最后一笔的起点。
        两者都是盘整背驰，标“盘背买”（类第一类买点），其后的二类买点标“类2买”。卖点反之。
        """
        buy = not P.is_top
        s = -1.0 if buy else 1.0
        st = self.seg_start
        if 0 <= st < m and z[st].is_top != P.is_top:
            c = _inner_center(z, st, m + 1)
            if c is not None:
                i, e, zd, zg = c
                cs = e + 1 if z[e + 1].is_top != P.is_top else e + 2  # 离开段从反向端点起步
                if (
                    cs <= m
                    and s * P.p > s * z[i].p  # 低于进入笔的终点（创新低）
                    and s * P.p > s * (zd if buy else zg)  # 离开了段内中枢
                    and not any(s * z[k].p > s * P.p for k in range(cs + 1, m, 2))  # P 是离开段的最低点
                    and self._diverge(z[cs].b, P.b, z[i - 1].b, z[i].b, buy)
                ):
                    return "盘背", "段内中枢·盘整背驰(第61课)"
        if m >= 2 and s * P.p > s * z[m - 1].p and s * z[m].p > s * z[m - 2].p:
            if self._diverge(z[m].b, P.b, z[m - 2].b, z[m - 1].b, buy):
                self.x_target = z[m].p
                return "盘背", "末笔背驰(第47课)"
        return "", ""

    def _first_class_base(self, z: Sequence[Pt], m: int, P: Pt) -> Tuple[str, str, bool]:
        """以 z[m] → P 作为最后一段走势判断第一类买卖点，不改变状态。

        返回 (kind, note, candidate)：kind 为 "1" / "盘背" / ""；
        candidate = 走势已创新低/新高、但本级别没有背驰（小转大的候选，第53课）。
        区间套也用它：把笔的端点当作线段级别当下这一段的终点来检验。
        第37课：A、B 须是同级别中枢，c 须包含对 B 的第三类买卖点；不满足时不算趋势背驰，
        按“B 的次级别波动”用盘整背驰判断。
        """
        if not self.zss:
            return "", "", False
        c = self.zss[-1]
        buy = not P.is_top
        s = -1.0 if buy else 1.0
        tdir = -1 if buy else 1
        if not s * P.p > s * (c.dd if buy else c.gg):
            return "", "", False
        cs = m if self.has_cur else c.i1 + 1  # c 段起点
        if cs < m and z[cs].is_top == P.is_top:
            cs += 1  # c 段须从反向端点起步（向下的 c 段从顶开始）
        if not (cs <= m and z[cs].is_top != P.is_top):
            return "", "", False
        if any(s * z[j].p > s * P.p for j in range(cs + 1, m, 2)):
            return "", "", False  # c 段内部已有更极端的点
        pan_note = ""
        if c.rel == tdir and len(self.zss) >= 2:
            e = c.zd if buy else c.zg
            if self.same_lvl and _lvl(self.zss[-2].cnt) != _lvl(c.cnt):
                # 第37课：A、B 不是同级别中枢，只能看成较大中枢的震荡，最多是盘整背驰
                pan_note = "A、B级别不同·按盘整背驰(第37课)"
            elif self.need3 and not any(s * z[j].p > s * e for j in range(cs, m + 1, 2)):
                # 第37课：c 至少包含对 B 的一个第三类卖点（c 段内有反抽高点低于 ZD），
                # 否则就是 B 的小级别波动，用盘整背驰处理（1卖：有回调低点高于 ZG）
                pan_note = ("c段未含对B的3卖" if buy else "c段未含对B的3买") + "·按盘整背驰(第37课)"
        if c.rel == tdir and len(self.zss) >= 2 and not pan_note:
            # a+A+b+B+c：比较 c 段与 b 段（第24、37课）
            bs, be = self.zss[-2].i1 + 1, c.i0
            # b 段端点对齐：向下的 b 段从顶开始、到底结束；中枢以反向笔开头时，其第一笔并入 b 段
            if z[bs].is_top == P.is_top:
                bs += 1
            if z[be].is_top != P.is_top:
                be += 1
            if be <= bs and be >= 1:
                # 两个中枢首尾相接、中间没有单独的连接段：取进入 B 的那一段（B 起点之前的同向一笔）作 b 段
                bs = be - 1
            if be > bs and z[bs].is_top != P.is_top and z[be].is_top == P.is_top:
                ok = self._diverge(z[cs].b, P.b, z[bs].b, z[be].b, buy)
                if ok and self.zero_axis:
                    ok = self._zero_ok(z, c, bs, be, P, buy)
                if ok:
                    note = "中枢扩张·按第20课属盘整背驰" if (not self.strict and c.ex) else ""
                    return "1", note, False
            return "", "", True
        if self.pan_bei:
            # 只有一个中枢（或不构成趋势）：离开段与进入段比较（第27课）
            ai = c.i0 - 1
            if ai >= 0 and z[c.i0].is_top == P.is_top and s * P.p > s * z[c.i0].p:
                if self._diverge(z[cs].b, P.b, z[ai].b, z[c.i0].b, buy):
                    return "盘背", pan_note, False
        return "", "", True

    def _eval_signals(self, z: Sequence[Pt], m: int) -> None:
        if not self.zss:
            return
        P = z[m + 1]
        c = self.zss[-1]
        buy = not P.is_top  # 向下走势结束于底 → 考察买点
        s = -1.0 if buy else 1.0  # s*价格 越大 = 越极端
        side = "买" if buy else "卖"
        txt, notes = "", []
        stop = target = float("nan")

        # 第一类：趋势背驰（第24、37课）/ 盘整背驰（第27课）
        kind, note1, cand = self.first_class(z, m, P)
        if kind:
            txt = kind + side
            stop = P.p  # 再创新低/新高 → 背驰判断失败
            if note1:
                notes.append(note1)
            if kind == "1":
                # 第29课：背驰后的反弹一定触及最后一个中枢的 DD（1卖后的回落一定触及 GG）
                target = c.dd if buy else c.gg
            elif self.x_target == self.x_target:
                target = self.x_target  # 第47课：末笔背驰后至少回抽到下跌最后一个反弹处
            if buy:
                self.b1, self.b1_lei, self.b0 = m + 1, kind == "盘背", -1
            else:
                self.s1, self.s1_lei, self.s0 = m + 1, kind == "盘背", -1
        elif cand:
            if buy:
                self.b0 = m + 1
            else:
                self.s0 = m + 1

        # 第二类：第一类买卖点后第一次次级别回调“不创新低或盘整背驰”（第17、21、53课）
        prev1 = self.b1 if buy else self.s1
        lei = "类" if (self.b1_lei if buy else self.s1_lei) else ""
        first_pull = prev1 >= 0 and m + 1 == prev1 + 2
        two = first_pull and s * P.p < s * z[prev1].p
        # 回调创了新低，但力度比 1买前的最后一段小（盘整背驰），仍是二类买点；止损移到新低
        two_pb = first_pull and not two and prev1 >= 1 and self._diverge(z[m].b, P.b, z[prev1 - 1].b, z[prev1].b, buy)
        # 小转大（第53课）：本级别没有第一类买点，次级别转折后本级别第一次回调不创新低，二类买点最佳
        p0 = self.b0 if buy else self.s0
        small2 = (
            not (two or two_pb)
            and p0 >= 1
            and m + 1 == p0 + 2
            and s * P.p < s * z[p0].p
            # 反弹收回最后一段下跌的比例（默认一半）；比例为 1 时即要求越过最后一段下跌的起点
            and abs(z[p0 + 1].p - z[p0].p) >= self.small_ratio * abs(z[p0 - 1].p - z[p0].p)
        )
        if small2:
            prev1 = p0

        # 第三类：次级别离开中枢后，次级别回抽不回到 ZG/ZD（第20课）。
        # 延伸到 9 段以上的中枢已升级（第33课）：plain3 关闭时它的三买只按升级中枢3买判断
        three = False
        q = -s
        if self.has_cur and m >= 1 and c.i1 == m - 1:
            e3 = c.zg if buy else c.zd
            body = c.cnt - 1 if c.cnt > 3 else c.cnt  # 离开段不属于中枢
            upg = _lvl(body) > 0
            three = (self.plain3 or not upg) and q * z[m].p > q * e3 and q * z[m - 1].p < q * e3 and q * P.p > q * e3
            if three:
                cross = q * z[m - 1].p < q * (c.zd if buy else c.zg)
                notes.append(f"参考 {c.zd:.2f}–{c.zg:.2f}" + (" 穿越" if cross else "") + (" ≥9段" if upg else ""))

        # 第44课：小级别背驰引发大级别转折的必要条件，是背驰前最后一个次级别中枢 c` 出现第三类买点
        t44 = self.b44 if buy else self.s44
        three44 = big = False
        e44 = float("nan")
        if t44 is not None and m >= 1:
            i44, zd44, zg44, x44 = t44
            e44 = zg44 if buy else zd44
            if q * z[m].p > q * e44 and q * z[m - 1].p < q * e44 and q * P.p > q * e44:
                big = True
                if kind or (three and i44 == len(self.zss) - 1):
                    notes.append("大转折条件(第44课)")  # 上面的 3买 就是 c` 的三买
                elif three:
                    notes.append(f"大转折条件(第44课·1{side}前中枢 {zd44:.2f}–{zg44:.2f})")
                else:
                    three44 = True
                    notes.append(f"参考 {zd44:.2f}–{zg44:.2f} 1{side}前中枢 大转折条件(第44课)")
            if big:
                t44 = None  # 只标第一次
            elif s * P.p > s * x44:
                # 跌破 1买低点：背驰判断失败，不再跟踪；创新低的 2买 则把低点移下去
                t44 = (i44, zd44, zg44, P.p) if two_pb else None
        if kind:
            t44 = (len(self.zss) - 1, c.zd, c.zg, P.p)  # 新的第一类买卖点：跟踪它之前的最后一个中枢
        if buy:
            self.b44 = t44
        else:
            self.s44 = t44

        if not kind:
            # 理论止损：2买 → 1买（或盘背、小转大低点）极值；创新低的 2买 → 新低；3买 → ZG，3卖 → ZD；重合时取更近者
            second = two or two_pb or small2
            third = three or three44
            if second or third:
                s2 = (P.p if two_pb else z[prev1].p) if second else None
                s3 = ((c.zg if buy else c.zd) if three else e44) if third else None
                cands = [v for v in (s2, s3) if v is not None]
                stop = max(cands) if buy else min(cands)
            pre = lei if (two or two_pb) else ("小转大" if small2 else "")
            if second and third:
                txt = pre + "2/3" + side
            elif second:
                txt = pre + "2" + side
            elif third:
                txt = "3" + side
            if two_pb:
                notes.append(("创新低" if buy else "创新高") + "·盘整背驰(第53课)")
        if txt:
            self.signals.append(Signal(txt, self.tag, P.b, P.p, stop, " ".join(notes), target))

    def trend_text(self) -> str:
        if not self.zss:
            return "—"
        c = self.zss[-1]
        r = 0
        i = len(self.zss) - 1
        while i >= 1 and c.rel != 0 and self.zss[i].rel == c.rel:
            r += 1
            i -= 1
        kind = {1: f"上涨（{r + 1}个中枢）", -1: f"下跌（{r + 1}个中枢）"}.get(c.rel, "盘整 / 中枢扩展")
        return f"{kind} [{c.zd:.2f}, {c.zg:.2f}]" + ("" if c.done else " 进行中")


# ═══════════════════════════ MACD 面积（背驰力度，第24课）═══════════════════════════


def _ema(a: Sequence[float], n: int) -> List[float]:
    k = 2 / (n + 1)
    out, v = [], a[0]
    for x in a:
        v = x * k + v * (1 - k)
        out.append(v)
    return out


def macd_area_fn(close: Sequence[float], fast: int = 12, slow: int = 26, sig: int = 9) -> AreaFn:
    """返回 area(b1, b2, up)：区间 (b1, b2] 的红柱(up)或绿柱面积"""
    dif = [a - b for a, b in zip(_ema(close, fast), _ema(close, slow))]
    hist = [a - b for a, b in zip(dif, _ema(dif, sig))]
    cu, cd = [0.0], [0.0]
    for h in hist:
        cu.append(cu[-1] + max(h, 0.0))
        cd.append(cd[-1] + max(-h, 0.0))

    def area(b1: int, b2: int, up: bool) -> Optional[float]:
        if not (0 <= b1 <= b2 < len(hist)):
            return None
        arr = cu if up else cd
        return arr[b2 + 1] - arr[b1 + 1]

    def dif_ext(b1: int, b2: int, low: bool) -> Optional[float]:
        """区间 (b1, b2] 内 DIF 的最低值(low)或最高值"""
        if not (0 <= b1 < b2 < len(dif)):
            return None
        seg = dif[b1 + 1 : b2 + 1]
        return min(seg) if low else max(seg)

    def dif_at(b: int) -> Optional[float]:
        return dif[b] if 0 <= b < len(dif) else None

    area.dif_ext = dif_ext  # type: ignore[attr-defined]
    area.dif_at = dif_at  # type: ignore[attr-defined]
    return area


# ═══════════════════════════ 辅助：均线吻（第11–15课）与缺口三分类（第77课）═══════════════════════════


def _sma(a: Sequence[float], n: int) -> List[float]:
    out, acc = [], 0.0
    for i, x in enumerate(a):
        acc += x
        if i >= n:
            acc -= a[i - n]
        out.append(acc / min(i + 1, n))
    return out


def _atr(high: Sequence[float], low: Sequence[float], close: Sequence[float], n: int = 14) -> List[float]:
    tr = [high[0] - low[0]] + [
        max(high[i] - low[i], abs(high[i] - close[i - 1]), abs(low[i] - close[i - 1])) for i in range(1, len(high))
    ]
    out, v = [], tr[0]
    for x in tr:
        v = v + (x - v) / n  # RMA，与 Pine ta.atr 一致
        out.append(v)
    return out


def ma_kisses(
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    short: int = 5,
    long: int = 10,
    near: float = 0.5,
    flat: float = 0.1,
) -> List[Tuple[int, str]]:
    """均线吻（第11–15课）。返回 [(K线序号, 类型)]，类型：

    湿吻：短均线穿越长均线（之后若在 20 根内再次穿越，记为“湿吻·缠绕N”）；
    唇吻：短均线靠近长均线（距离 < near×ATR）又离开，没有穿越；
    飞吻：短均线明显走平（斜率 < flat×ATR）又恢复原方向，期间没有靠近长均线。
    均线系统只是或然率工具，缠论本体是中枢（第25课）。
    """
    s, l, atr = _sma(close, short), _sma(close, long), _atr(high, low, close)
    out: List[Tuple[int, str]] = []
    last_cross, wind = -10**9, 0
    for t in range(max(long, 3), len(close)):
        g0, g1, g2 = s[t] - l[t], s[t - 1] - l[t - 1], s[t - 2] - l[t - 2]
        if (g0 > 0) != (g1 > 0):
            wind = wind + 1 if t - last_cross <= 20 else 1
            last_cross = t
            out.append((t, "湿吻" if wind == 1 else f"湿吻·缠绕{wind}"))
            continue
        d = 1 if g1 > 0 else -1
        a0, a1, a2 = abs(g0), abs(g1), abs(g2)
        if a1 < a2 and a1 <= a0 and a1 < near * atr[t - 1]:
            out.append((t - 1, "唇吻"))
            continue
        sl0, sl1, sl2 = d * (s[t] - s[t - 1]), d * (s[t - 1] - s[t - 2]), d * (s[t - 2] - s[t - 3])
        if sl1 < sl2 and sl1 <= sl0 and abs(sl1) < flat * atr[t - 1] and a1 >= near * atr[t - 1] and sl0 > 0:
            out.append((t - 1, "飞吻"))
    return out


@dataclass
class Gap:
    bar: int
    up: bool
    lo: float  # 缺口区间
    hi: float
    kind: str = "强势·未回补"  # 第77课：不回补=强势；回补后创新高/低=平势；回补后不创新高/低=弱势（衰竭）
    fill_bar: int = -1


def gaps(high: Sequence[float], low: Sequence[float], close: Sequence[float], min_atr: float = 0.3, wait: int = 50) -> List[Gap]:
    """缺口三分类（第77课）。向上缺口：今日最低 > 昨日最高；回补 = 回到缺口下沿。
    回补后若在 wait 根K线内创出缺口后的新高，记为平势；否则为弱势（衰竭缺口）。"""
    atr = _atr(high, low, close)
    res: List[Gap] = []
    active: List[Tuple[Gap, float]] = []  # (缺口, 缺口出现后的极值)
    for t in range(1, len(high)):
        keep = []
        for g, ext in active:
            if g.fill_bar < 0:
                ext = max(ext, high[t]) if g.up else min(ext, low[t])
                if (low[t] <= g.lo) if g.up else (high[t] >= g.hi):
                    g.fill_bar, g.kind = t, "回补·待定"
                keep.append((g, ext))
            else:
                if (high[t] > ext) if g.up else (low[t] < ext):
                    g.kind = "平势·回补后创新" + ("高" if g.up else "低")
                elif t - g.fill_bar >= wait:
                    g.kind = "弱势·回补后未创新" + ("高" if g.up else "低") + "（衰竭）"
                else:
                    keep.append((g, ext))
        active = keep
        if low[t] > high[t - 1] and low[t] - high[t - 1] >= min_atr * atr[t - 1]:
            g = Gap(t, True, high[t - 1], low[t])
            res.append(g)
            active.append((g, high[t]))
        elif high[t] < low[t - 1] and low[t - 1] - high[t] >= min_atr * atr[t - 1]:
            g = Gap(t, False, high[t], low[t - 1])
            res.append(g)
            active.append((g, low[t]))
    return res


# ═══════════════════════════ 整体分析 ═══════════════════════════


@dataclass
class ChanResult:
    strokes: List[Pt]
    segments: List[Pt]
    bi_level: Level
    seg_level: Level
    state: Tuple[int, int]
    signals: List[Signal] = field(default_factory=list)
    hi_level: Optional[Level] = None  # 再递归一层：以线段级别的走势类型为次级别走势
    hi_points: List[Pt] = field(default_factory=list)


def _zigzag_push(zz: List[Pt], pt: Pt) -> None:
    """走势类型端点序列：同向取更极端者，异向追加"""
    if zz and zz[-1].is_top == pt.is_top:
        if (pt.is_top and pt.p > zz[-1].p) or (not pt.is_top and pt.p < zz[-1].p):
            zz[-1] = pt
    elif not zz or (pt.p > zz[-1].p if pt.is_top else pt.p < zz[-1].p):
        zz.append(pt)


def analyze(
    high: Sequence[float],
    low: Sequence[float],
    close: Sequence[float],
    min_gap: int = 4,
    strict: bool = False,
    div_mode: str = "area_or_dif",
    need3: bool = False,
    zero_axis: bool = False,
    small_ratio: float = 0.5,
    same_lvl: bool = False,
    peak_end: bool = False,
    plain3: bool = True,
    extra_div: bool = True,
) -> ChanResult:
    """逐根K线运行，与 Pine 指标的计算顺序一致（不使用未来数据）"""
    area = macd_area_fn(close)
    eng = BiEngine(min_gap, peak_end)
    seg = SegmentBuilder()
    opts = dict(strict=strict, div_mode=div_mode, need3=need3, zero_axis=zero_axis, small_ratio=small_ratio, same_lvl=same_lvl, plain3=plain3)
    lb = Level("笔", area, track=True, extra_div=extra_div, **opts)
    ls = Level("段", area, **opts)
    lh = Level("高", area, **opts)
    zh: List[Pt] = []  # 线段级别走势类型的端点（由线段级别第一类买卖点、盘整背驰点构成）
    # 线段层级、zh、更高一级在处理线段划分最近一次 update 新锁定的线段之前的状态，随这次 update 一起撤回
    seg_snap = None
    last_ps = 0
    seg_pts: List[Pt] = []
    for i, (h, l) in enumerate(zip(high, low)):
        eng.update(i, h, l)
        ps = len(eng.pts)
        if eng.rolled:
            # 第77课回退：被改掉的端点那段走势，在笔层级的处理全部撤回，等新端点确认后重算。
            # 同一根K线上回退之后可能紧接着成了新的一笔，所以按回退后的端点数比较
            lb.undo()
            # 线段划分最近一次 update 看过的最后一个笔端点也被改掉了：撤回这次 update，
            # 以及线段层级、更高一级随后处理的线段
            seg.undo()
            if seg_snap is not None:
                s_ls, s_lh, nz, zl = seg_snap
                ls.undo(s_ls)
                del zh[nz:]
                if nz:
                    zh[-1] = zl
                lh.undo(s_lh)
                seg_snap = None
            seg_pts = [eng.pts[k] for k in seg.ends]
            last_ps -= eng.rolled
        if ps > last_ps:
            last_ps = ps
            last = ps - 2  # 已确认的最后一个笔端点
            n0 = len(lb.signals)
            lb.seg_start = seg.ends[-1] if seg.ends else -1  # 当前线段的起点（段内中枢补查用）
            if last >= 1:
                lb.process(eng.pts, last)
            # 区间套（第27、61课）：笔级别的第一类买卖点，同时也是线段级别当下这一段的背驰点
            if len(lb.signals) > n0 and seg_pts:
                P = eng.pts[last]
                sg = next((x for x in reversed(lb.signals[n0:]) if x.bar == P.b and (x.kind[:1] == "1" or x.kind.startswith("盘背"))), None)
                if sg is not None:
                    m = len(seg_pts) - 1 if seg_pts[-1].is_top != P.is_top else len(seg_pts) - 2
                    if m >= ls.next_move and m >= 0 and seg_pts[m].b < P.b:
                        # 最后一段线段还没锁定、线段层级还没处理它：先试算进去，判断完再撤回
                        snap = ls.snapshot()
                        while ls.next_move <= m - 1:
                            ls.step(seg_pts, ls.next_move)
                        k2, _, _ = ls.first_class(seg_pts, m, P)
                        ls.undo(snap)
                        if k2:
                            sg.note = (sg.note + " 区间套·段背驰").strip()
            seg.update(eng.pts, last)
            seg_pts = [eng.pts[k] for k in seg.ends]
            locked = seg.locked()  # 最后一段可能因延续而被撤销时不交给线段层级
            seg_snap = None
            if locked > ls.next_move:
                seg_snap = (ls.snapshot(), lh.snapshot(), len(zh), zh[-1] if zh else None)
                n1 = len(ls.signals)
                ls.process(seg_pts, locked)
                # 递归再上一层（第35、84课 f2）：线段级别走势类型在第一类买卖点处完成
                for sg in ls.signals[n1:]:
                    if sg.kind[:1] == "1" or sg.kind.startswith("盘背"):
                        _zigzag_push(zh, Pt(sg.kind.endswith("卖"), sg.price, sg.bar, 0))
                if len(zh) >= 3:
                    lh.process(zh, len(zh) - 2)
        # 已交给中枢 / 线段的端点不能再回退；只有笔层级最后处理的那段走势可以撤回
        eng.lock = max(lb.next_move - (1 if lb.snap is not None else 0), seg.ends[-1] if seg.ends else -1)
    seg_pts = [eng.pts[k] for k in seg.ends]
    sigs = sorted(lb.signals + ls.signals + lh.signals, key=lambda s: s.bar)
    return ChanResult(eng.pts, seg_pts, lb, ls, eng.state(), sigs, lh, zh)


# ═══════════════════════════ 命令行演示 ═══════════════════════════


def _load_csv(path: str) -> Tuple[List[float], List[float], List[float]]:
    with open(path, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    if not rows:
        raise ValueError("CSV 为空")
    keys = {k.lower().strip(): k for k in rows[0]}
    try:
        hk, lk, ck = keys["high"], keys["low"], keys["close"]
    except KeyError as e:
        raise ValueError("CSV 需含 high, low, close 列") from e
    return (
        [float(r[hk]) for r in rows],
        [float(r[lk]) for r in rows],
        [float(r[ck]) for r in rows],
    )


def synthetic(n: int = 3000, seed: int = 1) -> Tuple[List[float], List[float], List[float]]:
    rnd = random.Random(seed)
    x, H, L, C = 100.0, [], [], []
    for i in range(n):
        x += rnd.gauss(0, 1) + (0.15 if (i // 700) % 2 else -0.15)
        H.append(x + abs(rnd.gauss(0, 0.7)))
        L.append(x - abs(rnd.gauss(0, 0.7)))
        C.append(x)
    return H, L, C


STATE_TEXT = {
    (1, 1): "(1,1) 向上笔延伸",
    (1, 0): "(1,0) 向上笔·顶分型构造",
    (-1, 1): "(-1,1) 向下笔延伸",
    (-1, 0): "(-1,0) 向下笔·底分型构造",
}


def main(argv: List[str]) -> None:
    if len(argv) > 1:
        H, L, C = _load_csv(argv[1])
    else:
        H, L, C = synthetic()
    r = analyze(H, L, C)
    print(f"K线 {len(H)} 根 | 笔 {max(len(r.strokes) - 1, 0)} | 线段 {max(len(r.segments) - 1, 0)}")
    print(f"笔中枢 {len(r.bi_level.zss)} 个 | 线段中枢 {len(r.seg_level.zss)} 个")
    print("笔级别走势：", r.bi_level.trend_text())
    print("线段级别走势：", r.seg_level.trend_text())
    print(f"更高一级走势（端点 {len(r.hi_points)} 个）：", r.hi_level.trend_text() if r.hi_level else "—")
    print("当下笔状态：", STATE_TEXT.get(r.state, "—"))
    print("买卖点统计：", dict(Counter(f"{s.level}{s.kind}" for s in r.signals)))
    print("最近 10 个买卖点：")
    for s in r.signals[-10:]:
        print(f"  K线#{s.bar:<6} {s.level}{s.kind:<5} {s.price:.2f}  止损 {s.stop:.2f}  {s.note}")


if __name__ == "__main__":
    main(sys.argv)
