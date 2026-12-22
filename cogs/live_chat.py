"""
cogs/live_chat.py — bot vào voice và TRÒ CHUYỆN bằng giọng nói thật.

Khác hẳn tính năng đọc câu trả lời của `cogs/ask.py`:

    ask.py      : gõ chữ -> QAAggregator -> Google TTS -> phát 1 đoạn -> rời
    live_chat.py: NÓI    -> gemini-4-live (audio 2 chiều) -> bot nói lại

Lệnh:
    /live join    — bot vào kênh voice bạn đang ở và bắt đầu trò chuyện
    /live leave   — kết thúc buổi (AI CŨNG ĐƯỢC, không riêng người bật)
    /live status  — đang chạy thế nào, tốn bao nhiêu token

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

3. Vòng uplink phải **đều nhịp 20ms**, kể cả khi không ai nói (gửi im lặng).
   Gửi dồn hoặc gửi ngắt quãng làm VAD của model nhận sai điểm kết thúc câu →
   bot chen ngang giữa câu hoặc ngồi im chờ mãi.

==============================================================================
QUYỀN RIÊNG TƯ — CHỦ Ý THIẾT KẾ, KHÔNG PHẢI THỦ TỤC
==============================================================================

Tính năng này gửi giọng nói của người trong kênh ra server Google. Vì vậy:
- `/live join` thông báo CÔNG KHAI trong kênh text, không lặng lẽ.
- `/live leave` ai trong kênh cũng gọi được, không cần là người bật. Bảo
  bot nghỉ bằng lời cũng được (`config.LIVE_SMART_STOP`): model tự hiểu ý và
  gọi hàm `end_live_session`, không so khớp từ khoá nào cả.
- Phiên âm hai chiều được in ra kênh text, để "bot đang nghe gì" là chuyện
  nhìn thấy được.
- Không ghi file audio. Không lưu nội dung hội thoại vào DB.
- Tự rời khi kênh trống / không ai nói / quá giờ — vừa là chốt quyền riêng
  tư, vừa là chốt chi phí (mỗi giây trong kênh là token).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time

import discord
from discord import app_commands
from discord.ext import commands
from google.genai import types as genai_types

import config
from data.personas import DEFAULT_PERSONA, get_persona
from db import feature_config_repository
from services.live_audio import (
    SILENT_DISCORD_FRAME,
    LivePCMSource,
    Resampler,
    SpeakerMixer,
)
from services.live_voice_service import LiveEventType, LiveVoiceError
from services.voice_player import VoiceBusyError, VoicePlayerError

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
                "video, a game, another person), say goodbye to each other "
                "but not to you, or are just joking or quoting someone. If "
                "you are not sure, ask one short question instead. Say one "
                "very short goodbye BEFORE calling it."
            ),
        )
    ]
)

# ------------------------------------------------------------------------------
# TRA GOOGLE (config.LIVE_WEB_SEARCH)
# ------------------------------------------------------------------------------
# Công cụ có sẵn của Gemini: Google tự tìm ở phía server rồi đưa kết quả cho
# model, bot không phải làm gì. Chỉ in ra kênh text là model vừa tra gì
# (LiveEventType.SEARCH) — cùng lý do in phiên âm: mọi thứ bot làm với lời
# người trong kênh phải nhìn thấy được.
GOOGLE_SEARCH_TOOL = genai_types.Tool(google_search=genai_types.GoogleSearch())


def _live_tools() -> list[genai_types.Tool] | None:
    """Các công cụ gửi lên Live API lúc mở buổi, theo cờ trong config."""
    tools = []
    if config.LIVE_SMART_STOP:
        tools.append(END_SESSION_TOOL_DECL)
    if config.LIVE_WEB_SEARCH:
        tools.append(GOOGLE_SEARCH_TOOL)
    return tools or None


# Model gọi hàm xong thì chờ nó nói nốt câu tạm biệt rồi mới rời, nhưng
# không chờ quá ngưỡng này — người ta vừa bảo nghỉ, ngồi lì là sai.
GOODBYE_MAX_SECONDS = 8.0
GOODBYE_POLL_SECONDS = 0.1

# Cắt phiên âm trước khi gửi: embed/message của Discord tối đa 2000 ký tự.
MAX_TRANSCRIPT_CHARS = 1800

# Hướng dẫn thêm vào persona khi nói chuyện bằng GIỌNG. Persona gốc
# (data/personas.py) được viết cho câu trả lời dạng CHỮ: nó cho phép markdown,
# emoji, gạch đầu dòng, link — đọc ra miệng thì nghe rất kỳ.
VOICE_STYLE_SUFFIX = """

