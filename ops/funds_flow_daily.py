#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
资金面(仓位/情绪代理)每日指标管道 — 六维罗盘之"资金面"维度
================================================================
只用免费、无需 key 的公开数据源(2026-09-29 实测可用):

  1. CBOE 每日期权 Put/Call 比
     https://cdn.cboe.com/data/us/options/market_statistics/daily/{YYYY-MM-DD}_daily_options
     每日盘后更新(T+0 傍晚可取到前一日数据;周末/节假日返回 403/404,脚本自动往前找)。
     取 TOTAL / EQUITY / INDEX / ETP 四档。TOTAL P/C 相对其 20 日均值衡量对冲/恐慌情绪。
  2. VIX(经 Yahoo Finance chart API,免 key)
     https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX?interval=1d&range=3mo
     看绝对水平(波动率机制)与单日变化。
  3. CNN 恐惧贪婪指数(免 key,作为情绪确认,非严格资金面)
     https://production.dataviz.cnn.io/index/fearandgreed/current
     0-100 分:<=25 极度恐惧,>=75 极度贪婪。
  4. CFTC COT 金融期货持仓(免 key,周度,周五发布,截至上周二)
     https://www.cftc.gov/dea/newcot/FinFutWk.txt
     取 E-mini 标普500 / 纳指100 的非商业(对冲基金)净持仓,看环比变化。
     注:股指期货非商业净空是常态(对冲),信号看"变化"不看绝对值。
  5. 美联储流动性三件套(FRED fredgraph.csv,免 key)
     WALCL(资产负债表,周度) / RRPONTSYD(ON逆回购,日度) / WTREGEN(TGA财政部账户,周度)
  6. 个股空头持仓(Nasdaq API,免 key,半月度)
     https://api.nasdaq.com/api/quote/{T}/short-interest
     看 12 只的 short interest 环比与平均 cover 天数(空头是聪明的反指)。
  7. 内部人交易 Form 4(SEC EDGAR,免 key,T+2 披露)
     https://data.sec.gov/submissions/CIK{cik}.json + Form 4 XML 解析
     近 45 天 12 只的内部人买入/卖出金额(买入才是真信号,卖出多为常规减持)。

说明: NAAIM 持仓指数已转为付费订阅,故用 Nasdaq 空头持仓替代其"聪明钱情绪"角色。

方向判定逻辑(明确标注为"情绪/流向代理",不是机构真实资金流):
  - Put/Call z 分数: z=(当日TOTAL P/C - 20日均值)/20日标准差(需>=10 个有效点)
      z >= +1.0 → -1 (对冲/恐慌情绪升温,资金偏避险)
      z <= -1.0 → +1 (过度自满,情绪偏多但脆弱)
      否则 0。注:高 P/C 本身是逆向偏多信号,这里只度量"当下仓位情绪"。
  - VIX 得分 = 水平分 + 变化分:
      水平: >=30 → -1 ; 20~30 → -0.5 ; <=15 → +0.5 ; 其余 0
      单日变化: >=+8% → -0.5 ; <=-8% → +0.5 ; 其余 0
  - 恐惧贪婪: <=25 → -1 ; 25~45 → -0.5 ; >=75 → +1(注:极度贪婪偏多但属 late-stage)
      55~75 → +0.5 ; 其余 0
  - 综合分 = 0.35*PC + 0.35*VIX + 0.30*FG,范围 [-1, +1]
      >= +0.34 → 偏多 ; <= -0.34 → 偏空 ; 其余 中性
      强度 1-5: |分|>=1.0→5, >=0.7→4, >=0.45→3, >=0.2→2, 否则 1

输出:
  - JSON 快照: ~/workspace/bot-ops/data/funds_flow.json (供六维罗盘合并)
  - 历史追加: ~/workspace/bot-ops/data/funds_flow_history.jsonl
  - stdout: <1500 字的中文日报(可直接贴 Discord)
  - --post: 经 Discord REST 把日报发到 #bigtreesignal_ai(1539140161491832842)
  - --dry-run: 只打印将要发送的 payload,不真发(测试发送代码路径用)

