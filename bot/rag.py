"""RAG pipeline: embed query → retrieve from ChromaDB → generate styled answer."""

import logging
import os
import re
import time
from datetime import datetime, timezone
from pathlib import Path

import chromadb
import openai

from bot.cache import embedding_cache
from bot.utils import data_path as _data_path
from bot.config import (
    DEFAULT_STYLE_GUIDELINES,
    EMBEDDING_MODEL,
    FEATURE_HYBRID_SEARCH,
    FEATURE_RECENCY_RERANK,
    HYBRID_DISTANCE_SLACK,
    LLM_MAX_TOKENS,
    LLM_MODEL,
    LLM_TEMPERATURE,
    RAG_MAX_DISTANCE,
    RAG_RECENCY_HALF_LIFE_DAYS,
    RAG_RECENCY_WEIGHT,
    RAG_TOP_K,
    SYSTEM_PROMPT_TEMPLATE,
    USER_PROMPT_TEMPLATE,
    VISION_MODEL,
    get_locale,
)
from bot.tickers import contains_term, extract_tickers, search_terms_for

logger = logging.getLogger(__name__)

# Try to load custom style guidelines from file
_STYLE_PROFILE_PATH = Path(_data_path("data/style_profile.txt"))

# Cache for style guidelines to avoid re-reading disk on every query.
_style_cache: str | None = None
_style_cache_time: float = 0.0
_STYLE_CACHE_TTL: float = float(os.getenv("STYLE_CACHE_TTL", "300"))  # seconds


def _load_style_guidelines() -> str:
    """Load style guidelines from the profile file, or fall back to defaults.

    Results are cached for ``_STYLE_CACHE_TTL`` seconds.
    """
    global _style_cache, _style_cache_time
    now = time.monotonic()
    if _style_cache is not None and (now - _style_cache_time) < _STYLE_CACHE_TTL:
        return _style_cache

    if _STYLE_PROFILE_PATH.exists():
        text = _STYLE_PROFILE_PATH.read_text(encoding="utf-8")
        if text.strip():
            _style_cache = text
            _style_cache_time = now
            return text

    _style_cache = DEFAULT_STYLE_GUIDELINES
    _style_cache_time = now
    return DEFAULT_STYLE_GUIDELINES


# ── Negative feedback guidance ────────────────────────────────────────────────


_negative_cache: str | None = None
_negative_cache_time: float = 0.0
_NEGATIVE_CACHE_TTL: float = 120.0  # 2 minutes


def _build_negative_guidance() -> str:
    """Build a prompt section from rejected answers so the LLM avoids similar mistakes.

    Results are cached for ``_NEGATIVE_CACHE_TTL`` seconds.
    """
    global _negative_cache, _negative_cache_time
    now = time.monotonic()
    if _negative_cache is not None and (now - _negative_cache_time) < _NEGATIVE_CACHE_TTL:
        return _negative_cache

    from bot.review import load_negative_samples

    samples = load_negative_samples()
    if not samples:
        _negative_cache = ""
        _negative_cache_time = now
        return ""
    # Include last 5 negative examples to keep prompt size manageable
    recent = samples[-5:]
    lines = ["【以下是被频道主拒绝的回答示例，请避免类似的回答方式：】"]
    for s in recent:
        lines.append(f"问题：{s.get('question', '')[:200]}")
        lines.append(f"被拒绝的回答：{s.get('bad_answer', '')[:200]}")
        lines.append("---")
    _negative_cache = "\n".join(lines)
    _negative_cache_time = now
    return _negative_cache


# ── Retrieval ────────────────────────────────────────────────────────────────


def _parse_doc_time(meta: dict) -> datetime | None:
    """Return the document's timestamp as an aware UTC datetime, if present."""
    raw = (meta or {}).get("timestamp") or ""
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def recency_penalty(meta: dict, now: datetime | None = None) -> float:
    """Age penalty in [0, 1): 0 for today, 0.5 at one half-life, → 1 when old.

    Documents without a timestamp get no penalty.
    """
    dt = _parse_doc_time(meta)
    if dt is None or RAG_RECENCY_HALF_LIFE_DAYS <= 0:
        return 0.0
    now = now or datetime.now(timezone.utc)
    age_days = max(0.0, (now - dt).total_seconds() / 86400)
    return 1.0 - 0.5 ** (age_days / RAG_RECENCY_HALF_LIFE_DAYS)


