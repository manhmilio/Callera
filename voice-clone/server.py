"""Tiến trình đổi giọng cho /live của bot Callera (chạy trên máy có GPU).

Chạy trong container riêng (service `voice-clone`, docker-compose.yml). Bot nối
vào qua WebSocket, xem services/voice_clone.py.

Giao thức (một kết nối = một buổi /live):
    bot -> đây   text    {"op": "start", "pitch": 1}
                 binary  <I gen> + PCM 16-bit 24 kHz mono
                 text    {"op": "flush"}               hết một lượt nói
                 text    {"op": "clear", "gen": n}     bỏ mọi audio có gen < n
    đây -> bot   text    {"op": "ready"}
                 binary  <I gen><I số byte đầu vào đã xử lý> + PCM 16-bit 48 kHz mono

Chỉ phục vụ MỘT buổi mỗi lúc: engine giữ trạng thái của câu đang nói, hai buổi
dùng chung là trộn giọng vào nhau. Buổi thứ hai bị từ chối, bot tự dùng giọng
Gemini thường.
"""
import argparse
import asyncio
import json
import logging
import logging.handlers
import os
import queue
import struct
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# Applio tìm model phụ theo đường dẫn tương đối.
os.chdir(ROOT / "applio")
sys.path.insert(0, str(ROOT / "applio"))

import numpy as np  # noqa: E402
import soxr  # noqa: E402
import torch  # noqa: E402
import websockets  # noqa: E402
from rvc.realtime.core import VoiceChanger  # noqa: E402

logger = logging.getLogger("voice-clone")

IN_RATE = 24000
OUT_RATE = 48000
BLOCK_MS = 300
BLOCK = OUT_RATE * BLOCK_MS // 1000
BLOCK_IN_BYTES = IN_RATE * BLOCK_MS // 1000 * 2
# Engine nối mép nên tiếng ra trễ hơn tiếng vào vài chục ms: cho phần đuôi dài
# thêm chừng này để không cụt chữ cuối.
TAIL = OUT_RATE // 10
# Model ngừng gửi giữa chừng (vd đi gọi hàm) thì sau chừng này phát nốt phần lẻ.
IDLE_FLUSH_SECONDS = 0.6

INDEX_RATE = 1.0
PROTECT = 0.33


class Converter:
    """Một engine RVC, xử lý từng lượt nói. Mọi hàm ở đây chạy trong thread phụ."""

    def __init__(self, model: str, index: str) -> None:
        self.vc = VoiceChanger(
            BLOCK, 0.05, 2.0, model, index, "fcpe", "contentvec", silent_threshold=-60
        )
        self.pitch = 0
        self.vc.warmup(f0_up_key=0, index_rate=INDEX_RATE, protect=PROTECT)
        self.reset()

    def _run(self, block: np.ndarray) -> np.ndarray:
        out, _, perf = self.vc.on_request(
            block, f0_up_key=self.pitch, index_rate=INDEX_RATE, protect=PROTECT
        )
        if perf[1] > BLOCK_MS:
            logger.warning("Đổi giọng chậm hơn thời gian thực: %.0f ms/%d ms", perf[1], BLOCK_MS)
        return out.copy()

    def reset(self) -> None:
        """Quên câu cũ. Block im lặng làm engine tự xoá bộ đệm ngữ cảnh của nó."""
        self._run(np.zeros(BLOCK, np.float32))
        self._resampler = soxr.ResampleStream(IN_RATE, OUT_RATE, 1, dtype="float32")
        self._buffer = np.zeros(0, np.float32)
        self._in_bytes = 0
        self._acked = 0
        self._emitted = 0

    @property
    def active(self) -> bool:
        return self._in_bytes > 0

    def feed(self, pcm: bytes) -> None:
        samples = np.frombuffer(pcm, "<i2").astype(np.float32) / 32768
        self._in_bytes += len(pcm)
        self._buffer = np.concatenate([self._buffer, self._resampler.resample_chunk(samples)])

    def next_block(self) -> tuple[int, bytes] | None:
        """(số byte đầu vào đã xử lý xong, PCM đầu ra), hoặc None nếu chưa đủ một block."""
        if len(self._buffer) < BLOCK:
            return None
        block, self._buffer = self._buffer[:BLOCK], self._buffer[BLOCK:]
        out = self._run(block)
        acked = min(BLOCK_IN_BYTES, self._in_bytes - self._acked)
        self._acked += acked
        self._emitted += len(out)
        return acked, _to_pcm(out)

    def finish(self) -> tuple[int, bytes]:
        """Phát nốt phần lẻ của lượt nói rồi về trạng thái ban đầu."""
        rest = np.concatenate(
            [self._buffer, self._resampler.resample_chunk(np.zeros(0, np.float32), last=True)]
        )
        parts = []
        for start in range(0, len(rest), BLOCK):
            block = rest[start : start + BLOCK]
            parts.append(self._run(np.pad(block, (0, BLOCK - len(block)))))
        parts.append(self._run(np.zeros(BLOCK, np.float32)))
        # Cắt phần im lặng do đệm cho tròn block, nếu không bot "nói" thêm nửa giây.
        total = self._in_bytes // 2 * OUT_RATE // IN_RATE + TAIL
        out = np.concatenate(parts)[: max(0, total - self._emitted)]
        acked = self._in_bytes - self._acked
        self.reset()
        return acked, _to_pcm(out)


