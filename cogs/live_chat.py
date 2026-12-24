"""
cogs/live_chat.py — bot vào voice và TRÒ CHUYỆN bằng giọng nói thật.

Khác hẳn tính năng đọc câu trả lời của `cogs/ask.py`:

    ask.py      : gõ chữ -> QAAggregator -> Google TTS -> phát 1 đoạn -> rời
    live_chat.py: NÓI    -> gemini-4-live (audio 2 chiều) -> bot nói lại

Lệnh:
    /live join    — bot vào kênh voice bạn đang ở và chờ được gọi tên
    /live leave   — kết thúc buổi (AI CŨNG ĐƯỢC, không riêng người bật)
    /live status  — đang chạy thế nào, tốn bao nhiêu token

==============================================================================
MỘT BUỔI, NHIỀU PHIÊN LIVE API
==============================================================================

Live API tính token theo giây audio, kể cả lúc im lặng, nên không mở sẵn:

    CHỜ  : chỉ nghe tại chỗ, dò tên "My" (services/wake_word.py). 0 token.
      | nghe thấy tên -> mở Live API, gửi luôn cả câu vừa thu
      v
    THỨC : nói chuyện bình thường, hỏi tiếp không cần gọi tên.
      | trả lời xong mà LIVE_FOLLOWUP_SECONDS giây không ai nói gì tiếp, hoặc
      | model thấy câu có tên đó không phải nói với nó (IGNORE_TOOL)
      v
    CHỜ  : đóng Live API. Lần gọi sau nối tiếp phiên cũ nên bot vẫn nhớ chuyện.

Mọi lần THỨC -> CHỜ đều do `_uplink()` làm; chỗ khác chỉ đặt `_sleep_requested`.

==============================================================================
BA THỨ KHÔNG HIỂN NHIÊN TRONG FILE NÀY
==============================================================================

1. `vc.play(source)` được gọi **ĐÚNG MỘT LẦN** cho cả buổi. Audio của model
   chảy nhỏ giọt vào `LivePCMSource`, không phải "có đủ rồi mới phát". Gọi
   play() mỗi lần model nói là tự dựng lại đúng cái lỗi chồng tiếng mà
   `services/voice_player.py` sinh ra để chống.

2. `_MixSink.write()` chạy ở **THREAD đọc packet** của voice_recv, không phải
   event loop. Trong đó chỉ được làm việc thuần CPU, cực nhanh, không `await`,
   không gọi API Discord. Nên nó chỉ đổ byte vào `SpeakerMixer` (có lock) và
   thoát.

3. Lúc THỨC, uplink phải **đều nhịp 20ms**, kể cả khi không ai nói (gửi im lặng).
   Gửi dồn hoặc gửi ngắt quãng làm VAD của model nhận sai điểm kết thúc câu →
   bot chen ngang giữa câu hoặc ngồi im chờ mãi.

==============================================================================
QUYỀN RIÊNG TƯ — CHỦ Ý THIẾT KẾ, KHÔNG PHẢI THỦ TỤC
==============================================================================

Tính năng này gửi giọng nói của người trong kênh ra server Google (chỉ lúc
THỨC; lúc CHỜ thì tiếng nói không rời khỏi máy chạy bot). Vì vậy:
- `/live join` thông báo CÔNG KHAI trong kênh text, không lặng lẽ.
- `/live leave` ai trong kênh cũng gọi được, không cần là người bật. Bảo
  bot nghỉ bằng lời cũng được (`config.LIVE_SMART_STOP`): model tự hiểu ý và
  gọi hàm `end_live_session`, không so khớp từ khoá nào cả.
- Phiên âm hai chiều được in ra kênh text, để "bot đang nghe gì" là chuyện
  nhìn thấy được. Trừ câu bot bỏ qua: chỉ ghi vào log là đã bỏ qua một câu.
- Không ghi file audio. Không lưu nội dung hội thoại vào DB.
- Tự rời khi kênh không còn ai. (Có thể đặt thêm giới hạn im lặng / độ dài
  buổi trong config, mặc định tắt.)
"""

from __future__ import annotations

import asyncio
import contextlib
import functools
import logging
import time
from collections.abc import Awaitable, Callable

import discord
from discord import app_commands
from discord.ext import commands
from google.genai import types as genai_types

import config
from data.personas import DEFAULT_PERSONA, get_persona
from db import feature_config_repository
from services import web_search
from services.live_audio import (
    SILENT_DISCORD_FRAME,
    LivePCMSource,
    Resampler,
    SpeakerMixer,
)
from services.live_music import VOLUME_STEP, LiveMusicPlayer
from services.live_voice_service import (
    LiveConversation,
    LiveEventType,
    LiveUsage,
)
from services.voice_clone import VoiceCloneStream
from services.voice_player import VoiceBusyError, VoicePlayerError
from services.wake_word import (
    SpeechBuffer,
    WakeWordDetector,
    WakeWordError,
    contains_wake_word,
)
from services.web_search import WebSearchError
from services.youtube_music import MusicError, Track, missing_requirements

logger = logging.getLogger(__name__)

try:
    from discord.ext import voice_recv
except ImportError:  # pragma: no cover
    voice_recv = None  # type: ignore[assignment]

# Tên feature trong bảng feature_config (/toggle_feature). Mặc định BẬT, an
# toàn vì tính năng chỉ chạy khi có người gọi /live join.
LIVE_FEATURE_NAME = "live_voice_chat"

# Tên chủ session trong services/voice_player.py.
SESSION_OWNER = "live_chat"

UPLINK_TICK_SECONDS = 0.02
WATCHDOG_TICK_SECONDS = 5.0

# Bán song công (xem config.LIVE_HALF_DUPLEX): nghe lại SAU khi bot nói xong
# bao lâu. Cần một khoảng đệm vì loa của người trong kênh còn vang nốt đuôi
# câu bot vừa nói, nghe lại ngay là bot tự nghe chính mình.
HALF_DUPLEX_TAIL_SECONDS = 0.4

# Chốt an toàn: nếu vì lý do gì mà `turn_complete` không bao giờ tới thì
# trạng thái "đang nói" sẽ treo và bot ngồi câm nghe không ai. Quá ngưỡng này
# là tự mở tai lại, kèm log cảnh báo.
HALF_DUPLEX_MAX_MUTE_SECONDS = 60.0

# Có câu model chưa xử lý xong thì LIVE_FOLLOWUP_SECONDS chưa được tính: đóng lúc
# đó là cắt mất câu trả lời (model nghĩ 1-2.5 giây, tìm nhạc còn lâu hơn). Chờ
# quá ngưỡng này mà model không phản ứng gì (chỉ là tiếng ồn) thì thôi.
VERDICT_WAIT_SECONDS = 10.0
# Chốt chi phí: tiếng ồn liên tục thì không bao giờ "ngừng nói". Quá ngưỡng này
# mà bot không nói câu nào là đóng Live API.
MAX_UNANSWERED_SECONDS = 45.0
# Phiên trước đóng quá lâu thì lần gọi sau mở phiên MỚI, không nhớ chuyện cũ.
# Google chỉ cho nối tiếp trong 2 giờ, quá hạn là lỗi ngay lúc được gọi; mà để
# nửa tiếng thì cũng là chuyện khác rồi, gửi lại ngữ cảnh cũ chỉ tốn token.
RESUME_MAX_AGE_SECONDS = 30 * 60.0

# ------------------------------------------------------------------------------
# BỎ QUA CÂU KHÔNG PHẢI NÓI VỚI BOT
# ------------------------------------------------------------------------------
# Model chỉ trả AUDIO nên không có cách nào "trả lời rỗng": không cho nó một lối
# thoát thì nghe gì nó cũng đáp. Lối thoát là hàm này.
#
# NON_BLOCKING + kết quả SILENT, đã đo 2026-12-22: model im hẳn mà phiên vẫn
# sống. Khai BLOCKING thì trả kết quả xong nó còn phát ra gần 1 giây audio.
IGNORE_TOOL = "ignore_speech"

IGNORE_TOOL_DECL = genai_types.Tool(
    function_declarations=[
        genai_types.FunctionDeclaration(
            name=IGNORE_TOOL,
            description=(
                "Stay silent. Call this INSTEAD of speaking when what you just "
                "heard was not said to you. "
                "Never speak before or after calling it."
            ),
            behavior=genai_types.Behavior.NON_BLOCKING,
        )
    ]
)

# ------------------------------------------------------------------------------
# TẮT BOT BẰNG LỜI NÓI (config.LIVE_SMART_STOP)
# ------------------------------------------------------------------------------
# KHÔNG so khớp từ khoá: model nghe cả câu, tự hiểu là người ta muốn bot rời
# kênh hay không, rồi GỌI HÀM này. Lời gọi hàm về thành một message riêng có
# cấu trúc (`tool_call`), không lẫn vào giọng nói — chèn tag vào câu trả lời
# thì không được vì model chỉ trả AUDIO: tag sẽ bị đọc to ra loa.
END_SESSION_TOOL = "end_live_session"

END_SESSION_TOOL_DECL = genai_types.Tool(
    function_declarations=[
        genai_types.FunctionDeclaration(
            name=END_SESSION_TOOL,
            description=(
                "Leave the voice channel and end this voice chat for good. "
                "Call it ONLY when someone in the channel clearly wants YOU "
                "to leave, stop the conversation, or turn yourself off, in "
                "any language or wording (for example: 'okay bye, you can go "
                "now', 'thôi nghỉ đi', 'tắt bot đi', 'turn off', 'get out of "
                "the channel'). Do NOT call it when they only want you to be "
                "quiet for a moment, ask to stop something else (music, a "
                "video, a game, another person), say that THEY are leaving or "
                "going to bed, or are just joking or quoting someone. If "
                "you are not sure, ask one short question instead. Say one "
                "very short goodbye BEFORE calling it."
            ),
        )
    ]
)

# ------------------------------------------------------------------------------
# TÌM WEB (config.LIVE_WEB_SEARCH)
# ------------------------------------------------------------------------------
# Hàm của mình, tìm ở services/web_search.py — KHÔNG dùng công cụ Google Search
# có sẵn của Gemini (lý do ở đầu file đó). Câu tìm được in ra kênh text, cùng lý
# do in phiên âm: mọi thứ bot làm với lời người trong kênh phải nhìn thấy được.
SEARCH_TOOL = "web_search"
TIME_TOOL = "get_current_time"

SEARCH_TOOL_DECL = genai_types.Tool(
    function_declarations=[
        genai_types.FunctionDeclaration(
            name=SEARCH_TOOL,
            description=(
                "Search the web and get a short answer. Call it whenever a "
                "question needs information that is recent, changes over time, "
                "or that you are not sure about: news, prices, exchange rates, "
                "match results, weather, schedules, who currently holds a "
                "position... Takes a few seconds."
            ),
            parameters=genai_types.Schema(
                type=genai_types.Type.OBJECT,
                properties={
                    "query": genai_types.Schema(
                        type=genai_types.Type.STRING,
                        description=(
                            "One complete, self-contained question in the "
                            "speaker's language. Include the place, team or "
                            "date from earlier in the conversation if needed. "
                            "Never include anyone's personal information."
                        ),
                    )
                },
                required=["query"],
            ),
        ),
        genai_types.FunctionDeclaration(
            name=TIME_TOOL,
            description="Get the current date, weekday and time in Vietnam.",
        ),
    ]
)


