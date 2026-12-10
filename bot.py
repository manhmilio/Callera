"""Entry point của Discord Image Bot.

File này CHỈ chịu trách nhiệm: tạo bot instance, gắn ImageAggregator và
QAAggregator dùng chung, khởi tạo kết nối DB cho module farewell/study_reminder,
load các cogs (mỗi tính năng nằm ở cogs/), rồi chạy bot. Toàn bộ logic tính
năng nằm trong cogs/, services/, data/, utils/, db/ — xem README/các file
docs để biết chi tiết từng phần.
"""

import asyncio
import logging
import os

import discord
from discord.ext import commands

import config
from db.connection import close_db, init_db
from services import ImageAggregator, UnsplashService, PexelsService, PixabayService
from services.qa_service import GeminiQAService
from services.groq_qa_service import GroqCompoundQAService
from services.vyce_qa_service import VyceQAService
from services.vyce_image_service import VyceImageService
from services.qa_aggregator import QAAggregator
from services.tts_service import GoogleTTSService
from services.live_voice_service import GeminiLiveService
from services.voice_player import GuildVoicePlayer
from services import dave_fix, voice_recv_fix

logging.basicConfig(level=logging.INFO)

# PHẢI gọi TRƯỚC khi có bất kỳ kết nối voice nào. Không có patch này thì mọi
# audio bot phát ra đều KHÔNG AI NGHE ĐƯỢC (bot gửi opus thô vào kênh đã bật
# E2EE), trong khi log vẫn báo phát thành công — xem services/dave_fix.py để
# biết đầy đủ lý do và khi nào xoá được patch.
dave_fix.install()

# Chiều NGHE: discord-ext-voice-recv không biết DAVE tồn tại, nên trong kênh
# E2EE nó đưa payload còn mã hoá cho bộ decode opus -> frame rác. Patch này
# chèn bước giải mã DAVE vào giữa. Không có nó thì cogs/live_chat.py nghe
# được 0 chữ. PHẢI gọi SAU dave_fix.install() (cần session ready mới decrypt).
voice_recv_fix.install()

intents = discord.Intents.default()
# Cần bật "MESSAGE CONTENT INTENT" trong Discord Developer Portal > Bot,
# nếu không /guess_location, /blur_guess sẽ không đọc được nội dung tin
# nhắn người chơi gõ để đoán, và cogs/ask.py cũng không đọc được câu hỏi
# khi bị tag.
intents.message_content = True

# 3 intent dưới đây đều là Privileged Gateway Intent — phải bật thủ công ở
# Discord Developer Portal > Bot (ngoài việc set True ở code), nếu không
# on_presence_update sẽ không bắn và member.activities/member.voice sẽ rỗng.
# Dùng cho cogs/study_reminder.py:
intents.presences = True       # đọc được activity (đang chơi game gì)
intents.members = True         # presence data cần intent này đi kèm mới đầy đủ
intents.voice_states = True    # đọc được member.voice.channel (có đang ở voice không)

bot = commands.Bot(command_prefix="!", intents=intents)

# ImageAggregator dùng chung cho mọi cog — gắn thẳng vào bot instance để các
# cog truy cập qua self.bot.image_aggregator, tránh phải truyền tham số
# xuyên suốt hoặc import vòng giữa các module.
bot.image_aggregator = ImageAggregator(
    services=[
        UnsplashService(config.UNSPLASH_ACCESS_KEY),
        PexelsService(config.PEXELS_API_KEY),
        PixabayService(config.PIXABAY_API_KEY),
    ]
)

