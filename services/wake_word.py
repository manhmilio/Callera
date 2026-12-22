"""Nhận ra tên "Callera" trong tiếng nói, NGAY TRÊN MÁY chạy bot.

Vì sao có file này: Live API tính token theo giây audio, kể cả lúc im lặng.
Nên `/live` chỉ mở Live API khi có người gọi tên bot. Việc "nghe xem có ai gọi
không" phải chạy tại chỗ: gửi lên một STT đám mây thì vẫn là gửi mọi câu nói
trong kênh ra ngoài, đúng thứ đang muốn tránh.

Cách làm: model STT tiếng Việt nhỏ (Zipformer 30M int8, chạy bằng sherpa-onnx)
chép lời vài giây gần nhất thành chữ, rồi so chữ đó với cách đọc của tên bot.

ĐO ĐƯỢC 2026-12-22 (giọng tổng hợp, 4 giọng x 16 câu tiếng Việt):
- Giải mã nhanh gấp ~25 lần thời gian thực trên 1 nhân CPU, RAM ~180 MB.
- "Callera" ra nhiều kiểu chữ: calera, ca le ra, cà lê ra, kaleza, ekliza...
  nên `WAKE_PATTERN` phải bắt rộng. Bắt nhầm thì không sao: Live model nghe
  lại cả câu và tự bỏ qua (IGNORE_TOOL trong cogs/live_chat.py).
- Người bản xứ đọc "Callera" trong câu TIẾNG ANH thì model này nhận kém.

Model KHÔNG nằm trong repo, Dockerfile tải về lúc build. License của nó là
CC-BY-NC-ND 4.0 (chỉ dùng PHI THƯƠNG MẠI):
https://huggingface.co/hynt/Zipformer-30M-RNNT-6000h
Bản Apache-2.0 (sherpa-onnx-zipformer-vi-int8-2025-04-20) đã thử: hay nghe
"Callera" thành "canada".
"""

from __future__ import annotations

import logging
import re
import tempfile
import threading
import unicodedata
from pathlib import Path

from services.live_audio import LIVE_IN_FRAME_BYTES, LIVE_IN_RATE, SAMPLE_WIDTH

logger = logging.getLogger(__name__)

MODEL_FILES = {
    "encoder": "encoder.int8.onnx",
    "decoder": "decoder.onnx",
    "joiner": "joiner.int8.onnx",
    "tokens": "tokens.txt",
}
BPE_MODEL_FILE = "bpe.model"

# Thiên vị bộ giải mã về phía tên bot. Đã thử 1.5 / 3 / 5: 3 bắt được nhiều
# nhất, 5 thì bắt đầu nuốt mất chữ xung quanh.
HOTWORDS = ("CA LE RA", "CALERA", "CA LÊ RA")
HOTWORDS_SCORE = 3.0

# So trên chữ thường đã bỏ dấu.
#   1. calera, callera, ca le ra, ca li da, kaleza, "eka le gia" (chữ "ê" dính vào)
#   2. ekliza: "ê Callera" đọc nhanh
#   3. cale / calea: nuốt mất âm cuối. Phải viết LIỀN, "cà lê" thì không tính.
# Cố ý không nhận "co"/"ke" đứng riêng: "có lẽ ra", "kể lể ra" là lời nói thường.
WAKE_PATTERN = re.compile(
    r"(?:\b|(?<=\be))[ckqg]h?a\s?ll?[eiy]\s?(?:r|z|d|gi|j)[ae]\b"
    r"|\bkel[ei][rzdj]a\b"
    r"|\bekli[rz]a\b"
    r"|\b[ck]all?ea?\b"
)

_BYTES_PER_SECOND = LIVE_IN_RATE * SAMPLE_WIDTH


class WakeWordError(Exception):
    """Không nạp được bộ nhận tên: thiếu thư viện hoặc thiếu file model."""


def normalize(text: str) -> str:
    """Chữ thường, bỏ dấu tiếng Việt."""
    decomposed = unicodedata.normalize("NFD", text.lower().replace("đ", "d"))
    return "".join(char for char in decomposed if not unicodedata.combining(char))


def contains_wake_word(text: str) -> bool:
    return WAKE_PATTERN.search(normalize(text)) is not None


