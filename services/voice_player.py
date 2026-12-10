"""GuildVoicePlayer — phát audio vào voice channel, DÙNG CHUNG cho mọi cog.

VÌ SAO PHẢI CÓ FILE NÀY (đây không phải lớp bọc cho đẹp):

Discord chỉ cho phép **1 VoiceClient trên mỗi guild**. Trước đây
cogs/study_reminder.py tự gọi `channel.connect()` trần rồi `disconnect()`
trong `finally`. Khi chỉ có 1 tính năng dùng voice thì không sao. Từ lúc
cogs/ask.py cũng đọc câu trả lời trong voice thì hai bên tranh nhau:

- Cog B gọi `channel.connect()` trong lúc cog A đang phát -> ném
  `ClientException: Already connected to a voice channel`.
- Tệ hơn: cog B xong việc, `finally` của nó gọi `disconnect()` và NGẮT
  GIỮA LÚC cog A đang đọc dở — triệu chứng kiểu "bot tự nhiên câm giữa câu",
  rất khó lần ra nguyên nhân.

Nên mọi đường vào voice phải đi qua đây. Lock theo từng guild giúp các lượt
phát nối tiếp nhau thay vì chồng lên nhau, và chỉ lượt CUỐI CÙNG mới được
ngắt kết nối.

BỔ SUNG: KHÁI NIỆM "SESSION" (cho cogs/live_chat.py)

`play()` ở trên là mô hình "phát một đoạn rồi rời" — vài giây. Tính năng trò
chuyện voice (`cogs/live_chat.py`) thì **giữ voice client suốt cả buổi**, có
thể hàng chục phút. Hai mô hình này không thể dùng chung một cơ chế đếm lượt:

- `acquire_session()` chiếm voice của guild và giữ tới khi `release_session()`.
- Trong lúc đó `play()` **từ chối thẳng** (ném VoicePlayerError) thay vì xếp
  hàng chờ: xếp hàng nghĩa là câu trả lời của `cogs/ask.py` được đọc ra 20
  phút sau khi hỏi, vô nghĩa. Người gọi đã có đường rơi về text sẵn
  (`ask.py::_deliver`, `study_reminder::_remind_via_text`).

VÀ: LUÔN CONNECT BẰNG `VoiceRecvClient`

`discord.VoiceClient` không nhận audio được; muốn nghe phải connect với
`cls=voice_recv.VoiceRecvClient`. **Không thể đổi `cls` của một kết nối đang
mở** — nên nếu `ask.py` connect bằng VoiceClient thường rồi sau đó có người
gọi `/live`, phải disconnect/connect lại (mất 1-2 giây và hay lỗi).
`VoiceRecvClient` là subclass của `VoiceClient`, phát audio y như thường, nên
dùng nó cho MỌI kết nối là xong chuyện — không có nhược điểm nào.
"""

from __future__ import annotations

import asyncio
import io
import logging

import discord

logger = logging.getLogger(__name__)

try:
    from discord.ext import voice_recv

    VOICE_CLIENT_CLS = voice_recv.VoiceRecvClient
except ImportError:  # pragma: no cover
    # Thiếu discord-ext-voice-recv thì chiều NÓI vẫn phải chạy — chỉ mất
    # tính năng trò chuyện voice (cogs/live_chat.py tự không load).
    voice_recv = None  # type: ignore[assignment]
    VOICE_CLIENT_CLS = discord.VoiceClient
    logger.warning(
        "[voice_player] Không có discord-ext-voice-recv — dùng VoiceClient thường, "
        "bot sẽ không nghe được audio."
    )

# Chốt an toàn: nếu ffmpeg treo hoặc `after` callback không bao giờ bắn thì
# lock của guild đó sẽ bị giữ vĩnh viễn, và mọi lượt phát sau đứng im. Thà
# bỏ một lượt phát còn hơn khoá chết voice của cả server.
DEFAULT_PLAY_TIMEOUT_SECONDS = 180.0

# Tuỳ chọn ffmpeg: chỉ cần decode mp3 -> PCM, không reconnect gì vì nguồn là
# bytes trong RAM chứ không phải stream qua mạng.
FFMPEG_OPTIONS = {"options": "-vn"}