--- Bối cảnh: mày đang NÓI CHUYỆN BẰNG GIỌNG trong voice channel Discord ---
- Trả lời NGẮN, như nói chuyện thật: 1-3 câu. Không độc thoại dài.
- KHÔNG dùng markdown, gạch đầu dòng, emoji, link, code block — mọi thứ mày
  nói đều bị đọc thành tiếng.
- Có thể có NHIỀU NGƯỜI trong kênh cùng lúc, và mày nghe tất cả trộn vào một
  dòng âm thanh nên không phân biệt được ai đang nói. Đừng đoán bừa tên người.
- Nghe không rõ thì hỏi lại, đừng tự bịa ra nội dung.
- Không ai nói với mày thì IM LẶNG, đừng tự bắt chuyện.
"""

# Chỉ thêm vào prompt khi bật config.LIVE_SMART_STOP (lúc đó mới có hàm).
VOICE_STOP_RULE = f"""\
- Ai muốn mày RỜI KÊNH / tắt mày / kết thúc buổi (nói kiểu gì, tiếng gì cũng
  được) thì chào tạm biệt MỘT câu thật ngắn rồi gọi hàm `{END_SESSION_TOOL}`.
  Chỉ bảo im tạm, bảo tắt nhạc hay tắt thứ khác, hoặc đùa giỡn thì KHÔNG gọi.
  Không chắc thì hỏi lại một câu ngắn.
"""

# Chỉ thêm vào prompt khi bật config.LIVE_WEB_SEARCH.
VOICE_SEARCH_RULE = """\
- Hỏi chuyện MỚI hoặc hay thay đổi (tin tức, giá cả, tỉ số, thời tiết, lịch,
  ngày giờ hiện tại...) thì tra Google rồi mới trả lời, đừng đoán. Nói lại kết
  quả NGẮN gọn bằng lời của mày: không đọc link, không đọc tên trang web.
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

VOICE_STYLE_SUFFIX_EN = """

--- Context: you are TALKING OUT LOUD in a Discord voice channel ---
- ALWAYS reply in ENGLISH, even when people speak Vietnamese or mix \
languages. Understand them, then answer in English. Never switch to \
Vietnamese, not even for a single word, unless someone explicitly asks how \
to say something in Vietnamese.
- Keep the personality and attitude described above, but express it \
naturally in English (the Vietnamese "tao/mày" style becomes casual, cheeky \
English — do not translate word by word).
- Keep replies SHORT, like a real conversation: 1-3 sentences. No monologues.
- NO markdown, bullet points, emoji, links or code blocks — everything you \
say is read out loud.
- There may be SEVERAL people in the channel, all mixed into one audio \
stream, so you cannot tell who is speaking. Do not guess names.
- If you did not hear clearly, ask again instead of making things up.
- If nobody is talking to you, stay SILENT. Do not start conversations.
"""

VOICE_STOP_RULE_EN = f"""\
- If someone wants you to LEAVE the channel, turn yourself off or end the \
session (any wording, any language), say ONE very short goodbye, then call \
the `{END_SESSION_TOOL}` function. Do NOT call it when they only want you to \
be quiet for a moment, ask to stop the music or something else, or are \
joking. If you are not sure, ask one short question.
"""

