"""Đọc toàn bộ biến môi trường (.env) ở một chỗ duy nhất.

Mọi module khác import từ đây thay vì tự gọi os.getenv() rải rác, để sau này
đổi tên biến hoặc thêm nguồn mới chỉ cần sửa 1 file.
"""

import os

from dotenv import load_dotenv

load_dotenv()

DISCORD_TOKEN = os.getenv("DISCORD_TOKEN")
UNSPLASH_ACCESS_KEY = os.getenv("UNSPLASH_ACCESS_KEY")
PEXELS_API_KEY = os.getenv("PEXELS_API_KEY")
PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY")

# Dùng cho cogs/ask.py (tính năng hỏi đáp qua tag bot) — services/qa_service.py.
# Lấy key miễn phí tại https://aistudio.google.com/apikey. Nếu để trống,
# QAAggregator sẽ tự bỏ qua nguồn này (xem GROQ_API_KEY bên dưới để biết
# nguồn dự phòng).
GEMINI_API_KEY = os.getenv("GEMINI_API_KEY")

# Key AI Studio DỰ PHÒNG — GEMINI_FALLBACK_1..4 trong .env, dùng lần lượt
# theo đúng số thứ tự. Lý do có: free tier AI Studio rất hẹp (~10 RPM /
# 250 RPD mỗi key) nên key chính nghẽn là cả tính năng hỏi đáp đứng, dù
# Google cho tạo nhiều key miễn phí. Không cần điền đủ 4 — để trống cái nào
# thì cái đó bị bỏ qua, điền thêm sau chỉ cần sửa .env, không sửa code.
#
# Dùng ở HAI chỗ (xem GEMINI_API_KEYS / GEMINI_LIVE_API_KEYS bên dưới):
#   - hỏi đáp: mỗi key thành 1 GeminiQAService trong QAAggregator, hết quota
#     key này thì tự nhảy key sau, chỉ khi hết cả Gemini mới sang Groq.
#   - /live: GeminiLiveService đổi key khi nối lại nếu key đang dùng lỗi.
GEMINI_FALLBACK_KEYS = [
    key.strip()
    for key in (os.getenv(f"GEMINI_FALLBACK_{i}") for i in range(1, 5))
    if key and key.strip()
]


