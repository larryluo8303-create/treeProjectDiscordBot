"""Tests for bot.listener filtering and rate-limiting helpers."""

import re
import time
from unittest.mock import MagicMock, patch

from bot.listener import _is_pure_emoji, MessageListener


class TestIsPureEmoji:
    def test_single_emoji(self):
        assert _is_pure_emoji("😀")

    def test_multiple_emojis(self):
        assert _is_pure_emoji("😀🎉🔥")

    def test_text_with_emoji(self):
        assert not _is_pure_emoji("hello 😀")

    def test_plain_text(self):
        assert not _is_pure_emoji("hello world")

    def test_empty_string(self):
        assert not _is_pure_emoji("")

    def test_whitespace(self):
        assert not _is_pure_emoji("   ")

    def test_chinese_characters_not_emoji(self):
        assert not _is_pure_emoji("你好")

    def test_number_not_emoji(self):
        assert not _is_pure_emoji("123")

    def test_flag_emoji(self):
        assert _is_pure_emoji("🇺🇸")


class TestSpamPatterns:
    def test_detects_spam(self):
        assert MessageListener._SPAM_PATTERNS.search("免费开放VIP群组，加入我们")

    def test_detects_telegram_link(self):
        from bot.auto_mod import _EXTERNAL_PLATFORM_LINKS
        assert _EXTERNAL_PLATFORM_LINKS.search("加入 t.me/some_group")

    def test_normal_message_not_spam(self):
        assert not MessageListener._SPAM_PATTERNS.search("你觉得AAPL怎么样？")

    def test_empty_not_spam(self):
        assert not MessageListener._SPAM_PATTERNS.search("")


class TestCourtesyPatterns:
    def test_thanks(self):
        assert MessageListener._COURTESY_PATTERNS.search("谢谢")

    def test_ok_thanks(self):
        assert MessageListener._COURTESY_PATTERNS.search("好的谢谢")

    def test_normal_question_not_courtesy(self):
        assert not MessageListener._COURTESY_PATTERNS.search("AAPL现在能买吗")


class TestQuestionPatterns:
    def test_question_mark(self):
        assert MessageListener._QUESTION_PATTERNS.search("这个股票怎么样？")

    def test_how_to(self):
        assert MessageListener._QUESTION_PATTERNS.search("怎么看这个走势")

    def test_statement(self):
        assert not MessageListener._QUESTION_PATTERNS.search("今天大盘涨了")

    # 2026-10-15: "几个月前" (time duration) must not count as a question word
    def test_time_duration_not_question(self):
        assert not MessageListener._QUESTION_PATTERNS.search("几个月前没有，这是新的薅羊毛招数")

    def test_hours_duration_not_question(self):
        assert not MessageListener._QUESTION_PATTERNS.search("等了几个小时")

    def test_points_statement_not_question(self):
        assert not MessageListener._QUESTION_PATTERNS.search("涨了几个点")

    def test_years_statement_not_question(self):
        assert not MessageListener._QUESTION_PATTERNS.search("持有几年了")

    def test_genuine_ji_ge_question_still_matches(self):
        assert MessageListener._QUESTION_PATTERNS.search("几个意思")

    def test_question_with_mark_still_matches(self):
        assert MessageListener._QUESTION_PATTERNS.search("持有几个月？")


