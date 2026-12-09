"""
Cog cho tính năng hỏi đáp: tag bot (@Callera) kèm câu hỏi -> bot trả lời
bằng QAAggregator (thử Gemini + Google Search Grounding trước, tự động
fallback sang Groq Compound nếu Gemini bị rate limit/lỗi).

Cách dùng trong Discord:
    @Callera thủ đô của Nhật Bản là gì?

Bản cập nhật này: đọc system prompt ĐỘNG theo tính cách (persona) đang được
chọn cho từng guild (xem cogs/personality.py, đổi qua slash command
/personality), thay vì cá tính hard-code cố định. Nếu PersonalityCog chưa
load được vì lý do gì đó, tự fallback về persona mặc định
(data.personas.DEFAULT_PERSONA) để tính năng hỏi đáp không bao giờ crash.

LƯU Ý QUAN TRỌNG (cần đối chiếu với code thật của bạn):
QAAggregator.ask() / GeminiQAService.ask() / GroqCompoundQAService.ask()
cần nhận thêm tham số `system_prompt: str` và dùng nó khi build request,
thay vì có cá tính hard-code sẵn bên trong service như trước. Nếu các
service này hiện đang hard-code cá tính ở đâu đó (system instruction cố
định trong qa_service.py/groq_qa_service.py), cần dọn cá tính cứng đó ra,
để cog truyền `system_prompt` xuống mỗi lần gọi.
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from data.personas import DEFAULT_PERSONA, get_persona
from db import feature_config_repository
from services.qa_aggregator import QAAggregator
from services.tts_service import TTSServiceError
from services.voice_player import VoicePlayerError
from utils.qa_memory import QaMemory
from utils.qa_ratelimit import QaRateLimiter
from utils.tts_text import to_speech_text

logger = logging.getLogger(__name__)

MAX_EMBED_DESCRIPTION = 4096  # giới hạn ký tự của Discord embed description
USER_COOLDOWN_SECONDS = 10.0
CACHE_TTL_SECONDS = 600.0
MEMORY_MAX_TURNS = 5  # nhớ tối đa 5 lượt hỏi-đáp gần nhất mỗi user
MEMORY_TTL_SECONDS = 900.0  # tự quên nếu 15 phút không hỏi tiếp

# Tên feature trong bảng feature_config, bật/tắt bằng /toggle_feature.
# Mặc định của repository là BẬT khi guild chưa cấu hình gì
# (feature_config_repository.DEFAULT_ENABLED) — nhưng tính năng này chỉ kích
# hoạt khi người hỏi ĐANG ngồi trong voice, nên không làm ồn server nào
# không dùng voice.
VOICE_FEATURE_NAME = "voice_answer"

# Có gửi câu trả lời vào kênh chat nữa không. TẮT = chỉ vào voice đọc, khỏi
# làm bẩn kênh chat. Mặc định BẬT.
#
# Lưu ý: TẮT cờ này KHÔNG có nghĩa là bot được phép im lặng. Khi không đọc
# được (người hỏi không ở trong voice, TTS lỗi, thiếu quyền Speak) thì vẫn
# gửi text — xem bảng hành vi trong _deliver().
TEXT_FEATURE_NAME = "text_answer"


class AskCog(commands.Cog):
    def __init__(self, bot: commands.Bot, qa_service: QAAggregator):
        self.bot = bot
        self.qa_service = qa_service
        self.rate_limiter = QaRateLimiter(
            user_cooldown_seconds=USER_COOLDOWN_SECONDS,
            cache_ttl_seconds=CACHE_TTL_SECONDS,
        )
        self.memory = QaMemory(
            max_turns=MEMORY_MAX_TURNS, ttl_seconds=MEMORY_TTL_SECONDS
        )

    async def _get_persona(self, guild_id: int | None) -> tuple[str, str]:
        """Trả về (persona_key, system_prompt) hiện tại cho guild.

        Đọc qua PersonalityCog nếu cog đó đã load; fallback về persona mặc
        định nếu chưa có (vd cogs.personality lỡ chưa được thêm vào
        INITIAL_EXTENSIONS, hoặc lệnh gọi từ DM không có guild).
        """
        personality_cog = self.bot.get_cog("PersonalityCog")
        if personality_cog is None:
            return DEFAULT_PERSONA, get_persona(DEFAULT_PERSONA)["system_prompt"]
        key = await personality_cog.get_current_persona_key(guild_id)
        return key, get_persona(key)["system_prompt"]

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if message.author.bot:
            return
        if self.bot.user not in message.mentions:
            return

        question = self._extract_question(message)
        if not question:
            await message.reply(
                "Bạn tag mình kèm câu hỏi nhé, ví dụ: "
                "`@Callera thủ đô của Nhật Bản là gì?`"
            )
            return

        remaining = self.rate_limiter.is_on_cooldown(message.author.id)
        if remaining is not None:
            await message.reply(
                f"Từ từ đã, chờ khoảng {remaining:.0f} giây nữa rồi hỏi tiếp nhé 😅"
            )
            return

        guild_id = message.guild.id if message.guild else None
        persona_key, system_prompt = await self._get_persona(guild_id)

        # Ghép persona_key vào cache key: cùng 1 câu hỏi nhưng khác tính
        # cách (khác guild, hoặc guild đổi persona) sẽ KHÔNG dùng chung
        # cache, tránh trả lời sai giọng văn so với persona đang chọn.
        cache_key = f"{persona_key}:{question}"

        cached = self.rate_limiter.get_cached(cache_key)
        if cached is not None:
            answer, _sources = cached
            # Vẫn ghi vào memory của user để các câu hỏi nối tiếp sau đó
            # (dù câu này trả lời từ cache chung) vẫn có ngữ cảnh đúng.
            self.memory.add_turn(message.author.id, question, answer)
            await self._deliver(message, answer, cached=True)
            return

        self.rate_limiter.mark_asked(message.author.id)

        history = self.memory.get_history(message.author.id)

        async with message.channel.typing():
            try:
                answer = await self.qa_service.ask(
                    question, history=history, system_prompt=system_prompt
                )
            except Exception:
                logger.exception(
                    "Lỗi khi gọi QAAggregator cho câu hỏi: %s", question
                )
                await message.reply(
                    "Xin lỗi, mình đang gặp lỗi hoặc hết quota tạm thời, "
                    "thử lại sau một lát nhé 🙏"
                )
                return

        # QaRateLimiter.set_cached hiện vẫn nhận tham số sources (list) để
        # không phải sửa file utils/qa_ratelimit.py — luôn truyền [] vì bot
        # không còn hiển thị nguồn tham khảo nữa.
        self.rate_limiter.set_cached(cache_key, answer, [])
        self.memory.add_turn(message.author.id, question, answer)
        await self._deliver(message, answer)

    @app_commands.command(
        name="quen_di",
        description="Xoá lịch sử hỏi-đáp tạm của bạn với bot (ngữ cảnh hội thoại)",
    )
    async def quen_di(self, interaction: discord.Interaction) -> None:
        had_something = self.memory.clear(interaction.user.id)
        if had_something:
            message = "Đã quên hết rồi, coi như lần đầu gặp mày."
        else:
            message = "Có gì đâu mà quên, tao có nhớ gì mày đâu."
        await interaction.response.send_message(message, ephemeral=True)

    async def _feature_on(self, guild_id: int, name: str) -> bool:
        return await feature_config_repository.is_feature_enabled(
            self.bot.db, guild_id, name
        )

    def _voice_target(self, message: discord.Message):
        """Kênh voice sẽ đọc câu trả lời, hoặc None nếu không đọc được.

        Chỉ kiểm những điều kiện biết được NGAY, chưa gọi TTS. Cần biết trước
        khi gửi text, vì nếu người dùng tắt `text_answer` thì phải chắc là
        còn đường voice đã, không thì câu hỏi biến mất không dấu vết.
        """
        if message.guild is None:
            return None

        # message.author là Member khi ở trong guild, nên luôn có .voice.
        voice_state = message.author.voice
        if voice_state is None or voice_state.channel is None:
            return None

        tts_service = getattr(self.bot, "tts_service", None)
        voice_player = getattr(self.bot, "voice_player", None)
        if tts_service is None or voice_player is None:
            return None
        if not tts_service.is_configured():
            return None

        channel = voice_state.channel
        if not voice_player.can_play_in(channel):
            logger.info(
                "[ask] Bỏ qua đọc voice: thiếu quyền Connect/Speak ở kênh %s",
                channel.name,
            )
            return None
        return channel

    async def _speak(self, channel, answer: str) -> bool:
        """Đọc `answer` trong `channel`. Trả True nếu đọc được.

        Giá trị trả về là thứ quyết định có cần gửi text dự phòng hay không,
        nên KHÔNG được nuốt lỗi một cách im lặng ở đây.

        Hàm này CHỜ tới khi đọc xong. Không sao: mỗi on_message là một task
        riêng, và GuildVoicePlayer đã xếp hàng theo guild nên hai người hỏi
        cùng lúc sẽ được đọc lần lượt chứ không chồng tiếng.
        """
        # Bỏ markdown/emoji/link và cắt ngắn — xem utils/tts_text.py.
        # Trả "" khi câu trả lời chỉ gồm code block, lúc đó không có gì để đọc.
        spoken = to_speech_text(answer)
        if not spoken:
            logger.info("[ask] Câu trả lời không còn gì đọc được sau khi lọc markdown.")
            return False

        try:
            audio = await self.bot.tts_service.synthesize(spoken)
            await self.bot.voice_player.play(channel, audio)
            return True
        except (TTSServiceError, VoicePlayerError) as exc:
            logger.warning("[ask] Không đọc được câu trả lời trong voice: %s", exc)
        except Exception:
            logger.exception("[ask] Lỗi không lường trước khi đọc câu trả lời trong voice")
        return False

    async def _deliver(
        self, message: discord.Message, answer: str, *, cached: bool = False
    ) -> None:
        """Gửi câu trả lời theo đúng 2 cờ `text_answer` / `voice_answer`.

        Bảng hành vi:
          text ON,  voice được   -> gửi text VÀ đọc  (mặc định)
          text ON,  voice không  -> chỉ gửi text
          text OFF, voice được   -> CHỈ đọc, không làm bẩn kênh chat
          text OFF, voice không  -> VẪN gửi text

        Ô cuối là chủ ý, không phải bỏ sót: `text_answer=False` nghĩa là
        "khỏi gửi text khi đã nói rồi", chứ không phải "được phép im lặng".
        Người hỏi không ở trong voice, hoặc TTS chết, thì vẫn phải nhận được
        câu trả lời.
        """
        voice_channel = self._voice_target(message)
        if voice_channel is not None and not await self._feature_on(
            message.guild.id, VOICE_FEATURE_NAME
        ):
            voice_channel = None

        want_text = True
        if message.guild is not None:
            want_text = await self._feature_on(message.guild.id, TEXT_FEATURE_NAME)

        # Gửi text TRƯỚC khi đọc: đọc mất cả chục giây, để người hỏi phải chờ
        # hết mới thấy chữ là tệ.
        text_sent = want_text or voice_channel is None
        if text_sent:
            await message.reply(embed=self._build_embed(answer, cached=cached))

        if voice_channel is None:
            return

        spoke = await self._speak(voice_channel, answer)
        if not spoke and not text_sent:
            logger.warning(
                "[ask] Đọc voice thất bại mà text_answer đang TẮT -> gửi text dự phòng."
            )
            await message.reply(embed=self._build_embed(answer, cached=cached))

    def _extract_question(self, message: discord.Message) -> str:
        """Bỏ phần tag @bot khỏi nội dung tin nhắn, trả về câu hỏi thuần."""
        content = message.content
        for mention in message.mentions:
            content = content.replace(f"<@{mention.id}>", "")
            content = content.replace(f"<@!{mention.id}>", "")
        return content.strip()

    def _build_embed(self, answer: str, cached: bool = False) -> discord.Embed:
        description = answer[:MAX_EMBED_DESCRIPTION]
        embed = discord.Embed(description=description, color=discord.Color.blue())
        footer = "Câu trả lời do AI tạo, có thể không chính xác 100%."
        if cached:
            footer += " (đã lưu tạm cho câu hỏi giống trước đó)"
        embed.set_footer(text=footer)
        return embed


async def setup(bot: commands.Bot) -> None:
    qa_service = getattr(bot, "qa_service", None)
    if qa_service is None or not qa_service.is_configured():
        logger.warning(
            "Chưa cấu hình GEMINI_API_KEY hay GROQ_API_KEY nào trong "
            "config.py/.env — bỏ qua load AskCog."
        )
        return
    await bot.add_cog(AskCog(bot, qa_service))