# Rank bonus for documents that literally contain a ticker from the question.
_KEYWORD_RANK_BONUS = 0.05


async def _keyword_candidates(
    question: str,
    question_embedding: list[float],
    collection: chromadb.Collection,
    n_results: int,
) -> list[tuple[str, dict, float]]:
    """Vector search restricted to documents that contain a ticker from the question."""
    hits: list[tuple[str, dict, float]] = []
    for ticker in extract_tickers(question)[:3]:
        for term in search_terms_for(ticker)[:4]:
            try:
                res = await collection.query(
                    query_embeddings=[question_embedding],
                    n_results=n_results,
                    where_document={"$contains": term},
                    include=["documents", "metadatas", "distances"],
                )
            except Exception as exc:  # no matches / unsupported filter
                logger.debug("Keyword search for %r failed: %s", term, exc)
                continue
            docs = (res.get("documents") or [[]])[0] or []
            metas = (res.get("metadatas") or [[]])[0] or [{}] * len(docs)
            dists = (res.get("distances") or [[]])[0] or []
            # $contains is a substring match ("es" is in "yes"); keep whole words only.
            hits.extend(
                (doc, meta, dist)
                for doc, meta, dist in zip(docs, metas, dists)
                if contains_term(doc, term)
            )
    return hits


async def retrieve_context(
    question: str,
    collection: chromadb.Collection,
    openai_client: openai.AsyncOpenAI,
    top_k: int = RAG_TOP_K,
    max_distance: float = RAG_MAX_DISTANCE,
) -> list[dict]:
    """Retrieve top-K relevant historical posts for a question.

    Candidates come from vector search plus (with FEATURE_HYBRID_SEARCH) a
    keyword-restricted search for tickers named in the question. They are
    filtered by distance, de-duplicated, then ranked by distance with a bonus
    for keyword hits and (with FEATURE_RECENCY_RERANK) a penalty for age.

    Returns list of ``{text, score, distance, metadata, keyword_match}`` sorted
    best first. ``distance`` is the raw embedding distance.
    """
    # Embed the question (with LRU cache)
    question_embedding = embedding_cache.get(question)
    if question_embedding is None:
        try:
            response = await openai_client.embeddings.create(
                model=EMBEDDING_MODEL,
                input=[question],
            )
        except (openai.APITimeoutError, openai.APIConnectionError) as first_err:
            logger.warning("Embedding API error (%s) in retrieve_context — retrying once",
                           type(first_err).__name__)
            response = await openai_client.embeddings.create(
                model=EMBEDDING_MODEL,
                input=[question],
            )
        question_embedding = response.data[0].embedding
        embedding_cache.put(question, question_embedding)

    # Fetch extra candidates when re-ranking so recent posts can move up.
    fetch_k = top_k * 2 if FEATURE_RECENCY_RERANK else top_k

    # Query ChromaDB (async wrapper delegates to thread)
    results = await collection.query(
        query_embeddings=[question_embedding],
        n_results=fetch_k,
        include=["documents", "metadatas", "distances"],
    )

    candidates: list[tuple[str, dict, float, bool]] = []
    if results.get("documents") and results["documents"][0]:
        candidates.extend(
            (doc, meta, dist, False)
            for doc, meta, dist in zip(
                results["documents"][0], results["metadatas"][0], results["distances"][0],
            )
        )
    if FEATURE_HYBRID_SEARCH:
        keyword_hits = await _keyword_candidates(
            question, question_embedding, collection, top_k,
        )
        candidates.extend((doc, meta, dist, True) for doc, meta, dist in keyword_hits)

    if not candidates:
        logger.info("No results found for query: %s", question[:100])
        return []

    # Filter by max distance and deduplicate (keyword flag survives a merge)
    by_key: dict[str, dict] = {}
    for doc, meta, dist, is_keyword in candidates:
        limit = max_distance + (HYBRID_DISTANCE_SLACK if is_keyword else 0.0)
        if dist > limit:
            continue
        # Dedup key: combine head + tail so messages that share a common opener
        # (e.g. "做ES主要看...") but diverge later are NOT collapsed, while truly
        # near-identical messages still are.
        normalized = doc.strip().lower()
        doc_key = normalized[:200] + "||" + normalized[-80:]
        existing = by_key.get(doc_key)
        if existing is not None:
            existing["keyword_match"] = existing["keyword_match"] or is_keyword
            continue
        by_key[doc_key] = {
            "text": doc,
            "score": 1.0 - dist,  # convert distance to similarity
            "distance": dist,
            "metadata": meta or {},
            "keyword_match": is_keyword,
        }

    now = datetime.now(timezone.utc)

    def _rank(item: dict) -> float:
        rank = item["distance"]
        if item["keyword_match"]:
            rank -= _KEYWORD_RANK_BONUS
        if FEATURE_RECENCY_RERANK:
            rank += RAG_RECENCY_WEIGHT * recency_penalty(item["metadata"], now)
        return rank

    context_items = sorted(by_key.values(), key=_rank)[:top_k]

    logger.info(
        "Retrieved %d context items (from %d candidates, %d keyword) for query: %s",
        len(context_items),
        len(candidates),
        sum(1 for c in candidates if c[3]),
        question[:80],
    )
    return context_items