def _to_pcm(audio: np.ndarray) -> bytes:
    return (np.clip(audio, -1, 1) * 32767).astype("<i2").tobytes()


class Server:
    def __init__(self, converter: Converter) -> None:
        self.converter = converter
        self.busy = False

    async def handle(self, ws) -> None:
        if self.busy:
            await ws.close(1013, "busy")
            return
        self.busy = True
        logger.info("Bot đã nối vào.")
        session = Session(ws, self.converter)
        try:
            await session.run()
        except websockets.ConnectionClosed:
            pass
        finally:
            await asyncio.to_thread(self.converter.reset)
            self.busy = False
            logger.info("Bot đã ngắt (đổi giọng %.0f giây audio).", session.seconds)


class Session:
    def __init__(self, ws, converter: Converter) -> None:
        self.ws = ws
        self.converter = converter
        self.queue: asyncio.Queue = asyncio.Queue()
        # Nâng NGAY khi nhận "clear", trước cả khi hàng chờ chạy tới đó.
        self.min_gen = 0
        self.gen = 0
        self.seconds = 0.0

    async def run(self) -> None:
        worker = asyncio.create_task(self._work())
        reader = asyncio.create_task(self._read())
        # Bên nào dừng trước (bot ngắt, hoặc engine lỗi) thì dừng cả hai.
        done, pending = await asyncio.wait({worker, reader}, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        for task in done:
            task.result()

    async def _read(self) -> None:
        async for message in self.ws:
            if isinstance(message, bytes):
                self.queue.put_nowait(("audio", struct.unpack_from("<I", message)[0], message[4:]))
                continue
            data = json.loads(message)
            if data["op"] == "clear":
                self.min_gen = int(data["gen"])
            self.queue.put_nowait((data["op"], data, None))

    async def _work(self) -> None:
        conv = self.converter
        while True:
            try:
                timeout = IDLE_FLUSH_SECONDS if conv.active else None
                op, data, pcm = await asyncio.wait_for(self.queue.get(), timeout)
            except asyncio.TimeoutError:
                op, data, pcm = "flush", None, None

            if op == "start":
                conv.pitch = max(-24, min(24, int(data.get("pitch", 0))))
                await self.ws.send(json.dumps({"op": "ready"}))
            elif op == "audio":
                if data < self.min_gen:
                    continue
                self.gen = data
                self.seconds += len(pcm) / 2 / IN_RATE
                await asyncio.to_thread(conv.feed, pcm)
                while self.gen >= self.min_gen:
                    result = await asyncio.to_thread(conv.next_block)
                    if result is None:
                        break
                    await self._send(*result)
            elif op == "flush" and conv.active and self.gen >= self.min_gen:
                await self._send(*await asyncio.to_thread(conv.finish))
            elif op in ("flush", "clear") and conv.active and self.gen < self.min_gen:
                await asyncio.to_thread(conv.reset)

    async def _send(self, acked: int, pcm: bytes) -> None:
        if self.gen >= self.min_gen:
            await self.ws.send(struct.pack("<II", self.gen, acked) + pcm)


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--model", default="/voicemodel/voicemodel.pth")
    parser.add_argument("--index", default="/voicemodel/voicemodel.index")
    args = parser.parse_args()

    for path in (args.model, args.index):
        if not Path(path).is_file():
            logger.error(
                "Không thấy %s. Model giọng không có trong git: chép thư mục "
                "voicemodel/ từ máy cũ sang rồi chạy lại.", Path(path).name,
            )
            time.sleep(60)  # compose tự chạy lại, đừng để nó quay vòng liên tục
            sys.exit(1)
    if not torch.cuda.is_available():
        # Không chết: có thể chỉ là driver. Nhưng CPU không kịp thời gian thực.
        logger.warning("Không thấy card NVIDIA, chạy bằng CPU sẽ không kịp.")

    started = time.monotonic()
    server = Server(Converter(args.model, args.index))
    # Nghe mọi địa chỉ được vì compose KHÔNG mở cổng này ra ngoài: chỉ container
    # của bot tới được, máy khác trong mạng không dùng được giọng này.
    async with websockets.serve(
        server.handle, "0.0.0.0", args.port, origins=[None], max_size=2**20
    ):
        logger.info(
            "SẴN SÀNG sau %.0f giây, cổng %d.", time.monotonic() - started, args.port
        )
        await asyncio.get_running_loop().create_future()


if __name__ == "__main__":
    # In log ở THREAD RIÊNG: nơi nhận log mà nghẽn thì chỉ mất log, không treo cả
    # tiến trình (đã gặp khi còn chạy trong cửa sổ console của Windows).
    console = logging.StreamHandler()
    console.setFormatter(logging.Formatter("%(asctime)s %(message)s", "%H:%M:%S"))
    log_queue: queue.SimpleQueue = queue.SimpleQueue()
    logging.basicConfig(level=logging.INFO, handlers=[logging.handlers.QueueHandler(log_queue)])
    logging.getLogger("websockets").setLevel(logging.WARNING)
    logging.handlers.QueueListener(log_queue, console).start()
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