依赖: 仅 stdlib + requests。代理走当前 shell 的 https_proxy(凭证会轮换,勿从别处拷贝)。
用法:
  python3 funds_flow_daily.py            # 只抓取+写 JSON+打印日报
  python3 funds_flow_daily.py --dry-run  # 额外校验 Discord 发送代码路径(不真发)
  python3 funds_flow_daily.py --post      # 真发到 Discord(生产 cron 用)
建议 cron: 美东交易日 17:05( put/call 当日数据约 16:30-17:00 发布;脚本会自动回退找最近交易日)。
"""

import argparse
import csv
import json
import math
import os
import re
import sys
import xml.etree.ElementTree as ET
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.4 Safari/605.1.15"}
TZ = ZoneInfo("America/Toronto")
DATA_DIR = os.path.expanduser("~/workspace/bot-ops/data")
SNAPSHOT = os.path.join(DATA_DIR, "funds_flow.json")
HISTORY = os.path.join(DATA_DIR, "funds_flow_history.jsonl")
DISCORD_CHANNEL_ID = "1539140161491832842"
ENV_PATH = os.path.expanduser("~/workspace/user/files/env.txt")
WATCHLIST = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META", "TSLA", "AMD", "AVGO", "MU", "COIN", "MSTR"]


def log(msg):
    print(msg, file=sys.stderr, flush=True)


# ---------------- 数据抓取 ----------------

def fetch_cboe_pc_history(max_days_back=35):
    """抓 CBOE 每日 P/C JSON,往回找最近的交易日;返回 (latest_dict, total_pc_series[(datestr, value)])"""
    today = datetime.now(TZ).date()
    latest = None
    series = []
    for i in range(max_days_back):
        d = today - timedelta(days=i)
        ds = d.strftime("%Y-%m-%d")
        url = f"https://cdn.cboe.com/data/us/options/market_statistics/daily/{ds}_daily_options"
        try:
            r = requests.get(url, headers=UA, timeout=20)
        except Exception as e:
            log(f"[cboe] {ds} 请求异常: {e}")
            continue
        if r.status_code in (403, 404):
            continue  # 周末/节假日无数据
        if r.status_code != 200:
            log(f"[cboe] {ds} HTTP {r.status_code}")
            continue
        try:
            ratios = {x.get("name"): x.get("value") for x in r.json().get("ratios", [])}
        except Exception as e:
            log(f"[cboe] {ds} 解析失败: {e}")
            continue

        def f(name):
            try:
                return float(ratios.get(name, ""))
            except (TypeError, ValueError):
                return None

        rec = {
            "date": ds,
            "total": f("TOTAL PUT/CALL RATIO"),
            "equity": f("EQUITY PUT/CALL RATIO"),
            "index": f("INDEX PUT/CALL RATIO"),
            "etp": f("EXCHANGE TRADED PRODUCTS PUT/CALL RATIO"),
            "spx": f("SPX + SPXW PUT/CALL RATIO"),
        }
        if latest is None and rec["total"] is not None:
            latest = rec
        if rec["total"] is not None:
            series.append((ds, rec["total"]))
        if latest is not None and len(series) >= 20:
            break
    return latest, series


def fetch_vix():
    """Yahoo chart API 取 VIX 日线;返回 (last_close, prev_close, chg_pct)"""
    url = "https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX?interval=1d&range=3mo"
    r = requests.get(url, headers=UA, timeout=25)
    r.raise_for_status()
    res = r.json()["chart"]["result"][0]
    closes = [c for c in res["indicators"]["quote"][0]["close"] if c is not None]
    if len(closes) < 2:
        raise RuntimeError("VIX 数据不足")
    last, prev = closes[-1], closes[-2]
    return round(last, 2), round(prev, 2), round((last - prev) / prev * 100, 2)


def fetch_fear_greed():
    """CNN 恐惧贪婪指数 current;返回 (score, rating, prev_close)"""
    url = "https://production.dataviz.cnn.io/index/fearandgreed/current"
    r = requests.get(url, headers=UA, timeout=25)
    r.raise_for_status()
    j = r.json()
    return int(round(j["score"])), str(j.get("rating", "")), j.get("previous_close")


# ---------------- 大资金/聪明钱 ----------------

COT_URL = "https://www.cftc.gov/dea/newcot/FinFutWk.txt"
COT_STATE = os.path.join(DATA_DIR, "cot_weekly.json")
SEC_HEADERS = {"User-Agent": "BigTreeSignal research contact@example.com",
               "Accept": "application/json"}
CIK_MAP = {
    "NVDA": "0001045810", "AAPL": "0000320193", "MSFT": "0000789019",
    "AMZN": "0001018724", "GOOGL": "0001652044", "META": "0001326801",
    "TSLA": "0001318605", "AMD": "0000002488", "AVGO": "0001730168",
    "MU": "0000723125", "COIN": "0001679788", "MSTR": "0001050446",
}


def fetch_cot():
    """CFTC 金融期货 COT: E-mini标普500 / 纳指100 非商业净持仓(张)。
    返回 {sp:{date,net,chg}, nq:{...}}; chg 为周环比(与本地存档对比,首周为 None)。"""
    r = requests.get(COT_URL, headers=UA, timeout=40)
    r.raise_for_status()
    out = {}
    for row in csv.reader(r.text.splitlines()):
        if len(row) < 13:
            continue
        name = row[0].upper()
        key = ("sp" if name.startswith("E-MINI S&P 500 ")
               else "nq" if name.startswith("NASDAQ-100 CONSOLIDATED") else None)
        if not key:
            continue
        try:
            nc_long, nc_short = int(row[8].strip()), int(row[9].strip())
        except ValueError:
            continue
        out[key] = {"date": row[2], "net": nc_long - nc_short}
    if not out:
        raise RuntimeError("COT 未找到目标合约")
    prev = {}
    if os.path.exists(COT_STATE):
        try:
            prev = json.load(open(COT_STATE, encoding="utf-8"))
        except Exception:
            prev = {}
    for k, v in out.items():
        p = prev.get(k, {})
        v["chg"] = (v["net"] - p["net"]) if p.get("net") is not None and p.get("date") != v["date"] else None
    try:
        with open(COT_STATE, "w", encoding="utf-8") as f:
            json.dump({k: {"date": v["date"], "net": v["net"]} for k, v in out.items()}, f)
    except Exception as e:
        log(f"[cot] 存档失败: {e}")
    return out


def _fred_api_key():
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\s*FRED_API_KEY\s*=\s*(.+?)\s*$", line)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    return None


def fetch_fred_series(sid, since_days=60, tries=2):
    """优先走 FRED 官方 API(有 key),失败回退 fredgraph.csv。"""
    since = (datetime.now(TZ).date() - timedelta(days=since_days)).isoformat()
    rows, last_e = [], None
    key = _fred_api_key()
    urls = []
    if key:
        urls.append(
            f"https://api.stlouisfed.org/fred/series/observations?series_id={sid}"
            f"&api_key={key}&file_type=json&observation_start={since}&sort_order=asc")
    urls.append(f"https://fred.stlouisfed.org/graph/fredgraph.csv?id={sid}&cosd={since}")
    for url in urls:
        for _ in range(tries):
            try:
                r = requests.get(url, headers=UA, timeout=45)
                r.raise_for_status()
                if "file_type=json" in url:
                    for o in r.json().get("observations", []):
                        if o["value"] != ".":
                            rows.append((o["date"], float(o["value"])))
                else:
                    for line in r.text.strip().splitlines()[1:]:
                        line = line.strip()
                        if not line:
                            continue
                        d, v = line.split(",")
                        if v != ".":
                            rows.append((d, float(v)))
                if rows:
                    return rows
                last_e = RuntimeError(f"{sid} 返回空")
            except Exception as e:
                last_e = e
    raise last_e


def fetch_fed_liquidity():
    """美联储流动性: WALCL(百万美元,周)/RRP(十亿美元,日)/TGA(百万美元,周)。
    返回 {key:{date,v,dchg,wchg}}。"""
    out = {}
    for sid, key in (("WALCL", "walcl"), ("RRPONTSYD", "rrp"), ("WTREGEN", "tga")):
        rows = fetch_fred_series(sid)
        if len(rows) < 2:
            continue
        (d1, v1), (d0, v0) = rows[-1], rows[-2]
        wrow = v0
        for rd, rv in reversed(rows[:-1]):
            if (datetime.strptime(d1, "%Y-%m-%d") - datetime.strptime(rd, "%Y-%m-%d")).days >= 6:
                wrow = rv
                break
        out[key] = {"date": d1, "v": v1, "dchg": v1 - v0, "wchg": v1 - wrow}
    if not out:
        raise RuntimeError("FRED 无数据")
    return out


def fetch_short_interest(tickers):
    """Nasdaq API 个股空头持仓; 返回 {ticker:{date,interest(股),dtc(天),chg_pct}}。"""
    out = {}
    for t in tickers:
        try:
            r = requests.get(
                f"https://api.nasdaq.com/api/quote/{t}/short-interest?assetclass=stocks",
                headers={**UA, "Accept": "application/json"}, timeout=20)
            rows = r.json()["data"]["shortInterestTable"]["rows"]
            if not rows:
                continue
            cur = rows[0]
            prv = rows[1] if len(rows) > 1 else None

            def num(s):
                return int(str(s).replace(",", ""))

            interest = num(cur["interest"])
            dtc = float(cur["daysToCover"])
            chg = (interest - num(prv["interest"])) / num(prv["interest"]) * 100 if prv else None
            out[t] = {"date": cur["settlementDate"], "interest": interest,
                      "dtc": round(dtc, 2), "chg_pct": round(chg, 1) if chg is not None else None}
        except Exception as e:
            log(f"[short] {t}: {e}")
    if not out:
        raise RuntimeError("空头持仓无数据")
    return out


def _strip_ns(root):
    for el in root.iter():
        if "}" in el.tag:
            el.tag = el.tag.split("}", 1)[1]
    return root


def fetch_insider(tickers, days=45):
    """SEC Form 4 近 N 天内部人交易; 返回 {buy_val, sell_val, buys:[...], sells:[...]}。
    金额为美元; buys/sells 元素为 (ticker, name, value)。单 ticker 最多解析 8 份。"""
    cutoff = datetime.now(TZ).date() - timedelta(days=days)
    buy_val = sell_val = 0.0
    buys, sells = [], []
    for t in tickers:
        cik = CIK_MAP[t]
        try:
            j = requests.get(f"https://data.sec.gov/submissions/CIK{cik}.json",
                             headers=SEC_HEADERS, timeout=25).json()
            recent = j.get("filings", {}).get("recent", {})
            forms, dates = recent.get("form", []), recent.get("filingDate", [])
            accs, docs = recent.get("accessionNumber", []), recent.get("primaryDocument", [])
            n = 0
            for form, fd, acc, doc in zip(forms, dates, accs, docs):
                if form not in ("4", "4/A"):
                    continue
                try:
                    if datetime.strptime(fd, "%Y-%m-%d").date() < cutoff:
                        continue
                except ValueError:
                    continue
                n += 1
                if n > 8:
                    break
                try:
                    url = (f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
                           f"{acc.replace('-', '')}/{doc}")
                    # 部分 primaryDocument 带 xslF345X05/06 前缀(HTML渲染版),去前缀取原始XML
                    url = re.sub(r"/xslF345X0[56]/", "/", url)
                    raw = requests.get(url, headers=SEC_HEADERS, timeout=25).content
                    try:
                        root = _strip_ns(ET.fromstring(raw))
                    except ET.ParseError:
                        # 个别文件含字面量 \n 转义导致 mismatched tag,清洗后重试
                        root = _strip_ns(ET.fromstring(raw.replace(b"\\n", b" ")))
                    name = root.findtext(".//rptOwnerName") or "insider"
                    for txn in root.findall(".//nonDerivativeTransaction"):
                        code = txn.findtext(".//transactionAcquiredDisposedCode/value")
                        sh = txn.findtext(".//transactionShares/value")
                        px = txn.findtext(".//transactionPricePerShare/value")
                        if code not in ("A", "D") or not sh or not px:
                            continue
                        try:
                            val = float(sh.replace(",", "")) * float(px.replace(",", ""))
                        except ValueError:
                            continue
                        if val <= 0:
                            continue
                        if code == "A":
                            buy_val += val
                            buys.append((t, name.strip(), val))
                        else:
                            sell_val += val
                            sells.append((t, name.strip(), val))
                except Exception as e:
                    log(f"[insider] {t} {acc}: {e}")
        except Exception as e:
            log(f"[insider] {t}: {e}")
    return {"buy_val": round(buy_val), "sell_val": round(sell_val),
            "buys": sorted(buys, key=lambda x: -x[2]), "sells": sorted(sells, key=lambda x: -x[2])}


# ---------------- 信号计算 ----------------

def mean(xs):
    return sum(xs) / len(xs)


def stdev(xs):
    m = mean(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / len(xs))


def compute_signal(pc_latest, pc_series, vix, vix_chg, fg_score):
    details = {}
    # 1) Put/Call
    pc_score = 0.0
    z = None
    ma20 = None
    if pc_latest and len(pc_series) >= 10:
        vals = [v for _, v in pc_series[:20]]
        ma20 = mean(vals)
        sd = stdev(vals) if len(vals) > 1 else 0
        if sd > 1e-9:
            z = (pc_latest - ma20) / sd
        if z is not None:
            if z >= 1.0:
                pc_score = -1.0
            elif z <= -1.0:
                pc_score = 1.0
    details.update({"pc_score": pc_score, "pc_z": round(z, 2) if z is not None else None,
                    "pc_ma20": round(ma20, 3) if ma20 else None})
    # 2) VIX
    vix_score = 0.0
    if vix is not None:
        if vix >= 30:
            vix_score -= 1.0
        elif vix >= 20:
            vix_score -= 0.5
        elif vix <= 15:
            vix_score += 0.5
        if vix_chg is not None:
            if vix_chg >= 8:
                vix_score -= 0.5
            elif vix_chg <= -8:
                vix_score += 0.5
    details.update({"vix_score": vix_score})
    # 3) Fear & Greed
    fg_s = 0.0
    if fg_score is not None:
        if fg_score <= 25:
            fg_s = -1.0
        elif fg_score <= 45:
            fg_s = -0.5
        elif fg_score >= 75:
            fg_s = 1.0
        elif fg_score >= 55:
            fg_s = 0.5
    details.update({"fg_score_part": fg_s})

    comp = round(0.35 * pc_score + 0.35 * vix_score + 0.30 * fg_s, 3)
    if comp >= 0.34:
        direction = "偏多"
    elif comp <= -0.34:
        direction = "偏空"
    else:
        direction = "中性"
    a = abs(comp)
    strength = 5 if a >= 1.0 else 4 if a >= 0.7 else 3 if a >= 0.45 else 2 if a >= 0.2 else 1
    details["composite"] = comp
    return direction, strength, details


def build_reason_zh(pc, pc_z, vix, vix_chg, fg_score, fg_rating, direction):
    parts = []
    if pc is not None:
        ztxt = f"(z={pc_z:+.2f})" if pc_z is not None else ""
        parts.append(f"全市场 Put/Call {pc:.2f}{ztxt}")
    if vix is not None:
        parts.append(f"VIX {vix:.2f}({vix_chg:+.1f}%)")
    if fg_score is not None:
        parts.append(f"恐惧贪婪指数 {fg_score}({fg_rating})")
    mood = {"偏多": "资金情绪偏多", "偏空": "资金偏避险", "中性": "资金情绪中性"}[direction]
    return f"{'、'.join(parts)}：{mood}。"


# ---------------- 聪明钱解读行 ----------------

def fmt_wan_zhang(n):
    return f"{abs(n) / 10000:.1f}万张"


def cot_lines(cot):
    """返回 [sp行, nq行]; 净空为常态,解读看环比。"""
    out = []
    names = {"sp": "E-mini标普", "nq": "纳指100"}
    for k in ("sp", "nq"):
        v = cot.get(k)
        if not v:
            continue
        pos = "净多" if v["net"] > 0 else "净空"
        s = f"• {names[k]} 非商业{pos} {fmt_wan_zhang(v['net'])}"
        if v.get("chg") is not None:
            c = v["chg"] / 10000
            if v["net"] < 0:
                act = "空头加码" if c < 0 else "空头回补"
            else:
                act = "多头加码" if c > 0 else "多头减仓"
            s += f"(周{'+' if c > 0 else ''}{c:.1f}万张, {act})"
        out.append(s)
    if out:
        d = cot.get("sp", {}).get("date", "")[5:].replace("-", "/")
        out[0] = f"🏦 大资金持仓(COT {d}, 周度): " + out[0][2:]
    return out


def fed_lines(fed):
    out = []
    w = fed.get("walcl")
    if w:
        wc = w["wchg"] / 100  # 百万美元 -> 亿美元
        trend = "QT抽水" if wc <= -50 else "扩表放水" if wc >= 50 else "基本持平"
        out.append(f"• 资产负债表 ${w['v'] / 1_000_000:.3f}万亿(周{wc:+.0f}亿美元, {trend})")
    r = fed.get("rrp")
    if r:
        dc = r["dchg"] * 10
        note = "资金趴在美联储, 偏紧" if dc > 0 else "资金回流市场, 偏松"
        out.append(f"• ON逆回购 ${r['v'] * 10:.0f}亿(日{'+' if dc > 0 else ''}{dc:.0f}亿, {note})")
    t = fed.get("tga")
    if t:
        wc = t["wchg"] / 100
        note = "财政部抽水, 偏紧" if wc > 0 else "财政花钱, 偏松"
        out.append(f"• TGA ${t['v'] / 100:.0f}亿(周{'+' if wc > 0 else ''}{wc:.0f}亿, {note})")
    if out:
        out[0] = "💧 美联储流动性: " + out[0][2:]
    return out


def short_lines(si):
    if not si:
        return []
    dtcs = [v["dtc"] for v in si.values()]
    avg_dtc = sum(dtcs) / len(dtcs)
    up = sorted([t for t, v in si.items() if v["chg_pct"] is not None and v["chg_pct"] >= 10])
    dn = sorted([t for t, v in si.items() if v["chg_pct"] is not None and v["chg_pct"] <= -10])
    d = next(iter(si.values()))["date"]
    d = d[5:].replace("-", "/") if re.match(r"\d{4}-\d{2}-\d{2}", d) else d.rsplit("/", 1)[0]  # 统一为 MM/DD
    s = f"📉 做空动向(结算{d}): 12只平均cover {avg_dtc:.1f}天"
    if up:
        s += f"；空头加仓: {'/'.join(up)}"
    if dn:
        s += f"；空头回补: {'/'.join(dn)}"
    return [s]


def fmt_usd_wan(v):
    """美元金额 -> $137万 / $9.1亿"""
    w = v / 10000
    return f"${w / 10000:.1f}亿" if w >= 10000 else f"${w:.0f}万"


def insider_lines(ins):
    if not ins or (not ins["buys"] and not ins["sells"]):
        return []
    buy_t = sorted({t for t, _, _ in ins["buys"]})
    s = f"🕵️ 内部人交易(近45天): 买入 {fmt_usd_wan(ins['buy_val'])}({len(ins['buys'])}笔" + \
        (f": {'/'.join(buy_t)}" if buy_t else "") + f") / 卖出 {fmt_usd_wan(ins['sell_val'])}({len(ins['sells'])}笔)"
    big = [x for x in ins["buys"] + ins["sells"] if x[2] >= 1_000_000][:2]
    if big:
        s += "；大额: " + "、".join(f"{n.split()[0]}({t}) {'买入' if (t, n, v) in ins['buys'] else '卖出'}${v / 1_000_000:.1f}M"
                                   for t, n, v in big)
    return [s]


# ---------------- Discord 发送 ----------------

def read_env_token():
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            m = re.match(r"\s*DISCORD_BOT_TOKEN\s*=\s*(.+?)\s*$", line)
            if m:
                return m.group(1).strip().strip('"').strip("'")
    raise RuntimeError("env.txt 中未找到 DISCORD_BOT_TOKEN")


def build_discord_payload(report_text):
    return {"content": report_text, "allowed_mentions": {"parse": []}}


def post_to_discord(report_text, dry_run=False):
    token = read_env_token()
    payload = build_discord_payload(report_text)
    url = f"https://discord.com/api/v10/channels/{DISCORD_CHANNEL_ID}/messages"
    headers = {"Authorization": f"Bot {token}", "Content-Type": "application/json"}
    if dry_run:
        return {"dry_run": True, "url": url, "payload_chars": len(json.dumps(payload, ensure_ascii=False)),
                "token_present": bool(token)}
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    return {"status": r.status_code, "body": r.text[:300]}


# ---------------- 主流程 ----------------

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--post", action="store_true", help="真发到 Discord #bigtreesignal_ai")
    ap.add_argument("--dry-run", action="store_true", help="只校验发送代码路径,不真发")
    args = ap.parse_args()

    os.makedirs(DATA_DIR, exist_ok=True)
    now = datetime.now(TZ)
    errors = []

    # 抓取
    try:
        pc_rec, pc_series = fetch_cboe_pc_history()
    except Exception as e:
        pc_rec, pc_series = None, []
        errors.append(f"CBOE: {e}")
    try:
        vix, vix_prev, vix_chg = fetch_vix()
    except Exception as e:
        vix = vix_chg = None
        errors.append(f"VIX: {e}")
    try:
        fg_score, fg_rating, fg_prev = fetch_fear_greed()
    except Exception as e:
        fg_score = fg_rating = None
        errors.append(f"FearGreed: {e}")

    # 大资金/聪明钱(任一失败不阻塞其他)
    try:
        cot = fetch_cot()
    except Exception as e:
        cot = None
        errors.append(f"COT: {e}")
    try:
        fed = fetch_fed_liquidity()
    except Exception as e:
        fed = None
        errors.append(f"FRED: {e}")
    try:
        si = fetch_short_interest(WATCHLIST)
    except Exception as e:
        si = None
        errors.append(f"ShortInterest: {e}")
    try:
        ins = fetch_insider(WATCHLIST)
    except Exception as e:
        ins = None
        errors.append(f"Insider: {e}")

    if pc_rec is None and vix is None and fg_score is None:
        print("所有数据源抓取失败:" + "; ".join(errors), file=sys.stderr)
        sys.exit(2)

    pc_total = pc_rec["total"] if pc_rec else None
    direction, strength, det = compute_signal(pc_total, pc_series, vix, vix_chg, fg_score)
    reason = build_reason_zh(pc_total, det["pc_z"], vix, vix_chg, fg_score, fg_rating, direction)
    if errors:
        reason += f" (部分数据源异常: {'; '.join(errors)})"

    snapshot = {
        "date": now.strftime("%Y-%m-%d"),
        "dimension": "资金面",
        "direction": direction,
        "strength": strength,
        "indicators": {
            "put_call_total": pc_total,
            "put_call_total_ma20": det["pc_ma20"],
            "put_call_total_z": det["pc_z"],
            "put_call_equity": pc_rec["equity"] if pc_rec else None,
            "put_call_index": pc_rec["index"] if pc_rec else None,
            "put_call_etp": pc_rec["etp"] if pc_rec else None,
            "put_call_spx": pc_rec["spx"] if pc_rec else None,
            "put_call_data_date": pc_rec["date"] if pc_rec else None,
            "vix": vix,
            "vix_chg_pct": vix_chg,
            "fear_greed_score": fg_score,
            "fear_greed_rating": fg_rating,
            "scores": {"put_call": det["pc_score"], "vix": det["vix_score"],
                       "fear_greed": det["fg_score_part"], "composite": det["composite"]},
            "smart_money": {
                "cot": cot,
                "fed_liquidity": fed,
                "short_interest": si,
                "insider_45d": ({k: v for k, v in ins.items() if k in ("buy_val", "sell_val")}
                                | {"n_buys": len(ins["buys"]), "n_sells": len(ins["sells"])}) if ins else None,
            },
            "notes": "情绪/流向代理指标+聪明钱(COT/美联储流动性/空头持仓/Form4);NAAIM已转付费未接入",
        },
        "reason_zh": reason,
        "timestamp": now.isoformat(),
    }
    with open(SNAPSHOT, "w", encoding="utf-8") as f:
        json.dump(snapshot, f, ensure_ascii=False, indent=2)
    with open(HISTORY, "a", encoding="utf-8") as f:
        f.write(json.dumps(snapshot, ensure_ascii=False) + "\n")

    # 中文日报 (<1500 字)
    arrow = {"偏多": "🟢", "偏空": "🔴", "中性": "⚪"}[direction]
    lines = [
        f"📊 资金面日报 {now.strftime('%m-%d')} {arrow}{direction}(强度{strength}/5)",
    ]
    if pc_rec:
        ztxt = f", 偏离{det['pc_z']:+.2f}σ" if det["pc_z"] is not None else ""
        lines.append(f"• 期权 Put/Call: 全市场 {pc_rec['total']:.2f}{ztxt}｜个股 {pc_rec['equity']:.2f}｜指数 {pc_rec['index']:.2f}")
    if vix is not None:
        lines.append(f"• VIX: {vix:.2f}({vix_chg:+.1f}%)")
    if fg_score is not None:
        lines.append(f"• 恐惧贪婪指数: {fg_score}（{fg_rating}）")
    if cot:
        lines.extend(cot_lines(cot))
    if fed:
        lines.extend(fed_lines(fed))
    if si:
        lines.extend(short_lines(si))
    if ins:
        lines.extend(insider_lines(ins))
    lines.append(f"• 综合: {reason}")
    lines.append("基于免费公开代理指标，非实时机构资金流。")
    report = "\n".join(lines)
    print(report)

    if args.dry_run:
        info = post_to_discord(report, dry_run=True)
        print("\n[DRY-RUN] Discord 发送校验:", json.dumps(info, ensure_ascii=False), file=sys.stderr)
    elif args.post:
        res = post_to_discord(report, dry_run=False)
        print("\n[POST] Discord 返回:", json.dumps(res, ensure_ascii=False)[:400], file=sys.stderr)
        if res.get("status") not in (200, 201):
            sys.exit(3)


if __name__ == "__main__":
    main()
