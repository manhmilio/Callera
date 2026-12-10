"""Tầng audio nối Discord <-> Gemini Live API. Thuần xử lý byte, không gọi mạng.

==============================================================================
HAI THẾ GIỚI, BA ĐỊNH DẠNG — ĐÂY LÀ LÝ DO FILE NÀY TỒN TẠI
==============================================================================

| Chỗ | Định dạng | Ghi chú |
|---|---|---|
| Discord nhận (voice_recv) | PCM 16-bit LE, **48 kHz, stereo** | 3840 byte / frame 20ms |
| Live API nhận             | PCM 16-bit LE, **16 kHz, mono**  |  640 byte / frame 20ms |
| Live API trả              | PCM 16-bit LE, **24 kHz, mono**  | cố định, không đổi được |
| Discord phát (AudioSource)| PCM 16-bit LE, **48 kHz, stereo** | PHẢI đúng 3840 byte/read() |

Live API có tự resample nếu khai đúng `rate=` trong mime type, nhưng nó luôn
hiểu đầu vào là MONO — gửi stereo 48k vào là nó đọc xen kênh L/R thành một
dòng mẫu, ra giọng méo và nhanh gấp đôi. Nên vẫn phải tự trộn stereo -> mono.

==============================================================================
HAI CẠM BẪY ĐÃ BIẾT
==============================================================================

1. **`audioop.ratecv` có STATE và phải giữ nguyên giữa các chunk.** Reset mỗi
   lần gọi sẽ sinh tiếng "click" ở từng mối nối 20ms. Mỗi hướng một state
   riêng -> nên nó là thuộc tính của `Resampler`, không phải biến cục bộ.

2. **`AudioSource.read()` trả `b''` = discord.py coi là HẾT BÀI** và gọi
   `after()`, tức buổi trò chuyện tự chết ngay lúc người dùng im lặng. Với
   stream thời gian thực thì phải trả IM LẶNG, không bao giờ trả rỗng. Xem
   `LivePCMSource.read()`.

`audioop` là stdlib, không thêm phụ thuộc, và nhanh (C). Nó bị xoá khỏi stdlib
từ **Python 3.13** (PEP 594) — `Dockerfile` đang pin `python:3.12-slim` nên
hiện tại an toàn; khi nâng Python thì `pip install audioop-lts`.
"""

from __future__ import annotations

import audioop
import logging
import threading

import discord

logger = logging.getLogger(__name__)

FRAME_MS = 20

DISCORD_RATE = 48000
DISCORD_CHANNELS = 2
SAMPLE_WIDTH = 2  # 16-bit

LIVE_IN_RATE = 16000
LIVE_OUT_RATE = 24000

# 48000 * 2 byte * 2 kênh * 0.02s = 3840. discord.py đòi ĐÚNG con số này mỗi
# lần read(); thiếu byte là nghe ra tiếng tạch tạch.
DISCORD_FRAME_BYTES = DISCORD_RATE * SAMPLE_WIDTH * DISCORD_CHANNELS * FRAME_MS // 1000
LIVE_IN_FRAME_BYTES = LIVE_IN_RATE * SAMPLE_WIDTH * FRAME_MS // 1000  # 640

SILENT_DISCORD_FRAME = b"\x00" * DISCORD_FRAME_BYTES
SILENT_LIVE_FRAME = b"\x00" * LIVE_IN_FRAME_BYTES

# Biên độ đỉnh (0..32767) để coi một frame là "có người nói". 500 ~ -36 dBFS:
# đủ thấp để không bỏ sót tiếng nói nhỏ, đủ cao để nhiễu nền không bị tính là
# có tiếng (quan trọng, vì nó là căn cứ của bộ đếm idle -> tự rời kênh).
VOICE_PEAK_THRESHOLD = 500


class Resampler:
    """Đổi qua lại giữa định dạng Discord và Live API, giữ state của ratecv.

    KHÔNG dùng chung một instance cho hai buổi khác nhau: state mang theo
    ngữ cảnh mẫu cuối, trộn lẫn sẽ ra tiếng click ở đầu buổi sau.
    """

    def __init__(self) -> None:
        self._up_state = None  # Discord 48k -> Live 16k
        self._down_state = None  # Live 24k -> Discord 48k

    def discord_to_live(self, pcm48_stereo: bytes) -> bytes:
        """48 kHz stereo -> 16 kHz mono (định dạng Live API cần)."""
        if not pcm48_stereo:
            return b""
        mono = audioop.tomono(pcm48_stereo, SAMPLE_WIDTH, 0.5, 0.5)
        converted, self._up_state = audioop.ratecv(
            mono, SAMPLE_WIDTH, 1, DISCORD_RATE, LIVE_IN_RATE, self._up_state
        )
        return converted

    def live_to_discord(self, pcm24_mono: bytes) -> bytes:
        """24 kHz mono -> 48 kHz stereo (định dạng Discord phát)."""
        if not pcm24_mono:
            return b""
        converted, self._down_state = audioop.ratecv(
            pcm24_mono, SAMPLE_WIDTH, 1, LIVE_OUT_RATE, DISCORD_RATE, self._down_state
        )
        return audioop.tostereo(converted, SAMPLE_WIDTH, 1.0, 1.0)


def has_voice(pcm: bytes) -> bool:
    """Frame này có tiếng nói không (biên độ vượt ngưỡng)?"""
    if not pcm:
        return False
    return audioop.max(pcm, SAMPLE_WIDTH) >= VOICE_PEAK_THRESHOLD