def _ordered_unique(*keys: str | None) -> list[str]:
    """Bỏ key rỗng và key trùng, GIỮ NGUYÊN thứ tự ưu tiên truyền vào.

    Trùng là chuyện hay xảy ra khi copy .env (vd GEMINI_LIVE_API_KEY để
    trống nên tự lấy GEMINI_API_KEY, hoặc dán cùng một key vào 2 biến) —
    nếu không lọc thì aggregator sẽ thử lại đúng key vừa hết quota.
    """
    seen: set[str] = set()
    result: list[str] = []
    for key in keys:
        cleaned = (key or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            result.append(cleaned)
    return result


# Toàn bộ key AI Studio dùng cho HỎI ĐÁP, theo thứ tự thử: key chính trước,
# rồi GEMINI_FALLBACK_1..4. bot.py dựng 1 GeminiQAService cho mỗi key.
GEMINI_API_KEYS = _ordered_unique(GEMINI_API_KEY, *GEMINI_FALLBACK_KEYS)

# Model hỏi đáp, dùng cho MỌI key ở trên.
#
# ĐO ĐƯỢC 2026-12-11, đừng đổi về 2.5 nữa: key AI Studio mới tạo gọi
# `gemini-2.5-flash` bị 404 "This model is no longer available to new users.
# Please update your code to use models/gemini-3.5-flash-lite". Key cũ thì vẫn
# gọi được 2.5 — nên nếu để model cũ, các key dự phòng mới tạo sẽ CHẾT NGAY
# chứ không đỡ được gì cho key chính. `gemini-3.5-flash` thì cả key cũ lẫn key
# mới đều gọi được, nên lấy làm mặc định chung.
# Hạn mức hẹp quá thì đổi sang `gemini-3.5-flash-lite` (rẻ/rộng hơn, chất
# lượng thấp hơn một chút).
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.5-flash")

# Dùng cho services/groq_qa_service.py — nguồn hỏi đáp DỰ PHÒNG, tự động
# được QAAggregator gọi tới khi GEMINI_API_KEY bị rate limit/lỗi (free tier
# Gemini chỉ ~10 requests/phút, 250 requests/ngày, rất dễ nghẽn khi nhiều
# người cùng hỏi). Lấy key miễn phí, không cần thẻ tín dụng, tại
# https://console.groq.com/keys. Nếu để trống, tính năng hỏi đáp vẫn chạy
# bình thường bằng mình Gemini (không bắt buộc phải có cả 2 key).
GROQ_API_KEY = os.getenv("GROQ_API_KEY")

# Dùng cho HAI tính năng (cùng 1 key):
#   1. services/vyce_image_service.py — nguồn DUY NHẤT của lệnh /gen_img
#      (tạo ảnh bằng AI, model grok-imagine-2). Không có key này thì /gen_img
#      tự tắt, các lệnh ảnh khác (/photo...) không bị ảnh hưởng.
#   2. services/vyce_qa_service.py — nguồn hỏi đáp DỰ PHÒNG CUỐI CÙNG, gọi
#      model DeepSeek. Chỉ được QAAggregator gọi tới khi CẢ Gemini lẫn Groq
#      đều lỗi/hết quota — đặt cuối để không đốt credit cho mọi câu hỏi. Nếu
#      để trống, hỏi đáp vẫn chạy bình thường bằng Gemini/Groq.
# Vyce AI là API proxy tương thích OpenAI, TÍNH TIỀN THEO CREDIT (khác
# Gemini/Groq có free tier). Lấy key tại https://vyceai.com.
VYCE_API_KEY = os.getenv("VYCE_API_KEY")

# Dùng cho services/tts_service.py — để bot ĐỌC câu trả lời của /ask trong
# voice channel, bằng giọng Chirp 3: HD tiếng Việt của Google Cloud
# Text-to-Speech.
#
# Đây là key GOOGLE CLOUD (console.cloud.google.com, phải bật Cloud
# Text-to-Speech API cho project), KHÁC hẳn GEMINI_API_KEY ở trên là key của
# AI Studio — hai cái không dùng lẫn cho nhau được. Để trống thì AskCog vẫn
# trả lời text bình thường, chỉ không đọc trong voice.
GOOGLE_CONSOLE_TTS_API_KEY = os.getenv("GOOGLE_CONSOLE_TTS_API_KEY")

# Giọng đọc mặc định. Chirp 3: HD có 30 giọng vi-VN (Achernar, Aoede, Kore,
# Puck, Zephyr...); đổi tên giọng ở đây là đổi giọng cho cả bot.
# Lưu ý (đã thử trực tiếp với API): Chirp 3: HD KHÔNG nhận tham số `pitch`
# — truyền vào là 400 "This voice does not support pitch parameters at this
# time.". `speakingRate` thì dùng được bình thường.
TTS_VOICE_NAME = os.getenv("TTS_VOICE_NAME", "vi-VN-Chirp3-HD-Achernar")
TTS_LANGUAGE_CODE = os.getenv("TTS_LANGUAGE_CODE", "vi-VN")
TTS_SPEAKING_RATE = float(os.getenv("TTS_SPEAKING_RATE", "1.0"))

# ---------------------------------------------------------------------------
# Trò chuyện voice 2 chiều (cogs/live_chat.py — Gemini Live API)
# ---------------------------------------------------------------------------
# Đây là luồng KHÁC HẲN phần TTS ở trên: không phải "đọc câu trả lời đã có",
# mà bot NGHE giọng người trong voice và TRẢ LỜI bằng giọng, qua một WebSocket
# sống suốt buổi (model `gemini-4-live`, method bidiGenerateContent).
#
# Key: dùng key AI Studio, GIỐNG LOẠI với GEMINI_API_KEY ở trên. Tách riêng
# biến vì hai thứ này tiêu quota rất khác nhau — hỏi đáp thì vài request lẻ,
# còn trò chuyện voice tính theo GIÂY audio (25 token/giây mỗi chiều). Dùng
# một key cho cả hai là một buổi voice dài có thể làm tính năng hỏi đáp hết
# quota theo. Để trống thì tự lấy GEMINI_API_KEY, và nếu cả hai đều trống thì
# LiveChatCog không load (các tính năng khác không ảnh hưởng).
GEMINI_LIVE_API_KEY = os.getenv("GEMINI_LIVE_API_KEY") or GEMINI_API_KEY

# Thứ tự key cho /live: key Live trước, rồi GEMINI_FALLBACK_1..4, cuối cùng
# là key hỏi đáp. GeminiLiveService chỉ đổi sang key sau khi key đang dùng
# làm MỞ/NỐI LẠI socket thất bại (hết quota, key sai), chứ không đổi giữa
# buổi đang chạy êm — đổi key là mất ngữ cảnh hội thoại.
GEMINI_LIVE_API_KEYS = _ordered_unique(
    GEMINI_LIVE_API_KEY, *GEMINI_FALLBACK_KEYS, GEMINI_API_KEY
)

# Model Live. Đã xác thực 2026-12-09: `gemini-4-live` gọi được bằng key AI
# Studio thường. Lựa chọn khác: `gemini-3.8-live` (cùng giá, không có
# thinking, có thể nhanh hơn), `gemini-3.1-flash-live-preview`.
GEMINI_LIVE_MODEL = os.getenv("GEMINI_LIVE_MODEL", "gemini-4-live")

# Giọng của model. Để TRỐNG = giọng mặc định (`Zephyr`).
#
# Có 2150 giọng, chia 2 họ (services/live_voice_service.py tự khai đúng dạng):
#   - 30 giọng "cổ điển", tên một từ: Kore, Puck, Zephyr, Charon, Aoede...
#   - thư viện mở rộng, tên có gạch ngang: vi-vn-assistant-8, vi-vn-tutor-5...
#     Riêng tiếng Việt có 40 giọng `vi-vn-*` (advisor / assistant / concierge /
#     csagent / training / tutor), mỗi giọng có mô tả tuổi–giới–tông giọng.
#
# Liệt kê đầy đủ (có phân trang):
#   GET https://generativelanguage.googleapis.com/v1beta/voices?type=prebuilt&pageSize=1000&key=...
#
# LƯU Ý: đây KHÔNG phải TTS_VOICE_NAME ở trên — hai hệ thống giọng khác nhau
# hoàn toàn, tên giọng Chirp 3: HD không dùng được ở đây và ngược lại.
LIVE_VOICE_NAME = os.getenv("LIVE_VOICE_NAME", "")

LIVE_LANGUAGE_CODE = os.getenv("LIVE_LANGUAGE_CODE", "vi-VN")

# Chế độ TIẾNG ANH của /live — bật theo từng server bằng
# `/toggle_feature ten:live_english bat:true` (mặc định TẮT). Khi bật, bot
# nói và nhắn tin trong /live hoàn toàn bằng tiếng Anh.
#
# Cần giọng RIÊNG: nếu LIVE_VOICE_NAME ở trên là giọng `vi-vn-*` thì đem nó
# đọc tiếng Anh sẽ ra tiếng Anh giọng Việt. Mặc định `Zephyr` — giọng cổ
# điển, đa ngôn ngữ (cũng là giọng mặc định của model khi không khai gì).
# Muốn giọng tiếng Anh chuyên biệt thì chọn một giọng `en-us-*` từ danh sách
# GET /v1beta/voices ở trên.
LIVE_VOICE_NAME_EN = os.getenv("LIVE_VOICE_NAME_EN", "") or "Zephyr"
LIVE_LANGUAGE_CODE_EN = os.getenv("LIVE_LANGUAGE_CODE_EN", "") or "en-US"

# GỌI TÊN MỚI NGHE: `/live join` xong bot chỉ nghe tại chỗ (không gửi đi đâu,
# không tốn token). Có người gọi "My" thì mới mở Live API, trả lời xong mà
# không ai nói gì tiếp trong LIVE_FOLLOWUP_SECONDS thì đóng lại.
#
# Thư mục model nhận tên, do Dockerfile tải về — xem services/wake_word.py.
LIVE_WAKE_MODEL_DIR = os.getenv("LIVE_WAKE_MODEL_DIR", "") or "models/wake-word-vi"
LIVE_FOLLOWUP_SECONDS = float(os.getenv("LIVE_FOLLOWUP_SECONDS", "") or 5)

# Hai chốt tự rời kênh: không ai nói gì / buổi quá dài. Mặc định 0 = TẮT: ngồi
# chờ gọi tên không tốn token nên bot cứ ở lại, chỉ rời khi kênh không còn ai.
LIVE_IDLE_TIMEOUT_SECONDS = float(os.getenv("LIVE_IDLE_TIMEOUT_SECONDS", "") or 0)
LIVE_MAX_SESSION_MINUTES = float(os.getenv("LIVE_MAX_SESSION_MINUTES", "") or 0)

# TẮT BOT BẰNG LỜI NÓI: không có từ khoá cứng. Model tự hiểu khi người trong
# kênh muốn bot rời kênh (nói kiểu gì, tiếng gì cũng được) rồi gọi hàm
# `end_live_session` (xem cogs/live_chat.py). `false` = chỉ dừng được bằng
# `/live leave` — dùng khi thấy bot hay tự rời nhầm.
LIVE_SMART_STOP = os.getenv("LIVE_SMART_STOP", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# TÌM WEB trong /live: model tự quyết khi nào cần tìm (tin tức, giá cả, tỉ số,
# thời tiết...), bot tìm bằng GROQ_API_KEY rồi trả kết quả cho model. Mỗi lần tìm
# bot im thêm 2-3 giây. Không có key thì chỉ lấy được tiêu đề Google News. Hạn mức
# và cách chọn nguồn: services/web_search.py.
LIVE_WEB_SEARCH = os.getenv("LIVE_WEB_SEARCH", "true").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)

# GIỌNG CLONE trong /live: audio của model đi qua tiến trình đổi giọng
# (rvc-local/server.py, chạy trên máy có GPU) rồi mới phát ra kênh. Tiến trình đó
# chưa chạy hay bị lỗi thì bot tự nói bằng giọng gốc của model.
#
# RVC chỉ đổi âm sắc; vùng miền, nhịp và ngữ điệu vẫn là của LIVE_VOICE_NAME. Nên
# chọn giọng có cách nói gần giọng clone nhất.
LIVE_VOICE_CLONE = os.getenv("LIVE_VOICE_CLONE", "false").strip().lower() in (
    "1",
    "true",
    "yes",
    "on",
)
# Mặc định cho bot chạy trong Docker Desktop. Chạy thẳng trên máy: 127.0.0.1.
LIVE_CLONE_URL = os.getenv("LIVE_CLONE_URL", "") or "ws://host.docker.internal:8765"
# Nâng/hạ cao độ (nửa cung) để giọng gốc của model khớp cao độ giọng clone.
LIVE_CLONE_PITCH = int(os.getenv("LIVE_CLONE_PITCH", "") or 0)

# PHÁT NHẠC trong /live (bật/tắt theo server: /toggle_feature live_music).
# Âm lượng lúc đầu, 0-100: nhạc trên YouTube to hơn giọng nói nhiều nên để
# thấp. Bài dài quá LIVE_MUSIC_MAX_MINUTES bị bỏ qua lúc tìm (phải tải hết
# bài rồi mới phát, tuyển tập 2 tiếng là tải cả trăm MB).
LIVE_MUSIC_VOLUME = int(os.getenv("LIVE_MUSIC_VOLUME", "35"))
LIVE_MUSIC_MAX_MINUTES = float(os.getenv("LIVE_MUSIC_MAX_MINUTES", "15"))

# BÁN SONG CÔNG (half-duplex): trong lúc bot đang nói thì KHÔNG gửi tiếng
# trong kênh lên API, xong mới nghe lại.
#
# Vì sao mặc định BẬT: kênh đông người nói chồng lên nhau làm model bị kích
# hoạt liên tục — nó tự ngắt lời chính mình, trả lời dở câu rồi lại trả lời
# tiếp, nghe như bot bị giật.
#
# Đổi lại, TẮT khả năng ngắt lời (barge-in): trong lúc bot đang nói thì nói
# chen vào nó không nghe. Muốn ngắt lời được thì đặt LIVE_HALF_DUPLEX=false,
# nhưng chỉ nên làm ở kênh ít người.
LIVE_HALF_DUPLEX = os.getenv("LIVE_HALF_DUPLEX", "true").strip().lower() not in (
    "0",
    "false",
    "no",
    "off",
)

# Đường dẫn file SQLite dùng cho module farewell (db/connection.py).
# Mặc định nằm trong thư mục data/ — thư mục này được mount qua Docker volume
# (xem docker-compose.yml) để không mất dữ liệu khi container rebuild/xoá.
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", "data/bot.sqlite3")