# ── Generation ───────────────────────────────────────────────────────────────


def _build_context_block(context_chunks: list[dict]) -> str:
    """Format retrieved chunks into the context block for the prompt.

    Each example is labelled with its post date when known, so the model can
    prefer the newest view when older posts disagree.
    """
    blocks: list[str] = []
    for i, chunk in enumerate(context_chunks, 1):
        meta = chunk.get("metadata", {})
        doc_type = meta.get("type", "")
        text = chunk["text"]

        label = f"Example {i}"
        if doc_type == "qa_pair":
            label += " — Q&A"
        dt = _parse_doc_time(meta)
        if dt is not None:
            label += f" · {dt.date().isoformat()}"
        blocks.append(f"[{label}]\n{text}")

    return "\n\n---\n\n".join(blocks)


_RECENCY_PROMPT_RULE = (
    "【时效性】历史帖子标注了发布日期。不同日期的观点有冲突时，以日期最新的为准；"
    "如果你引用的观点已经是一个月以前的，简短说明是什么时候说的（例如“10月初提到过”）。"
)


# Learned review Q&A pairs: their message id is the member's question.
_NON_OWNER_SOURCES = frozenset({"owner_review", "app_review"})


def format_citations(
    context_chunks: list[dict],
    guild_id: int | None,
    max_items: int = 2,
) -> str:
    """Build a "📎 出处" line linking the top source posts, newest date shown.

    Only chunks with a known channel and message id are linked; returns "" if
    none qualify or *guild_id* is unknown.
    """
    if not guild_id or max_items <= 0:
        return ""
    parts: list[str] = []
    seen: set[str] = set()
    for chunk in context_chunks:
        meta = chunk.get("metadata") or {}
        if meta.get("source") in _NON_OWNER_SOURCES:
            continue  # message id points at a member's question, not an owner post
        channel_id = str(meta.get("channel_id") or "").strip()
        message_id = str(
            meta.get("message_id") or meta.get("source_message_id") or ""
        ).strip()
        if not (channel_id.isdigit() and message_id.isdigit()) or message_id in seen:
            continue
        seen.add(message_id)
        dt = _parse_doc_time(meta)
        label = f"{dt.month}/{dt.day}" if dt else "原帖"
        if dt and dt.year != datetime.now(timezone.utc).year:
            label = f"{dt.year}/{dt.month}/{dt.day}"
        url = f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}"
        parts.append(f"[{label}](<{url}>)")
        if len(parts) >= max_items:
            break
    if not parts:
        return ""
    return "📎 出处：" + " · ".join(parts)


def _parse_confidence(text: str) -> tuple[str, int]:
    """Extract the CONFIDENCE: X line and return (clean_answer, score).

    If parsing fails, returns the full text and a default low score.
    """
    match = re.search(r"CONFIDENCE:\s*(\d+)", text, re.IGNORECASE)
    if match:
        score = int(match.group(1))
        score = max(1, min(10, score))
        # Remove the confidence line from the answer
        answer = text[: match.start()].rstrip("\n ")
        return answer, score
    return text.strip(), 3  # default low confidence if parsing fails


