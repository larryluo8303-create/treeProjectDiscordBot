#!/usr/bin/env python3
"""胜率统计看板 MVP：读取 signals_ledger.jsonl，生成静态 HTML。

用法:
    python3 signal_dashboard.py                       # -> data/signal_dashboard.html
    python3 signal_dashboard.py --output /path/x.html # 指定输出路径
    python3 signal_dashboard.py --weeks 12             # 最近 N 周趋势（默认 8）

胜率口径（与 score_signals.py 一致，原定义见 score_signals.py 头部 docstring）：
  - 已结算 = 信号已到期（信号日 + horizon_days 个交易日 <= 今天）且已从
    Yahoo 拉到进出价格，ledger 中 scored=true。
  - 胜率 = 命中数 / 已结算的非 neutral 信号数。
  - 命中：long 信号要求到期价 > 入场价（涨幅 > 0）；short 要求到期价 < 入场价
    （涨幅 < 0）。direction=neutral 的信号计入"中性/不计入"，不进入分母。
  - 未到期或价格拉取失败的信号记为"待结算"，不参与胜率计算。
本脚本只读 ledger，不做任何结算/回写（结算由 score_signals.py 负责）。
离线可打开：无外部 JS/CSS/CDN 依赖，图表用内联 SVG。
"""
import argparse
import json
import os
from datetime import date, datetime
from html import escape

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_LEDGER = os.path.join(SCRIPT_DIR, "data", "signals_ledger.jsonl")
DEFAULT_OUTPUT = os.path.join(SCRIPT_DIR, "data", "signal_dashboard.html")

AGENT_CN = {
    "tradingagents": "TradingAgents",
    "finrobot": "FinRobot",
    "hedgefund": "对冲基金",
    "funds_daily": "资金面日报",
    "compass": "六维罗盘",
}


def load_records(path):
    """返回 (records, bad_lines)。文件缺失抛 FileNotFoundError。"""
    records, bad = [], 0
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if isinstance(r, dict):
                    records.append(r)
                else:
                    bad += 1
            except json.JSONDecodeError:
                bad += 1
    return records, bad


def is_settled(rec):
    """已结算的口径：scored=true。neutral 信号另行单独计数。"""
    return bool(rec.get("scored"))


def settled_directional(rec):
    """已结算且进入胜率分母的信号：long/short 且 hit 已判定。"""
    return (is_settled(rec)
            and rec.get("direction") in ("long", "short")
            and rec.get("hit") is not None)


def rate(n_hit, n):
    return (n_hit / n) if n else None


def fmt_rate(r):
    return f"{r:.1%}" if r is not None else "—"


def compute_stats(records, weeks):
    """统计总体 / 按标的 / 按 Agent / 最近 N 周趋势。"""
    total = len(records)
    n_scored = sum(1 for r in records if is_settled(r))
    n_neutral = sum(1 for r in records
                    if is_settled(r) and r.get("direction") == "neutral")
    n_pending = total - n_scored
    dir_rec = [r for r in records if settled_directional(r)]
    n_hit = sum(1 for r in dir_rec if r["hit"] is True)

    def group(records, key_fn):
        g = {}
        for r in records:
            k = key_fn(r) or "未知"
            e = g.setdefault(k, {"n": 0, "hits": 0})
            e["n"] += 1
            if r["hit"] is True:
                e["hits"] += 1
        return {k: {"n": v["n"], "hits": v["hits"],
                    "rate": rate(v["hits"], v["n"])}
                for k, v in g.items()}

    by_symbol = group(dir_rec, lambda r: r.get("symbol"))
    by_agent = group(dir_rec, lambda r: r.get("agent"))

    # 最近 N 周趋势：按信号日 ISO 周分组
    week_map = {}
    for r in dir_rec:
        try:
            d = date.fromisoformat(str(r["date"])[:10])
        except (ValueError, TypeError):
            continue
        iso = d.isocalendar()
        wk = f"{iso[0]}-W{iso[1]:02d}"
        e = week_map.setdefault(wk, {"n": 0, "hits": 0, "label": None,
                                     "date": d})
        e["n"] += 1
        if r["hit"] is True:
            e["hits"] += 1
        if e["label"] is None or d < e["date"]:
            e["date"] = d
            e["label"] = f"{d.month}/{d.day}"
    # 最近 N 个有数据的周（不足则实际有几周写几周）
    week_list = sorted(week_map.items())[-weeks:]
    weekly = [{"week": w, "n": v["n"], "hits": v["hits"],
               "rate": rate(v["hits"], v["n"]), "label": v["label"]}
              for w, v in week_list]

    date_min = date_max = None
    dates = []
    for r in records:
        try:
            dates.append(date.fromisoformat(str(r["date"])[:10]))
        except (ValueError, TypeError):
            pass
    if dates:
        date_min, date_max = min(dates), max(dates)

    return {
        "total": total,
        "n_scored": n_scored,
        "n_neutral": n_neutral,
        "n_pending": n_pending,
        "n_dir": len(dir_rec),
        "n_hit": n_hit,
        "hit_rate": rate(n_hit, len(dir_rec)),
        "by_symbol": dict(sorted(by_symbol.items(),
                                key=lambda kv: (kv[1]["rate"]
                                                if kv[1]["rate"] is not None
                                                else -1))),
        "by_agent": by_agent,
        "weekly": weekly,
        "date_min": date_min.isoformat() if date_min else None,
        "date_max": date_max.isoformat() if date_max else None,
        "generated_at": datetime.now().astimezone().strftime(
            "%Y-%m-%d %H:%M %Z"),
    }


