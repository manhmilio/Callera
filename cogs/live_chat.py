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
- `/live leave` ai trong kênh cũng gọi được, không cần là người bật.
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
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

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
from utils.text import normalize_text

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

# Phiên âm về theo từng mảnh nhỏ ("turn" rồi "off"), nên phải so khớp từ khoá
# trên một cửa sổ trượt chứ không phải từng mảnh rời.
RECENT_SPEECH_CHARS = 200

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
- Ai nói "turn off" là họ muốn mày rời kênh, không phải câu hỏi: chỉ chào tạm
  biệt một câu thật ngắn rồi thôi.
"""


def _collapse(text: str) -> str:
    """Bỏ dấu, viết thường, bỏ mọi ký tự không phải chữ/số.

    Nhờ vậy "turn off", "Turn-off", "turn, off" và cả phiên âm dính liền
    "turnoff" đều khớp cùng một từ khoá.
    """
    return re.sub(r"[^a-z0-9]+", "", normalize_text(text))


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
    ) -> None:
        self.cog = cog
        self.voice_client = voice_client
        self.voice_channel = voice_channel
        self.text_channel = text_channel
        self.starter = starter
        self.conversation = conversation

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

        # Cửa sổ trượt lời người nói, để so khớp từ khoá tắt.
        self._recent_speech = ""

        self._tasks: list[asyncio.Task] = []
        self._stopping = asyncio.Lock()
        self._stopped = False
        self._user_text: list[str] = []
        self._bot_text: list[str] = []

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
            await self.stop("tầng mã hoá DAVE không sẵn sàng lại được")
            await self._announce(
                "Tầng mã hoá voice của Discord không hồi lại được nên mình phải "
                "dừng buổi trò chuyện. Thử `/live join` lại nhé."
            )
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
                self.source.feed(self.resampler.live_to_discord(event.audio))

            elif event.type is LiveEventType.USER_TEXT:
                self._user_text.append(event.text)
                if await self._check_stop_keyword(event.text):
                    return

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
                # Xoá cửa sổ trượt từ khoá: mọi mảnh phiên âm của một câu nói
                # đều về TRƯỚC turn_complete của câu đó, nên xoá ở đây không
                # làm hụt từ khoá — mà tránh được ca "turn" ở lượt này ghép
                # với "off" ở lượt sau thành báo tắt oan.
                self._recent_speech = ""
                await self._flush_transcript()

            elif event.type is LiveEventType.RECONNECTED:
                logger.info("[live] Đã nối lại session, ngữ cảnh được giữ nguyên.")

            elif event.type is LiveEventType.CLOSED:
                await self._flush_transcript()
                # API chủ động kết thúc (hết đường nối lại), khác với người
                # dùng gõ /live leave. stop() biết bỏ task hiện tại ra nên
                # await thẳng ở đây là an toàn.
                await self.cog.end_session(
                    self.voice_channel.guild,
                    reason=event.detail or "session đã đóng",
                    announce=True,
                )
                return

    async def _check_stop_keyword(self, text: str) -> bool:
        """Có ai vừa NÓI từ khoá tắt bot không? True = đã kết thúc buổi.

        Phiên âm về theo từng mảnh ("turn" rồi " off"), nên phải so khớp trên
        một cửa sổ trượt chứ không phải từng mảnh rời.
        """
        if not config.LIVE_STOP_KEYWORDS:
            return False

        self._recent_speech = (self._recent_speech + " " + text)[-RECENT_SPEECH_CHARS:]
        collapsed = _collapse(self._recent_speech)

        for keyword in config.LIVE_STOP_KEYWORDS:
            needle = _collapse(keyword)
            if needle and needle in collapsed:
                logger.info("[live] Nghe thấy từ khoá tắt %r — kết thúc buổi.", keyword)
                # Im ngay, đừng nói nốt câu đang nói: người ta vừa bảo tắt.
                self.source.clear()
                self._recent_speech = ""
                await self._announce(
                    f'🛑 Nghe thấy "**{keyword}**" — mình ra nhé.'
                )
                # announce=False: đã tự thông báo ở trên, khỏi gửi 2 tin liền.
                await self.cog.end_session(
                    self.voice_channel.guild,
                    reason=f'có người nói từ khoá "{keyword}"',
                    announce=False,
                )
                return True
        return False

    async def _flush_transcript(self) -> None:
        """In phiên âm một lượt hội thoại ra kênh text (nếu có gì để in)."""
        heard = "".join(self._user_text).strip()
        said = "".join(self._bot_text).strip()
        self._user_text.clear()
        self._bot_text.clear()
        if not heard and not said:
            return

        lines = []
        if heard:
            lines.append(f"🗣️ **nghe được:** {heard[:MAX_TRANSCRIPT_CHARS // 2]}")
        if said:
            lines.append(f"🤖 **Callera:** {said[:MAX_TRANSCRIPT_CHARS // 2]}")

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
                    reason="không còn ai trong kênh voice",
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
                    reason=f"không ai nói trong {idle:.0f} giây",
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
                    reason=f"đã hết {config.LIVE_MAX_SESSION_MINUTES:.0f} phút tối đa mỗi buổi",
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
            if guild is not None:
                await self.end_session(guild, reason="bot đang tắt/reload", announce=False)

    # ------------------------------------------------------------------ helpers

    async def _feature_on(self, guild_id: int) -> bool:
        return await feature_config_repository.is_feature_enabled(
            self.bot.db, guild_id, LIVE_FEATURE_NAME
        )

    async def _voice_system_prompt(self, guild_id: int | None) -> str:
        """Persona đang chọn của guild + hướng dẫn riêng cho việc NÓI.

        Dùng chung `cogs/personality.py` với `cogs/ask.py` để `/personality`
        áp dụng cho cả voice, thay vì có hai cá tính lệch nhau.
        """
        personality_cog = self.bot.get_cog("PersonalityCog")
        if personality_cog is None:
            key = DEFAULT_PERSONA
        else:
            key = await personality_cog.get_current_persona_key(guild_id)
        return get_persona(key)["system_prompt"] + VOICE_STYLE_SUFFIX

    async def _undeafen_if_needed(self, guild: discord.Guild) -> str | None:
        """Bot bị server-deafen là nhận 0 packet, không liên quan gì DAVE.

        Đã mất một lần điều tra vì chuyện này (docs/voice-dave-findings.md).
        Trả về chuỗi cảnh báo nếu không tự sửa được, None nếu ổn.
        """
        me = guild.me
        if me is None or me.voice is None or not me.voice.deaf:
            return None
        if not me.guild_permissions.deafen_members:
            return (
                "⚠️ Bot đang bị **server-deafen** nên sẽ không nghe được ai nói. "
                "Nhờ admin bỏ deafen cho bot (hoặc cấp quyền *Deafen Members* "
                "để bot tự bỏ) rồi thử lại."
            )
        try:
            await me.edit(deafen=False)
            logger.info("[live] Đã tự bỏ server-deafen ở guild %s.", guild.id)
            return None
        except discord.HTTPException as exc:
            return f"⚠️ Bot đang bị server-deafen và không tự bỏ được: {exc}"

    async def end_session(
        self, guild: discord.Guild, *, reason: str, announce: bool
    ) -> bool:
        """Dừng buổi của guild (nếu có) và nhả voice. An toàn khi gọi nhiều lần."""
        session = self.sessions.pop(guild.id, None)
        if session is None:
            return False

        await session.stop(reason)
        with contextlib.suppress(Exception):
            await self.voice_player.release_session(guild, SESSION_OWNER)

        if announce:
            minutes = (time.monotonic() - session.started_at) / 60
            await session._announce(
                f"👋 Kết thúc buổi trò chuyện ({reason}). Đã nói chuyện {minutes:.1f} phút."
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

        if not await self._feature_on(interaction.guild.id):
            await interaction.response.send_message(
                "Tính năng trò chuyện voice đang TẮT ở server này. "
                "Admin bật lại bằng `/toggle_feature live_voice_chat`.",
                ephemeral=True,
            )
            return

        voice_state = interaction.user.voice
        if voice_state is None or voice_state.channel is None:
            await interaction.response.send_message(
                "Bạn phải đang ở trong một kênh voice đã, rồi gọi lại `/live join`.",
                ephemeral=True,
            )
            return

        channel = voice_state.channel
        existing = self.sessions.get(interaction.guild.id)
        if existing is not None:
            await interaction.response.send_message(
                f"Mình đang trò chuyện ở **{existing.voice_channel.name}** rồi. "
                "Dùng `/live leave` để kết thúc buổi đó trước.",
                ephemeral=True,
            )
            return

        # acquire_session + mở WebSocket mất vài giây -> defer trước.
        await interaction.response.defer(thinking=True)

        try:
            voice_client = await self.voice_player.acquire_session(channel, SESSION_OWNER)
        except VoiceBusyError as exc:
            await interaction.followup.send(f"Voice của server đang bị chiếm: {exc}")
            return
        except VoicePlayerError as exc:
            await interaction.followup.send(f"Không vào voice được: {exc}")
            return

        warning = await self._undeafen_if_needed(interaction.guild)

        try:
            system_prompt = await self._voice_system_prompt(interaction.guild.id)
            conversation = await self.live_service.open(system_prompt)
        except LiveVoiceError as exc:
            await self.voice_player.release_session(interaction.guild, SESSION_OWNER)
            await interaction.followup.send(f"Không mở được buổi trò chuyện: {exc}")
            return
        except Exception:
            logger.exception("[live] Lỗi không lường trước khi mở session Live API")
            await self.voice_player.release_session(interaction.guild, SESSION_OWNER)
            await interaction.followup.send(
                "Có lỗi không lường trước khi kết nối tới Gemini Live, thử lại sau nhé."
            )
            return

        session = LiveSession(
            self,
            voice_client,
            channel,
            interaction.channel,
            interaction.user,
            conversation,
        )
        self.sessions[interaction.guild.id] = session

        try:
            await session.start()
        except Exception:
            logger.exception("[live] Lỗi khi khởi động buổi trò chuyện")
            await self.end_session(
                interaction.guild, reason="lỗi khi khởi động", announce=False
            )
            await interaction.followup.send("Không khởi động được buổi trò chuyện, thử lại nhé.")
            return

        limits = []
        if config.LIVE_IDLE_TIMEOUT_SECONDS > 0:
            limits.append(f"im lặng {config.LIVE_IDLE_TIMEOUT_SECONDS:.0f}s")
        if config.LIVE_MAX_SESSION_MINUTES > 0:
            limits.append(f"quá {config.LIVE_MAX_SESSION_MINUTES:.0f} phút")
        limits.append("kênh không còn ai")

        # Thông báo CÔNG KHAI (không ephemeral) — xem mục quyền riêng tư ở
        # đầu file. Người trong kênh có quyền biết chuyện gì đang xảy ra.
        message = (
            f"🎙️ **Mình vào {channel.mention} trò chuyện rồi, nói chuyện bình thường nhé.**\n"
            f"• Giọng nói trong kênh được gửi tới Gemini (`{self.live_service.model}`) "
            "để mình nghe và trả lời. Mình **không ghi âm, không lưu lại**.\n"
            "• Phiên âm sẽ hiện ở kênh này để mọi người thấy mình đang nghe gì.\n"
            "• **Bất kỳ ai** trong kênh đều có thể dừng bằng `/live leave`"
            + (
                f", hoặc nói thẳng \"**{config.LIVE_STOP_KEYWORDS[0]}**\".\n"
                if config.LIVE_STOP_KEYWORDS
                else ".\n"
            )
            + (
                "• Trong lúc mình đang nói thì mình **không nghe** (tránh chồng "
                "tiếng khi nhiều người nói cùng lúc) — mình nói xong sẽ nghe lại ngay.\n"
                if config.LIVE_HALF_DUPLEX
                else "• Có thể ngắt lời mình giữa câu.\n"
            )
            + f"• Tự rời khi: {', '.join(limits)}."
        )
        if warning:
            message += f"\n{warning}"
        await interaction.followup.send(message)

    @live.command(name="leave", description="Kết thúc buổi trò chuyện voice")
    async def live_leave(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong server.", ephemeral=True
            )
            return

        session = self.sessions.get(interaction.guild.id)
        if session is None:
            await interaction.response.send_message(
                "Hiện không có buổi trò chuyện nào đang chạy.", ephemeral=True
            )
            return

        # CỐ Ý không kiểm "có phải người bật không": ai đang bị bot nghe thì
        # người đó phải tự tắt được, không phải đi xin người khác.
        await interaction.response.defer()
        await self.end_session(
            interaction.guild,
            reason=f"{interaction.user.display_name} gọi /live leave",
            announce=False,
        )
        minutes = (time.monotonic() - session.started_at) / 60
        await interaction.followup.send(
            f"👋 Xong, mình ra. Buổi vừa rồi dài {minutes:.1f} phút."
        )

    @live.command(name="status", description="Buổi trò chuyện voice đang chạy thế nào")
    async def live_status(self, interaction: discord.Interaction) -> None:
        if interaction.guild is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong server.", ephemeral=True
            )
            return

        session = self.sessions.get(interaction.guild.id)
        if session is None:
            await interaction.response.send_message(
                "Không có buổi nào đang chạy. Vào voice rồi gõ `/live join` để bắt đầu.",
                ephemeral=True,
            )
            return

        usage = session.conversation.usage
        now = time.monotonic()
        lines = [
            f"**Kênh:** {session.voice_channel.mention}",
            f"**Model:** `{self.live_service.model}`",
            f"**Đã chạy:** {(now - session.started_at) / 60:.1f} phút",
            f"**Lần cuối có người nói:** {now - session.last_voice_at:.0f}s trước",
            f"**Số người bot từng nghe thấy:** {len(session.sink.speakers)}",
            f"**Token:** {usage.total_tokens} (vào {usage.prompt_tokens} / ra {usage.response_tokens})",
            f"**Nối lại session:** {usage.reconnects} lần",
            # Chỉ hiện khi đã phải đổi key — đây là dấu hiệu key chính hết
            # quota/bị lỗi, đáng để người dùng biết (và cũng giải thích vì sao
            # bot "quên" ngữ cảnh giữa buổi).
            *(
                [f"**Đổi key dự phòng:** {usage.key_switches} lần"]
                if usage.key_switches
                else []
            ),
            f"**Audio chờ phát:** {session.source.pending_bytes} byte",
            f"**Frame bỏ (uplink nghẽn):** {usage.dropped_frames}",
            (
                "**Bán song công:** BẬT — "
                f"đã bỏ {session.muted_frames * 0.02:.0f}s tiếng trong lúc bot nói, "
                f"mở tai lại {session.resumed_count} lần"
                if config.LIVE_HALF_DUPLEX
                else "**Bán song công:** TẮT (ngắt lời được, nhưng kênh đông sẽ bị chồng tiếng)"
            ),
            "**Đang nghe:** "
            + ("KHÔNG (bot đang nói)" if session._should_mute_input() else "có"),
        ]
        if config.LIVE_STOP_KEYWORDS:
            keywords = ", ".join(f'"{kw}"' for kw in config.LIVE_STOP_KEYWORDS)
            lines.append(f"**Từ khoá tắt bằng lời nói:** {keywords}")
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
                member.guild, reason="bot bị ngắt khỏi kênh voice", announce=True
            )
        elif after.channel != session.voice_channel:
            await self.end_session(
                member.guild, reason="bot bị chuyển sang kênh khác", announce=True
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
