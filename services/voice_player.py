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
"""

from __future__ import annotations

import asyncio
import io
import logging

import discord

logger = logging.getLogger(__name__)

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


class GuildVoicePlayer:
    """Phát bytes audio vào 1 voice channel, tuần tự theo từng guild."""

    def __init__(self) -> None:
        self._locks: dict[int, asyncio.Lock] = {}
        # Đếm số lượt đang chờ/đang phát của mỗi guild. Dùng để biết mình có
        # phải lượt cuối không — chỉ lượt cuối mới disconnect, nhờ vậy nhiều
        # lượt liên tiếp không bị join/leave liên tục (vừa ồn kênh vừa chậm).
        self._pending: dict[int, int] = {}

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
                voice_client = await channel.connect()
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
