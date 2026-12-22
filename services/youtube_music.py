"""Tìm và tải nhạc từ YouTube bằng yt-dlp. Không import discord.

==============================================================================
ĐO THẬT TRONG CONTAINER (2026-12-22) — lý do code có hình dạng này
==============================================================================

| Cách lấy audio | Kết quả |
|---|---|
| Lấy link rồi cho ffmpeg mở thẳng | 403 ở 4/4 MV, kể cả khi có Deno |
| yt-dlp tự tải, KHÔNG có Deno | 2/4 bài, còn lại 403 |
| yt-dlp tự tải, CÓ Deno | 4/4 bài, ~9 giây/bài |

Nên: BẮT BUỘC có Deno (gói `deno` trong requirements.txt), và phải để yt-dlp
tải hẳn file về chứ không stream. Vì tải mất ~9 giây, việc TÌM được tách
riêng (`search()`, ~1.5 giây, chỉ lấy metadata) để bot báo tên bài ngay.

YouTube đổi cơ chế liên tục. Tự nhiên mọi bài đều 403 thì việc đầu tiên cần
làm là nâng yt-dlp: `docker compose build --no-cache && docker compose up -d`
(không có `--no-cache` thì Docker dùng lại bản cũ trong cache).

yt-dlp chạy bằng TIẾN TRÌNH RIÊNG, không phải import vào bot: nó tốn CPU đủ
để tranh GIL với thread phát audio 20ms/frame (nghe ra tiếng giật), và tiến
trình thì kill được ngay khi người ta đổi ý, thread thì không.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import re
import shutil
import signal
import sys
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger(__name__)

SEARCH_RESULTS = 8
SEARCH_TIMEOUT_SECONDS = 20.0
DOWNLOAD_TIMEOUT_SECONDS = 90.0
# 403 của YouTube đôi khi chỉ thoáng qua, thử lại một lần là được.
DOWNLOAD_ATTEMPTS = 2
MAX_FILE_SIZE = "100M"
MAX_QUERY_CHARS = 150

_VIDEO_ID = re.compile(r"[\w-]{11}")


class MusicError(Exception):
    """Không tìm/tải được nhạc. Nội dung viết bằng tiếng Anh vì gửi cho model."""


@dataclass(slots=True, eq=False)
class Track:
    video_id: str
    title: str
    duration: int  # giây
    channel: str = ""

    @property
    def url(self) -> str:
        return f"https://www.youtube.com/watch?v={self.video_id}"

    @property
    def length(self) -> str:
        minutes, seconds = divmod(self.duration, 60)
        return f"{minutes}:{seconds:02d}"


def missing_requirements() -> list[str]:
    """Những thứ còn thiếu để phát nhạc được (rỗng = đủ)."""
    missing = [name for name in ("ffmpeg", "deno") if shutil.which(name) is None]
    if importlib.util.find_spec("yt_dlp") is None:
        missing.append("yt-dlp")
    return missing


def _kill(process: asyncio.subprocess.Process) -> None:
    """Giết cả nhóm tiến trình: yt-dlp tự đẻ thêm Deno."""
    if process.returncode is not None:
        return
    with contextlib.suppress(ProcessLookupError):
        if hasattr(os, "killpg"):
            os.killpg(process.pid, signal.SIGKILL)
        else:
            process.kill()


async def _run_ytdlp(*args: str, timeout: float) -> str:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "yt_dlp", "--ignore-config", "--no-warnings", *args,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
    except asyncio.TimeoutError as exc:
        raise MusicError("YouTube took too long to respond.") from exc
    finally:
        # Cả đường hết giờ lẫn đường bị cancel (bỏ bài, /live leave).
        if process.returncode is None:
            _kill(process)
            await process.wait()

    if process.returncode != 0:
        detail = stderr.decode("utf-8", "replace").strip()
        logger.warning("[music] yt-dlp lỗi (mã %s): %s", process.returncode, detail[-500:])
        raise MusicError("YouTube refused the request.")
    return stdout.decode("utf-8", "replace")


def pick_track(lines: list[str], max_seconds: float) -> Track:
    """Chọn kết quả đầu tiên phát được. Bỏ livestream và bản quá dài."""
    found_any = False
    for line in lines:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        video_id = str(item.get("id") or "")
        # Kết quả tìm có thể lẫn cả kênh/playlist (id dài hơn).
        if not _VIDEO_ID.fullmatch(video_id):
            continue
        found_any = True
        if item.get("live_status") in ("is_live", "is_upcoming"):
            continue
        duration = item.get("duration")
        if not duration or duration > max_seconds:
            continue
        return Track(
            video_id=video_id,
            title=str(item.get("title") or video_id),
            duration=int(duration),
            channel=str(item.get("channel") or "").strip(),
        )

    if found_any:
        # Hay gặp khi tìm chung chung ("nhạc chill"): toàn tuyển tập vài tiếng.
        # Nói rõ để model tự gọi lại với một bài cụ thể.
        raise MusicError(
            f"Only livestreams or mixes longer than {max_seconds / 60:.0f} minutes "
            "were found. Pick one specific song that fits and call play_music again."
        )
    raise MusicError("No matching song was found.")


async def search(query: str, max_seconds: float) -> Track:
    """Tìm một bài. Chỉ lấy metadata nên nhanh (~1.5s)."""
    cleaned = " ".join(query.split())[:MAX_QUERY_CHARS]
    if not cleaned:
        raise MusicError("The query is empty.")
    # Tiền tố `ytsearch` + `--`: dù model đưa vào link hay thứ trông như tham
    # số dòng lệnh thì vẫn chỉ là chữ để tìm trên YouTube.
    output = await _run_ytdlp(
        "--flat-playlist",
        "--print", "%(.{id,title,duration,channel,live_status})j",
        "--", f"ytsearch{SEARCH_RESULTS}:{cleaned}",
        timeout=SEARCH_TIMEOUT_SECONDS,
    )
    return pick_track(output.splitlines(), max_seconds)


async def download(track: Track, target: Path) -> Path:
    """Tải audio của `track`. `target` là đường dẫn CHƯA có đuôi file."""
    for attempt in range(1, DOWNLOAD_ATTEMPTS + 1):
        try:
            output = await _run_ytdlp(
                "-f", "bestaudio[acodec=opus]/bestaudio/best",
                "--no-playlist",
                "--max-filesize", MAX_FILE_SIZE,
                "-o", f"{target}.%(ext)s",
                "--print", "after_move:filepath",
                "--", track.url,
                timeout=DOWNLOAD_TIMEOUT_SECONDS,
            )
        except MusicError:
            if attempt == DOWNLOAD_ATTEMPTS:
                raise
            logger.info("[music] Tải %s hỏng, thử lại.", track.video_id)
            continue

        lines = output.strip().splitlines()
        if lines and Path(lines[-1]).is_file():
            return Path(lines[-1])
        break  # yt-dlp bỏ qua file (vd vượt MAX_FILE_SIZE): thử lại vô ích
    raise MusicError("The song could not be downloaded.")