VOICE_SEARCH_RULE_EN = """\
- For anything RECENT or that changes over time (news, prices, scores, \
weather, schedules, today's date...), search Google before answering instead \
of guessing. Retell the result BRIEFLY in your own words: do not read out \
links or website names.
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
        "open_failed": "Không mở được buổi trò chuyện: {error}",
        "open_unexpected": (
            "Có lỗi không lường trước khi kết nối tới Gemini Live, thử lại sau nhé."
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
            "🎙️ **Mình vào {channel} trò chuyện rồi, nói chuyện bình thường nhé.**"
        ),
        "join_privacy": (
            "• Giọng nói trong kênh được gửi tới Gemini (`{model}`) để mình nghe "
            "và trả lời. Mình **không ghi âm, không lưu lại**."
        ),
        "join_transcript": "• Phiên âm sẽ hiện ở kênh này để mọi người thấy mình đang nghe gì.",
        "join_search": (
            "• Hỏi tin mới, giá cả, tỉ số... thì mình **tra Google** rồi trả lời "
            "(chậm hơn vài giây). Mình tra gì cũng hiện ở đây."
        ),
        "join_stop": "• **Bất kỳ ai** trong kênh đều có thể dừng bằng `/live leave`.",
        "join_stop_voice": (
            "• **Bất kỳ ai** trong kênh đều có thể dừng bằng `/live leave`, "
            'hoặc cứ bảo mình nghỉ (vd "**thôi nghỉ đi Callera**").'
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
        "transcript_heard": "🗣️ **nghe được:** {text}",
        "transcript_said": "🤖 **Callera:** {text}",
        "transcript_search": "🔎 **tra Google:** {text}",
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
        "reason_closed": "{detail}",
        "reason_closed_default": "session đã đóng",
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
        "status_elapsed": "**Đã chạy:** {minutes:.1f} phút",
        "status_last_voice": "**Lần cuối có người nói:** {seconds:.0f}s trước",
        "status_speakers": "**Số người bot từng nghe thấy:** {count}",
        "status_tokens": "**Token:** {total} (vào {prompt} / ra {response})",
        "status_reconnects": "**Nối lại session:** {count} lần",
        "status_key_switches": "**Đổi key dự phòng:** {count} lần",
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
        "status_search_on": "**Tra Google:** BẬT — đã tra {count} lần",
        "status_search_off": "**Tra Google:** TẮT",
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
        "open_failed": (
            "I couldn't start the conversation with Gemini Live. Please try again later."
        ),
        "open_unexpected": (
            "Something unexpected went wrong while connecting to Gemini Live. "
            "Please try again later."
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
        "join_header": "🎙️ **I'm in {channel} now. Just talk normally — I'll answer in English.**",
        "join_privacy": (
            "• Voices in this channel are sent to Gemini (`{model}`) so I can hear "
            "and reply. I **don't record or store** anything."
        ),
        "join_transcript": "• A transcript will appear in this channel so everyone can see what I hear.",
        "join_search": (
            "• For news, prices, scores and the like I'll **search Google** first "
            "(a few seconds slower). Every search shows up here."
        ),
        "join_stop": "• **Anyone** in the channel can stop me with `/live leave`.",
        "join_stop_voice": (
            "• **Anyone** in the channel can stop me with `/live leave`, "
            'or just tell me to leave (e.g. "**okay Callera, you can go now**").'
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
        "transcript_heard": "🗣️ **Heard:** {text}",
        "transcript_said": "🤖 **Callera:** {text}",
        "transcript_search": "🔎 **Searched Google:** {text}",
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
        # `detail` từ live_voice_service là tiếng Việt -> không đưa ra ngoài.
        "reason_closed": "the connection to Gemini Live was closed",
        "reason_closed_default": "the connection to Gemini Live was closed",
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
        "status_elapsed": "**Running for:** {minutes:.1f} minutes",
        "status_last_voice": "**Last heard someone:** {seconds:.0f}s ago",
        "status_speakers": "**People heard so far:** {count}",
        "status_tokens": "**Tokens:** {total} (in {prompt} / out {response})",
        "status_reconnects": "**Session reconnects:** {count}",
        "status_key_switches": "**Switched to backup key:** {count} times",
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
        "status_search_on": "**Google Search:** ON — searched {count} times",
        "status_search_off": "**Google Search:** OFF",
    },
}


def _t(lang: str, key: str, **kwargs) -> str:
    """Lấy chuỗi theo ngôn ngữ; thiếu key bên tiếng Anh thì rơi về tiếng Việt."""
    table = MESSAGES.get(lang, MESSAGES[LANG_VI])
    template = table.get(key) or MESSAGES[LANG_VI][key]
    return template.format(**kwargs)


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
        conversation,
        lang: str = LANG_VI,
    ) -> None:
        self.cog = cog
        self.voice_client = voice_client
        self.voice_channel = voice_channel
        self.text_channel = text_channel
        self.starter = starter
        self.conversation = conversation
        # Chốt lúc join, không đổi giữa buổi (xem LIVE_ENGLISH_FEATURE_NAME).
        self.lang = lang

        self.mixer = SpeakerMixer()
        self.resampler = Resampler()
        self.source = LivePCMSource()
        self.sink = _MixSink(self.mixer)

        self.started_at = time.monotonic()
        self.last_voice_at = time.monotonic()
        self.stop_reason: str | None = None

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
        # Câu model đã tra Google trong lượt này (in kèm phiên âm).
        self._search_queries: list[str] = []
        self.search_count = 0

    def t(self, key: str, **kwargs) -> str:
        """Chuỗi hiển thị theo ngôn ngữ của buổi này."""
        return _t(self.lang, key, **kwargs)

    # --------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        self.voice_client.listen(self.sink)
        self._start_playback()
        self._tasks = [
            asyncio.create_task(self._uplink(), name="live-uplink"),
            asyncio.create_task(self._downlink(), name="live-downlink"),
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
            others = [task for task in self._tasks if task is not current]
            for task in others:
                task.cancel()
            for task in others:
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            self._tasks.clear()

            with contextlib.suppress(Exception):
                await self.conversation.close()

            self.source.close()
            with contextlib.suppress(Exception):
                if self.voice_client.is_listening():
                    self.voice_client.stop_listening()

            usage = self.conversation.usage
            logger.info(
                "[live] Kết thúc buổi ở guild %s (%s). Dài %.0fs, token=%s, "
                "nối lại=%d, frame bỏ=%d.",
                self.voice_channel.guild.id,
                reason,
                time.monotonic() - self.started_at,
                usage.total_tokens,
                usage.reconnects,
                usage.dropped_frames,
            )

    # ---------------------------------------------------------------- playback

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
        self.source.clear()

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
        speaking = self._bot_turn_active or self.source.pending_bytes > 0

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
                self.source.clear()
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
        """Bơm audio của người dùng lên Live API, đều nhịp 20ms."""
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
            self.conversation.send_audio(self.resampler.discord_to_live(frame))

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

    async def _downlink(self) -> None:
        """Nhận sự kiện từ Live API: audio để phát + phiên âm để in ra."""
        async for event in self.conversation.events():
            if event.type is LiveEventType.AUDIO:
                # Mốc "bot bắt đầu nói" của chế độ bán song công.
                self._bot_turn_active = True
                if self._leaving:
                    self._goodbye_started = True
                self.source.feed(self.resampler.live_to_discord(event.audio))

            elif event.type is LiveEventType.USER_TEXT:
                self._user_text.append(event.text)

            elif event.type is LiveEventType.TOOL_CALL:
                await self._handle_tool_call(event)

            elif event.type is LiveEventType.SEARCH:
                # grounding_metadata có thể về nhiều lần trong một lượt với
                # cùng câu tìm — chỉ đếm và in một lần.
                if event.text not in self._search_queries:
                    self._search_queries.append(event.text)
                    self.search_count += 1
                    logger.info("[live] Model tra Google: %r", event.text)

            elif event.type is LiveEventType.BOT_TEXT:
                self._bot_text.append(event.text)

            elif event.type is LiveEventType.INTERRUPTED:
                # Người dùng chen ngang: bỏ hết audio chưa phát, nếu không bot
                # nói tiếp đoạn cũ như thể không nghe thấy gì.
                # Ở chế độ bán song công việc này gần như không xảy ra nữa
                # (lúc bot nói thì mình không gửi tiếng lên), nhưng vẫn xử lý:
                # model có thể tự ngắt lượt vì lý do khác.
                self._bot_turn_active = False
                self.source.clear()

            elif event.type is LiveEventType.TURN_COMPLETE:
                # Hết lượt nói của bot. Chưa mở tai ngay tại đây: audio còn
                # đang chảy ra loa, `_should_mute_input()` lo phần còn lại.
                self._bot_turn_active = False
                await self._flush_transcript()

            elif event.type is LiveEventType.RECONNECTED:
                logger.info("[live] Đã nối lại session, ngữ cảnh được giữ nguyên.")

            elif event.type is LiveEventType.CLOSED:
                await self._flush_transcript()
                # API chủ động kết thúc (hết đường nối lại), khác với người
                # dùng gõ /live leave. stop() biết bỏ task hiện tại ra nên
                # await thẳng ở đây là an toàn.
                if event.detail:
                    logger.info("[live] Session đóng: %s", event.detail)
                await self.cog.end_session(
                    self.voice_channel.guild,
                    reason=(
                        self.t("reason_closed", detail=event.detail)
                        if event.detail
                        else self.t("reason_closed_default")
                    ),
                    announce=True,
                )
                return

    async def _handle_tool_call(self, event) -> None:
        """Model gọi hàm. Hiện chỉ có END_SESSION_TOOL (tắt bằng lời nói)."""
        if event.name != END_SESSION_TOOL:
            # Hàm BLOCKING: không trả lời là model đứng chờ mãi.
            logger.warning("[live] Model gọi hàm lạ %r — trả lỗi.", event.name)
            await self.conversation.send_tool_response(
                event.call_id, event.name, {"error": f"unknown function {event.name}"}
            )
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
        already_spoke = self._bot_turn_active or self.source.pending_bytes > 0
        if not already_spoke:
            await self.conversation.send_tool_response(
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

    async def _leave_after_goodbye(self, already_spoke: bool) -> None:
        """Chờ nói xong câu tạm biệt (tối đa GOODBYE_MAX_SECONDS) rồi rời kênh."""
        deadline = time.monotonic() + GOODBYE_MAX_SECONDS
        while time.monotonic() < deadline:
            if already_spoke:
                # Audio tạm biệt đã về hết trước lời gọi hàm, chỉ chờ phát xong.
                done = self.source.pending_bytes == 0
            else:
                done = (
                    self._goodbye_started
                    and not self._bot_turn_active
                    and self.source.pending_bytes == 0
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
            await self.text_channel.send(content[:1990])
        except discord.HTTPException as exc:
            logger.warning("[live] Không gửi được tin nhắn vào kênh text: %s", exc)

    # ---------------------------------------------------------------- watchdog

    async def _watchdog(self) -> None:
        """Chốt an toàn: kênh trống / không ai nói / quá giờ -> tự rời.

        Vừa là chuyện quyền riêng tư (không ngồi nghe một kênh không ai dùng),
        vừa là chuyện tiền: mỗi giây trong kênh đều tính token.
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

            idle = now - self.last_voice_at
            if (
                config.LIVE_IDLE_TIMEOUT_SECONDS > 0
                and idle > config.LIVE_IDLE_TIMEOUT_SECONDS
                and not self.source.is_speaking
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

    async def _voice_system_prompt(self, guild_id: int | None, lang: str) -> str:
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
                + persona_prompt
                + VOICE_STYLE_SUFFIX_EN
                + (VOICE_STOP_RULE_EN if config.LIVE_SMART_STOP else "")
                + (VOICE_SEARCH_RULE_EN if config.LIVE_WEB_SEARCH else "")
            )
        return (
            persona_prompt
            + VOICE_STYLE_SUFFIX
            + (VOICE_STOP_RULE if config.LIVE_SMART_STOP else "")
            + (VOICE_SEARCH_RULE if config.LIVE_WEB_SEARCH else "")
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

        # acquire_session + mở WebSocket mất vài giây -> defer trước.
        await interaction.response.defer(thinking=True)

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
            system_prompt = await self._voice_system_prompt(interaction.guild.id, lang)
            conversation = await self.live_service.open(
                system_prompt,
                # None = giữ LIVE_LANGUAGE_CODE / LIVE_VOICE_NAME như cũ.
                language_code=config.LIVE_LANGUAGE_CODE_EN if english else None,
                voice_name=config.LIVE_VOICE_NAME_EN if english else None,
                tools=_live_tools(),
            )
        except LiveVoiceError as exc:
            logger.warning("[live] Không mở được session Live API: %s", exc)
            await self.voice_player.release_session(interaction.guild, SESSION_OWNER)
            await interaction.followup.send(_t(lang, "open_failed", error=exc))
            return
        except Exception:
            logger.exception("[live] Lỗi không lường trước khi mở session Live API")
            await self.voice_player.release_session(interaction.guild, SESSION_OWNER)
            await interaction.followup.send(_t(lang, "open_unexpected"))
            return

        session = LiveSession(
            self,
            voice_client,
            channel,
            interaction.channel,
            interaction.user,
            conversation,
            lang=lang,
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
            session.t("join_privacy", model=self.live_service.model),
            session.t("join_transcript"),
            *([session.t("join_search")] if config.LIVE_WEB_SEARCH else []),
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
        usage = session.conversation.usage
        now = time.monotonic()
        lines = [
            t("status_channel", channel=session.voice_channel.mention),
            t("status_language"),
            t("status_model", model=self.live_service.model),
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
            t("status_pending", count=session.source.pending_bytes),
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
        ]
        await interaction.response.send_message("\n".join(lines), ephemeral=True)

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
