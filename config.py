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

# Đường dẫn file SQLite dùng cho module farewell (db/connection.py).
# Mặc định nằm trong thư mục data/ — thư mục này được mount qua Docker volume
# (xem docker-compose.yml) để không mất dữ liệu khi container rebuild/xoá.
SQLITE_DB_PATH = os.getenv("SQLITE_DB_PATH", "data/bot.sqlite3")