# ── Price-level redaction (safety net) ───────────────────────────────────────
#
# Even with prompt rules, the LLM occasionally leaks specific price numbers.
# These regexes catch the most common phrasings and rewrite them with relative
# language. Indicator parameters (EMA13, MA200, RSI 70), timeframes (5min, 1h),
# and percentages (90% 仓位) are intentionally left untouched.

_NUM = r"\d+(?:\.\d+)?"  # integer or decimal
_RANGE = rf"{_NUM}(?:\s*[-~～到至–—]\s*{_NUM})?"  # number or range

_PRICE_REDACTIONS: list[tuple[re.Pattern, str]] = [
    # 2+ digit number directly followed by 附近/一带/位置/区域 — most common phrasing for a price level.
    # Catches "86附近", "之前提到的 86 附近", "3900 一带" etc.
    # Negative lookbehind on letters/digits prevents matching numbers embedded in identifiers like EMA13/MA200.
    (re.compile(r"(?<![A-Za-z\d])\d{2,}(?:\.\d+)?\s*(?:附近|一带|位置|区域)"), "关键位附近"),
    # 支撑/阻力/压力 + (位/区/区域)? + (在|于)? + 数字 + (附近|一带|位置|区域)?
    (re.compile(rf"(支撑|阻力|压力)(?:位|区|区域)?\s*(?:在|于)?\s*{_RANGE}(?:\s*(?:附近|一带|位置|区域))?"), r"\1附近"),
    # 目标 (价/位)? + 数字
    (re.compile(rf"目标(?:价|位)?\s*(?:在|于|看)?\s*{_RANGE}(?:\s*(?:附近|一带|位置|区域))?"), "目标位"),
    # 止损 (位)? + 数字
    (re.compile(rf"止损(?:位)?\s*(?:在|于|设|放)?\s*{_RANGE}(?:\s*(?:附近|一带|位置|区域))?"), "止损位"),
    # 突破/跌破/站上/站稳/失守/回踩 + 数字
    (re.compile(rf"(突破|跌破|站上|站稳|失守|回踩)\s*{_RANGE}(?:\s*(?:附近|一带|位置|区域))?"), r"\1关键位"),
    # 进场/入场/出场/买入/卖出/进多/进空/加仓/减仓/加过/减过 + 数字
    (re.compile(rf"(进场|入场|出场|买入|卖出|进多|进空|加仓|减仓|加过|减过)\s*(?:在|于)?\s*{_RANGE}(?:\s*(?:附近|一带|位置|区域))?"), r"\1"),
    # 区间 + 范围  →  对应区间 (must run before generic range below)
    (re.compile(rf"区间\s*\d{{2,}}(?:\.\d+)?\s*[-~～到至–—]\s*\d{{2,}}(?:\.\d+)?"), "对应区间"),
    # Bare prepositional reference: 在/到/至/看/破/过/于 + 2+digit number (lookbehind skips identifiers)
    (re.compile(r"(在|到|至|看|破|过|于)\s*(?<![A-Za-z\d])\d{2,}(?:\.\d+)?"), r"\1关键位"),
    # 数字 + 点位/位/点 (3+ digits to avoid "13点" time reference)
    (re.compile(r"(?<![A-Za-z\d])\d{3,}(?:\.\d+)?\s*(?:点位|点|位)"), "对应位置"),
    # Standalone numeric range with 2+ digit endpoints
    (re.compile(r"(?<![A-Za-z\d])\d{2,}(?:\.\d+)?\s*[-~～到至–—]\s*\d{2,}(?:\.\d+)?(?![A-Za-z])"), "对应区间"),
]

# Cosmetic cleanup: collapse adjacent duplicate position words after redaction
_DEDUP_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"(附近|一带|位置|区域|区间|关键位|目标位|止损位)\s*\1"), r"\1"),
    # "关键位附近 附近" → "关键位附近"
    (re.compile(r"关键位附近\s*(?:附近|一带)"), "关键位附近"),
    # "关键位 附近" → "关键位附近"
    (re.compile(r"关键位\s+(?:附近|一带)"), "关键位附近"),
    (re.compile(r" {2,}"), " "),
]


