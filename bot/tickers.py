"""Ticker extraction and normalization.

Shared by hybrid retrieval (find documents that literally mention a ticker)
and the watchlist (match owner posts to subscribed tickers).
"""

import re

# Chinese names / nicknames commonly used in the community -> ticker.
ALIASES: dict[str, str] = {
    "英伟达": "NVDA",
    "辉达": "NVDA",
    "特斯拉": "TSLA",
    "苹果": "AAPL",
    "微软": "MSFT",
    "谷歌": "GOOGL",
    "亚马逊": "AMZN",
    "脸书": "META",
    "奈飞": "NFLX",
    "超微": "AMD",
    "台积电": "TSM",
    "博通": "AVGO",
    "标普": "SPX",
    "标普500": "SPX",
    "纳指": "NDX",
    "纳斯达克": "NDX",
    "道指": "DJI",
    "罗素": "RUT",
    "黄金": "GOLD",
    "原油": "CL",
    "比特币": "BTC",
    "以太坊": "ETH",
    "恐慌指数": "VIX",
}

# Upper-case words that look like tickers but are indicators, jargon or English.
STOPWORDS: frozenset[str] = frozenset({
    "A", "I", "AI", "AM", "PM", "OK", "US", "USA", "ET", "CEO", "IPO", "ETF",
    "MACD", "RSI", "EMA", "SMA", "MA", "KDJ", "BOLL", "VWAP", "ATR", "OBV", "ADX",
    "CPI", "PPI", "PCE", "GDP", "FOMC", "FED", "NFP", "PMI",
    "HH", "HL", "LH", "LL", "TP", "SL", "PNL", "ATH", "YTD", "EPS", "PE",
    "DM", "VIP", "FAQ", "KB", "BOT", "Q", "QA", "THE", "AND", "OR", "TO", "IN",
    "IS", "IT", "OF", "ON", "AT", "BE", "DO", "GO", "SO", "NO", "UP", "MY", "ME",
    "WE", "IF", "BY", "AN", "AS",
})

# Tickers this community writes in any case ("es", "qqq", "Nq"). Matched
# case-insensitively as whole words; others must be upper-case or $-prefixed.
KNOWN_TICKERS: frozenset[str] = frozenset({
    "ES", "NQ", "YM", "RTY", "MES", "MNQ", "CL", "GC",
    "SPX", "SPY", "QQQ", "NDX", "DIA", "DJI", "IWM", "RUT", "VIX", "TLT", "SMH", "SOXX",
    "BTC", "ETH", "IBIT", "GLD", "SLV",
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "META", "GOOGL", "GOOG", "AMD", "AVGO",
    "NFLX", "TSM", "PLTR", "COIN", "MSTR", "SMCI", "NBIS",
})

_DOLLAR_TICKER = re.compile(r"\$([A-Za-z]{1,6}(?:\.[A-Za-z])?)")
_BARE_TICKER = re.compile(r"(?<![A-Za-z0-9$])([A-Z]{2,5}(?:\.[A-Z])?)(?![A-Za-z0-9])")
_ANY_CASE_WORD = re.compile(r"(?<![A-Za-z0-9$])([A-Za-z]{2,5})(?![A-Za-z0-9])")
_VALID = re.compile(r"^[A-Z]{1,6}(?:\.[A-Z])?$")


def normalize_ticker(raw: str) -> str | None:
    """Return the canonical ticker for user input, or None if it is not valid.

    Accepts ``nvda``, ``$NVDA``, ``NVDA`` or a known Chinese alias (``英伟达``).
    """
    text = (raw or "").strip()
    if not text:
        return None
    if text in ALIASES:
        return ALIASES[text]
    text = text.lstrip("$").upper()
    if not _VALID.match(text):
        return None
    return text


def extract_tickers(text: str) -> list[str]:
    """Find tickers mentioned in free text, in order of first appearance.

    ``$tsla`` is always taken; bare words must be upper-case (2–5 letters) and
    not in STOPWORDS, except KNOWN_TICKERS which match in any case; Chinese
    aliases are mapped to their ticker.
    """
    if not text:
        return []
    found: list[str] = []

    def _add(ticker: str) -> None:
        if ticker not in found:
            found.append(ticker)

    for m in _DOLLAR_TICKER.finditer(text):
        _add(m.group(1).upper())
    for m in _BARE_TICKER.finditer(text):
        word = m.group(1)
        if word not in STOPWORDS:
            _add(word)
    for m in _ANY_CASE_WORD.finditer(text):
        word = m.group(1).upper()
        if word in KNOWN_TICKERS:
            _add(word)
    for alias in sorted(ALIASES, key=len, reverse=True):
        if alias in text:
            _add(ALIASES[alias])
    return found


def search_terms_for(ticker: str) -> list[str]:
    """Strings to look for in documents when searching for *ticker*.

    Includes the ticker and any Chinese aliases that map to it.
    """
    terms = [ticker]
    if ticker in KNOWN_TICKERS:
        terms.append(ticker.lower())  # owner posts often write "es", "qqq"
    terms.extend(alias for alias, t in ALIASES.items() if t == ticker)
    return terms


def contains_term(text: str, term: str) -> bool:
    """True if *term* occurs in *text*; ASCII terms must be whole words.

    "ES" matches "做es 30min" and "ES," but not "yes" or "times". Chinese
    aliases are matched as plain substrings.
    """
    if not text or not term:
        return False
    if term.isascii():
        pattern = rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])"
        return re.search(pattern, text, re.IGNORECASE) is not None
    return term in text