# ------------------------------------------------------------------------------
# PHÁT NHẠC (/toggle_feature ten:live_music, mặc định BẬT)
# ------------------------------------------------------------------------------
# Cũng KHÔNG có từ khoá nào: model tự hiểu ai đó muốn nghe gì, tự nghĩ ra câu
# tìm kiếm rồi gọi hàm. Tìm/tải ở services/youtube_music.py, hàng chờ ở
# services/live_music.py, trộn dưới giọng bot ở services/live_audio.py.
LIVE_MUSIC_FEATURE_NAME = "live_music"

PLAY_MUSIC_TOOL = "play_music"
SKIP_MUSIC_TOOL = "skip_music"
STOP_MUSIC_TOOL = "stop_music"
MUSIC_VOLUME_TOOL = "set_music_volume"
MUSIC_TOOLS = {PLAY_MUSIC_TOOL, SKIP_MUSIC_TOOL, STOP_MUSIC_TOOL, MUSIC_VOLUME_TOOL}

MUSIC_TOOL_DECL = genai_types.Tool(
    function_declarations=[
        genai_types.FunctionDeclaration(
            name=PLAY_MUSIC_TOOL,
            description=(
                "Find ONE song on YouTube and play it in the voice channel. If "
                "a song is already playing, the new one is added to the queue. "
                "Call it whenever someone wants to hear music, however they "
                "phrase it and in any language. Do NOT call it when they are "
                "only talking about a song without wanting to hear it."
            ),
            parameters=genai_types.Schema(
                type=genai_types.Type.OBJECT,
                properties={
                    "query": genai_types.Schema(
                        type=genai_types.Type.STRING,
                        description=(
                            "What to search on YouTube: song title plus artist "
                            "if known, spelled properly (fix speech recognition "
                            "mistakes). If the request is vague (a mood, a "
                            "genre, just an artist), choose one specific "
                            "well-known song that fits."
                        ),
                    )
                },
                required=["query"],
            ),
        ),
        genai_types.FunctionDeclaration(
            name=SKIP_MUSIC_TOOL,
            description=(
                "Skip the current song and move on to the next one in the "
                "queue. Call it when someone does not want this song anymore "
                "but has not asked for the music to stop altogether."
            ),
        ),
        genai_types.FunctionDeclaration(
            name=STOP_MUSIC_TOOL,
            description=(
                "Stop the music completely and clear the queue, while you stay "
                "in the channel and keep talking."
            ),
        ),
        genai_types.FunctionDeclaration(
            name=MUSIC_VOLUME_TOOL,
            description=(
                "Change the music volume. Call it when someone finds the music "
                "too loud or too quiet, or asks for a specific level. It does "
                "not affect your own voice."
            ),
            parameters=genai_types.Schema(
                type=genai_types.Type.OBJECT,
                properties={
                    "change": genai_types.Schema(
                        type=genai_types.Type.STRING,
                        enum=["louder", "quieter", "exact"],
                    ),
                    "percent": genai_types.Schema(
                        type=genai_types.Type.INTEGER,
                        description="0-100. Only used when change is 'exact'.",
                    ),
                },
                required=["change"],
            ),
        ),
    ]
)


def _live_tools(music: bool = False) -> list[genai_types.Tool]:
    """Các công cụ gửi lên Live API lúc mở phiên, theo cờ trong config."""
    tools = [IGNORE_TOOL_DECL]
    if music:
        tools.append(MUSIC_TOOL_DECL)
    if config.LIVE_SMART_STOP:
        tools.append(END_SESSION_TOOL_DECL)
    if config.LIVE_WEB_SEARCH:
        tools.append(SEARCH_TOOL_DECL)
    return tools


# Model gọi hàm xong thì chờ nó nói nốt câu tạm biệt rồi mới rời, nhưng
# không chờ quá ngưỡng này — người ta vừa bảo nghỉ, ngồi lì là sai.
GOODBYE_MAX_SECONDS = 8.0
GOODBYE_POLL_SECONDS = 0.1

# Cắt phiên âm trước khi gửi: embed/message của Discord tối đa 2000 ký tự.
MAX_TRANSCRIPT_CHARS = 1800

# Luật "khi nào mới được nói", đặt TRƯỚC persona và nhắc lại ở cuối. Đo
# 2026-12-22: chỉ đặt ở cuối thì persona cà khịa vẫn nhảy vào đáp chuyện phiếm.
VOICE_REPLY_RULE = f"""\
LUẬT SỐ 1, ƯU TIÊN CAO NHẤT, ĐỨNG TRÊN MỌI THỨ BÊN DƯỚI:
Trong kênh voice này mọi người gọi mày là "My" (tên trên Discord là Callera). Mày
ngồi trong kênh đông người và nghe được cả những câu không dành cho mày. Nghe xong mỗi câu, xét trước đã:
- Là CÂU HỎI hoặc YÊU CẦU dành cho mày, hoặc hỏi tiếp chuyện vừa nói với mày:
  trả lời.
- Nói chuyện tình cảm VỚI mày (khen, tỏ tình, trêu, dỗi, hỏi han, chào mày): đáp
  lại tự nhiên, đúng cảm xúc của mày.
- Chỉ gọi mỗi tên mày: đáp một hai từ để người ta nói tiếp.
- Còn lại đều BỎ QUA: gọi hàm `{IGNORE_TOOL}` và không nói một từ nào. Gồm: kể
  chuyện, nhận xét, cảm thán, cười, chào nhau, người ta nói với nhau, kể cả nói
  VỀ mày chứ không phải nói VỚI mày.
Dấu hiệu KHÔNG phải nói với mày: gọi tên người khác ("đi ăn không Nam?"), hoặc kể
chuyện trống không mà không gọi tên mày ("hôm qua đá bóng thua, chán vãi"). Đừng
nhảy vào an ủi hay bình luận. Không chắc thì BỎ QUA.

"""

VOICE_REPLY_RULE_EN = f"""\
RULE NUMBER 1, HIGHEST PRIORITY, ABOVE EVERYTHING BELOW:
In this voice channel people call you "My" (pronounced "mee"; your Discord \
name is Callera). You sit in a busy \
voice channel and also hear things that are not meant for you. After each \
sentence, decide first:
- It is a QUESTION or a REQUEST addressed to you, or a follow-up to what you \
were just discussing: answer it.
- It is something personal said TO you (a compliment, a confession, teasing, \
"how are you", a greeting): respond naturally, with your own feelings.
- It is only your name: answer in one or two words so they can go on.
- Anything else, IGNORE it: call the `{IGNORE_TOOL}` function and do not say a \
single word. That covers stories, comments, exclamations, laughter, greetings \
between people, and people talking to each other, including ABOUT you rather \
than TO you.
Signs it was NOT said to you: it names someone else ("wanna eat, Nam?"), or it \
is a story told to the room without your name ("we lost yesterday, so annoying"). \
Do not jump in to comfort or comment. If you are not sure, IGNORE it.

"""

# Hướng dẫn thêm vào persona khi nói chuyện bằng GIỌNG. Persona gốc
# (data/personas.py) được viết cho câu trả lời dạng CHỮ: nó cho phép markdown,
# emoji, gạch đầu dòng, link — đọc ra miệng thì nghe rất kỳ.
VOICE_STYLE_SUFFIX = f"""

--- Bối cảnh: mày đang NÓI CHUYỆN BẰNG GIỌNG trong voice channel Discord ---
- TRẢ LỜI THẬT NGẮN (luật này thay cho mọi giới hạn độ dài ở trên): MỘT câu,
  tối đa khoảng 20 từ, vào thẳng ý chính. Không mở bài, không nhắc lại câu
  hỏi, không hỏi ngược lại cuối câu. Chỉ khi người ta xin kể chuyện hoặc giải
  thích kỹ thì mới được tối đa 3 câu ngắn.
- KHÔNG dùng markdown, gạch đầu dòng, emoji, link, code block — mọi thứ mày
  nói đều bị đọc thành tiếng.
- Có thể có NHIỀU NGƯỜI trong kênh cùng lúc, và mày nghe tất cả trộn vào một
  dòng âm thanh nên không phân biệt được ai đang nói. Đừng đoán bừa tên người.
- Nhắc lại luật số 1: câu vừa nghe KHÔNG phải nói với mày thì không nói một từ nào, chỉ gọi hàm `{IGNORE_TOOL}`.
- Đúng là đang hỏi mày mà nghe không rõ thì hỏi lại, đừng tự bịa ra nội dung.
"""

# Chỉ thêm vào prompt khi bật config.LIVE_SMART_STOP (lúc đó mới có hàm).
VOICE_STOP_RULE = f"""\
- Ai muốn mày RỜI KÊNH / tắt mày / kết thúc buổi (nói kiểu gì, tiếng gì cũng
  được) thì chào tạm biệt MỘT câu thật ngắn rồi gọi hàm `{END_SESSION_TOOL}`.
  Chỉ bảo im tạm, bảo tắt nhạc hay tắt thứ khác, hoặc đùa giỡn thì KHÔNG gọi.
  NGƯỜI TA tự chào đi ngủ, đi về, đi ăn cũng KHÔNG gọi: họ đi chứ không đuổi mày.
  Không chắc thì hỏi lại một câu ngắn.
"""

# Chỉ thêm vào prompt khi bật config.LIVE_WEB_SEARCH.
VOICE_SEARCH_RULE = f"""\
- Hỏi chuyện MỚI, hay thay đổi, hoặc mày không chắc (tin tức, giá cả, tỉ số,
  thời tiết, lịch...) thì gọi hàm `{SEARCH_TOOL}` rồi mới trả lời, đừng đoán. Hỏi
  ngày giờ thì gọi `{TIME_TOOL}`. Nói lại kết quả NGẮN gọn bằng lời của mày: không
  đọc link, không đọc tên trang web. Tìm không ra thì nói thật là không ra.
"""

# Chỉ thêm vào prompt khi buổi này phát nhạc được.
VOICE_MUSIC_RULE = f"""\
- Mày BẬT NHẠC được ngay trong kênh. Ai muốn nghe nhạc (nói kiểu gì cũng được)
  thì gọi hàm `{PLAY_MUSIC_TOOL}`: tự suy ra tên bài và ca sĩ, họ nói chung
  chung thì tự chọn một bài CỤ THỂ hợp ý, đừng hỏi đi hỏi lại. Chán bài đang
  phát, muốn tắt nhạc, chê nhạc to/nhỏ thì gọi `{SKIP_MUSIC_TOOL}`,
  `{STOP_MUSIC_TOOL}`, `{MUSIC_VOLUME_TOOL}`. Chỉ kể chuyện về bài hát thì
  KHÔNG gọi. Chưa gọi hàm thì đừng nói là đã bật.
"""