class TestQuestionGateIdioms:
    # 2026-11-01: LynnZ chatter false-triggered the question gate twice in
    # the ETF channel and got auto-replies. The gate must strip non-question
    # idioms that merely contain question substrings.
    def _gate(self, text):
        return MessageListener._question_gate_text(text)

    def _matches(self, text):
        return MessageListener._QUESTION_PATTERNS.search(self._gate(text))

    def test_negation_idiom_not_question(self):
        assert not self._matches("还有和ai没什么关系🤣")

    def test_negation_idiom_traditional(self):
        assert not self._matches("還有和ai沒什麼關係")

    def test_rhetorical_feeling_not_question(self):
        assert not self._matches("朋友们 有没有种要发财的感觉 LOL 明年真有周线的话")

    def test_rhetorical_feeling_variant(self):
        assert not self._matches("有没有一种要起飞的感觉")

    def test_genuine_you_mei_you_question_still_matches(self):
        assert self._matches("有没有什么推荐的ETF")

    def test_genuine_signal_question_still_matches(self):
        assert self._matches("SPY有没有周线信号")

    def test_real_shenme_question_still_matches(self):
        assert self._matches("这个和AI有什么关系")

    def test_idiom_plus_real_question_still_matches(self):
        assert self._matches("没什么问题，就是想问SPY现在能买吗")

    def test_explicit_question_mark_still_matches(self):
        assert self._matches("有没有种要发财的感觉？")

    def _warranted(self, content):
        listener = MessageListener.__new__(MessageListener)
        listener.bot = MagicMock()
        listener.bot.user = MagicMock()
        listener.bot.user.id = 999
        msg = MagicMock()
        msg.mentions = []
        msg.reference = None
        msg.content = content
        with patch("bot.listener.RESPOND_MODE", "questions"):
            return listener._is_response_warranted(msg, False)

    def test_warranted_lynnz_chatter_skipped(self):
        assert self._warranted("还有和ai没什么关系🤣") is False
        assert self._warranted("朋友们 有没有种要发财的感觉 LOL 明年真有周线的话") is False

    def test_warranted_real_question_kept(self):
        assert self._warranted("请问SPY有没有周线信号") is True

    # 2026-12-01~15 log scan: real questions the gate missed.
    MISSED_QUESTIONS = [
        "今天收盘要是还在632 之上算守住咩 还是等一周的时间看呀",
        "树哥求问orcl这样的股 下降趋势走成这样 两个周线买信号值得入场嘛",
        "树哥你是不减仓对嘛",
        "树哥qqq的leverage down还依然是675嘛",
        "树哥树哥 之前你视频里说 大概率不会创新低 但是底部还是需要确认。昨天和今天这样的走法 是在确认底部嘛",
        "但是小时k的话 也只能说明小趋势 现在大趋势（波段）就能确认是上行的 对吧",
        "根据周末的视频 生死线还是676，如果这次突破了下降趋势线 也只是能代表止跌了 依然是突破676才叫反转 是吧树哥",
        "树哥现在是40%仓位是吧",
        "明天会不会 不加息🚀",
        "好滴树哥。守住的话 一般等待收盘就算是确认 还是等待三根k线呀",
        "我现在40%仓位，止损和加仓经常是同一个点，有点不明白",
    ]

    def test_missed_questions_match(self):
        for text in self.MISSED_QUESTIONS:
            assert self._matches(text), text

    def test_missed_questions_warranted(self):
        for text in self.MISSED_QUESTIONS:
            assert self._warranted(text) is True, text

    def test_marker_variants_match(self):
        for text in [
            "求問一下", "會不會跌", "你说得对吧 树哥", "对吧😀", "是吧老师",
            "对嘛？", "对嘛😀 ", "算守住咩，还是等", "守住咩", "守住咩？",
            "是守住还是跌破", "算突破还是假突破", "算守住咩还是等一周呀", "是买还是卖", "看不懂", "有些搞不懂", "没看懂这个",
        ]:
            assert self._matches(text), text

    def test_short_ne_questions_match(self):
        for text in ["QQQ呢", "那支撑位呢", "如果跌破632呢", "我呢", "QQQ呢？", "我呢😀",
                     "如果不跌破呢", "要是跌破632呢", "万一没守住呢"]:
            assert self._matches(text), text

    def test_ne_statements_do_not_match(self):
        for text in [
            "我正在看盘呢", "还在等呢", "不想看呢",
            "然后呢，在犹太爬山，没有信号", "今天涨得好呢", "问题是还是没信号",
        ]:
            assert not self._matches(text), text

    def test_false_trigger_guards(self):
        for text in [
            "这ANT最近也太强了吧",
            "牛逼啊，这刚刚确认了两个Oracle周买，今天就大涨11%😆",
            "哦找到了，是hide, 谢谢啦",
            "4根k线了现在",
            "好呀",
            "还有和ai没什么关系🤣",
            "朋友们 有没有种要发财的感觉 LOL 明年真有周线的话",
            "就是嘛", "本来就是这样嘛", "当然嘛",
            "我正在看盘呢", "不想看呢",
            "生死线还是676", "应该还是可以买呀", "仓位还是在50%",
            "谁607 买到了哈哈哈",
            "未来一年不会就这样不断地震荡探底吧",
            "羊咩咩", "咩咩叫", "但是生死线还是676", "就算跌了还是拿着",
            "不是吧",
        ]:
            assert not self._matches(text), text
            assert self._warranted(text) is False, text