class WakeWordDetector:
    """Một instance dùng chung cho mọi buổi. Mọi hàm ở đây CHẶN: gọi qua to_thread."""

    def __init__(self, model_dir: str) -> None:
        self._dir = Path(model_dir)
        self._recognizer = None
        self._lock = threading.Lock()

    def load(self) -> None:
        """Nạp model (~1 giây, chỉ lần đầu). Ném WakeWordError nếu không được."""
        with self._lock:
            if self._recognizer is None:
                self._recognizer = self._create()

    def _create(self):
        try:
            import sentencepiece
            import sherpa_onnx
        except ImportError as exc:
            raise WakeWordError(f"thiếu thư viện {exc.name}") from exc

        missing = [
            name
            for name in (*MODEL_FILES.values(), BPE_MODEL_FILE)
            if not (self._dir / name).is_file()
        ]
        if missing:
            raise WakeWordError(f"thiếu {', '.join(missing)} trong {self._dir}")

        # sherpa-onnx đọc hotword từ file, và cần bảng điểm BPE để tách hotword
        # đúng như lúc train. Nó đọc xong ngay lúc khởi tạo nên xoá được luôn.
        with tempfile.TemporaryDirectory(prefix="callera-wake-") as tmp:
            bpe = sentencepiece.SentencePieceProcessor(
                model_file=str(self._dir / BPE_MODEL_FILE)
            )
            vocab = Path(tmp, "bpe.vocab")
            vocab.write_text(
                "".join(
                    f"{bpe.id_to_piece(i)}\t{bpe.get_score(i)}\n"
                    for i in range(bpe.get_piece_size())
                ),
                encoding="utf-8",
            )
            hotwords = Path(tmp, "hotwords.txt")
            hotwords.write_text("\n".join(HOTWORDS) + "\n", encoding="utf-8")
            try:
                recognizer = sherpa_onnx.OfflineRecognizer.from_transducer(
                    **{key: str(self._dir / name) for key, name in MODEL_FILES.items()},
                    num_threads=1,
                    decoding_method="modified_beam_search",
                    hotwords_file=str(hotwords),
                    hotwords_score=HOTWORDS_SCORE,
                    modeling_unit="bpe",
                    bpe_vocab=str(vocab),
                )
            except Exception as exc:
                raise WakeWordError(f"không nạp được model: {exc}") from exc
        logger.info("[live] Đã nạp model nhận tên từ %s.", self._dir)
        return recognizer

    def transcribe(self, pcm_16k_mono: bytes) -> str:
        import numpy

        self.load()
        samples = numpy.frombuffer(pcm_16k_mono, dtype=numpy.int16)
        # Đệm 0.3s im lặng: không có thì chữ cuối hay bị nuốt.
        samples = numpy.pad(samples.astype(numpy.float32) / 32768, (0, LIVE_IN_RATE * 3 // 10))
        with self._lock:
            stream = self._recognizer.create_stream()
            stream.accept_waveform(LIVE_IN_RATE, samples)
            self._recognizer.decode_stream(stream)
            return stream.result.text.strip().lower()


class SpeechBuffer:
    """Giữ vài giây tiếng nói gần nhất trong RAM, và báo khi nào nên dò tên.

    Nhận từng frame 20ms (16 kHz mono). Im lặng dài thì ngừng ghi, câu mới bắt
    đầu thì bỏ câu cũ.
    """

    # Phần gửi cho Live API khi được gọi: cả câu đang nói, kể cả đoạn TRƯỚC tên.
    MAX_SECONDS = 8.0
    # Phần đem dò tên. Ngắn hơn cho nhẹ CPU, vẫn dư để gối lên lần dò trước.
    CHECK_WINDOW_SECONDS = 3.0
    CHECK_EVERY_SECONDS = 0.8
    # Im chừng này là hết câu: dò luôn, khỏi chờ đủ CHECK_EVERY_SECONDS.
    END_SILENCE_SECONDS = 0.4
    # Im chừng này rồi nói lại thì tính là câu MỚI.
    NEW_SPEECH_SILENCE_SECONDS = 1.5
    # Giữ lại chút tiếng trước câu mới, để không cụt âm đầu.
    LEAD_IN_SECONDS = 0.3

    def __init__(self) -> None:
        self._pcm = bytearray()
        self._silence = 0.0
        # Số giây đã ghi kể từ lần dò trước, và trong đó có tiếng nói không.
        self._unchecked = 0.0
        self._unchecked_voice = False

    def add(self, frame: bytes, voiced: bool) -> None:
        seconds = len(frame) / _BYTES_PER_SECOND
        if voiced:
            if self._silence >= self.NEW_SPEECH_SILENCE_SECONDS:
                self._keep_last(self.LEAD_IN_SECONDS)
            self._silence = 0.0
            self._unchecked_voice = True
        else:
            self._silence += seconds
        self._pcm.extend(frame)
        self._unchecked += seconds
        self._keep_last(self.MAX_SECONDS)

    @property
    def due(self) -> bool:
        """Có tiếng nói chưa dò, và đã tới lúc dò."""
        return self._unchecked_voice and (
            self._unchecked >= self.CHECK_EVERY_SECONDS
            or self._silence >= self.END_SILENCE_SECONDS
        )

    def take_check_window(self) -> bytes:
        self._unchecked = 0.0
        self._unchecked_voice = False
        return bytes(self._pcm[-self._to_bytes(self.CHECK_WINDOW_SECONDS) :])

    def take_all(self) -> bytes:
        """Lấy hết ra và bắt đầu lại từ đầu."""
        pcm = bytes(self._pcm)
        self.clear()
        return pcm

    def clear(self) -> None:
        self._pcm.clear()
        self._silence = 0.0
        self._unchecked = 0.0
        self._unchecked_voice = False

    def _keep_last(self, seconds: float) -> None:
        excess = len(self._pcm) - self._to_bytes(seconds)
        if excess > 0:
            del self._pcm[:excess]

    @staticmethod
    def _to_bytes(seconds: float) -> int:
        # Tròn theo frame, để không bao giờ cắt giữa một mẫu 16-bit.
        return round(seconds * 1000 / 20) * LIVE_IN_FRAME_BYTES