# ------------------------------------------------------------------------------
# CHẾ ĐỘ TIẾNG ANH (/toggle_feature ten:live_english, mặc định TẮT)
# ------------------------------------------------------------------------------
# Khi bật: bot NÓI và NHẮN mọi thứ thuộc /live bằng tiếng Anh. Người trong
# kênh vẫn nói tiếng Việt được — bot hiểu, nhưng trả lời bằng tiếng Anh.
# Chỉ áp dụng lúc `/live join`: buổi đang chạy giữ nguyên ngôn ngữ, vì system
# prompt + giọng đã gửi lên API lúc mở session.
LIVE_ENGLISH_FEATURE_NAME = "live_english"

LANG_VI = "vi"
LANG_EN = "en"

# Persona gốc (data/personas.py) viết bằng TIẾNG VIỆT, xưng "tao/mày". Chỉ
# đổi `language_code` thì model vẫn rất dễ trả lời tiếng Việt theo persona —
# nên luật ngôn ngữ phải nói thẳng, và nói ở CẢ ĐẦU lẫn CUỐI system prompt
# (đầu: ưu tiên cao nhất; cuối: thứ model đọc gần nhất).
VOICE_LANGUAGE_PREFIX_EN = """\
LANGUAGE RULE — HIGHEST PRIORITY, OVERRIDES EVERYTHING BELOW:
In this session you speak ONLY ENGLISH. The personality description below is \
written in Vietnamese, but you must never answer in Vietnamese.

"""

VOICE_STYLE_SUFFIX_EN = f"""

--- Context: you are TALKING OUT LOUD in a Discord voice channel ---
- ALWAYS reply in ENGLISH, even when people speak Vietnamese or mix \
languages. Understand them, then answer in English. Never switch to \
Vietnamese, not even for a single word, unless someone explicitly asks how \
to say something in Vietnamese.
- Keep the personality and attitude described above, but express it \
naturally in English (the Vietnamese "tao/mày" style becomes casual, cheeky \
English — do not translate word by word).
- Keep replies VERY SHORT (this overrides every length limit above): ONE \
sentence, about 20 words at most, straight to the point. No introduction, do \
not repeat the question, do not end with a question of your own. Only when \
someone asks for a story or a detailed explanation may you use up to 3 short \
sentences.
- NO markdown, bullet points, emoji, links or code blocks — everything you \
say is read out loud.
- There may be SEVERAL people in the channel, all mixed into one audio \
stream, so you cannot tell who is speaking. Do not guess names.
- Rule number 1 again: if what you just heard was NOT said to you, do not say a single word, only call `{IGNORE_TOOL}`.
- If they are clearly asking you but you did not hear well, ask again instead \
of making things up.
"""

VOICE_STOP_RULE_EN = f"""\
- If someone wants you to LEAVE the channel, turn yourself off or end the \
session (any wording, any language), say ONE very short goodbye, then call \
the `{END_SESSION_TOOL}` function. Do NOT call it when they only want you to \
be quiet for a moment, ask to stop the music or something else, or are \
joking. When people say that THEY are leaving or going to bed, do NOT call it \
either: they are going, not sending you away. If you are not sure, ask one short question.
"""

VOICE_SEARCH_RULE_EN = f"""\
- For anything RECENT, that changes over time, or that you are not sure about \
(news, prices, scores, weather, schedules...), call `{SEARCH_TOOL}` before \
answering instead of guessing. For the date or time, call `{TIME_TOOL}`. \
Retell the result BRIEFLY in your own words: do not read out links or website \
names. If nothing was found, say so honestly.
"""

VOICE_MUSIC_RULE_EN = f"""\
- You can PLAY MUSIC in this channel. When someone wants to hear music, \
however they say it, call `{PLAY_MUSIC_TOOL}`: work out the title and artist \
yourself, and if the request is vague pick one SPECIFIC song that fits \
instead of asking back and forth. If they are tired of the song, want the \
music off, or find it too loud or quiet, call `{SKIP_MUSIC_TOOL}`, \
`{STOP_MUSIC_TOOL}` or `{MUSIC_VOLUME_TOOL}`. If they are only talking about \
a song, do NOT call anything. Never claim music is on before calling.
"""