class TestNoReplyPatterns:
    # 2026-10-15: explicit "don't answer" must suppress reply even on
    # @mention / reply-to-bot fast paths
    def test_no_need_reply(self):
        assert MessageListener._NO_REPLY_PATTERNS.search("没事儿，不用回答")

    def test_do_not_reply(self):
        assert MessageListener._NO_REPLY_PATTERNS.search("不用回了")

    def test_its_fine(self):
        assert MessageListener._NO_REPLY_PATTERNS.search("没事了")

    def test_real_question_not_suppressed(self):
        assert not MessageListener._NO_REPLY_PATTERNS.search("请问怎么开户")

    def test_bu_yong_dan_xin_not_suppressed(self):
        assert not MessageListener._NO_REPLY_PATTERNS.search("不用担心")


class TestTestimonialPatterns:
    def test_profit_simplified(self):
        assert MessageListener._TESTIMONIAL_PATTERNS.search("跟单赚了不少")

    def test_english_gains(self):
        assert MessageListener._TESTIMONIAL_PATTERNS.search("I made some gains today")

    def test_normal_not_testimonial(self):
        assert not MessageListener._TESTIMONIAL_PATTERNS.search("今天天气不错")


class TestRateLimiter:
    """Test the token-bucket rate limiter in MessageListener."""

    def _make_listener(self):
        """Build a minimal MessageListener without a real bot/collection/openai."""
        listener = MessageListener.__new__(MessageListener)
        listener._user_cooldowns = {}
        listener._global_tokens = 10.0
        listener._global_last_refill = time.time()
        return listener

    def test_first_request_allowed(self):
        from unittest.mock import patch
        listener = self._make_listener()
        with patch("bot.listener.USER_COOLDOWN_SECONDS", 30), \
             patch("bot.listener.GLOBAL_MAX_PER_MINUTE", 10):
            assert listener._is_rate_limited(123) is False

    def test_second_request_blocked(self):
        listener = self._make_listener()
        with patch("bot.listener.USER_COOLDOWN_SECONDS", 30), \
             patch("bot.listener.GLOBAL_MAX_PER_MINUTE", 10):
            assert listener._is_rate_limited(123) is False
            listener._record_reply(123)
            assert listener._is_rate_limited(123) is True

    def test_different_users_independent(self):
        from unittest.mock import patch
        listener = self._make_listener()
        with patch("bot.listener.USER_COOLDOWN_SECONDS", 30), \
             patch("bot.listener.GLOBAL_MAX_PER_MINUTE", 10):
            assert listener._is_rate_limited(1) is False
            assert listener._is_rate_limited(2) is False


class TestConversationMemory:
    def _make_listener(self):
        listener = MessageListener.__new__(MessageListener)
        listener._channel_memory = {}
        return listener

    def test_add_and_get(self):
        listener = self._make_listener()
        listener._add_to_memory(100, "user", "hello")
        history = listener._get_memory(100)
        assert len(history) == 1
        assert history[0][0] == "user"
        assert history[0][1] == "hello"

    def test_caps_long_text(self):
        listener = self._make_listener()
        long_text = "x" * 1000
        listener._add_to_memory(100, "user", long_text)
        history = listener._get_memory(100)
        assert len(history[0][1]) == 500  # capped at 500

    def test_format_memory_empty(self):
        listener = self._make_listener()
        assert listener._format_memory(999) == ""

    def test_format_memory_nonempty(self):
        listener = self._make_listener()
        listener._add_to_memory(100, "user", "Question?")
        listener._add_to_memory(100, "bot", "Answer.")
        formatted = listener._format_memory(100)
        assert len(formatted) > 0
        assert "Question?" in formatted
        assert "Answer." in formatted