# ---- HTML 渲染 ------------------------------------------------------------

PAGE_CSS = """
*{box-sizing:border-box}body{margin:0;font-family:-apple-system,BlinkMacSystemFont,
"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;background:#f4f6f8;
color:#222;line-height:1.5}.wrap{max-width:680px;margin:0 auto;padding:14px 12px 40px}
.card{background:#fff;border-radius:10px;padding:14px;margin:12px 0;
box-shadow:0 1px 3px rgba(0,0,0,.08)}h1{font-size:20px;margin:4px 0}
h2{font-size:16px;margin:0 0 10px;border-left:4px solid #2b7de9;padding-left:8px}
.big{font-size:34px;font-weight:700;color:#1a6fd4}.dim{color:#888;font-size:13px}
.meta{font-size:12.5px;color:#555;background:#fff8e1;border:1px solid #f0df9e;
border-radius:8px;padding:10px 12px;margin:12px 0}.warn{font-size:13px;color:#b45309;
background:#fef3c7;border-radius:8px;padding:8px 12px;margin:12px 0}
table{width:100%;border-collapse:collapse;font-size:14px}
th,td{padding:8px 6px;text-align:right;border-bottom:1px solid #eee}
th:first-child,td:first-child{text-align:left}th{color:#666;font-weight:600;
font-size:12.5px}tr:last-child td{border-bottom:none}
.rate-up{color:#16a34a;font-weight:700}.rate-down{color:#dc2626;font-weight:700}
.rate-mid{color:#d97706;font-weight:700}.scroll{overflow-x:auto}
.tag{display:inline-block;background:#eef4ff;color:#2b7de9;border-radius:4px;
padding:1px 6px;font-size:12px;margin-right:4px}
footer{font-size:12px;color:#999;text-align:center;margin-top:18px}
"""


def rate_cell(r, n):
    if r is None:
        return "<td>—</td>"
    cls = "rate-up" if r >= 0.6 else ("rate-mid" if r >= 0.4 else "rate-down")
    return f'<td class="{cls}">{r:.1%}<div class="dim">n={n}</div></td>'