# QAAggregator dùng chung cho tính năng hỏi đáp (cogs/ask.py) — theo đúng
# pattern của image_aggregator ở trên, nhưng thử LẦN LƯỢT theo thứ tự ưu
# tiên dưới đây chứ không random:
#   1. Gemini — chất lượng cao nhất, có Google Search Grounding. Free tier
#      hẹp (~10 RPM / 250 RPD) nên dễ nghẽn khi đông người hỏi.
#   2. Groq Compound — web search tích hợp sẵn, free tier RPM/RPD rộng hơn
#      Gemini nhiều lần. Đỡ đạn khi Gemini hết quota.
#   3. Vyce (DeepSeek) — chốt chặn cuối. Cố ý xếp cuối vì đây là nguồn DUY
#      NHẤT tính tiền theo credit (2 nguồn trên free tier), và cũng là nguồn
#      duy nhất KHÔNG có web search — câu trả lời chỉ dựa trên dữ liệu
#      huấn luyện tĩnh. Chỉ đụng tới khi cả 2 nguồn miễn phí đều chết.
# Chỉ cần cấu hình tối thiểu 1 trong 3 API key là tính năng hỏi đáp vẫn chạy
# được (không bắt buộc đủ cả 3) — AskCog.setup() tự kiểm tra qua
# qa_service.is_configured().
#
# Bước 1 không phải MỘT service mà là MỘT CHUỖI: mỗi key AI Studio trong
# config.GEMINI_API_KEYS (key chính + GEMINI_FALLBACK_1..4) thành một
# GeminiQAService riêng, xếp liền nhau. Nghĩa là key chính hết quota thì vắt
# tiếp key dự phòng — chỉ khi CẢ các key Gemini đều chết mới xuống Groq, vì
# Gemini vẫn là nguồn chất lượng cao nhất và có Google Search Grounding.
_gemini_qa_services = [
    GeminiQAService(
        key,
        model_name=config.GEMINI_MODEL,
        label="Gemini" if index == 0 else f"Gemini (key dự phòng {index})",
    )
    for index, key in enumerate(config.GEMINI_API_KEYS)
]

bot.qa_service = QAAggregator(
    services=[
        # Không có key Gemini nào thì danh sách này rỗng — aggregator vẫn
        # chạy bình thường bằng Groq/Vyce.
        *_gemini_qa_services,
        GroqCompoundQAService(config.GROQ_API_KEY),
        VyceQAService(config.VYCE_API_KEY),
    ]
)

# Service SINH ảnh bằng AI cho lệnh /gen_img (cogs/gen_image.py). Cố ý KHÔNG
# nhét vào image_aggregator ở trên: aggregator kia TÌM ảnh có sẵn trong kho
# miễn phí và được /photo, /random_photo, nút "Ảnh khác" gọi liên tục, còn
# cái này SINH ảnh mới và tốn credit mỗi lần gọi — trộn chung là có ngày
# cháy ví vì 1 cú bấm nhầm. Dùng chung VYCE_API_KEY với VyceQAService.
bot.image_generator = VyceImageService(config.VYCE_API_KEY)

# Đọc câu trả lời của /ask trong voice channel (Google Cloud TTS, giọng
# Chirp 3: HD tiếng Việt). Không có GOOGLE_CONSOLE_TTS_API_KEY thì AskCog tự
# bỏ phần đọc, vẫn trả lời text bình thường.
bot.tts_service = GoogleTTSService(
    config.GOOGLE_CONSOLE_TTS_API_KEY,
    voice_name=config.TTS_VOICE_NAME,
    language_code=config.TTS_LANGUAGE_CODE,
    speaking_rate=config.TTS_SPEAKING_RATE,
)

# Trò chuyện voice 2 chiều (cogs/live_chat.py): bot NGHE giọng trong kênh và
# TRẢ LỜI bằng giọng qua model gemini-4-live. Khác hẳn tts_service ở trên —
# cái kia chỉ đọc lại câu trả lời đã có sẵn dưới dạng chữ. Không có key thì
# LiveChatCog tự không load, các tính năng khác không ảnh hưởng.
# Key: dùng cả GEMINI_FALLBACK_1..4 — key chính hết quota giữa buổi thì tự
# đổi key dự phòng khi nối lại, thay vì buổi trò chuyện đứt hẳn.
bot.live_voice_service = GeminiLiveService(
    config.GEMINI_LIVE_API_KEYS[0] if config.GEMINI_LIVE_API_KEYS else None,
    model=config.GEMINI_LIVE_MODEL,
    language_code=config.LIVE_LANGUAGE_CODE,
    voice_name=config.LIVE_VOICE_NAME,
    fallback_keys=config.GEMINI_LIVE_API_KEYS[1:],
)