# Chờ bao lâu cho tầng mã hoá DAVE sẵn sàng sau khi join. Khi có người
# vào/ra kênh, nhóm MLS chuyển epoch và việc mã hoá bị chặn tạm thời; phát
# trong lúc đó là `encrypt_opus()` ném NotReady GIỮA LUỒNG, ở thread phát
# audio — lỗi hiện ra dưới dạng "ffmpeg lỗi", cực khó lần ra nguyên nhân.
# Thực đo: trạng thái bình thường sẵn sàng ngay sau handshake (<0.1s), nên
# 5s là rất thoải mái.
ENCRYPTION_WAIT_SECONDS = 5.0


class VoicePlayerError(Exception):
    """Không phát được: thiếu quyền, join thất bại, ffmpeg lỗi, hoặc hết giờ."""


class VoiceBusyError(VoicePlayerError):
    """Guild đang có buổi trò chuyện voice chiếm kênh (xem acquire_session).

    Là lớp con của VoicePlayerError nên mọi chỗ `except VoicePlayerError`
    đang có (cogs/ask.py, cogs/study_reminder.py) tự xử lý đúng mà không cần
    sửa gì — chúng sẽ rơi về gửi text.
    """


class GuildVoicePlayer:
    """Phát bytes audio vào 1 voice channel, tuần tự theo từng guild."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        # Đếm số lượt đang chờ/đang phát của mỗi guild. Dùng để biết mình có
        # phải lượt cuối không — chỉ lượt cuối mới disconnect, nhờ vậy nhiều
        # lượt liên tiếp không bị join/leave liên tục (vừa ồn kênh vừa chậm).
        self._pending: dict[int, int] = {}
        # guild_id -> tên chủ session đang giữ voice (vd "live_chat").
        self._sessions: dict[int, str] = {}

    def _lock_for(self, guild_id: int) -> asyncio.Lock:
        lock = self._locks.get(guild_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[guild_id] = lock
        return lock

    @staticmethod
    def can_play_in(channel: discord.VoiceChannel) -> bool:
        """Bot có đủ quyền Connect + Speak ở kênh này không?

        Kiểm tra TRƯỚC khi gọi play() để báo lỗi tử tế, thay vì để
        discord.py ném Forbidden giữa luồng.
        """
        me = channel.guild.me
        if me is None:
            return False
        perms = channel.permissions_for(me)
        return perms.connect and perms.speak

    async def play(
        self,
        channel: discord.VoiceChannel,
        audio: bytes,
        *,
        timeout: float = DEFAULT_PLAY_TIMEOUT_SECONDS,
    ) -> None:
        """Join `channel` (nếu chưa ở đó) và phát hết `audio`, rồi tự rời nếu
        không còn lượt nào đang chờ.

        Block cho tới khi phát xong. Ném VoicePlayerError nếu thất bại.
        """
        if not audio:
            raise VoicePlayerError("Không có dữ liệu audio để phát.")
        if not self.can_play_in(channel):
            raise VoicePlayerError(
                f"Bot thiếu quyền Connect/Speak ở kênh {channel.name}."
            )

        owner = self._sessions.get(channel.guild.id)
        if owner is not None:
            raise VoiceBusyError(
                f"Guild đang có buổi trò chuyện voice ({owner}) chiếm kênh — "
                "không chen lượt phát vào giữa."
            )

        guild = channel.guild
        self._pending[guild.id] = self._pending.get(guild.id, 0) + 1

        try:
            async with self._lock_for(guild.id):
                await self._play_locked(channel, audio, timeout)
        finally:
            remaining = self._pending.get(guild.id, 1) - 1
            if remaining <= 0:
                self._pending.pop(guild.id, None)
                await self._disconnect_if_idle(guild)
            else:
                self._pending[guild.id] = remaining

    async def _play_locked(
        self, channel: discord.VoiceChannel, audio: bytes, timeout: float
    ) -> None:
        guild = channel.guild
        voice_client = guild.voice_client

        try:
            if voice_client is None:
                voice_client = await channel.connect(cls=VOICE_CLIENT_CLS)
            elif voice_client.channel != channel:
                # Lượt trước phát ở kênh khác (vd study_reminder nhắc ở kênh
                # A, giờ có người hỏi ở kênh B) — di chuyển thay vì
                # disconnect + connect lại, nhanh hơn và không mất session.
                await voice_client.move_to(channel)
        except discord.ClientException as exc:
            raise VoicePlayerError(f"Không join được voice: {exc}") from exc
        except asyncio.TimeoutError as exc:
            raise VoicePlayerError("Hết thời gian chờ khi join voice.") from exc

        if not await self._wait_for_encryption(voice_client):
            raise VoicePlayerError(
                "Tầng mã hoá DAVE chưa sẵn sàng sau "
                f"{ENCRYPTION_WAIT_SECONDS:.0f}s — không phát, vì audio gửi ra "
                "lúc này sẽ không ai nghe được."
            )

        # Về lý thuyết không xảy ra vì đã có lock, nhưng nếu một cog nào đó
        # vẫn gọi vc.play() trực tiếp thì dừng nó lại cho đỡ chồng tiếng.
        if voice_client.is_playing():
            logger.warning(
                "[voice_player] Có luồng audio khác đang phát ở guild %s, dừng nó trước.",
                guild.id,
            )
            voice_client.stop()

        source = discord.FFmpegPCMAudio(io.BytesIO(audio), pipe=True, **FFMPEG_OPTIONS)

        loop = asyncio.get_running_loop()
        finished: asyncio.Future[Exception | None] = loop.create_future()

        def _after(error: Exception | None) -> None:
            # `after` được discord.py gọi từ THREAD KHÁC (thread phát audio),
            # nên không được chạm vào future trực tiếp — phải đẩy về event
            # loop, nếu không là race condition.
            if not finished.done():
                loop.call_soon_threadsafe(finished.set_result, error)

        try:
            voice_client.play(source, after=_after)
        except discord.ClientException as exc:
            raise VoicePlayerError(f"Không phát được audio: {exc}") from exc

        try:
            error = await asyncio.wait_for(finished, timeout=timeout)
        except asyncio.TimeoutError as exc:
            voice_client.stop()
            raise VoicePlayerError(
                f"Phát audio quá {timeout:.0f}s mà chưa xong, đã dừng."
            ) from exc

        if error is not None:
            raise VoicePlayerError(f"ffmpeg lỗi khi phát audio: {error}") from error

    # ------------------------------------------------------------------ session

    def session_owner(self, guild_id: int) -> str | None:
        """Ai đang giữ voice của guild này (None = không ai)."""
        return self._sessions.get(guild_id)

    async def acquire_session(self, channel: discord.VoiceChannel, owner: str):
        """Chiếm voice của guild và trả về VoiceClient để dùng cả buổi.

        Khác `play()`: hàm này KHÔNG tự rời kênh. Người gọi **phải** gọi
        `release_session()` trong `finally`, nếu không bot ngồi trong kênh
        mãi mãi và mọi tính năng voice khác bị chặn theo.

        Ném VoiceBusyError nếu guild đã có session khác, VoicePlayerError nếu
        thiếu quyền / join thất bại / tầng mã hoá DAVE không sẵn sàng.
        """
        guild = channel.guild
        existing = self._sessions.get(guild.id)
        if existing is not None:
            raise VoiceBusyError(f"Guild này đang có buổi trò chuyện voice ({existing}).")
        if not self.can_play_in(channel):
            raise VoicePlayerError(f"Bot thiếu quyền Connect/Speak ở kênh {channel.name}.")

        # Chờ lượt phát đang dở (nếu có) xong hẳn rồi mới chiếm — nếu không
        # là cắt ngang câu trả lời của ask.py giữa chừng.
        async with self._lock_for(guild.id):
            voice_client = guild.voice_client
            try:
                if voice_client is None:
                    voice_client = await channel.connect(cls=VOICE_CLIENT_CLS)
                elif not isinstance(voice_client, VOICE_CLIENT_CLS):
                    # Kết nối cũ không nhận được audio và không đổi cls được
                    # -> phải dựng lại. Về lý thuyết không xảy ra vì mọi
                    # đường connect trong file này đều dùng VOICE_CLIENT_CLS.
                    logger.warning(
                        "[voice_player] VoiceClient hiện tại không nhận audio được, "
                        "kết nối lại bằng %s.",
                        VOICE_CLIENT_CLS.__name__,
                    )
                    await voice_client.disconnect(force=True)
                    voice_client = await channel.connect(cls=VOICE_CLIENT_CLS)
                elif voice_client.channel != channel:
                    await voice_client.move_to(channel)
            except discord.ClientException as exc:
                raise VoicePlayerError(f"Không join được voice: {exc}") from exc
            except asyncio.TimeoutError as exc:
                raise VoicePlayerError("Hết thời gian chờ khi join voice.") from exc

            if not await self._wait_for_encryption(voice_client):
                # Không rời kênh ở đây: lượt phát khác có thể đang chờ lock.
                # _disconnect_if_idle của chúng sẽ lo.
                raise VoicePlayerError(
                    "Tầng mã hoá DAVE chưa sẵn sàng sau "
                    f"{ENCRYPTION_WAIT_SECONDS:.0f}s — không mở buổi trò chuyện, vì "
                    "audio gửi ra lúc này sẽ không ai nghe được."
                )

            self._sessions[guild.id] = owner
            logger.info(
                "[voice_player] %s đã chiếm voice của guild %s (kênh %s).",
                owner,
                guild.id,
                channel.name,
            )
            return voice_client

    async def release_session(self, guild: discord.Guild, owner: str) -> None:
        """Nhả session và rời kênh nếu không còn gì đang phát. An toàn khi gọi lại."""
        current = self._sessions.get(guild.id)
        if current is None:
            return
        if current != owner:
            logger.warning(
                "[voice_player] %s cố nhả session của %s — bỏ qua.", owner, current
            )
            return

        self._sessions.pop(guild.id, None)
        voice_client = guild.voice_client
        if voice_client is not None and voice_client.is_playing():
            voice_client.stop()
        if voice_client is not None and getattr(voice_client, "is_listening", None):
            try:
                if voice_client.is_listening():
                    voice_client.stop_listening()
            except Exception:
                logger.debug("[voice_player] stop_listening lỗi, bỏ qua.", exc_info=True)

        await self._disconnect_if_idle(guild)
        logger.info("[voice_player] %s đã nhả voice của guild %s.", owner, guild.id)

    async def wait_for_encryption(self, voice_client) -> bool:
        """Bản public của `_wait_for_encryption`, cho cogs/live_chat.py dùng
        sau khi nhóm MLS chuyển epoch giữa buổi (có người vào/ra kênh)."""
        return await self._wait_for_encryption(voice_client)

    @staticmethod
    async def _wait_for_encryption(
        voice_client, timeout: float = ENCRYPTION_WAIT_SECONDS
    ) -> bool:
        """Chờ tới khi gửi audio mã hoá được. True nếu sẵn sàng (hoặc không cần).

        Kênh không bật DAVE (`dave_protocol_version == 0`) thì gửi opus thô là
        ĐÚNG, trả True luôn. Chỉ chờ khi kênh có E2EE.

        Thà từ chối phát còn hơn phát ra thứ không ai nghe được: cái thứ hai
        trông y như thành công trong log (`ffmpeg return code of 0`) và đã làm
        mất rất nhiều thời gian truy lỗi — xem docs/voice-dave-findings.md.
        """
        connection = getattr(voice_client, "_connection", None)
        if connection is None:
            return True
        if getattr(connection, "dave_protocol_version", 0) == 0:
            return True

        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        warned = False
        while not connection.can_encrypt:
            if loop.time() >= deadline:
                return False
            if not warned:
                warned = True
                logger.info(
                    "[voice_player] Đang chờ tầng mã hoá DAVE sẵn sàng "
                    "(nhóm MLS có lẽ đang chuyển epoch)..."
                )
            await asyncio.sleep(0.1)

        if warned:
            logger.info("[voice_player] Mã hoá đã sẵn sàng, phát tiếp.")
        return True

    async def _disconnect_if_idle(self, guild: discord.Guild) -> None:
        voice_client = guild.voice_client
        if voice_client is None or not voice_client.is_connected():
            return
        if voice_client.is_playing():
            # Có lượt khác vừa chen vào giữa lúc mình đang dọn — để nó tự lo.
            return
        try:
            await voice_client.disconnect()
        except Exception:
            logger.exception("[voice_player] Lỗi khi rời voice ở guild %s", guild.id)