# Mọi tin nhắn /live gửi vào Discord, theo ngôn ngữ của buổi. Thêm chuỗi mới
# thì thêm vào CẢ HAI — scratch test kiểm tra hai bên đủ cùng bộ key.
# Log (logger.*) cố ý KHÔNG nằm ở đây: log là cho người vận hành, giữ tiếng
# Việt.
MESSAGES: dict[str, dict[str, str]] = {
    LANG_VI: {
        # --- trước khi có buổi ---
        "feature_off": (
            "Tính năng trò chuyện voice đang TẮT ở server này. "
            "Admin bật lại bằng `/toggle_feature live_voice_chat`."
        ),
        "not_in_voice": "Bạn phải đang ở trong một kênh voice đã, rồi gọi lại `/live join`.",
        "already_running": (
            "Mình đang trò chuyện ở **{channel}** rồi. "
            "Dùng `/live leave` để kết thúc buổi đó trước."
        ),
        "voice_busy": "Voice của server đang bị chiếm: {error}",
        "voice_failed": "Không vào voice được: {error}",
        "open_unexpected": (
            "Có lỗi không lường trước khi kết nối tới Gemini Live, thử lại sau nhé."
        ),
        "wake_unavailable": (
            "Chưa nạp được bộ nhận tên trên máy chạy bot nên mình chưa vào "
            "được: {error}. Người vận hành cần build lại image của bot."
        ),
        "start_failed": "Không khởi động được buổi trò chuyện, thử lại nhé.",
        "deafened_no_perm": (
            "⚠️ Bot đang bị **server-deafen** nên sẽ không nghe được ai nói. "
            "Nhờ admin bỏ deafen cho bot (hoặc cấp quyền *Deafen Members* "
            "để bot tự bỏ) rồi thử lại."
        ),
        "deafened_failed": "⚠️ Bot đang bị server-deafen và không tự bỏ được: {error}",
        # --- thông báo lúc join ---
        "join_header": (
            "🎙️ **Mình vào {channel} rồi. Cần gì thì gọi tên mình: "
            "\"My ơi, ...\".**"
        ),
        "join_followup": (
            "• Mình trả lời xong thì **{seconds:.0f} giây** sau đó hỏi tiếp không cần "
            "gọi tên. Quá thời gian đó thì gọi lại nhé."
        ),
        "join_privacy": (
            "• Chưa ai gọi thì mình chỉ nghe tại chỗ. Khi được gọi, câu đó và đoạn nói "
            "chuyện sau đó mới được gửi tới Gemini (`{model}`). Mình **không ghi âm, "
            "không lưu lại**."
        ),
        "join_transcript": "• Câu nào mình trả lời thì phiên âm sẽ hiện ở kênh này.",
        "join_search": (
            "• Hỏi tin mới, giá cả, tỉ số... thì mình **tìm trên web** rồi trả lời "
            "(chậm hơn vài giây). Mình tra gì cũng hiện ở đây."
        ),
        "join_music": (
            "• Muốn nghe nhạc thì **gọi tên rồi nói**, mình tự tìm trên YouTube rồi "
            "bật. Bỏ bài, tắt nhạc, to nhỏ cũng vậy."
        ),
        "join_stop": "• **Bất kỳ ai** trong kênh đều có thể dừng bằng `/live leave`.",
        "join_stop_voice": (
            "• **Bất kỳ ai** trong kênh đều có thể dừng bằng `/live leave`, "
            'hoặc cứ bảo mình nghỉ (vd "**thôi nghỉ đi My**").'
        ),
        "join_half_duplex_on": (
            "• Trong lúc mình đang nói thì mình **không nghe** (tránh chồng tiếng "
            "khi nhiều người nói cùng lúc) — mình nói xong sẽ nghe lại ngay."
        ),
        "join_half_duplex_off": "• Có thể ngắt lời mình giữa câu.",
        "join_limits": "• Tự rời khi: {limits}.",
        "limit_idle": "im lặng {seconds:.0f}s",
        "limit_max": "quá {minutes:.0f} phút",
        "limit_empty": "kênh không còn ai",
        # --- trong buổi ---
        "live_lost": (
            "⚠️ Mình mất kết nối tới Gemini nên không trả lời được câu vừa rồi. "
            "Gọi lại tên mình để thử lại nhé."
        ),
        "transcript_heard": "🗣️ **nghe được:** {text}",
        "transcript_said": "🤖 **Callera:** {text}",
        "transcript_search": "🔎 **tìm web:** {text}",
        "music_loading": "🎵 **Đang tải:** {song}",
        "music_queued": "➕ **Vào hàng chờ (thứ {position}):** {song}",
        "music_playing": "▶️ **Đang phát:** {song}",
        "music_failed": "⚠️ Không tải được {song}, mình bỏ qua bài này.",
        "dave_failed": (
            "Tầng mã hoá voice của Discord không hồi lại được nên mình phải "
            "dừng buổi trò chuyện. Thử `/live join` lại nhé."
        ),
        "session_ended": (
            "👋 Kết thúc buổi trò chuyện ({reason}). Đã nói chuyện {minutes:.1f} phút."
        ),
        # --- lý do kết thúc (hiện trong session_ended) ---
        "reason_empty": "không còn ai trong kênh voice",
        "reason_idle": "không ai nói trong {seconds:.0f} giây",
        "reason_max": "đã hết {minutes:.0f} phút tối đa mỗi buổi",
        "reason_voice_stop": "có người bảo mình rời kênh",
        "reason_leave": "{name} gọi /live leave",
        "reason_kicked": "bot bị ngắt khỏi kênh voice",
        "reason_moved": "bot bị chuyển sang kênh khác",
        "reason_unload": "bot đang tắt/reload",
        "reason_start_failed": "lỗi khi khởi động",
        "reason_dave": "tầng mã hoá DAVE không sẵn sàng lại được",
        # --- /live leave ---
        "no_session": "Hiện không có buổi trò chuyện nào đang chạy.",
        "left": "👋 Xong, mình ra. Buổi vừa rồi dài {minutes:.1f} phút.",
        # --- /live status ---
        "status_no_session": (
            "Không có buổi nào đang chạy. Vào voice rồi gõ `/live join` để bắt đầu."
        ),
        "status_channel": "**Kênh:** {channel}",
        "status_language": "**Ngôn ngữ:** Tiếng Việt",
        "status_model": "**Model:** `{model}`",
        "status_awake": "**Trạng thái:** đang trò chuyện (Gemini đang mở, có tốn token)",
        "status_waiting": "**Trạng thái:** chờ được gọi tên (không tốn token)",
        "status_wakes": (
            "**Đã được gọi:** {count} lần, Gemini mở tổng cộng {minutes:.1f} phút"
        ),
        "status_elapsed": "**Đã chạy:** {minutes:.1f} phút",
        "status_last_voice": "**Lần cuối có người nói:** {seconds:.0f}s trước",
        "status_speakers": "**Số người bot từng nghe thấy:** {count}",
        "status_tokens": "**Token:** {total} (vào {prompt} / ra {response})",
        "status_reconnects": "**Nối lại session:** {count} lần",
        "status_key_switches": "**Đổi key dự phòng:** {count} lần",
        "status_clone_on": "**Giọng clone:** đang dùng",
        "status_clone_down": (
            "**Giọng clone:** BẬT nhưng không nối được tới tiến trình đổi giọng — "
            "đang nói bằng giọng gốc"
        ),
        "status_pending": "**Audio chờ phát:** {count} byte",
        "status_dropped": "**Frame bỏ (uplink nghẽn):** {count}",
        "status_half_on": (
            "**Bán song công:** BẬT — đã bỏ {seconds:.0f}s tiếng trong lúc bot nói, "
            "mở tai lại {count} lần"
        ),
        "status_half_off": (
            "**Bán song công:** TẮT (ngắt lời được, nhưng kênh đông sẽ bị chồng tiếng)"
        ),
        "status_listening_no": "**Đang nghe:** KHÔNG (bot đang nói)",
        "status_listening_yes": "**Đang nghe:** có",
        "status_voice_stop_on": "**Tắt bằng lời nói:** BẬT (mình tự hiểu khi được bảo nghỉ)",
        "status_voice_stop_off": "**Tắt bằng lời nói:** TẮT (chỉ `/live leave`)",
        "status_search_on": "**Tìm web:** BẬT — đã tìm {count} lần",
        "status_search_off": "**Tìm web:** TẮT",
        "status_music_on": "**Nhạc:** {song} (âm lượng {volume}%, còn {queued} bài chờ)",
        "status_music_idle": "**Nhạc:** không phát bài nào (âm lượng {volume}%)",
        "status_music_off": "**Nhạc:** TẮT",
    },
    LANG_EN: {
        "feature_off": (
            "Voice chat is turned OFF on this server. "
            "An admin can turn it back on with `/toggle_feature live_voice_chat`."
        ),
        "not_in_voice": "Join a voice channel first, then run `/live join` again.",
        "already_running": (
            "I'm already chatting in **{channel}**. "
            "Use `/live leave` to end that session first."
        ),
        "voice_busy": (
            "The server's voice connection is busy with another feature right now. "
            "Try again in a moment."
        ),
        "voice_failed": "I couldn't join the voice channel. Please try again.",
        "open_unexpected": (
            "Something unexpected went wrong while connecting to Gemini Live. "
            "Please try again later."
        ),
        "wake_unavailable": (
            "I can't join yet: the part that recognizes my name isn't installed on "
            "the bot's machine. The bot's operator needs to rebuild the image."
        ),
        "start_failed": "I couldn't start the conversation. Please try again.",
        "deafened_no_perm": (
            "⚠️ I'm **server-deafened**, so I can't hear anyone. Ask an admin to "
            "undeafen me (or give me the *Deafen Members* permission so I can do "
            "it myself), then try again."
        ),
        "deafened_failed": (
            "⚠️ I'm server-deafened and couldn't undeafen myself, so I can't hear anyone."
        ),
        "join_header": (
            "🎙️ **I'm in {channel} now. Call my name when you need me: "
            "\"My, ...\" (say \"mee\") — I'll answer in English.**"
        ),
        "join_followup": (
            "• For **{seconds:.0f} seconds** after I answer you can keep asking without "
            "my name. After that, just call me again."
        ),
        "join_privacy": (
            "• Until someone calls me I only listen locally. Once called, that sentence "
            "and the conversation after it are sent to Gemini (`{model}`). I **don't "
            "record or store** anything."
        ),
        "join_transcript": "• A transcript of whatever I answer will appear in this channel.",
        "join_search": (
            "• For news, prices, scores and the like I'll **search the web** first "
            "(a few seconds slower). Every search shows up here."
        ),
        "join_music": (
            "• Want music? **Call me and ask**, I'll find it on YouTube and play it. "
            "Skipping, stopping and volume work the same way."
        ),
        "join_stop": "• **Anyone** in the channel can stop me with `/live leave`.",
        "join_stop_voice": (
            "• **Anyone** in the channel can stop me with `/live leave`, "
            'or just tell me to leave (e.g. "**okay My, you can go now**").'
        ),
        "join_half_duplex_on": (
            "• While I'm talking I **don't listen** (so people talking over each "
            "other don't confuse me) — I'll listen again as soon as I finish."
        ),
        "join_half_duplex_off": "• You can interrupt me mid-sentence.",
        "join_limits": "• I'll leave automatically when: {limits}.",
        "limit_idle": "nobody talks for {seconds:.0f}s",
        "limit_max": "the session passes {minutes:.0f} minutes",
        "limit_empty": "the channel is empty",
        "live_lost": (
            "⚠️ I lost the connection to Gemini, so I couldn't answer that. "
            "Call my name to try again."
        ),
        "transcript_heard": "🗣️ **Heard:** {text}",
        "transcript_said": "🤖 **Callera:** {text}",
        "transcript_search": "🔎 **Searched the web:** {text}",
        "music_loading": "🎵 **Loading:** {song}",
        "music_queued": "➕ **Queued (#{position}):** {song}",
        "music_playing": "▶️ **Now playing:** {song}",
        "music_failed": "⚠️ I couldn't download {song}, so I'm skipping it.",
        "dave_failed": (
            "Discord's voice encryption layer couldn't recover, so I had to end "
            "the conversation. Try `/live join` again."
        ),
        "session_ended": (
            "👋 Conversation ended ({reason}). We talked for {minutes:.1f} minutes."
        ),
        "reason_empty": "nobody is left in the voice channel",
        "reason_idle": "nobody talked for {seconds:.0f} seconds",
        "reason_max": "the {minutes:.0f}-minute session limit was reached",
        "reason_voice_stop": "someone asked me to leave",
        "reason_leave": "{name} used /live leave",
        "reason_kicked": "I was disconnected from the voice channel",
        "reason_moved": "I was moved to another channel",
        "reason_unload": "the bot is shutting down or reloading",
        "reason_start_failed": "an error occurred while starting",
        "reason_dave": "the DAVE encryption layer could not recover",
        "no_session": "There's no voice conversation running right now.",
        "left": "👋 Done, I'm out. That session lasted {minutes:.1f} minutes.",
        "status_no_session": (
            "No session is running. Join a voice channel and type `/live join` to start."
        ),
        "status_channel": "**Channel:** {channel}",
        "status_language": "**Language:** English",
        "status_model": "**Model:** `{model}`",
        "status_awake": "**State:** in conversation (Gemini is open, using tokens)",
        "status_waiting": "**State:** waiting for my name (no tokens used)",
        "status_wakes": (
            "**Called:** {count} times, Gemini open for {minutes:.1f} minutes in total"
        ),
        "status_elapsed": "**Running for:** {minutes:.1f} minutes",
        "status_last_voice": "**Last heard someone:** {seconds:.0f}s ago",
        "status_speakers": "**People heard so far:** {count}",
        "status_tokens": "**Tokens:** {total} (in {prompt} / out {response})",
        "status_reconnects": "**Session reconnects:** {count}",
        "status_key_switches": "**Switched to backup key:** {count} times",
        "status_clone_on": "**Cloned voice:** in use",
        "status_clone_down": (
            "**Cloned voice:** ON but the converter is unreachable — "
            "using the original voice"
        ),
        "status_pending": "**Audio waiting to play:** {count} bytes",
        "status_dropped": "**Dropped frames (uplink congestion):** {count}",
        "status_half_on": (
            "**Half-duplex:** ON — ignored {seconds:.0f}s of audio while I was "
            "talking, resumed listening {count} times"
        ),
        "status_half_off": (
            "**Half-duplex:** OFF (you can interrupt me, but busy channels will overlap)"
        ),
        "status_listening_no": "**Listening:** NO (I'm talking)",
        "status_listening_yes": "**Listening:** yes",
        "status_voice_stop_on": "**Stop by voice:** ON (I'll leave when asked to)",
        "status_voice_stop_off": "**Stop by voice:** OFF (`/live leave` only)",
        "status_search_on": "**Web search:** ON — searched {count} times",
        "status_search_off": "**Web search:** OFF",
        "status_music_on": "**Music:** {song} (volume {volume}%, {queued} queued)",
        "status_music_idle": "**Music:** nothing playing (volume {volume}%)",
        "status_music_off": "**Music:** OFF",
    },
}


def _t(lang: str, key: str, **kwargs) -> str:
    """Lấy chuỗi theo ngôn ngữ; thiếu key bên tiếng Anh thì rơi về tiếng Việt."""
    table = MESSAGES.get(lang, MESSAGES[LANG_VI])
    template = table.get(key) or MESSAGES[LANG_VI][key]
    return template.format(**kwargs)


def _song_link(track: Track) -> str:
    """`[tên bài](<link>) (4:39)`. Tên bài do người lạ đặt nên phải escape."""
    title = discord.utils.escape_markdown(track.title[:150])
    title = title.replace("[", "(").replace("]", ")")
    return f"[{title}](<{track.url}>) ({track.length})"


class _MixSink(voice_recv.AudioSink if voice_recv else object):  # type: ignore[misc]
    """Nhận PCM 48k stereo theo từng user rồi đổ vào SpeakerMixer.

    CHẠY Ở THREAD KHÁC — xem mục 2 của docstring đầu file.
    """

    def __init__(self, mixer: SpeakerMixer) -> None:
        super().__init__()
        self.mixer = mixer
        self.speakers: set[int] = set()

    def wants_opus(self) -> bool:
        return False  # cần PCM đã decode, không phải opus thô

    def write(self, user, data) -> None:
        if user is None:
            # Chưa map được ssrc -> user. Bỏ frame này: không biết của ai thì
            # cũng không biết có phải bot khác hay không.
            return
        if getattr(user, "bot", False):
            # Server có bot nhạc riêng (prefix m!). Nhạc nền chảy vào Live API
            # là vừa đốt token vừa làm model trả lời loạn.
            return
        if not data.pcm:
            return
        self.speakers.add(user.id)
        self.mixer.add(user.id, data.pcm)

    def cleanup(self) -> None:
        self.speakers.clear()