def svg_trend(weekly):
    """纯 SVG 折线图（无 JS）。"""
    W, H = 620, 220
    pad_l, pad_r, pad_t, pad_b = 36, 10, 14, 34
    iw, ih = W - pad_l - pad_r, H - pad_t - pad_b
    parts = [f'<svg viewBox="0 0 {W} {H}" width="100%" role="img" '
             f'aria-label="每周胜率趋势">']
    # 网格线 0/25/50/75/100%
    for y in (0, 0.25, 0.5, 0.75, 1.0):
        py = pad_t + ih * (1 - y)
        parts.append(
            f'<line x1="{pad_l}" y1="{py}" x2="{W - pad_r}" y2="{py}" '
            f'stroke="#e5e7eb" stroke-width="1"/>')
        parts.append(
            f'<text x="{pad_l - 4}" y="{py + 4}" font-size="10" fill="#999" '
            f'text-anchor="end">{int(y * 100)}%</text>')
    n = len(weekly)
    if n >= 2:
        pts = []
        for i, w in enumerate(weekly):
            px = pad_l + iw * i / (n - 1)
            r = w["rate"]
            py = (pad_t + ih * (1 - r)) if r is not None else None
            pts.append((px, py, w))
        line = " ".join(f"{x:.1f},{y:.1f}" for x, y, _ in pts if y is not None)
        if line:
            parts.append(f'<polyline points="{line}" fill="none" '
                         f'stroke="#1a6fd4" stroke-width="2.5"/>')
        for i, (px, py, w) in enumerate(pts):
            lx = pad_l + iw * i / (n - 1)
            label = escape(w["label"] or w["week"])
            parts.append(
                f'<text x="{lx}" y="{H - 12}" font-size="10" fill="#666" '
                f'text-anchor="middle">{label}</text>')
            if py is not None:
                parts.append(
                    f'<circle cx="{px:.1f}" cy="{py:.1f}" r="4.5" '
                    f'fill="#1a6fd4"/>')
                parts.append(
                    f'<text x="{px:.1f}" y="{py - 9:.1f}" font-size="10" '
                    f'fill="#1a6fd4" text-anchor="middle" font-weight="bold">'
                    f'{w["rate"]:.0%}</text>')
                parts.append(
                    f'<text x="{px:.1f}" y="{H - 24}" font-size="9" fill="#aaa" '
                    f'text-anchor="middle">n={w["n"]}</text>')
            else:
                parts.append(
                    f'<text x="{lx}" y="{H - 24}" font-size="9" fill="#aaa" '
                    f'text-anchor="middle">无数据</text>')
    elif n == 1:
        w = weekly[0]
        label = escape(w["label"] or w["week"])
        parts.append(
            f'<text x="{W / 2}" y="{H / 2}" font-size="13" fill="#666" '
            f'text-anchor="middle">{label} 周胜率 '
            f'{fmt_rate(w["rate"])}（n={w["n"]}）</text>')
    else:
        parts.append(
            f'<text x="{W / 2}" y="{H / 2}" font-size="13" fill="#999" '
            f'text-anchor="middle">暂无已结算数据</text>')
    parts.append("</svg>")
    return "\n".join(parts)


def notice_page(title, message, generated_at):
    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title><style>{PAGE_CSS}</style></head>
<body><div class="wrap">
<h1>📊 信号胜率看板</h1>
<div class="card"><h2>⚠️ {escape(title)}</h2>
<p>{escape(message)}</p>
<p class="dim">先运行信号结算再生成看板：<br>
<code>python3 score_signals.py &amp;&amp; python3 signal_dashboard.py</code></p></div>
<footer>生成时间：{escape(generated_at)} · 仅供参考，不构成投资建议</footer>
</div></body></html>"""


def render(st, weeks):
    title = "信号胜率看板（MVP）"
    agent_cn = lambda a: AGENT_CN.get(a, a)

    # 总体卡片
    if st["n_dir"] == 0:
        overall = '<p class="dim">暂无已结算的 long/short 信号数据。</p>'
    else:
        overall = (f'<div class="big">{st["hit_rate"]:.1%}</div>'
                   f'<p>已结算样本 <b>{st["n_dir"]}</b> · '
                   f'命中 <b>{st["n_hit"]}</b></p>')
    overall += (f'<p class="dim">信号总数 {st["total"]} · '
                f'已结算 {st["n_scored"]}（其中中性 {st["n_neutral"]} 不计入胜率）'
                f' · 待结算 <b>{st["n_pending"]}</b></p>')

    # 按标的表
    if st["by_symbol"]:
        rows = "\n".join(
            f"<tr><td><b>{escape(s)}</b></td>{rate_cell(v['rate'], v['n'])}"
            f"<td>{v['hits']}</td></tr>"
            for s, v in st["by_symbol"].items())
        symbol_tbl = (f'<div class="scroll"><table><tr><th>标的</th>'
                      f'<th>胜率</th><th>命中数</th></tr>{rows}</table></div>')
    else:
        symbol_tbl = '<p class="dim">暂无数据</p>'

    # 按 Agent 表
    if st["by_agent"]:
        rows = "\n".join(
            f"<tr><td><b>{escape(agent_cn(a))}</b></td>"
            f"{rate_cell(v['rate'], v['n'])}<td>{v['hits']}</td></tr>"
            for a, v in sorted(st["by_agent"].items()))
        agent_tbl = (f'<div class="scroll"><table><tr><th>Agent</th>'
                     f'<th>胜率</th><th>命中数</th></tr>{rows}</table></div>')
    else:
        agent_tbl = '<p class="dim">暂无数据</p>'

    date_range = (f'{st["date_min"]} ～ {st["date_max"]}'
                  if st["date_min"] else "—")

    return f"""<!DOCTYPE html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title}</title><style>{PAGE_CSS}</style></head>