class TestIsThread:
    def test_regular_channel_not_thread(self):
        channel = MagicMock(spec=[])  # no Thread spec
        assert MessageListener._is_thread(channel) is False

    def test_thread_is_thread(self):
        import discord
        thread = MagicMock(spec=discord.Thread)
        assert MessageListener._is_thread(thread) is True

    def test_get_parent_channel_id_regular(self):
        channel = MagicMock(spec=[])
        channel.id = 123
        assert MessageListener._get_parent_channel_id(channel) == 123

    def test_get_parent_channel_id_thread(self):
        import discord
        thread = MagicMock(spec=discord.Thread)
        thread.parent_id = 456
        thread.id = 789
        assert MessageListener._get_parent_channel_id(thread) == 456


class TestVoiceAttachmentHelpers:
    def _listener(self):
        listener = MessageListener.__new__(MessageListener)
        listener.bot = MagicMock()
        listener.bot.user = MagicMock()
        listener.bot.user.id = 999
        return listener

    def test_detects_discord_voice_message_flag(self):
        att = MagicMock()
        att.is_voice_message = MagicMock(return_value=True)
        att.filename = "clip.ogg"
        att.content_type = "audio/ogg"
        msg = MagicMock()
        msg.attachments = [att]
        assert MessageListener._get_voice_attachment(msg) is att

    def test_detects_voice_message_filename_fallback(self):
        att = MagicMock()
        att.is_voice_message = MagicMock(return_value=False)
        att.filename = "voice-message.ogg"
        att.content_type = "audio/ogg; codecs=opus"
        msg = MagicMock()
        msg.attachments = [att]
        assert MessageListener._get_voice_attachment(msg) is att

    def test_ignores_arbitrary_mp3(self):
        att = MagicMock()
        att.is_voice_message = MagicMock(return_value=False)
        att.filename = "song.mp3"
        att.content_type = "audio/mpeg"
        msg = MagicMock()
        msg.attachments = [att]
        assert MessageListener._get_voice_attachment(msg) is None

    def test_ignores_image_only(self):
        att = MagicMock()
        att.is_voice_message = MagicMock(return_value=False)
        att.filename = "chart.png"
        att.content_type = "image/png"
        msg = MagicMock()
        msg.attachments = [att]
        assert MessageListener._get_voice_attachment(msg) is None

    def test_rejects_oversized_voice(self):
        from bot.listener import _MAX_VOICE_BYTES
        att = MagicMock()
        att.size = _MAX_VOICE_BYTES + 1
        att.duration = 10
        assert MessageListener._voice_reject_reason(att) is not None

    def test_rejects_too_long_duration(self):
        att = MagicMock()
        att.size = 1000
        att.duration = 120
        assert MessageListener._voice_reject_reason(att) is not None

    def test_allows_normal_voice(self):
        att = MagicMock()
        att.size = 50_000
        att.duration = 30
        assert MessageListener._voice_reject_reason(att) is None

    def test_voice_warrants_response(self):
        listener = self._listener()
        msg = MagicMock()
        msg.mentions = []
        msg.reference = None
        msg.content = ""
        assert listener._is_response_warranted(msg, False, has_voice=True) is True

    def test_should_not_skip_voice_only_message(self):
        listener = self._listener()
        msg = MagicMock()
        msg.author.bot = False
        msg.author.id = 12345
        msg.content = ""
        msg.channel.id = 111
        msg.mentions = []
        msg.reference = None
        att = MagicMock()
        att.is_voice_message = MagicMock(return_value=True)
        att.filename = "voice-message.ogg"
        att.content_type = "audio/ogg"
        msg.attachments = [att]

        with patch("bot.listener.OWNER_USER_ID", 1), \
             patch("bot.listener.EXCLUDED_CHANNEL_IDS", []), \
             patch("bot.listener.TARGET_CHANNEL_IDS", []), \
             patch("bot.listener.RESPOND_MODE", "questions"):
            assert listener._should_skip(msg) is False

    def test_transcript_skips_courtesy(self):
        listener = self._listener()
        msg = MagicMock()
        msg.mentions = []
        msg.reference = None
        with patch("bot.listener.RESPOND_MODE", "questions"):
            assert listener._voice_transcript_wants_reply(msg, "好的谢谢") is False

    def test_transcript_keeps_question(self):
        listener = self._listener()
        msg = MagicMock()
        msg.mentions = []
        msg.reference = None
        with patch("bot.listener.RESPOND_MODE", "questions"):
            assert listener._voice_transcript_wants_reply(msg, "TLT现在能买吗？") is True