def _redact_price_levels(text: str) -> tuple[str, int]:
    """Strip specific price numbers from text. Returns (clean_text, hits)."""
    hits = 0
    for pattern, replacement in _PRICE_REDACTIONS:
        text, n = pattern.subn(replacement, text)
        hits += n
    if hits:
        for pattern, replacement in _DEDUP_PATTERNS:
            text = pattern.sub(replacement, text)
    return text, hits


def _record_openai_call(success: bool) -> None:
    """Record one logical OpenAI request (not each retry attempt)."""
    try:
        from bot.reliability import record_openai_call
        record_openai_call(success)
    except Exception:
        pass


async def _openai_chat_with_retry(
    openai_client: openai.AsyncOpenAI,
    *,
    model: str,
    messages: list[dict],
    max_tokens: int = LLM_MAX_TOKENS,
    temperature: float = LLM_TEMPERATURE,
) -> str | None:
    """Call OpenAI chat completions with a single retry on transient errors.

    Returns the raw response text, or ``None`` if both attempts fail.
    Records SLA success/failure once per logical request, so a recovered
    retry does not inflate the error rate.
    """
    try:
        response = await openai_client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=max_tokens,
            temperature=temperature,
        )
        _record_openai_call(True)
        return response.choices[0].message.content or ""
    except (openai.APITimeoutError, openai.APIConnectionError) as first_err:
        logger.warning("OpenAI API error (%s) — retrying once", type(first_err).__name__)
        try:
            response = await openai_client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=max_tokens,
                temperature=temperature,
            )
            _record_openai_call(True)
            return response.choices[0].message.content or ""
        except Exception as retry_err:
            _record_openai_call(False)
            logger.error("OpenAI API retry also failed: %s", retry_err)
            return None


async def generate_answer(
    question: str,
    context_chunks: list[dict],
    openai_client: openai.AsyncOpenAI,
    conversation_history: str = "",
) -> tuple[str, int]:
    """Generate an answer using retrieved context.

    Returns
    -------
    tuple[str, int]
        (answer_text, confidence_score)
    """
    answer, confidence, _ = await generate_answer_with_stats(
        question, context_chunks, openai_client, conversation_history,
    )
    return answer, confidence


async def generate_answer_with_stats(
    question: str,
    context_chunks: list[dict],
    openai_client: openai.AsyncOpenAI,
    conversation_history: str = "",
) -> tuple[str, int, int]:
    """Like ``generate_answer`` but also returns how many price levels the
    model emitted and the redaction removed (used by the evaluation)."""
    style_guidelines = _load_style_guidelines()
    system_prompt = SYSTEM_PROMPT_TEMPLATE.format(style_guidelines=style_guidelines)

    # Inject negative samples (rejected answers) into the system prompt
    negative_guidance = _build_negative_guidance()
    if negative_guidance:
        system_prompt += "\n\n" + negative_guidance
    if FEATURE_RECENCY_RERANK:
        system_prompt += "\n\n" + _RECENCY_PROMPT_RULE

    context_block = _build_context_block(context_chunks)
    user_prompt = USER_PROMPT_TEMPLATE.format(
        context=context_block,
        conversation_history=conversation_history,
        question=question,
    )

    raw_answer = await _openai_chat_with_retry(
        openai_client,
        model=LLM_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
    )
    if raw_answer is None:
        return get_locale("no_answer"), 1, 0

    answer, confidence = _parse_confidence(raw_answer)
    answer, redactions = _redact_price_levels(answer)
    if redactions:
        logger.info("Redacted %d price-level mention(s) from answer", redactions)
    logger.info("Generated answer (confidence=%d, len=%d chars)", confidence, len(answer))
    return answer, confidence, redactions


# ── Full pipeline ────────────────────────────────────────────────────────────


async def run_rag_pipeline(
    question: str,
    collection: chromadb.Collection,
    openai_client: openai.AsyncOpenAI,
    conversation_history: str = "",
) -> tuple[str, int, list[dict]]:
    """Run the full RAG pipeline: retrieve → generate.

    Returns
    -------
    tuple[str, int, list[dict]]
        (answer_text, confidence_score, context_chunks)
    """
    context_chunks = await retrieve_context(question, collection, openai_client)

    if not context_chunks:
        return (
            "这个我不太确定，等频道主来回答",
            1,
            [],
        )

    answer, confidence = await generate_answer(
        question, context_chunks, openai_client, conversation_history
    )
    return answer, confidence, context_chunks


