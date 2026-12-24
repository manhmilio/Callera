"""Đổi giọng của model Live sang giọng clone, trước khi phát ra Discord.

Việc đổi giọng cần GPU nên KHÔNG chạy ở đây mà ở một tiến trình riêng trên máy
chủ (rvc-local/server.py, có mô tả giao thức). Lớp này chỉ chuyển audio qua lại:

    Live API (PCM 24k) -> VoiceCloneStream -> tiến trình đổi giọng -> loa

File này không import discord. Hai điều phải giữ:

1. **Hỏng thì vẫn phải nói.** Tiến trình kia chưa chạy, bị tắt giữa câu hay bị
   treo thì phần audio chưa đổi được phát bằng giọng gốc, không nuốt mất chữ.
2. **`pending_bytes` phải tính cả audio đang nằm bên kia.** Nó là căn cứ để biết
   bot đang nói (bán song công). Thiếu nó thì bot mở tai giữa câu của chính mình.
"""

from __future__ import annotations

import asyncio
import audioop
import contextlib
import logging
import struct
import time
from collections.abc import Callable

import aiohttp

logger = logging.getLogger(__name__)

CONNECT_TIMEOUT_SECONDS = 5
RECONNECT_SECONDS = 5
# Bình thường cứ ~0.4s phải có audio trả về, phần lẻ cuối câu chậm nhất ~0.8s.
STALL_SECONDS = 2.0
STALL_CHECK_SECONDS = 0.25


class VoiceCloneStream:
    """Đường đổi giọng của MỘT buổi /live. Mọi hàm gọi từ event loop.

    `play_cloned` nhận PCM 48k stereo đã đổi giọng, `play_original` nhận PCM
    24k mono nguyên gốc của model khi không đổi được.
    """

    def __init__(
        self,
        url: str,
        pitch: int,
        play_cloned: Callable[[bytes], None],
        play_original: Callable[[bytes], None],
    ) -> None:
        self._url = url
        self._pitch = pitch
        self._play_cloned = play_cloned
        self._play_original = play_original
        self._task: asyncio.Task | None = None
        self._outgoing: asyncio.Queue[bytes | dict] = asyncio.Queue()
        self.ready = False
        # Đã gửi đi mà chưa có bản đổi giọng trả về.
        self._unconverted = bytearray()
        self._progress_at = 0.0
        # Tăng mỗi lần bỏ audio, để nhận ra audio cũ còn đang trên đường về.
        self._generation = 0
        # Chốt ở mảnh đầu của lượt nói: không đổi từ giọng gốc sang giọng clone
        # giữa câu. None = lượt chưa bắt đầu.
        self._turn_cloned: bool | None = None

    @property
    def pending_bytes(self) -> int:
        return len(self._unconverted)

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="live-voice-clone")

    async def close(self) -> None:
        self.ready = False
        self._unconverted.clear()
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    def feed(self, pcm24_mono: bytes) -> None:
        if not pcm24_mono:
            return
        if self._turn_cloned is None:
            self._turn_cloned = self.ready
        if not self._turn_cloned:
            self._play_original(pcm24_mono)
            return
        if not self._unconverted:
            self._progress_at = time.monotonic()
        self._unconverted.extend(pcm24_mono)
        self._outgoing.put_nowait(struct.pack("<I", self._generation) + pcm24_mono)

    def end_turn(self) -> None:
        """Model nói hết lượt: bảo bên kia trả nốt phần lẻ, đừng chờ thêm."""
        if self._turn_cloned:
            self._outgoing.put_nowait({"op": "flush"})
        self._turn_cloned = None

    def clear(self) -> None:
        """Bỏ hết audio đang đổi dở (bị ngắt lời, lượt bị bỏ qua...)."""
        self._unconverted.clear()
        self._turn_cloned = None
        self._generation += 1
        if self.ready:
            self._outgoing.put_nowait({"op": "clear", "gen": self._generation})

    # ---------------------------------------------------------------- kết nối

    async def _run(self) -> None:
        reported = False  # chỉ ghi log lần đầu, không lặp lại mỗi 5 giây
        async with aiohttp.ClientSession() as http:
            while True:
                try:
                    await self._serve(http)
                    reason = "bên kia đóng kết nối (đang bận buổi khác, hoặc vừa tắt)"
                except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
                    reason = str(exc) or type(exc).__name__
                except Exception as exc:
                    logger.exception("[live] Lỗi không lường trước ở đường đổi giọng")
                    reason = str(exc)
                if self.ready:
                    reported = False
                self._fall_back()
                if not reported:
                    logger.warning("[live] Không đổi giọng được, dùng giọng gốc: %s", reason)
                    reported = True
                await asyncio.sleep(RECONNECT_SECONDS)

    async def _serve(self, http: aiohttp.ClientSession) -> None:
        async with asyncio.timeout(CONNECT_TIMEOUT_SECONDS):
            ws = await http.ws_connect(self._url)
        async with ws:
            while not self._outgoing.empty():
                self._outgoing.get_nowait()
            await ws.send_json({"op": "start", "pitch": self._pitch})
            helpers = [
                asyncio.create_task(self._send(ws)),
                asyncio.create_task(self._watch_stall(ws)),
            ]
            try:
                async for message in ws:
                    if message.type is aiohttp.WSMsgType.BINARY:
                        self._receive(message.data)
                    elif message.type is aiohttp.WSMsgType.TEXT:
                        # Chỉ có một loại tin chữ: {"op": "ready"}.
                        self.ready = True
                        logger.info("[live] Đã nối tới tiến trình đổi giọng.")
            finally:
                for task in helpers:
                    task.cancel()
                await asyncio.gather(*helpers, return_exceptions=True)

    async def _send(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            item = await self._outgoing.get()
            if isinstance(item, bytes):
                await ws.send_bytes(item)
            else:
                await ws.send_json(item)

    def _receive(self, data: bytes) -> None:
        generation, consumed = struct.unpack_from("<II", data)
        if generation != self._generation:
            return
        del self._unconverted[:consumed]
        self._progress_at = time.monotonic()
        if len(data) > 8:
            self._play_cloned(audioop.tostereo(data[8:], 2, 1, 1))

    async def _watch_stall(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        while True:
            await asyncio.sleep(STALL_CHECK_SECONDS)
            if self._unconverted and time.monotonic() - self._progress_at > STALL_SECONDS:
                logger.warning("[live] Đổi giọng bị treo quá %.0fs.", STALL_SECONDS)
                # Phát ngay, đừng chờ đóng socket: bên kia treo thì đóng cũng lâu.
                self._fall_back()
                await ws.close()
                return

    def _fall_back(self) -> None:
        """Phát phần chưa đổi được bằng giọng gốc, và ở giọng gốc tới hết lượt."""
        self.ready = False
        self._generation += 1
        if self._turn_cloned:
            self._turn_cloned = False
        rest = bytes(self._unconverted)
        self._unconverted.clear()
        if rest:
            self._play_original(rest)