class SpeakerMixer:
    """Trộn audio của NHIỀU người nói thành một dòng duy nhất cho Live API.

    Vì sao cần trộn: `voice_recv` gọi callback **theo từng user**, còn Live API
    chỉ có một đường audio vào. Ba cách xử lý (xem
    docs/voice-live-chat-plan.md 4.2) thì trộn là cách duy nhất vừa giữ được
    cảm giác "bot ngồi trong nhóm" vừa không nhân số tiền lên N lần.

    An toàn theo thread: `add()` bị gọi từ **thread đọc packet** của
    voice_recv, còn `pop_frame()` chạy ở event loop asyncio.
    """

    # Bộ đệm mỗi người tối đa 1 giây. Người nào bị nghẽn mạng rồi dồn một
    # cục 5 giây thì audio đó đã quá hạn để trả lời, giữ lại chỉ làm bot nói
    # chậm hơn thực tế mãi mãi.
    MAX_BUFFER_BYTES = DISCORD_FRAME_BYTES * 50

    def __init__(self) -> None:
        self._buffers: dict[int, bytearray] = {}
        self._lock = threading.Lock()
        self.dropped_bytes = 0

    def add(self, user_id: int, pcm48_stereo: bytes) -> None:
        if not pcm48_stereo:
            return
        with self._lock:
            buffer = self._buffers.get(user_id)
            if buffer is None:
                buffer = self._buffers[user_id] = bytearray()
            buffer.extend(pcm48_stereo)
            excess = len(buffer) - self.MAX_BUFFER_BYTES
            if excess > 0:
                del buffer[:excess]
                self.dropped_bytes += excess

    def pop_frame(self) -> tuple[bytes, bool]:
        """Lấy 1 frame 20ms đã trộn. Trả (pcm48_stereo, có_tiếng_không).

        Luôn trả đủ `DISCORD_FRAME_BYTES`: không ai nói thì trả im lặng, vì
        dòng audio gửi lên Live API phải liên tục để VAD của nó nhận đúng
        điểm kết thúc câu.
        """
        with self._lock:
            frames = []
            for user_id, buffer in list(self._buffers.items()):
                if len(buffer) >= DISCORD_FRAME_BYTES:
                    frames.append(bytes(buffer[:DISCORD_FRAME_BYTES]))
                    del buffer[:DISCORD_FRAME_BYTES]
                elif not buffer:
                    # Người này im đã lâu -> bỏ hẳn khỏi dict, khỏi giữ rác.
                    self._buffers.pop(user_id, None)

        if not frames:
            return SILENT_DISCORD_FRAME, False

        mixed = frames[0]
        for frame in frames[1:]:
            # audioop.add tự chặn biên (clamp) khi tràn int16, nên không bị
            # hiện tượng mẫu lộn dấu (nghe ra tiếng rè chói) khi nhiều người
            # nói to cùng lúc.
            mixed = audioop.add(mixed, frame, SAMPLE_WIDTH)
        return mixed, has_voice(mixed)

    def clear(self) -> None:
        with self._lock:
            self._buffers.clear()


class LivePCMSource(discord.AudioSource):
    """AudioSource đọc từ một bộ đệm được ghi dần theo thời gian thực.

    Khác hẳn `FFmpegPCMAudio` mà bot đang dùng ở `services/voice_player.py`:
    cái đó giả định "có đủ audio rồi mới phát", còn Live API trả audio nhỏ
    giọt. Nên `vc.play(source)` được gọi **một lần duy nhất** cho cả buổi, và
    source này sống suốt buổi đó.

    An toàn theo thread: `read()` bị discord.py gọi từ **thread phát audio**
    (mỗi 20ms), còn `feed()` / `clear()` gọi từ event loop.
    """

    def __init__(self) -> None:
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._closed = False
        self.frames_played = 0
        self.frames_starved = 0

    def is_opus(self) -> bool:
        return False

    def feed(self, pcm48_stereo: bytes) -> None:
        if not pcm48_stereo:
            return
        with self._lock:
            if not self._closed:
                self._buffer.extend(pcm48_stereo)

    def clear(self) -> None:
        """Bỏ hết audio chưa phát.

        Gọi khi người dùng NGẮT LỜI bot (`server_content.interrupted`). Không
        xoá thì bot nói tiếp đoạn cũ sau khi đã bị chen vào — nghe rất giống
        bot bị lag và không nghe lời.
        """
        with self._lock:
            self._buffer.clear()

    @property
    def pending_bytes(self) -> int:
        with self._lock:
            return len(self._buffer)

    @property
    def is_speaking(self) -> bool:
        """Bot có đang còn audio để nói không (dùng cho /live status)."""
        return self.pending_bytes > 0

    def read(self) -> bytes:
        with self._lock:
            if self._closed:
                # CHỈ ở đây mới được trả b'': đó là tín hiệu kết thúc, và lúc
                # này mình CỐ Ý kết thúc.
                return b""
            if len(self._buffer) >= DISCORD_FRAME_BYTES:
                frame = bytes(self._buffer[:DISCORD_FRAME_BYTES])
                del self._buffer[:DISCORD_FRAME_BYTES]
                self.frames_played += 1
                return frame

            # Còn lẻ chút ít: phát nốt rồi đệm im lặng cho đủ frame, thay vì
            # giữ lại chờ đủ (giữ lại là tự thêm độ trễ vào mỗi câu nói).
            if self._buffer:
                frame = bytes(self._buffer).ljust(DISCORD_FRAME_BYTES, b"\x00")
                self._buffer.clear()
                self.frames_played += 1
                return frame

        self.frames_starved += 1
        return SILENT_DISCORD_FRAME

    def close(self) -> None:
        """Kết thúc hẳn: read() sau đó trả b'' -> discord.py gọi after()."""
        with self._lock:
            self._closed = True
            self._buffer.clear()

    def cleanup(self) -> None:
        self.close()