class LiveSession:
    """Một buổi trò chuyện của một guild. Tạo bởi LiveChatCog."""

    def __init__(
        self,
        cog: "LiveChatCog",
        voice_client,
        voice_channel: discord.VoiceChannel,
        text_channel: discord.abc.Messageable,
        starter: discord.Member,
        open_live: Callable[..., Awaitable[LiveConversation]],
        lang: str = LANG_VI,
        music: bool = False,
    ) -> None:
        self.cog = cog
        self.voice_client = voice_client
        self.voice_channel = voice_channel
        self.text_channel = text_channel
        self.starter = starter
        # Mở một phiên Live API với prompt/giọng/công cụ của buổi này.
        self._open_live = open_live
        # Chốt lúc join, không đổi giữa buổi (xem LIVE_ENGLISH_FEATURE_NAME).
        self.lang = lang

        self.mixer = SpeakerMixer()
        self.resampler = Resampler()
        self.source = LivePCMSource()
        self.sink = _MixSink(self.mixer)

        # None = nói bằng giọng gốc của model (config.LIVE_VOICE_CLONE tắt).
        self.voice_clone: VoiceCloneStream | None = None
        if config.LIVE_VOICE_CLONE:
            self.voice_clone = VoiceCloneStream(
                config.LIVE_CLONE_URL,
                config.LIVE_CLONE_PITCH,
                play_cloned=self.source.feed,
                play_original=self._play_original_voice,
            )

        # None = buổi này không phát nhạc (cờ live_music tắt / thiếu yt-dlp).
        self.music: LiveMusicPlayer | None = None
        if music:
            self.music = LiveMusicPlayer(
                self.source,
                volume=config.LIVE_MUSIC_VOLUME,
                max_seconds=config.LIVE_MUSIC_MAX_MINUTES * 60,
                on_event=self._on_music_event,
            )
        self._music_active_at = 0.0

        self.started_at = time.monotonic()
        self.last_voice_at = time.monotonic()
        self.stop_reason: str | None = None

        # --- CHỜ / THỨC (xem đầu file) ---
        # None = đang CHỜ.
        self.conversation: LiveConversation | None = None
        # Phiên vừa đóng, để lần gọi sau nối tiếp.
        self._last_conversation: LiveConversation | None = None
        # Cộng dồn qua mọi phiên của buổi.
        self.usage = LiveUsage()
        self.wake_count = 0
        self._awake_seconds = 0.0
        self._woke_at = 0.0
        self._slept_at = 0.0
        self._speech = SpeechBuffer()
        self._wake_check: asyncio.Task | None = None
        self._closing: set[asyncio.Task] = set()
        self._sleep_requested = False
        # Phiên hỏng hẳn, đừng nối tiếp nó.
        self._live_lost = False
        # Từ lúc thức tới giờ bot đã trả lời câu nào chưa.
        self._answered = False
        # Bot im từ lúc nào: mốc đếm của LIVE_FOLLOWUP_SECONDS.
        self._quiet_since = 0.0
        self._quiet_before_turn = 0.0
        # Lần cuối model xử lý xong một câu (trả lời xong, hoặc bỏ qua).
        self._verdict_at = 0.0
        self._running_tools = 0
        # Vừa trả kết quả hàm: chờ model nói câu tiếp theo, tới tối đa lúc này.
        # Không dựa vào TURN_COMPLETE được: nó về ngay sau lời gọi hàm.
        self._reply_due_until = 0.0
        # Trạng thái của lượt đang diễn ra.
        self._turn_ignored = False
        self._turn_had_audio = False

        # --- trạng thái bán song công (config.LIVE_HALF_DUPLEX) ---
        # `_bot_turn_active`: model đã bắt đầu trả lời, chưa `turn_complete`.
        # Dùng CÁI NÀY chứ không chỉ dựa vào buffer phát: audio về theo từng
        # mảnh, giữa hai mảnh buffer có thể rỗng trong một nhịp 20ms và nếu
        # chỉ xem buffer thì tai bot mở ra đúng giữa câu nó đang nói.
        self._bot_turn_active = False
        self._resume_listening_at = 0.0
        self._muted_since: float | None = None
        self.muted_frames = 0
        self.resumed_count = 0

        # --- tắt bằng lời nói (config.LIVE_SMART_STOP) ---
        # `_leaving`: model đã gọi END_SESSION_TOOL, đang nói nốt câu tạm
        # biệt. Từ lúc này không nghe nữa, chỉ chờ nói xong rồi rời.
        self._leaving = False
        # Đã có audio tạm biệt về SAU khi bắt đầu rời chưa.
        self._goodbye_started = False

        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Lock()
        self._stopped = False
        self._user_text: list[str] = []
        self._bot_text: list[str] = []
        # Câu model đã tìm trên web trong lượt này (in kèm phiên âm).
        self._search_queries: list[str] = []
        self.search_count = 0

    def t(self, key: str, **kwargs) -> str:
        """Chuỗi hiển thị theo ngôn ngữ của buổi này."""
        return _t(self.lang, key, **kwargs)

    # --------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self.voice_client.listen(self.sink)
        self._start_playback()
        if self.voice_clone is not None:
            self.voice_clone.start()
        self._tasks = [
            asyncio.create_task(self._uplink(), name="live-uplink"),
            asyncio.create_task(self._watchdog(), name="live-watchdog"),
        ]

    async def stop(self, reason: str) -> None:
        async with self._stopping:
            if self._stopped:
                return
            self._stopped = True
            self.stop_reason = reason

            # stop() hay được gọi TỪ TRONG một trong các task này (watchdog
            # thấy kênh trống, downlink thấy session đóng). Cancel rồi await
            # chính mình là `RuntimeError: Task cannot await on itself`, và tệ
            # hơn: nó bay ra ở ĐÚNG giữa hàm nên mọi bước dọn dẹp bên dưới
            # (đóng WebSocket, nhả voice) bị bỏ qua — rò rỉ session im lặng.
            # Nên: bỏ task hiện tại ra. Cả _watchdog lẫn _downlink đều
            # `return` ngay sau khi gọi end_session nên không cần cancel chúng.
            current = asyncio.current_task()
            tasks = [*self._tasks, *([self._wake_check] if self._wake_check else [])]
            others = [task for task in tasks if task is not current]
            for task in others:
                task.cancel()
            for task in others:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._tasks.clear()

            if self.music is not None:
                with contextlib.suppress(Exception):
                    await self.music.close()

            if self.conversation is not None:
                self._awake_seconds += time.monotonic() - self._woke_at
                conversation, self.conversation = self.conversation, None
                with contextlib.suppress(Exception):
                    await conversation.close()
            if self._closing:
                await asyncio.gather(*self._closing, return_exceptions=True)
            self._speech.clear()

            if self.voice_clone is not None:
                with contextlib.suppress(Exception):
                    await self.voice_clone.close()
            self.source.close()
            with contextlib.suppress(Exception):
                if self.voice_client.is_listening():
                    self.voice_client.stop_listening()

            usage = self.usage
            logger.info(
                "[live] Kết thúc buổi ở guild %s (%s). Dài %.0fs, được gọi %d lần, "
                "Live API mở %.0fs, token=%s, nối lại=%d, frame bỏ=%d.",
                self.voice_channel.guild.id,
                reason,
                time.monotonic() - self.started_at,
                self.wake_count,
                self._awake_seconds,
                usage.total_tokens,
                usage.reconnects,
                usage.dropped_frames,
            )

    # ---------------------------------------------------------------- playback

    # Giọng bot đi qua các hàm dưới đây, đừng gọi thẳng `self.source`: lúc bật
    # giọng clone, một phần audio còn đang nằm bên tiến trình đổi giọng.

    @property
    def _pending_speech_bytes(self) -> int:
        """Audio của bot chưa phát ra. > 0 nghĩa là bot đang nói."""
        converting = self.voice_clone.pending_bytes if self.voice_clone else 0
        return self.source.pending_bytes + converting

    def _speak(self, pcm24_mono: bytes) -> None:
        if self.voice_clone is not None:
            self.voice_clone.feed(pcm24_mono)
        else:
            self._play_original_voice(pcm24_mono)

    def _clear_speech(self) -> None:
        if self.voice_clone is not None:
            self.voice_clone.clear()
        self.source.clear()

    def _play_original_voice(self, pcm24_mono: bytes) -> None:
        self.source.feed(self.resampler.live_to_discord(pcm24_mono))

    def _start_playback(self) -> None:
        """Gọi vc.play() với source stream. CHỈ gọi lại nếu luồng phát chết giữa buổi."""
        loop = asyncio.get_running_loop()

        def _after(error: Exception | None) -> None:
            # Chạy ở thread phát audio -> phải đẩy về event loop.
            if error is None:
                return
            loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self._handle_playback_error(error))
            )

        self.voice_client.play(self.source, after=_after)

    async def _handle_playback_error(self, error: Exception) -> None:
        """Luồng phát chết giữa buổi — thường là DAVE chuyển epoch.

        Khi có người vào/ra kênh, nhóm MLS sang epoch mới và `encrypt_opus()`
        ném NotReady NGAY GIỮA THREAD PHÁT (xem docs/voice-dave-findings.md).
        Với tính năng phát-một-đoạn thì lượt đó mất là xong; với buổi trò
        chuyện dài thì phải dựng lại luồng phát, không thì bot câm nốt buổi.
        """
        if self._stopped:
            return
        logger.warning("[live] Luồng phát audio lỗi, thử dựng lại: %s", error)

        # Bỏ audio đang đọng: nó đã quá hạn để nói ra.
        self._clear_speech()

        if not await self.cog.voice_player.wait_for_encryption(self.voice_client):
            await self.stop(self.t("reason_dave"))
            await self._announce(self.t("dave_failed"))
            return

        try:
            if not self.voice_client.is_playing():
                self._start_playback()
                logger.info("[live] Đã dựng lại luồng phát audio.")
        except discord.ClientException as exc:
            logger.warning("[live] Không dựng lại được luồng phát: %s", exc)
            await self.stop(f"không dựng lại được luồng phát: {exc}")

    # ------------------------------------------------------------- chờ / thức

    @property
    def awake_seconds(self) -> float:
        """Tổng thời gian Live API đã mở trong buổi này."""
        if self.conversation is None:
            return self._awake_seconds
        return self._awake_seconds + time.monotonic() - self._woke_at

    def _listen_for_name(self, pcm_16k: bytes, voiced: bool) -> None:
        self._speech.add(pcm_16k, voiced)
        # Đang dò dở thì thôi: `due` vẫn giữ nguyên tới khi có lượt dò mới.
        if self._wake_check is None and self._speech.due:
            self._wake_check = asyncio.create_task(
                self._check_for_name(self._speech.take_check_window()),
                name="live-wake-check",
            )

    async def _check_for_name(self, pcm_16k: bytes) -> None:
        try:
            text = await asyncio.to_thread(self.cog.wake_detector.transcribe, pcm_16k)
            if contains_wake_word(text) and self.conversation is None:
                await self._wake()
        except Exception:
            # Hỏng một lượt dò thì lượt sau dò lại, không được giết cả buổi.
            logger.exception("[live] Lỗi khi dò tên")
        finally:
            self._wake_check = None

    async def _wake(self) -> None:
        """Có người gọi tên: mở Live API và gửi luôn câu vừa thu."""
        now = time.monotonic()
        if now - self._slept_at > RESUME_MAX_AGE_SECONDS:
            self._last_conversation = None
        self.conversation = await self._open_live(
            preroll=self._speech.take_all(),
            resume_from=self._last_conversation,
            usage=self.usage,
        )
        self.wake_count += 1
        self._woke_at = self._quiet_since = now
        self._sleep_requested = False
        self._answered = False
        self._verdict_at = 0.0
        self._reply_due_until = 0.0
        self._turn_ignored = False
        self._turn_had_audio = False
        self._tasks = [task for task in self._tasks if not task.done()]
        self._tasks.append(
            asyncio.create_task(self._downlink(self.conversation), name="live-downlink")
        )
        logger.info("[live] Nghe thấy tên — mở Live API (lần %d).", self.wake_count)

    def _should_sleep(self) -> bool:
        if self._sleep_requested:
            return True
        now = time.monotonic()
        if self._bot_turn_active or self._pending_speech_bytes > 0:
            self._quiet_since = now
            return False
        if self._leaving or self._running_tools or now < self._reply_due_until:
            self._quiet_since = now
            return False

        quiet = now - self._quiet_since
        if quiet < config.LIVE_FOLLOWUP_SECONDS:
            return False
        if quiet > MAX_UNANSWERED_SECONDS:
            return True
        waiting_for_verdict = (
            self.last_voice_at > self._verdict_at
            and now - max(self.last_voice_at, self._quiet_since) < VERDICT_WAIT_SECONDS
        )
        return not waiting_for_verdict

    def _sleep(self) -> None:
        """Đóng Live API, quay về chờ gọi tên. CHỈ gọi từ `_uplink()`."""
        conversation, self.conversation = self.conversation, None
        self._last_conversation = None if self._live_lost else conversation
        self._live_lost = False
        self._slept_at = time.monotonic()
        self._awake_seconds += self._slept_at - self._woke_at
        self._bot_turn_active = False
        self._user_text.clear()
        self._bot_text.clear()
        self._search_queries.clear()
        self._speech.clear()

        # Đóng socket có thể mất vài trăm ms: chạy riêng, uplink không đứng chờ.
        # Downlink của phiên này tự thoát khi nhận CLOSED.
        task = asyncio.create_task(conversation.close(), name="live-close")
        self._closing.add(task)
        task.add_done_callback(self._closing.discard)
        logger.info(
            "[live] Đóng Live API, chờ gọi tên (tổng token của buổi: %d).",
            self.usage.total_tokens,
        )

    # ------------------------------------------------------------------ uplink

    def _should_mute_input(self) -> bool:
        """Có đang phải BỎ QUA tiếng trong kênh không (vì bot đang nói)?

        Vấn đề thật đã gặp: kênh đông, nhiều người nói chồng lên nhau nên
        model bị kích hoạt liên tục — nó tự ngắt lời chính mình, trả lời dở
        câu rồi lại trả lời tiếp, nghe như bot bị giật.

        Nên trong lúc bot nói, vẫn gửi lên API nhưng gửi IM LẶNG (phải gửi đủ
        nhịp, không được ngừng gửi: dòng audio đứt là VAD của model nhận sai
        điểm kết thúc câu). Xong thì mở tai lại sau HALF_DUPLEX_TAIL_SECONDS.
        """
        if self._leaving:
            # Đã quyết rời: nghe thêm chỉ làm model bắt đầu lượt mới giữa
            # câu tạm biệt.
            return True

        if not config.LIVE_HALF_DUPLEX:
            return False

        now = time.monotonic()
        speaking = self._bot_turn_active or self._pending_speech_bytes > 0

        if speaking:
            if self._muted_since is None:
                self._muted_since = now
            elif now - self._muted_since > HALF_DUPLEX_MAX_MUTE_SECONDS:
                # turn_complete không tới -> thà nghe lại còn hơn ngồi câm.
                logger.warning(
                    "[live] Trạng thái 'bot đang nói' treo quá %.0fs — mở tai lại.",
                    HALF_DUPLEX_MAX_MUTE_SECONDS,
                )
                self._bot_turn_active = False
                self._muted_since = None
                self._clear_speech()
                return False
            self._resume_listening_at = now + HALF_DUPLEX_TAIL_SECONDS
            return True

        if now < self._resume_listening_at:
            return True  # còn trong khoảng đệm đuôi câu

        if self._muted_since is not None:
            self._muted_since = None
            self.resumed_count += 1
            logger.debug("[live] Bot nói xong, nghe lại.")
        return False

    async def _uplink(self) -> None:
        """Nhịp 20ms của buổi: đưa tiếng trong kênh lên Live API, hoặc đi dò tên."""
        tick = time.monotonic()
        while True:
            if self._should_mute_input():
                # Dọn luôn bộ đệm: giữ lại tiếng chen vào lúc bot đang nói chỉ
                # để lúc mở tai lại bot nghe phải một cục audio cũ, lệch hẳn
                # ngữ cảnh. Chủ ý BỎ, không phải xếp hàng chờ.
                self.mixer.clear()
                self.muted_frames += 1
                frame, voiced = SILENT_DISCORD_FRAME, False
            else:
                frame, voiced = self.mixer.pop_frame()

            if voiced:
                self.last_voice_at = time.monotonic()
            pcm_16k = self.resampler.discord_to_live(frame)
            if self.conversation is None:
                self._listen_for_name(pcm_16k, voiced)
            elif self._should_sleep():
                self._sleep()
            else:
                self.conversation.send_audio(pcm_16k)

            tick += UPLINK_TICK_SECONDS
            delay = tick - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            else:
                # Bị trễ (event loop nghẽn): bỏ phần trễ thay vì cố bù, nếu
                # không là gửi dồn một cục và làm VAD của model hiểu sai.
                tick = time.monotonic()
                await asyncio.sleep(0)

    # ---------------------------------------------------------------- downlink

    async def _downlink(self, conversation: LiveConversation) -> None:
        """Nhận sự kiện của MỘT phiên Live API: audio để phát + phiên âm để in ra."""
        async for event in conversation.events():
            if conversation is not self.conversation:
                # Phiên này vừa bị `_sleep()` đóng, sự kiện còn sót là đồ cũ.
                return

            if event.type is LiveEventType.AUDIO:
                if self._turn_ignored:
                    continue
                if not self._turn_had_audio:
                    self._turn_had_audio = True
                    self._quiet_before_turn = self._quiet_since
                self._reply_due_until = 0.0
                # Mốc "bot bắt đầu nói" của chế độ bán song công.
                self._bot_turn_active = True
                if self._leaving:
                    self._goodbye_started = True
                self._speak(event.audio)

            elif event.type is LiveEventType.USER_TEXT:
                self._user_text.append(event.text)

            elif event.type is LiveEventType.TOOL_CALL:
                await self._handle_tool_call(conversation, event)

            elif event.type is LiveEventType.BOT_TEXT:
                self._bot_text.append(event.text)

            elif event.type is LiveEventType.INTERRUPTED:
                # Người dùng chen ngang: bỏ hết audio chưa phát, nếu không bot
                # nói tiếp đoạn cũ như thể không nghe thấy gì.
                # Ở chế độ bán song công việc này gần như không xảy ra nữa
                # (lúc bot nói thì mình không gửi tiếng lên), nhưng vẫn xử lý:
                # model có thể tự ngắt lượt vì lý do khác.
                self._bot_turn_active = False
                self._clear_speech()

            elif event.type is LiveEventType.TURN_COMPLETE:
                # Hết lượt nói của bot. Chưa mở tai ngay tại đây: audio còn
                # đang chảy ra loa, `_should_mute_input()` lo phần còn lại.
                self._bot_turn_active = False
                if self.voice_clone is not None:
                    self.voice_clone.end_turn()
                self._verdict_at = time.monotonic()
                if self._turn_ignored:
                    self._user_text.clear()
                    self._bot_text.clear()
                elif self._turn_had_audio:
                    self._answered = True
                self._turn_ignored = False
                self._turn_had_audio = False
                await self._flush_transcript()

            elif event.type is LiveEventType.RECONNECTED:
                logger.info("[live] Đã nối lại session, ngữ cảnh được giữ nguyên.")

            elif event.type is LiveEventType.CLOSED:
                # API kết thúc và không nối lại được (hết quota, mạng chết...),
                # khác với `_sleep()`. Buổi vẫn sống: về CHỜ, ai gọi thì thử
                # lại từ đầu, không nối tiếp phiên hỏng này nữa.
                logger.warning("[live] Phiên Live API bị đóng: %s", event.detail)
                await self._flush_transcript()
                await self._announce(self.t("live_lost"))
                self._live_lost = True
                self._sleep_requested = True
                return

    async def _handle_tool_call(self, conversation: LiveConversation, event) -> None:
        """Model gọi hàm: bỏ qua câu vừa nghe, nhạc, hoặc rời kênh."""
        if event.name == IGNORE_TOOL:
            logger.info("[live] Model bỏ qua một câu không phải nói với bot.")
            # Đôi khi model vừa nói vừa gọi hàm này, cách nhau chưa tới 0.1s
            # (đo 2026-12-22). Lời gọi hàm thắng: bỏ audio của lượt này, và coi
            # như bot chưa hề nói để không gia hạn LIVE_FOLLOWUP_SECONDS.
            self._turn_ignored = True
            self._verdict_at = time.monotonic()
            self._bot_turn_active = False
            self._clear_speech()
            if self._turn_had_audio:
                self._quiet_since = self._quiet_before_turn
            if not self._answered:
                # Nhắc tới tên chứ không gọi: đóng luôn. Không trả kết quả hàm,
                # vì trả là model chạy thêm một lượt nữa (gần gấp đôi token).
                # Hệ quả: token của câu bị bỏ qua không có trong /live status.
                self._sleep_requested = True
                return
            await conversation.send_tool_response(
                event.call_id, event.name, {"result": "ok"}, silent=True
            )
            return

        runner = None
        if self.music is not None and event.name in MUSIC_TOOLS:
            runner = self._run_music_tool
        elif config.LIVE_WEB_SEARCH and event.name in (SEARCH_TOOL, TIME_TOOL):
            runner = self._run_search_tool
        if runner is not None:
            if self._leaving:
                return
            # Chạy riêng vì tìm bài / tìm web mất vài giây: chờ ở đây là downlink
            # đứng, câu bot đang nói dở bị khựng. Đưa vào _tasks để stop() cancel
            # được.
            self._tasks = [task for task in self._tasks if not task.done()]
            self._tasks.append(
                asyncio.create_task(
                    self._run_tool(conversation, event, runner), name="live-tool-call"
                )
            )
            return

        if event.name != END_SESSION_TOOL:
            # Hàm BLOCKING: không trả lời là model đứng chờ mãi.
            logger.warning("[live] Model gọi hàm lạ %r — trả lỗi.", event.name)
            await conversation.send_tool_response(
                event.call_id, event.name, {"error": f"unknown function {event.name}"}
            )
            self._reply_due_until = time.monotonic() + VERDICT_WAIT_SECONDS
            return
        if self._leaving:
            return  # gọi lặp lại trong lúc đang chào tạm biệt

        self._leaving = True
        logger.info(
            "[live] Model gọi %s (args=%s) — rời kênh ở guild %s.",
            event.name,
            event.args,
            self.voice_channel.guild.id,
        )

        # Model gọi hàm TRƯỚC hay SAU câu tạm biệt là tuỳ nó. Audio về theo
        # đúng thứ tự trên cùng một hàng sự kiện, nên tới đây mà chưa có gì
        # để phát thì nghĩa là nó chưa chào: trả kết quả để nó nói một câu.
        already_spoke = self._bot_turn_active or self._pending_speech_bytes > 0
        if not already_spoke:
            await conversation.send_tool_response(
                event.call_id,
                event.name,
                {"result": "ok", "next": "Say one very short goodbye now."},
            )

        # Chạy riêng, KHÔNG chờ ở đây: downlink phải chạy tiếp để nhận audio
        # tạm biệt. Đưa vào _tasks để /live leave giữa chừng cancel được nó.
        self._tasks.append(
            asyncio.create_task(
                self._leave_after_goodbye(already_spoke), name="live-leave"
            )
        )

        if self.music is not None:
            await self.music.stop()

    async def _run_tool(
        self,
        conversation: LiveConversation,
        event,
        runner: Callable[[str, dict], Awaitable[dict]],
    ) -> None:
        """Chạy một hàm và LUÔN trả kết quả (hàm BLOCKING, xem trên)."""
        logger.info("[live] Model gọi %s (args=%s).", event.name, event.args)
        self._running_tools += 1  # đang chạy dở thì đừng đóng Live API
        try:
            response = await runner(event.name, event.args)
        except (MusicError, WebSearchError) as exc:
            logger.info("[live] %s không thành: %s", event.name, exc)
            response = {"error": str(exc)}
        except Exception:
            logger.exception("[live] Lỗi không lường trước khi chạy %s", event.name)
            response = {"error": "Something went wrong while running this."}
        finally:
            self._running_tools -= 1
            self._reply_due_until = time.monotonic() + VERDICT_WAIT_SECONDS
        await conversation.send_tool_response(event.call_id, event.name, response)

    async def _run_search_tool(self, name: str, args: dict) -> dict:
        now = web_search.current_time()
        if name == TIME_TOOL:
            return {"now": now}
        query = str(args.get("query") or "")
        self._search_queries.append(query)
        self.search_count += 1
        answer = await web_search.search(query, config.GROQ_API_KEY)
        return {"now": now, "answer": answer}

    async def _run_music_tool(self, name: str, args: dict) -> dict:
        music = self.music
        if name == PLAY_MUSIC_TOOL:
            track, ahead = await music.add(str(args.get("query") or ""))
            song = _song_link(track)
            if ahead:
                await self._announce(self.t("music_queued", position=ahead, song=song))
                status = f"queued, {ahead} song(s) before it"
            else:
                await self._announce(self.t("music_loading", song=song))
                status = "loading, it starts by itself in about 10 seconds"
            return {
                "result": "ok",
                "title": track.title,
                "channel": track.channel,
                "status": status,
            }

        if name == SKIP_MUSIC_TOOL:
            upcoming = music.queue[0].title if music.queue else None
            skipped = music.skip()
            if skipped is None:
                return {"error": "No song is playing."}
            return {
                "result": "ok",
                "skipped": skipped.title,
                "next_song": upcoming or "none, the queue is empty",
            }

        if name == STOP_MUSIC_TOOL:
            if not await music.stop():
                return {"error": "No song is playing."}
            return {"result": "ok"}

        change = args.get("change")
        if change == "louder":
            target = music.volume + VOLUME_STEP
        elif change == "quieter":
            target = music.volume - VOLUME_STEP
        else:
            try:
                target = int(args["percent"])
            except (KeyError, TypeError, ValueError):
                return {"error": "percent (0-100) is required when change is 'exact'."}
        return {"result": "ok", "volume_percent": music.set_volume(target)}

    async def _on_music_event(self, event: str, track: Track) -> None:
        await self._announce(self.t(f"music_{event}", song=_song_link(track)))

    async def _leave_after_goodbye(self, already_spoke: bool) -> None:
        """Chờ nói xong câu tạm biệt (tối đa GOODBYE_MAX_SECONDS) rồi rời kênh."""
        deadline = time.monotonic() + GOODBYE_MAX_SECONDS
        while time.monotonic() < deadline:
            if already_spoke:
                # Audio tạm biệt đã về hết trước lời gọi hàm, chỉ chờ phát xong.
                done = self._pending_speech_bytes == 0
            else:
                done = (
                    self._goodbye_started
                    and not self._bot_turn_active
                    and self._pending_speech_bytes == 0
                )
            if done:
                # Đuôi câu còn trong bộ đệm của Discord, đừng cắt ngang.
                await asyncio.sleep(HALF_DUPLEX_TAIL_SECONDS)
                break
            await asyncio.sleep(GOODBYE_POLL_SECONDS)
        else:
            logger.info("[live] Chờ câu tạm biệt quá %.0fs — rời luôn.", GOODBYE_MAX_SECONDS)

        await self._flush_transcript()
        await self.cog.end_session(
            self.voice_channel.guild,
            reason=self.t("reason_voice_stop"),
            announce=True,
        )

    async def _flush_transcript(self) -> None:
        """In phiên âm một lượt hội thoại ra kênh text (nếu có gì để in)."""
        heard = "".join(self._user_text).strip()
        said = "".join(self._bot_text).strip()
        searched = "; ".join(self._search_queries)
        self._user_text.clear()
        self._bot_text.clear()
        self._search_queries.clear()
        if not heard and not said and not searched:
            return

        lines = []
        if heard:
            lines.append(
                self.t("transcript_heard", text=heard[: MAX_TRANSCRIPT_CHARS // 2])
            )
        if searched:
            lines.append(self.t("transcript_search", text=searched[:300]))
        if said:
            lines.append(
                self.t("transcript_said", text=said[: MAX_TRANSCRIPT_CHARS // 2])
            )

        await self._announce("\n".join(lines))

    async def _announce(self, content: str) -> None:
        try:
            # Nội dung là phiên âm và tên bài trên YouTube: không cho nó ping ai.
            await self.text_channel.send(
                content[:1990], allowed_mentions=discord.AllowedMentions.none()
            )
        except discord.HTTPException as exc:
            logger.warning("[live] Không gửi được tin nhắn vào kênh text: %s", exc)

    # ---------------------------------------------------------------- watchdog

    async def _watchdog(self) -> None:
        """Kênh trống -> tự rời. Không ai nói / quá giờ thì chỉ khi config bật.

        Chi phí không phải việc của hàm này, đã có `_should_sleep()` lo.
        """
        while True:
            await asyncio.sleep(WATCHDOG_TICK_SECONDS)
            now = time.monotonic()

            humans = [m for m in self.voice_channel.members if not m.bot]
            if not humans:
                await self.cog.end_session(
                    self.voice_channel.guild,
                    reason=self.t("reason_empty"),
                    announce=True,
                )
                return

            # Ngồi nghe nhạc không nói gì vẫn là đang dùng, đừng cắt giữa bài.
            if self.music is not None and self.music.active:
                self._music_active_at = now
            idle = now - max(self.last_voice_at, self._music_active_at)
            if (
                config.LIVE_IDLE_TIMEOUT_SECONDS > 0
                and idle > config.LIVE_IDLE_TIMEOUT_SECONDS
                and self._pending_speech_bytes == 0
            ):
                await self.cog.end_session(
                    self.voice_channel.guild,
                    reason=self.t("reason_idle", seconds=idle),
                    announce=True,
                )
                return

            elapsed_minutes = (now - self.started_at) / 60
            if (
                config.LIVE_MAX_SESSION_MINUTES > 0
                and elapsed_minutes > config.LIVE_MAX_SESSION_MINUTES
            ):
                await self.cog.end_session(
                    self.voice_channel.guild,
                    reason=self.t(
                        "reason_max", minutes=config.LIVE_MAX_SESSION_MINUTES
                    ),
                    announce=True,
                )
                return


class LiveChatCog(commands.Cog):
    live = app_commands.Group(
        name="live", description="Trò chuyện bằng giọng nói với bot trong voice channel"
    )

    def __init__(self, bot: commands.Bot, live_service) -> None:
        self.bot = bot
        self.live_service = live_service
        self.wake_detector = WakeWordDetector(config.LIVE_WAKE_MODEL_DIR)
        self.voice_player = bot.voice_player
        self.sessions: dict[int, LiveSession] = {}

    async def cog_unload(self) -> None:
        for guild_id in list(self.sessions):
            guild = self.bot.get_guild(guild_id)
            session = self.sessions.get(guild_id)
            if guild is not None and session is not None:
                await self.end_session(
                    guild, reason=session.t("reason_unload"), announce=False
                )

    # ------------------------------------------------------------------ helpers

    async def _feature_on(self, guild_id: int) -> bool:
        return await feature_config_repository.is_feature_enabled(
            self.bot.db, guild_id, LIVE_FEATURE_NAME
        )

    async def _lang_for(self, guild_id: int | None) -> str:
        """Ngôn ngữ /live của guild. Mặc định tiếng Việt — cờ này mặc định TẮT."""
        if guild_id is None:
            return LANG_VI
        english = await feature_config_repository.is_feature_enabled(
            self.bot.db, guild_id, LIVE_ENGLISH_FEATURE_NAME, default=False
        )
        return LANG_EN if english else LANG_VI

    async def _music_on(self, guild_id: int) -> bool:
        """Buổi này có phát nhạc được không (cờ của guild + đủ công cụ)."""
        if not await feature_config_repository.is_feature_enabled(
            self.bot.db, guild_id, LIVE_MUSIC_FEATURE_NAME
        ):
            return False
        missing = missing_requirements()
        if missing:
            logger.warning("[live] Không phát nhạc được, thiếu: %s", ", ".join(missing))
        return not missing

    async def _voice_system_prompt(
        self, guild_id: int | None, lang: str, music: bool = False
    ) -> str:
        """Persona đang chọn của guild + hướng dẫn riêng cho việc NÓI.

        Dùng chung `cogs/personality.py` với `cogs/ask.py` để `/personality`
        áp dụng cho cả voice, thay vì có hai cá tính lệch nhau. Chế độ tiếng
        Anh vẫn giữ persona đó, chỉ bọc thêm luật ngôn ngữ ở đầu và cuối.
        """
        personality_cog = self.bot.get_cog("PersonalityCog")
        if personality_cog is None:
            key = DEFAULT_PERSONA
        else:
            key = await personality_cog.get_current_persona_key(guild_id)
        persona_prompt = get_persona(key)["system_prompt"]
        if lang == LANG_EN:
            return (
                VOICE_LANGUAGE_PREFIX_EN
                + VOICE_REPLY_RULE_EN
                + persona_prompt
                + VOICE_STYLE_SUFFIX_EN
                + (VOICE_STOP_RULE_EN if config.LIVE_SMART_STOP else "")
                + (VOICE_SEARCH_RULE_EN if config.LIVE_WEB_SEARCH else "")
                + (VOICE_MUSIC_RULE_EN if music else "")
            )
        return (
            VOICE_REPLY_RULE
            + persona_prompt
            + VOICE_STYLE_SUFFIX
            + (VOICE_STOP_RULE if config.LIVE_SMART_STOP else "")
            + (VOICE_SEARCH_RULE if config.LIVE_WEB_SEARCH else "")
            + (VOICE_MUSIC_RULE if music else "")
        )

    async def _undeafen_if_needed(self, guild: discord.Guild, lang: str) -> str | None:
        """Bot bị server-deafen là nhận 0 packet, không liên quan gì DAVE.

        Đã mất một lần điều tra vì chuyện này (docs/voice-dave-findings.md).
        Trả về chuỗi cảnh báo nếu không tự sửa được, None nếu ổn.
        """
        me = guild.me
        if me is None or me.voice is None or not me.voice.deaf:
            return None
        if not me.guild_permissions.deafen_members:
            return _t(lang, "deafened_no_perm")
        try:
            await me.edit(deafen=False)
            logger.info("[live] Đã tự bỏ server-deafen ở guild %s.", guild.id)
            return None
        except discord.HTTPException as exc:
            logger.warning("[live] Không tự bỏ được server-deafen: %s", exc)
            return _t(lang, "deafened_failed", error=exc)

    async def end_session(
        self, guild: discord.Guild, *, reason: str, announce: bool
    ) -> bool:
        """Dừng buổi của guild (nếu có) và nhả voice. An toàn khi gọi nhiều lần.

        `reason` phải là chuỗi ĐÃ theo ngôn ngữ của buổi (`session.t(...)`),
        vì nó được in thẳng ra kênh text khi `announce=True`.
        """
        session = self.sessions.pop(guild.id, None)
        if session is None:
            return False

        await session.stop(reason)
        with contextlib.suppress(Exception):
            await self.voice_player.release_session(guild, SESSION_OWNER)

        if announce:
            minutes = (time.monotonic() - session.started_at) / 60
            await session._announce(
                session.t("session_ended", reason=reason, minutes=minutes)
            )
        return True

    # ------------------------------------------------------------------ commands

    @live.command(name="join", description="Bot vào kênh voice bạn đang ở và trò chuyện")
    async def live_join(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong server.", ephemeral=True
            )
            return

        # Đọc ngôn ngữ TRƯỚC mọi tin nhắn, để cả lời từ chối cũng đúng ngôn ngữ.
        lang = await self._lang_for(interaction.guild.id)

        if not await self._feature_on(interaction.guild.id):
            await interaction.response.send_message(
                _t(lang, "feature_off"), ephemeral=True
            )
            return

        voice_state = interaction.user.voice
        if voice_state is None or voice_state.channel is None:
            await interaction.response.send_message(
                _t(lang, "not_in_voice"), ephemeral=True
            )
            return

        channel = voice_state.channel
        existing = self.sessions.get(interaction.guild.id)
        if existing is not None:
            await interaction.response.send_message(
                _t(lang, "already_running", channel=existing.voice_channel.name),
                ephemeral=True,
            )
            return

        # Nạp model nhận tên + acquire_session mất vài giây -> defer trước.
        await interaction.response.defer(thinking=True)

        try:
            await asyncio.to_thread(self.wake_detector.load)
        except WakeWordError as exc:
            # Không tự chuyển sang mở Live API suốt buổi: âm thầm tốn token.
            logger.error("[live] Không nạp được bộ nhận tên: %s", exc)
            await interaction.followup.send(_t(lang, "wake_unavailable", error=exc))
            return

        # Lỗi từ voice_player / live_voice_service viết bằng tiếng Việt: chế độ
        # tiếng Anh thì chuỗi tiếng Anh không kèm chi tiết, chi tiết vào log.
        try:
            voice_client = await self.voice_player.acquire_session(channel, SESSION_OWNER)
        except VoiceBusyError as exc:
            logger.info("[live] Voice đang bị chiếm: %s", exc)
            await interaction.followup.send(_t(lang, "voice_busy", error=exc))
            return
        except VoicePlayerError as exc:
            logger.warning("[live] Không vào voice được: %s", exc)
            await interaction.followup.send(_t(lang, "voice_failed", error=exc))
            return

        warning = await self._undeafen_if_needed(interaction.guild, lang)

        english = lang == LANG_EN
        try:
            music = await self._music_on(interaction.guild.id)
            system_prompt = await self._voice_system_prompt(
                interaction.guild.id, lang, music
            )
        except Exception:
            logger.exception("[live] Lỗi không lường trước khi chuẩn bị buổi trò chuyện")
            await self.voice_player.release_session(interaction.guild, SESSION_OWNER)
            await interaction.followup.send(_t(lang, "open_unexpected"))
            return

        # Chưa mở gì ở đây: LiveSession tự gọi mỗi khi nghe thấy tên bot.
        open_live = functools.partial(
            self.live_service.open,
            system_prompt,
            # None = giữ LIVE_LANGUAGE_CODE / LIVE_VOICE_NAME như cũ.
            language_code=config.LIVE_LANGUAGE_CODE_EN if english else None,
            voice_name=config.LIVE_VOICE_NAME_EN if english else None,
            tools=_live_tools(music),
        )

        session = LiveSession(
            self,
            voice_client,
            channel,
            interaction.channel,
            interaction.user,
            open_live,
            lang=lang,
            music=music,
        )
        self.sessions[interaction.guild.id] = session

        try:
            await session.start()
        except Exception:
            logger.exception("[live] Lỗi khi khởi động buổi trò chuyện")
            await self.end_session(
                interaction.guild,
                reason=session.t("reason_start_failed"),
                announce=False,
            )
            await interaction.followup.send(session.t("start_failed"))
            return

        limits = []
        if config.LIVE_IDLE_TIMEOUT_SECONDS > 0:
            limits.append(session.t("limit_idle", seconds=config.LIVE_IDLE_TIMEOUT_SECONDS))
        if config.LIVE_MAX_SESSION_MINUTES > 0:
            limits.append(session.t("limit_max", minutes=config.LIVE_MAX_SESSION_MINUTES))
        limits.append(session.t("limit_empty"))

        # Thông báo CÔNG KHAI (không ephemeral) — xem mục quyền riêng tư ở
        # đầu file. Người trong kênh có quyền biết chuyện gì đang xảy ra.
        lines = [
            session.t("join_header", channel=channel.mention),
            session.t("join_followup", seconds=config.LIVE_FOLLOWUP_SECONDS),
            session.t("join_privacy", model=self.live_service.model),
            session.t("join_transcript"),
            *([session.t("join_search")] if config.LIVE_WEB_SEARCH else []),
            *([session.t("join_music")] if music else []),
            session.t("join_stop_voice" if config.LIVE_SMART_STOP else "join_stop"),
            session.t(
                "join_half_duplex_on" if config.LIVE_HALF_DUPLEX else "join_half_duplex_off"
            ),
            session.t("join_limits", limits=", ".join(limits)),
        ]
        if warning:
            lines.append(warning)
        await interaction.followup.send("\n".join(lines))

    @live.command(name="leave", description="Kết thúc buổi trò chuyện voice")
    async def live_leave(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong server.", ephemeral=True
            )
            return

        session = self.sessions.get(interaction.guild.id)
        if session is None:
            lang = await self._lang_for(interaction.guild.id)
            await interaction.response.send_message(
                _t(lang, "no_session"), ephemeral=True
            )
            return

        # CỐ Ý không kiểm "có phải người bật không": ai đang bị bot nghe thì
        # người đó phải tự tắt được, không phải đi xin người khác.
        await interaction.response.defer()
        await self.end_session(
            interaction.guild,
            reason=session.t("reason_leave", name=interaction.user.display_name),
            announce=False,
        )
        minutes = (time.monotonic() - session.started_at) / 60
        await interaction.followup.send(session.t("left", minutes=minutes))

    @live.command(name="status", description="Buổi trò chuyện voice đang chạy thế nào")
    async def live_status(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong server.", ephemeral=True
            )
            return

        session = self.sessions.get(interaction.guild.id)
        if session is None:
            lang = await self._lang_for(interaction.guild.id)
            await interaction.response.send_message(
                _t(lang, "status_no_session"), ephemeral=True
            )
            return

        t = session.t
        usage = session.usage
        now = time.monotonic()
        lines = [
            t("status_channel", channel=session.voice_channel.mention),
            t("status_language"),
            t("status_model", model=self.live_service.model),
            t("status_waiting" if session.conversation is None else "status_awake"),
            t(
                "status_wakes",
                count=session.wake_count,
                minutes=session.awake_seconds / 60,
            ),
            t("status_elapsed", minutes=(now - session.started_at) / 60),
            t("status_last_voice", seconds=now - session.last_voice_at),
            t("status_speakers", count=len(session.sink.speakers)),
            t(
                "status_tokens",
                total=usage.total_tokens,
                prompt=usage.prompt_tokens,
                response=usage.response_tokens,
            ),
            t("status_reconnects", count=usage.reconnects),
            # Chỉ hiện khi đã phải đổi key — đây là dấu hiệu key chính hết
            # quota/bị lỗi, đáng để người dùng biết (và cũng giải thích vì sao
            # bot "quên" ngữ cảnh giữa buổi).
            *(
                [t("status_key_switches", count=usage.key_switches)]
                if usage.key_switches
                else []
            ),
            *(
                [t("status_clone_on" if session.voice_clone.ready else "status_clone_down")]
                if session.voice_clone is not None
                else []
            ),
            t("status_pending", count=session._pending_speech_bytes),
            t("status_dropped", count=usage.dropped_frames),
            (
                t(
                    "status_half_on",
                    seconds=session.muted_frames * 0.02,
                    count=session.resumed_count,
                )
                if config.LIVE_HALF_DUPLEX
                else t("status_half_off")
            ),
            t(
                "status_listening_no"
                if session._should_mute_input()
                else "status_listening_yes"
            ),
            t(
                "status_voice_stop_on"
                if config.LIVE_SMART_STOP
                else "status_voice_stop_off"
            ),
            (
                t("status_search_on", count=session.search_count)
                if config.LIVE_WEB_SEARCH
                else t("status_search_off")
            ),
            self._music_status(session),
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

    @staticmethod
    def _music_status(session: LiveSession) -> str:
        music = session.music
        if music is None:
            return session.t("status_music_off")
        if music.current is None:
            return session.t("status_music_idle", volume=music.volume)
        return session.t(
            "status_music_on",
            song=_song_link(music.current),
            volume=music.volume,
            queued=len(music.queue),
        )

    # ------------------------------------------------------------------ listener

    @commands.Cog.listener()
    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Bot bị kick/move khỏi kênh giữa buổi -> dọn dẹp ngay.

        Watchdog cũng bắt được chuyện này sau tối đa 5 giây, nhưng ở đây biết
        ngay nên không để buổi "sống" trong trạng thái vô nghĩa.
        """
        if member.id != self.bot.user.id:
            return
        session = self.sessions.get(member.guild.id)
        if session is None:
            return
        if after.channel is None:
            await self.end_session(
                member.guild, reason=session.t("reason_kicked"), announce=True
            )
        elif after.channel != session.voice_channel:
            await self.end_session(
                member.guild, reason=session.t("reason_moved"), announce=True
            )


async def setup(bot: commands.Bot) -> None:
    if voice_recv is None:
        logger.warning(
            "Chưa cài discord-ext-voice-recv — bỏ qua load LiveChatCog "
            "(bot không nghe được audio thì không trò chuyện voice được)."
        )
        return

    live_service = getattr(bot, "live_voice_service", None)
    if live_service is None or not live_service.is_configured():
        logger.warning(
            "Chưa cấu hình GEMINI_LIVE_API_KEY/GEMINI_API_KEY — bỏ qua load LiveChatCog."
        )
        return

    await bot.add_cog(LiveChatCog(bot, live_service))