<body><div class="wrap">
<h1>📊 信号胜率看板</h1>
<div class="dim">数据口径见下方说明 · 数据截止 {escape(date_range)} ·
生成于 {escape(st["generated_at"])}</div>

<div class="meta"><b>数据口径</b><br>
1）胜率 = 命中数 ÷ 已结算的非中性（long/short）信号数。<br>
2）命中判定：到期价（信号日 + 约 5 个交易日收盘）vs 入场价；
long 要求上涨（&gt;0），short 要求下跌（&lt;0）。<br>
3）direction=neutral 的信号不计入胜率（单独列中性数）。<br>
4）未到期或价格数据缺失的信号记为"待结算"，不参与胜率计算。<br>
5）胜率按台账 <code>hit</code> 字段现状统计（由 <code>score_signals.py</code> 结算），
本页面不做任何重新结算。</div>

<div class="warn">⚠️ 仅供参考，不构成投资建议。样本量较小时（n&lt;10）胜率波动大，仅供参考。</div>

<div class="card"><h2>总体胜率</h2>{overall}</div>

<div class="card"><h2>按标的胜率</h2>{symbol_tbl}</div>

<div class="card"><h2>按 Agent 胜率</h2>{agent_tbl}</div>

<div class="card"><h2>最近 {weeks} 周胜率趋势</h2>
{svg_trend(st["weekly"])}
<p class="dim">按信号日所在 ISO 周分组；n 为该周已结算非中性信号数。</p></div>

<footer>BigTree 信号台账 · 生成时间 {escape(st["generated_at"])} ·
仅供参考，不构成投资建议</footer>
</div></body></html>"""


def main():
    ap = argparse.ArgumentParser(description="生成信号胜率静态看板 HTML")
    ap.add_argument("--output", default=DEFAULT_OUTPUT,
                    help="输出 HTML 路径（默认 data/signal_dashboard.html）")
    ap.add_argument("--weeks", type=int, default=8,
                    help="趋势周数（默认 8）")
    ap.add_argument("--ledger", default=DEFAULT_LEDGER,
                    help="台账路径（默认 data/signals_ledger.jsonl）")
    args = ap.parse_args()

    now = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M %Z")
    out_dir = os.path.dirname(os.path.abspath(args.output))
    os.makedirs(out_dir, exist_ok=True)

    try:
        records, bad = load_records(args.ledger)
    except FileNotFoundError:
        html = notice_page("台账文件不存在",
                           f"未找到台账文件：{args.ledger}。"
                           "请确认路径或先运行信号台账流程。", now)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"ledger missing -> notice page: {args.output}")
        return 0

    if not records:
        msg = ("台账文件为空或无有效记录"
               + (f"（{bad} 行解析失败）" if bad else "")
               + "。暂无数据可展示。")
        html = notice_page("暂无数据", msg, now)
        with open(args.output, "w", encoding="utf-8") as f:
            f.write(html)
        print(f"ledger empty -> notice page: {args.output}")
        return 0

    st = compute_stats(records, max(1, args.weeks))
    html = render(st, max(1, args.weeks))
    with open(args.output, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"dashboard -> {args.output}")
    print(f"  total={st['total']} scored={st['n_scored']} "
          f"dir_settled={st['n_dir']} hit_rate="
          f"{fmt_rate(st['hit_rate'])} pending={st['n_pending']}")
    if bad:
        print(f"  warning: {bad} bad lines skipped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