# BẮT BUỘC dùng chung cho mọi cog có phát audio (hiện là cogs/ask.py và
# cogs/study_reminder.py). Discord chỉ cho 1 VoiceClient mỗi guild, nên nếu
# mỗi cog tự gọi channel.connect()/disconnect() thì chúng sẽ ngắt nhau giữa
# lúc đang phát — xem docstring services/voice_player.py.
bot.voice_player = GuildVoicePlayer()

# Danh sách cogs cần load — thêm tính năng mới = thêm 1 dòng ở đây.
# Lưu ý: "cogs.personality" load TRƯỚC "cogs.ask" (không bắt buộc về mặt kỹ
# thuật vì AskCog tra cứu PersonalityCog qua self.bot.get_cog() lúc runtime,
# không phải lúc load — nhưng đặt trước cho dễ đọc, đúng thứ tự phụ thuộc).
INITIAL_EXTENSIONS = [
    "cogs.photo",
    "cogs.gen_image",
    "cogs.rating",
    "cogs.battle",
    "cogs.guess",
    "cogs.blur_guess",
    "cogs.farewell",
    "cogs.study_reminder",
    "cogs.feature_toggle",
    "cogs.personality",
    "cogs.ask",
    "cogs.playlist",
    # Sau cogs.personality: LiveChatCog lấy persona qua get_cog() lúc runtime
    # nên không bắt buộc, nhưng giữ đúng thứ tự phụ thuộc cho dễ đọc.
    "cogs.live_chat",
]

@bot.event
async def on_ready():
    await bot.tree.sync()
    active_sources = [s.name for s in bot.image_aggregator.available_services()]
    print(f"Đã đăng nhập với tên {bot.user}. Nguồn ảnh đang bật: {', '.join(active_sources) or 'KHÔNG CÓ'}")
    active_qa_sources = [s.name for s in bot.qa_service.available_services()]
    if active_qa_sources:
        print(f"Tính năng hỏi đáp đang bật, nguồn: {', '.join(active_qa_sources)}")
    else:
        print(
            "Lưu ý: chưa cấu hình GEMINI_API_KEY hay GROQ_API_KEY nào — "
            "tính năng hỏi đáp (tag bot) đang tắt."
        )
    if bot.live_voice_service.is_configured():
        print(
            "Trò chuyện voice 2 chiều (/live join) đang bật, model: "
            f"{bot.live_voice_service.model}"
        )
    else:
        print(
            "Lưu ý: chưa cấu hình GEMINI_LIVE_API_KEY/GEMINI_API_KEY — "
            "lệnh /live đang tắt."
        )
    if bot.image_generator.is_configured():
        print(f"Tính năng tạo ảnh /gen_img đang bật, nguồn: {bot.image_generator.name}")
    else:
        print("Lưu ý: chưa cấu hình VYCE_API_KEY — lệnh /gen_img đang tắt.")


async def main() -> None:
    # Đảm bảo thư mục chứa file SQLite tồn tại (khi chạy local không qua
    # Docker thì thư mục data/ có thể chưa được tạo sẵn).
    os.makedirs(os.path.dirname(config.SQLITE_DB_PATH) or ".", exist_ok=True)

    async with bot:
        # Gắn kết nối DB dùng chung vào bot instance — các cog truy cập qua
        # self.bot.db (xem cogs/farewell.py, cogs/study_reminder.py,
        # cogs/personality.py).
        bot.db = await init_db(config.SQLITE_DB_PATH)
        try:
            for extension in INITIAL_EXTENSIONS:
                await bot.load_extension(extension)
            await bot.start(config.DISCORD_TOKEN)
        finally:
            await close_db(bot.db)


if __name__ == "__main__":
    if not config.DISCORD_TOKEN:
        raise SystemExit("Thiếu DISCORD_TOKEN trong file .env.")
    if not any([config.UNSPLASH_ACCESS_KEY, config.PEXELS_API_KEY, config.PIXABAY_API_KEY]):
        raise SystemExit(
            "Cần ít nhất 1 API key ảnh: UNSPLASH_ACCESS_KEY, PEXELS_API_KEY, hoặc PIXABAY_API_KEY."
        )
    asyncio.run(main())