# ── Vision (image analysis) ──────────────────────────────────────────────────

VISION_SYSTEM_PROMPT = """你是一个专业的股票技术分析AI助手。用户会发送K线图、技术指标截图或其他股市相关图表。

你的任务：
1. 仔细分析图片中的技术形态（如分型、笔、线段、中枢、趋势线、均线、MACD、RSI等）。
2. 识别关键价格水平（支撑位、阻力位）。
3. 判断当前趋势方向和可能的买卖信号。
4. 用简体中文、简洁直接的语气回答，就像一个资深交易员在Discord里分析盘面。

{style_guidelines}

注意：
- 回复要简洁，1-5句话即可，不需要长篇大论。
- 如果图片不清楚或不是股票相关图表，简短说明。
- 不要添加"以上不构成投资建议"等免责声明。
- 【做分析，不提点位】详细说明图中的趋势、形态、指标信号、可能的交易逻辑——这部分要详细。但不得引用图上任何具体价格数字、点位区间或目标价。用相对描述代替数字：
  - "支撑在 3900" → "前期低点支撑区域 / 均线附近"
  - "压力 250" → "前期高点压力 / 上方压力区"
  - "突破 18000" → "突破前期高点 / 突破关键压力"
  - "止损 3850" → "跌破关键位止损"
  指标参数（EMA13/RSI/MA200）、时间周期（5min/1h/4h/日线）、仓位百分比可以提，仅禁价格本身的数字。被问具体点位时回复 "具体点位需要根据当前实时行情判断，我只能分享分析方法和思路"。

在回复的最后，另起一行，严格输出：
CONFIDENCE: X
其中X是1到10的数字，表示你对图片分析的信心。"""


async def analyze_image(
    image_urls: list[str],
    user_text: str,
    openai_client: openai.AsyncOpenAI,
    conversation_history: str = "",
    context_chunks: list[dict] | None = None,
) -> tuple[str, int]:
    """Analyze image(s) using GPT-4o vision.

    Parameters
    ----------
    image_urls : list[str]
        URLs of the images to analyze.
    user_text : str
        Optional text message from the user accompanying the image.
    openai_client : openai.AsyncOpenAI
    conversation_history : str
        Recent conversation context.
    context_chunks : list[dict] | None
        Optional RAG context from knowledge base for chart comparison.

    Returns
    -------
    tuple[str, int]
        (answer_text, confidence_score)
    """
    style_guidelines = _load_style_guidelines()
    system_prompt = VISION_SYSTEM_PROMPT.format(style_guidelines=style_guidelines)

    # Build user message content with images
    user_content: list[dict] = []

    for url in image_urls:
        user_content.append({
            "type": "image_url",
            "image_url": {"url": url, "detail": "high"},
        })

    # Build text prompt
    text_parts = []
    if conversation_history:
        text_parts.append(conversation_history)

    # Inject RAG context for chart comparison when available
    if context_chunks:
        context_block = _build_context_block(context_chunks)
        text_parts.append(
            "以下是频道主过往关于类似标的/形态的历史分析，供参考对比：\n" + context_block
        )

    if user_text:
        text_parts.append(f"用户提问: {user_text}")
    else:
        text_parts.append("请分析这张图片，给出技术分析观点。")

    user_content.append({"type": "text", "text": "\n".join(text_parts)})

    raw_answer = await _openai_chat_with_retry(
        openai_client,
        model=VISION_MODEL,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_content},
        ],
    )
    if raw_answer is None:
        return "抱歉，图片分析失败，请稍后再试。", 1

    answer, confidence = _parse_confidence(raw_answer)
    answer, redactions = _redact_price_levels(answer)
    if redactions:
        logger.info("Redacted %d price-level mention(s) from vision answer", redactions)
    logger.info("Vision analysis complete (confidence=%d, len=%d chars)", confidence, len(answer))
    return answer, confidence
