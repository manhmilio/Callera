"""LiveMusicPlayer — hàng chờ nhạc của MỘT buổi /live.

Nhạc KHÔNG đi qua `vc.play()`: Discord chỉ cho một luồng phát mỗi kết nối và
buổi /live đã dùng nó cho giọng bot. Nên nhạc được đưa vào kênh trộn riêng
của `LivePCMSource` (xem `set_music()` ở services/live_audio.py).

Vòng đời một bài: `add()` tìm (~1.5s) -> vào hàng chờ -> tải nền (~9s) ->
phát -> xoá file. Bài kế tiếp được tải sẵn trong lúc bài trước đang phát, nên
chuyển bài không bị khoảng lặng.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import shutil
import tempfile
from collections import deque
from collections.abc import Awaitable, Callable
from pathlib import Path

import discord

from services import youtube_music
from services.live_audio import LivePCMSource
from services.youtube_music import MusicError, Track

logger = logging.getLogger(__name__)

MAX_QUEUE = 20
VOLUME_STEP = 15

# (tên sự kiện: "playing" | "failed", bài)
EventCallback = Callable[[str, Track], Awaitable[None]]


class LiveMusicPlayer:
    def __init__(
        self,
        source: LivePCMSource,
        *,
        volume: int,
        max_seconds: float,
        on_event: EventCallback,
    ) -> None:
        self._source = source
        self._max_seconds = max_seconds
        self._on_event = on_event
        self.current: Track | None = None
        self.queue: deque[Track] = deque()
        self._downloads: dict[Track, asyncio.Task[Path]] = {}
        self._worker: asyncio.Task | None = None
        self._playing: asyncio.Task | None = None
        # Giữ đúng thứ tự khi model xin nhiều bài trong một lần gọi.
        self._add_lock = asyncio.Lock()
        self._dir: Path | None = None
        self._file_ids = itertools.count()
        self.volume = 0
        self.set_volume(volume)

    @property
    def active(self) -> bool:
        """Đang phát, đang tải, hoặc còn bài chờ."""
        return self.current is not None or bool(self.queue)

    # ----------------------------------------------------------------- điều khiển

    async def add(self, query: str) -> tuple[Track, int]:
        """Tìm rồi xếp vào hàng. Trả (bài, số bài đứng trước nó)."""
        async with self._add_lock:
            if len(self.queue) >= MAX_QUEUE:
                raise MusicError(f"The queue is full ({MAX_QUEUE} songs).")
            track = await youtube_music.search(query, self._max_seconds)
            ahead = len(self.queue) + (1 if self.current is not None else 0)
            self.queue.append(track)
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._run(), name="live-music")
            self._prefetch_next()
            return track, ahead

    def skip(self) -> Track | None:
        """Bỏ bài đang phát (hoặc đang tải). Trả bài vừa bỏ, None nếu không có."""
        skipped = self.current
        if self._playing is not None:
            self._playing.cancel()
        return skipped

    async def stop(self) -> bool:
        """Tắt nhạc và xoá hàng chờ. True = lúc gọi có nhạc."""
        was_active = self.active
        self.queue.clear()
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.cancel()
            await asyncio.wait({worker})
        for task in list(self._downloads.values()):
            task.cancel()
        if self._downloads:
            # gather chứ không wait: lấy luôn lỗi của lượt tải hỏng, khỏi bị
            # asyncio kêu "exception was never retrieved".
            await asyncio.gather(*self._downloads.values(), return_exceptions=True)
        self._downloads.clear()
        self.current = None
        return was_active

    async def close(self) -> None:
        await self.stop()
        if self._dir is not None:
            await asyncio.to_thread(shutil.rmtree, self._dir, True)
            self._dir = None

    def set_volume(self, percent: int) -> int:
        self.volume = max(0, min(100, percent))
        self._source.set_music_volume(self.volume / 100)
        return self.volume

    # ------------------------------------------------------------------ nội bộ

    def _ensure_download(self, track: Track) -> asyncio.Task[Path]:
        task = self._downloads.get(track)
        if task is None:
            if self._dir is None:
                self._dir = Path(tempfile.mkdtemp(prefix="callera-music-"))
            target = self._dir / str(next(self._file_ids))
            task = asyncio.create_task(
                youtube_music.download(track, target), name="live-music-download"
            )
            self._downloads[track] = task
        return task

    def _prefetch_next(self) -> None:
        if self.current is not None and self.queue:
            self._ensure_download(self.queue[0])

    async def _discard(self, track: Track) -> None:
        """Huỷ lượt tải (nếu còn) và xoá file."""
        task = self._downloads.pop(track, None)
        if task is None:
            return
        task.cancel()
        await asyncio.wait({task})
        if not task.cancelled() and task.exception() is None:
            with contextlib.suppress(OSError):
                task.result().unlink()

    async def _run(self) -> None:
        while self.queue:
            track = self.queue.popleft()
            self.current = track
            playing = self._playing = asyncio.create_task(self._play(track))
            try:
                # wait() chứ không await thẳng: skip() cancel riêng `playing`,
                # còn stop() cancel cả vòng này — phải phân biệt được hai ca.
                await asyncio.wait({playing})
                error = None if playing.cancelled() else playing.exception()
            finally:
                self._playing = None
                playing.cancel()
                await asyncio.wait({playing})
                await self._discard(track)
                self.current = None

            if error is not None:
                logger.warning(
                    "[music] Không phát được %s (%s): %s",
                    track.title, track.video_id, error,
                    exc_info=None if isinstance(error, MusicError) else error,
                )
                await self._notify("failed", track)

    async def _notify(self, event: str, track: Track) -> None:
        try:
            await self._on_event(event, track)
        except Exception:
            logger.exception("[music] Lỗi khi báo sự kiện %s", event)

    async def _play(self, track: Track) -> None:
        path = await self._ensure_download(track)
        audio = discord.FFmpegPCMAudio(str(path), options="-vn")
        try:
            # Chờ ffmpeg khởi động ở đây, đừng để thread phát audio phải chờ.
            # Mất đúng 20ms đầu bài.
            if not await asyncio.to_thread(audio.read):
                raise MusicError("The audio file could not be decoded.")

            loop = asyncio.get_running_loop()
            finished = asyncio.Event()
            self._source.set_music(
                audio, lambda: loop.call_soon_threadsafe(finished.set)
            )
            self._prefetch_next()
            await self._notify("playing", track)
            await finished.wait()
        finally:
            self._source.clear_music(audio)
            await asyncio.to_thread(audio.cleanup)
