"""
cogs/feature_toggle.py

Slash command chung để admin bật/tắt các tính năng tự động của bot theo
từng server: lời tạm biệt (farewell), nhắc nhở học tập (study_reminder),
đọc câu trả lời trong voice (voice_answer) và gửi câu trả lời vào kênh chat
(text_answer).

Dùng chung 1 lệnh /toggle_feature thay vì tách riêng từng lệnh cho mỗi
tính năng, theo yêu cầu đã chốt.

`voice_answer` + `text_answer` phối hợp với nhau để ra 3 kiểu dùng:
    cả hai BẬT            -> vừa gửi chữ vừa đọc (mặc định)
    voice BẬT, text TẮT   -> chỉ vào voice đọc, không làm bẩn kênh chat
    voice TẮT             -> chỉ trả lời bằng chữ như trước khi có tính năng
Thêm cờ mới = thêm 1 dòng vào FEATURE_CHOICES và FEATURE_DISPLAY_NAMES;
không cần sửa gì trong db/feature_config_repository.py.
"""

import discord
from discord import app_commands
from discord.ext import commands

from db import feature_config_repository

FEATURE_CHOICES = [
    app_commands.Choice(name="Lời tạm biệt khi rời voice (farewell)", value="farewell"),
    app_commands.Choice(name="Nhắc nhở học tập (study_reminder)", value="study_reminder"),
    app_commands.Choice(
        name="Đọc câu trả lời trong voice (voice_answer)", value="voice_answer"
    ),
    app_commands.Choice(
        name="Gửi câu trả lời vào kênh chat (text_answer)", value="text_answer"
    ),
    app_commands.Choice(
        name="Trò chuyện voice 2 chiều (live_voice_chat)", value="live_voice_chat"
    ),
    app_commands.Choice(
        name="/live chỉ dùng tiếng Anh (live_english)", value="live_english"
    ),
    app_commands.Choice(name="Phát nhạc trong /live (live_music)", value="live_music"),
]

FEATURE_DISPLAY_NAMES = {
    "farewell": "Lời tạm biệt khi rời voice",
    "study_reminder": "Nhắc nhở học tập",
    "voice_answer": "Đọc câu trả lời trong voice",
    "text_answer": "Gửi câu trả lời vào kênh chat",
    "live_voice_chat": "Trò chuyện voice 2 chiều",
    "live_english": "/live chỉ dùng tiếng Anh",
    "live_music": "Phát nhạc trong /live",
}

# Giải thích thêm sau khi bật/tắt, cho những cờ mà hệ quả không hiển nhiên.
FEATURE_HINTS = {
    "text_answer": {
        False: (
            "Từ giờ khi có người hỏi mà họ **đang ở trong voice**, bot chỉ vào "
            "đọc chứ không gửi chữ vào kênh chat nữa.\n"
            "Nếu người hỏi **không** ở trong voice (hoặc bot đọc không được) "
            "thì bot **vẫn gửi text** — để câu hỏi không bị rơi vào im lặng."
        ),
        True: "Bot sẽ gửi câu trả lời vào kênh chat như bình thường.",
    },
    "voice_answer": {
        True: (
            "Khi người hỏi đang ở trong voice, bot sẽ vào kênh đó đọc câu trả "
            "lời rồi tự rời. Cần bot có quyền Connect + Speak."
        ),
        False: "Bot sẽ không vào voice đọc nữa, chỉ trả lời bằng chữ.",
    },
    "live_voice_chat": {
        True: (
            "Thành viên đang ở trong voice có thể gõ `/live join` để bot vào "
            "kênh và **trò chuyện bằng giọng nói**.\n"
            "Lưu ý: trong buổi đó, giọng nói của người trong kênh được gửi tới "
            "Gemini để bot nghe và trả lời (bot không ghi âm, không lưu lại). "
            "Ai trong kênh cũng dừng được bằng `/live leave`."
        ),
        False: "Lệnh `/live join` sẽ bị từ chối ở server này.",
    },
    # Cờ này MẶC ĐỊNH TẮT (khác các cờ khác) — cogs/live_chat.py đọc nó với
    # default=False.
    "live_english": {
        True: (
            "Từ lần `/live join` tiếp theo, bot sẽ **nói và nhắn tin hoàn toàn "
            "bằng tiếng Anh** trong buổi trò chuyện voice. Người trong kênh vẫn "
            "nói tiếng Việt được — bot hiểu nhưng trả lời bằng tiếng Anh.\n"
            "Buổi **đang chạy** (nếu có) không đổi: `/live leave` rồi "
            "`/live join` lại để áp dụng. Bảo bot nghỉ bằng tiếng Anh hay "
            "tiếng Việt đều được."
        ),
        False: (
            "Từ lần `/live join` tiếp theo, bot quay về nói tiếng Việt. "
            "Buổi đang chạy (nếu có) không đổi cho tới khi join lại."
        ),
    },
    "live_music": {
        True: (
            "Trong buổi `/live`, ai muốn nghe nhạc thì cứ nói, bot tự tìm trên "
            "YouTube rồi phát. Áp dụng từ lần `/live join` tiếp theo."
        ),
        False: (
            "Bot không phát nhạc trong `/live` nữa. Áp dụng từ lần `/live join` "
            "tiếp theo."
        ),
    },
}


class FeatureToggleCog(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @app_commands.command(
        name="toggle_feature",
        description="Bật/tắt 1 tính năng tự động của bot cho server này",
    )
    @app_commands.describe(ten="Tính năng cần bật/tắt", bat="Bật hay tắt")
    @app_commands.choices(ten=FEATURE_CHOICES)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def toggle_feature(
        self,
        interaction: discord.Interaction,
        ten: app_commands.Choice[str],
        bat: bool,
    ):
        if interaction.guild is None:
            await interaction.response.send_message(
                "Lệnh này chỉ dùng được trong server.", ephemeral=True
            )
            return

        await feature_config_repository.set_feature_enabled(
            self.bot.db, interaction.guild.id, ten.value, bat
        )

        trang_thai = "BẬT ✅" if bat else "TẮT ❌"
        display_name = FEATURE_DISPLAY_NAMES.get(ten.value, ten.value)
        noi_dung = f"Đã {trang_thai} tính năng **{display_name}** cho server này."

        hint = FEATURE_HINTS.get(ten.value, {}).get(bat)
        if hint:
            noi_dung += f"\n\n{hint}"

        await interaction.response.send_message(noi_dung, ephemeral=True)

    @toggle_feature.error
    async def _admin_only_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ):
        if isinstance(error, app_commands.MissingPermissions):
            await interaction.response.send_message(
                "❌ Lệnh này chỉ dành cho admin (cần quyền Manage Server).",
                ephemeral=True,
            )
        else:
            raise error


async def setup(bot: commands.Bot):
    await bot.add_cog(FeatureToggleCog(bot))