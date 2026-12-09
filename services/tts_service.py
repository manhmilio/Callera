"""GoogleTTSService — đọc text thành giọng nói bằng Google Cloud
Text-to-Speech, giọng Chirp 3: HD tiếng Việt.

Dùng cho cogs/ask.py: sau khi trả lời bằng text, nếu người hỏi đang ngồi
trong voice channel thì bot vào đọc câu trả lời ra.

Vì sao chọn đường này: tính năng chỉ GỬI audio, không nhận — tức nằm hoàn
toàn trong phần Discord hỗ trợ chính thức. (Chiều NGHE giọng member thì
Discord không document, và thực tế đang vỡ vì DAVE; xem docs/ nếu cần.)

Cài đặt: KHÔNG cần SDK google-cloud-texttospeech. Gọi thẳng REST endpoint
bằng `aiohttp` đã có sẵn, giống services/groq_qa_service.py.

Biến môi trường:
    GOOGLE_CONSOLE_TTS_API_KEY - key Google Cloud, phải bật Cloud
        Text-to-Speech API cho project. KHÁC GEMINI_API_KEY (key AI Studio),
        hai cái không dùng lẫn được.
    TTS_VOICE_NAME  - mặc định vi-VN-Chirp3-HD-Achernar (30 giọng vi-VN).
    TTS_SPEAKING_RATE - mặc định 1.0.

Đã kiểm chứng trực tiếp với API (quan trọng, vì doc hay đổi):
- `GET /v1/voices?languageCode=vi-VN` trả 40 giọng, trong đó 30 giọng
  `vi-VN-Chirp3-HD-*`.
- Chirp 3: HD KHÔNG nhận `pitch` — truyền vào là HTTP 400 "This voice does
  not support pitch parameters at this time.". Nên audioConfig ở dưới cố ý
  CHỈ gửi `speakingRate`.
"""

from __future__ import annotations

import base64
import logging

import aiohttp

logger = logging.getLogger(__name__)

TTS_API_URL = "https://texttospeech.googleapis.com/v1/text:synthesize"

# Google chặn cứng 5000 byte cho `input.text` mỗi request. Bản đọc đã được
# utils/tts_text.py cắt còn ~700 ký tự nên bình thường không tới ngưỡng này;
# cắt thêm ở đây là chốt an toàn, để một bug ở tầng trên không biến thành
# HTTP 400 khó hiểu giữa lúc đang chạy.
MAX_INPUT_BYTES = 4800

REQUEST_TIMEOUT_SECONDS = 20

# MP3 thay vì LINEAR16: nhẹ hơn nhiều khi tải về, và ffmpeg (đã có trong
# Dockerfile cho cogs/study_reminder.py) decode thoải mái.
AUDIO_ENCODING = "MP3"


class TTSServiceError(Exception):
    """Gọi TTS thất bại: chưa cấu hình key, sai key, hết quota, lỗi mạng,
    hoặc response không đúng định dạng.

    Người gọi (cogs/ask.py) bắt lỗi này và bỏ qua phần đọc voice — câu trả
    lời text đã gửi xong rồi, không được để TTS chết kéo theo cả tính năng
    hỏi đáp.
    """


class GoogleTTSService:
    """Synthesize text -> bytes MP3 qua Google Cloud Text-to-Speech."""

    name = "Google Cloud TTS (Chirp 3: HD)"

    def __init__(
        self,
        api_key: str | None,
        voice_name: str = "vi-VN-Chirp3-HD-Achernar",
        language_code: str = "vi-VN",
        speaking_rate: float = 1.0,
    ):
        self.api_key = api_key
        self.voice_name = voice_name
        self.language_code = language_code
        self.speaking_rate = speaking_rate

    def is_configured(self) -> bool:
        return bool(self.api_key)

    @staticmethod
    def _clamp_bytes(text: str, max_bytes: int = MAX_INPUT_BYTES) -> str:
        """Cắt text về <= max_bytes khi encode UTF-8.

        Cắt theo BYTE chứ không theo ký tự: tiếng Việt có dấu tốn 2-3 byte
        mỗi ký tự, nên đếm ký tự sẽ ước lượng sai hẳn so với giới hạn của
        Google. `errors="ignore"` ở bước decode để không trả về ký tự rách
        nếu điểm cắt rơi vào giữa một code point.
        """
        encoded = text.encode("utf-8")
        if len(encoded) <= max_bytes:
            return text
        return encoded[:max_bytes].decode("utf-8", errors="ignore")

    async def synthesize(self, text: str) -> bytes:
        """Trả về bytes MP3 của `text`. Ném TTSServiceError nếu thất bại."""
        if not self.is_configured():
            raise TTSServiceError(
                "Chưa cấu hình GOOGLE_CONSOLE_TTS_API_KEY trong .env."
            )

        spoken = self._clamp_bytes(text.strip())
        if not spoken:
            raise TTSServiceError("Không có nội dung nào để đọc.")

        payload = {
            "input": {"text": spoken},
            "voice": {
                "languageCode": self.language_code,
                "name": self.voice_name,
            },
            # Cố ý KHÔNG gửi `pitch`: Chirp 3: HD trả 400 nếu có nó.
            "audioConfig": {
                "audioEncoding": AUDIO_ENCODING,
                "speakingRate": self.speaking_rate,
            },
        }

        timeout = aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS)
        try:
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.post(
                    TTS_API_URL,
                    params={"key": self.api_key},
                    json=payload,
                ) as response:
                    body = await response.json(content_type=None)

                    if response.status != 200:
                        # Lấy message của Google ra thay vì chỉ in status —
                        # 400 do pitch, 403 do chưa bật API, 429 do quota là
                        # ba chuyện phải xử lý khác nhau hẳn.
                        detail = (body or {}).get("error", {}).get(
                            "message", "không rõ nguyên nhân"
                        )
                        raise TTSServiceError(
                            f"Google TTS trả HTTP {response.status}: {detail}"
                        )

                    audio = (body or {}).get("audioContent")
                    if not audio:
                        raise TTSServiceError(
                            "Response của Google TTS không có audioContent."
                        )
                    return base64.b64decode(audio)

        except TTSServiceError:
            raise
        except aiohttp.ClientError as exc:
            raise TTSServiceError(f"Lỗi mạng khi gọi Google TTS: {exc}") from exc
        except Exception as exc:
            raise TTSServiceError(f"Lỗi không lường trước khi gọi Google TTS: {exc}") from exc
