"""
cogs/playlist.py

Nhóm lệnh `/playlist` — sổ ghi chép playlist nhạc của từng thành viên.

Server đã có một bot phát nhạc riêng (prefix `m!`), Callera KHÔNG phát nhạc và
cố ý KHÔNG tự gửi `m!play` vào kênh: bot tự gọi bot là kiểu rất dễ tạo vòng
lặp và dễ bị coi là spam. Vai trò của cog này chỉ là lưu danh sách các dòng
`m!play ...` rồi in ra thành một khối text liền mạch để người dùng COPY một
lần và tự dán cho bot nhạc chạy.

Về hình dạng lệnh: Discord không cho đặt giá trị động ở giữa đường dẫn lệnh
(`/playlist <tên> add` là bất khả thi — cấu trúc slash command chỉ có tối đa
2 cấp TĨNH, mọi giá trị động phải là option). Nên tên playlist đi vào option
`ten`, bù lại bằng autocomplete liệt kê sẵn playlist của chính người gõ.

Về nút copy: bot không có quyền ghi clipboard của người dùng, nên dùng 2 lớp —
(1) nội dung in trong code block ở phần message content (KHÔNG nhét vào embed)
để client Discord hiện nút copy sẵn có ở góc khối; (2) nút `📋 Copy nội dung`
gửi ephemeral chứa đúng text thô, kèm file .txt khi playlist dài quá 1 message.
"""

from __future__ import annotations

import difflib
import io
import re
from datetime import datetime

import discord
from discord import app_commands
from discord.ext import commands

from db import playlist_repository as repo
from utils.playlist_format import (
    MAX_NAME_LENGTH,
    MUSIC_PREFIX,
    PlaylistFormatError,
    chunk_for_messages,
    entry_key,
    has_fence,
    name_key,
    normalize_entry,
    paginate,
    render_block,
    render_plain,
    split_entries,
    validate_name,
)

# Các giới hạn dưới đây là chặn lạm dụng, không phải giới hạn kỹ thuật —
# chỉnh thoải mái. NGOẠI TRỪ 2 con số bị Discord ép, đừng nâng:
#   - AUTOCOMPLETE_LIMIT: Discord chỉ nhận tối đa 25 choice.
#   - PAGE_CHAR_BUDGET / COPY_CHAR_BUDGET: message content tối đa 2000 ký tự,
#     phải chừa chỗ cho dòng header + 8 ký tự fence của code block.
MAX_PLAYLISTS_PER_USER = 20
MAX_ITEMS_PER_PLAYLIST = 300
MAX_ADD_PER_CALL = 25
DEFAULT_PAGE_SIZE = 20
PAGE_CHAR_BUDGET = 1700
COPY_CHAR_BUDGET = 1900
VIEW_TIMEOUT = 300.0
AUTOCOMPLETE_LIMIT = 25
SUGGESTION_COUNT = 3

_FILENAME_SAFE = re.compile(r"[^\w\-]+", re.UNICODE)

# Tên playlist và tên bài KHÔNG bị giới hạn loại ký tự (xem validate_name),
# nên người dùng đặt được playlist tên "@everyone" — và tên đó được in thẳng
# vào message content mỗi lần /playlist show. discord.utils.escape_markdown()
# chỉ chặn markdown, KHÔNG chặn mention, nên mọi message có chứa nội dung do
# người dùng tự nhập đều phải gửi kèm allowed_mentions=NO_PING.
NO_PING = discord.AllowedMentions.none()

FULL_FILE_NOTE = "📄 Bản đầy đủ trong 1 file, copy một phát cho gọn:"

# Tên bài KHÔNG bị chặn ký hiệu nào, kể cả backtick. Nhưng dãy 3 backtick
# trùng đúng chuỗi đóng code block của Discord nên lúc hiển thị phải chèn ký
# tự vô hình vào giữa (utils.playlist_format._escape_fence) — nghĩa là khối
# text trên màn hình không còn khớp từng ký tự với dữ liệu gốc. Nói thẳng cho
# người dùng biết và đưa file nguyên văn, thay vì để họ copy ra lệnh sai mà
# không hiểu tại sao.
# (Chú ý: chuỗi dưới đây KHÔNG được chứa 3 backtick thật, nếu không chính
# message thông báo lại tự vỡ khung.)
FENCE_ESCAPED_NOTE = (
    "📄 Có bài chứa dãy 3 dấu nháy ngược liền nhau nên khối text trên phải "
    "chèn ký tự vô hình để khỏi vỡ khung. **File dưới đây là bản nguyên văn** "
    "— dùng file để copy cho chắc."
)


def _safe_filename(name: str) -> str:
    """Tên file .txt đính kèm, bỏ hết ký tự có thể gây rắc rối khi tải về."""
    cleaned = _FILENAME_SAFE.sub("_", name).strip("_")
    return f"{cleaned or 'playlist'}.txt"


def _as_file(name: str, lines: list[str]) -> discord.File:
    """Toàn bộ playlist dưới dạng file .txt — dùng khi nội dung dài quá 1
    message, để người dùng vẫn copy được một phát thay vì copy từng khối."""
    data = render_plain(lines).encode("utf-8")
    return discord.File(io.BytesIO(data), filename=_safe_filename(name))


def _render_capped(lines: list[str], char_budget: int) -> str:
    """Code block chỉ lấy phần đầu nếu danh sách dài quá ngân sách ký tự.

    Dùng cho phản hồi của /playlist add: thêm 25 bài tên dài một lúc là vượt
    giới hạn 2000 ký tự của Discord và message bị từ chối gửi.
    """
    pages = paginate(lines, per_page=len(lines) or 1, char_budget=char_budget)
    shown = pages[0]
    block = render_block(shown)
    hidden = len(lines) - len(shown)
    if hidden > 0:
        block += f"\n…và {hidden} bài nữa."
    return block


def _page_header(playlist: repo.Playlist, owner_label: str, start: int, end: int, total: int) -> str:
    """Dòng tiêu đề nằm NGOÀI code block.

    Số thứ tự bài cố ý để ở đây chứ không chen vào trong khối: khối đó chính
    là text người dùng sẽ dán cho bot nhạc, thêm "1." vào là dán xong lệnh sai.
    """
    name = discord.utils.escape_markdown(playlist.name)
    return f"🎵 **{name}** · playlist của {owner_label} · bài {start}–{end} / {total}"


class PlaylistShowView(discord.ui.View):
    """View kèm message `/playlist show`: lật trang + lấy nội dung để copy.

    Phân quyền cố ý không đều tay giữa các nút (nên KHÔNG dùng
    View.interaction_check vì nó áp cho mọi nút):
      - Lật trang / hiện tất cả: chỉ người gọi lệnh, vì 2 nút này SỬA message
        đang hiển thị — người khác bấm là người đang đọc mất chỗ.
      - Copy: mở cho tất cả. Chỉ đọc, trả về ephemeral, và chia sẻ playlist
        cho người khác copy chính là mục đích của tính năng này.
    """

    def __init__(
        self,
        playlist: repo.Playlist,
        owner_label: str,
        lines: list[str],
        page_size: int,
        invoker_id: int,
    ):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.playlist = playlist
        self.owner_label = owner_label
        self.lines = lines
        self.invoker_id = invoker_id
        self.pages = paginate(lines, per_page=page_size, char_budget=PAGE_CHAR_BUDGET)
        self.index = 0
        self.message: discord.Message | None = None

        # Playlist ngắn gọn trong 1 trang thì 3 nút điều hướng chỉ làm rối mắt.
        if len(self.pages) == 1:
            self.remove_item(self.previous_page)
            self.remove_item(self.next_page)
            self.remove_item(self.show_all)
        self._sync_buttons()

    def render(self) -> str:
        page = self.pages[self.index]
        start = sum(len(p) for p in self.pages[: self.index]) + 1
        end = start + len(page) - 1
        header = _page_header(self.playlist, self.owner_label, start, end, len(self.lines))
        if len(self.pages) > 1:
            header += f" · trang {self.index + 1}/{len(self.pages)}"
        return f"{header}\n{render_block(page)}"

    def _sync_buttons(self) -> None:
        if len(self.pages) > 1:
            self.previous_page.disabled = self.index == 0
            self.next_page.disabled = self.index >= len(self.pages) - 1

    async def _guard_navigation(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.invoker_id:
            return True
        await interaction.response.send_message(
            "Nút lật trang chỉ dành cho người gọi lệnh — mày gõ "
            "`/playlist show` để có bản của riêng mày nhé. Nút 📋 thì cứ bấm thoải mái.",
            ephemeral=True,
            allowed_mentions=NO_PING,
        )
        return False

    @discord.ui.button(label="Trước", emoji="◀", style=discord.ButtonStyle.secondary)
    async def previous_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._guard_navigation(interaction):
            return
        self.index = max(0, self.index - 1)
        self._sync_buttons()
        await interaction.response.edit_message(
            content=self.render(), view=self, allowed_mentions=NO_PING
        )

    @discord.ui.button(label="Sau", emoji="▶", style=discord.ButtonStyle.secondary)
    async def next_page(self, interaction: discord.Interaction, button: discord.ui.Button):
        if not await self._guard_navigation(interaction):
            return
        self.index = min(len(self.pages) - 1, self.index + 1)
        self._sync_buttons()
        await interaction.response.edit_message(
            content=self.render(), view=self, allowed_mentions=NO_PING
        )

    @discord.ui.button(label="Copy nội dung", emoji="📋", style=discord.ButtonStyle.primary)
    async def copy_content(self, interaction: discord.Interaction, button: discord.ui.Button):
        await send_copyable(interaction, self.playlist.name, self.lines)

    @discord.ui.button(label="Hiện tất cả", emoji="📄", style=discord.ButtonStyle.secondary)
    async def show_all(self, interaction: discord.Interaction, button: discord.ui.Button):
        """Dump toàn bộ playlist nhưng gửi EPHEMERAL, không sửa message chung:
        một cú bấm vu vơ không nên đẩy 5-6 message vào kênh của cả server."""
        if not await self._guard_navigation(interaction):
            return
        await send_full_dump(
            interaction,
            self.playlist,
            self.owner_label,
            self.lines,
            ephemeral=True,
        )

    async def on_timeout(self) -> None:
        for item in self.children:
            item.disabled = True
        if self.message is not None:
            try:
                await self.message.edit(view=self)
            except discord.HTTPException:
                pass  # message bị xoá / mất quyền sửa — không có gì phải cứu


class ConfirmDeleteView(discord.ui.View):
    """Xác nhận 2 bước cho `/playlist delete` — xoá playlist không hoàn tác
    được, nên phải hỏi lại một lần kèm số bài sẽ mất."""

    def __init__(self, db, playlist: repo.Playlist, invoker_id: int):
        super().__init__(timeout=VIEW_TIMEOUT)
        self.db = db
        self.playlist = playlist
        self.invoker_id = invoker_id
        self.origin: discord.Interaction | None = None

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id == self.invoker_id:
            return True
        await interaction.response.send_message(
            "Đây không phải playlist của mày.", ephemeral=True, allowed_mentions=NO_PING
        )
        return False

    @discord.ui.button(label="Xoá luôn", emoji="🗑️", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button):
        await repo.delete_playlist(self.db, self.playlist.id)
        name = discord.utils.escape_markdown(self.playlist.name)
        self.stop()
        await interaction.response.edit_message(
            content=f"🗑️ Đã xoá playlist **{name}** cùng {self.playlist.item_count} bài trong đó.",
            view=None,
            allowed_mentions=NO_PING,
        )

    @discord.ui.button(label="Thôi", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button):
        name = discord.utils.escape_markdown(self.playlist.name)
        self.stop()
        await interaction.response.edit_message(
            content=f"Ok, giữ nguyên playlist **{name}**.",
            view=None,
            allowed_mentions=NO_PING,
        )

    async def on_timeout(self) -> None:
        if self.origin is None:
            return
        try:
            await self.origin.edit_original_response(
                content="Hết thời gian xác nhận, không xoá gì cả.",
                view=None,
                allowed_mentions=NO_PING,
            )
        except discord.HTTPException:
            pass


async def send_copyable(
    interaction: discord.Interaction, playlist_name: str, lines: list[str]
) -> None:
    """Gửi ephemeral chứa ĐÚNG text thô của playlist để người dùng copy.

    Không header, không chú thích, không số thứ tự — bôi chọn cả khối là dán
    được ngay cho bot nhạc. Dài quá 1 message thì chia nhiều khối và đính kèm
    file .txt đầy đủ (Discord chặn cứng 2000 ký tự/message).
    """
    if not lines:
        await interaction.response.send_message(
            "Playlist này đang trống, chưa có gì để copy.",
            ephemeral=True,
            allowed_mentions=NO_PING,
        )
        return

    chunks = chunk_for_messages(lines, COPY_CHAR_BUDGET)
    escaped = has_fence(lines)

    await interaction.response.send_message(
        chunks[0], ephemeral=True, allowed_mentions=NO_PING
    )
    for chunk in chunks[1:]:
        await interaction.followup.send(chunk, ephemeral=True, allowed_mentions=NO_PING)

    # File .txt là bản NGUYÊN VĂN (render_plain, không qua escape). Đính kèm
    # trong 2 trường hợp: nội dung dài hơn 1 message, hoặc có dòng chứa dãy 3
    # backtick nên khối trên đã phải chèn ký tự vô hình để khỏi vỡ — lúc đó
    # khối hiển thị không còn khớp từng ký tự với dữ liệu gốc nữa.
    if len(chunks) > 1 or escaped:
        await interaction.followup.send(
            FENCE_ESCAPED_NOTE if escaped else FULL_FILE_NOTE,
            file=_as_file(playlist_name, lines),
            ephemeral=True,
            allowed_mentions=NO_PING,
        )


async def send_full_dump(
    interaction: discord.Interaction,
    playlist: repo.Playlist,
    owner_label: str,
    lines: list[str],
    ephemeral: bool,
) -> None:
    """In TOÀN BỘ playlist, bỏ qua phân trang.

    Vừa 1 message thì gửi gọn 1 message kèm nút copy; không vừa thì gửi nhiều
    message nối tiếp và đính kèm file .txt đầy đủ ở message cuối.
    """
    header = _page_header(playlist, owner_label, 1, len(lines), len(lines))
    chunks = chunk_for_messages(lines, PAGE_CHAR_BUDGET)

    if len(chunks) == 1:
        view = PlaylistShowView(
            playlist=playlist,
            owner_label=owner_label,
            lines=lines,
            page_size=len(lines),
            invoker_id=interaction.user.id,
        )
        await interaction.response.send_message(
            f"{header}\n{chunks[0]}",
            view=view,
            ephemeral=ephemeral,
            allowed_mentions=NO_PING,
        )
        if not ephemeral:
            view.message = await interaction.original_response()
        return

    await interaction.response.send_message(
        f"{header} · chia {len(chunks)} phần\n{chunks[0]}",
        ephemeral=ephemeral,
        allowed_mentions=NO_PING,
    )
    for chunk in chunks[1:-1]:
        await interaction.followup.send(
            chunk, ephemeral=ephemeral, allowed_mentions=NO_PING
        )
    await interaction.followup.send(
        chunks[-1],
        file=_as_file(playlist.name, lines),
        ephemeral=ephemeral,
        allowed_mentions=NO_PING,
    )


class PlaylistCog(commands.Cog):
    """Nhóm lệnh /playlist: create, add, remove, delete, show, list."""

    # guild_only=True: playlist được phân vùng theo (guild_id, user_id) nên
    # gọi trong DM là vô nghĩa — để Discord chặn sẵn, đỡ phải tự kiểm tra
    # guild is None ở từng lệnh.
    playlist = app_commands.Group(
        name="playlist",
        description="Quản lý playlist nhạc của riêng bạn (dùng với bot nhạc của server)",
        guild_only=True,
    )

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @property
    def db(self):
        return self.bot.db

    # ------------------------------------------------------------------
    # Helper dùng chung
    # ------------------------------------------------------------------

    async def _autocomplete_name(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        """Gợi ý tên playlist — đây là thứ bù lại cho việc Discord không cho
        đặt tên playlist ở giữa đường dẫn lệnh: người dùng không phải nhớ tên.

        Nếu lệnh có option `cua` (xem playlist người khác) và option đó đã
        được điền thì gợi ý theo playlist của NGƯỜI ĐÓ, không phải của mình.
        """
        if interaction.guild is None:
            return []

        target = getattr(interaction.namespace, "cua", None)
        target_id = target.id if isinstance(target, (discord.User, discord.Member)) else interaction.user.id

        try:
            playlists = await repo.list_playlists(self.db, interaction.guild.id, target_id)
        except Exception:  # noqa: BLE001 - autocomplete lỗi thì trả rỗng, đừng làm vỡ ô nhập
            return []

        needle = name_key(current)
        matched = [p for p in playlists if needle in name_key(p.name)]
        return [
            app_commands.Choice(name=f"{p.name} ({p.item_count} bài)", value=p.name)
            for p in matched[:AUTOCOMPLETE_LIMIT]
        ]

    async def _resolve(
        self, interaction: discord.Interaction, ten: str, owner_id: int
    ) -> repo.Playlist | None:
        """Validate tên + tìm playlist. Tự trả lời lỗi và trả None nếu không có.

        Khi không tìm thấy thì liệt kê luôn các playlist đang có của chủ sở
        hữu — người dùng gõ sai tên mà bot chỉ nói "không tìm thấy" thì họ
        không biết đi tiếp bằng cách nào.
        """
        try:
            name = validate_name(ten)
        except PlaylistFormatError as exc:
            await interaction.response.send_message(
                f"❌ {exc}", ephemeral=True, allowed_mentions=NO_PING
            )
            return None

        playlist = await repo.get_playlist(self.db, interaction.guild.id, owner_id, name)
        if playlist is not None:
            return playlist

        is_self = owner_id == interaction.user.id
        existing = await repo.list_playlists(self.db, interaction.guild.id, owner_id)
        if existing:
            names = ", ".join(f"**{discord.utils.escape_markdown(p.name)}**" for p in existing[:10])
            hint = f"\nHiện có: {names}"
        elif is_self:
            hint = "\nMày chưa có playlist nào — tạo bằng `/playlist create`."
        else:
            hint = "\nNgười này chưa có playlist nào."

        await interaction.response.send_message(
            f"❌ Không tìm thấy playlist **{discord.utils.escape_markdown(name)}**.{hint}",
            ephemeral=True,
            allowed_mentions=NO_PING,
        )
        return None

    # ------------------------------------------------------------------
    # Lệnh
    # ------------------------------------------------------------------

    @playlist.command(name="create", description="Tạo một playlist mới của riêng bạn")
    @app_commands.describe(ten=f"Tên playlist, ví dụ: Chill tối 🎵 (tối đa {MAX_NAME_LENGTH} ký tự)")
    async def create(self, interaction: discord.Interaction, ten: str):
        try:
            name = validate_name(ten)
        except PlaylistFormatError as exc:
            await interaction.response.send_message(
                f"❌ {exc}", ephemeral=True, allowed_mentions=NO_PING
            )
            return

        total = await repo.count_playlists(self.db, interaction.guild.id, interaction.user.id)
        if total >= MAX_PLAYLISTS_PER_USER:
            await interaction.response.send_message(
                f"❌ Mày đã có {total} playlist rồi, tối đa {MAX_PLAYLISTS_PER_USER}. "
                "Xoá bớt bằng `/playlist delete` trước đã.",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        playlist = await repo.create_playlist(
            self.db, interaction.guild.id, interaction.user.id, name
        )
        safe_name = discord.utils.escape_markdown(name)
        if playlist is None:
            await interaction.response.send_message(
                f"❌ Mày đã có playlist tên **{safe_name}** rồi (tên không phân biệt "
                "hoa thường và dấu). Đặt tên khác đi.",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        await interaction.response.send_message(
            f"✅ Đã tạo playlist **{safe_name}**.\n"
            f"Thêm bài: `/playlist add ten:{name} bai:Túy Âm`",
            ephemeral=True,
            allowed_mentions=NO_PING,
        )

    @playlist.command(name="add", description="Thêm bài vào playlist của bạn")
    @app_commands.describe(
        ten="Playlist cần thêm vào",
        bai='Tên bài hoặc "m!play Túy Âm". Nhiều bài thì cách nhau bằng dấu |',
    )
    @app_commands.autocomplete(ten=_autocomplete_name)
    async def add(self, interaction: discord.Interaction, ten: str, bai: str):
        playlist = await self._resolve(interaction, ten, interaction.user.id)
        if playlist is None:
            return

        if playlist.item_count >= MAX_ITEMS_PER_PLAYLIST:
            await interaction.response.send_message(
                f"❌ Playlist này đã đủ {MAX_ITEMS_PER_PLAYLIST} bài, không thêm được nữa.",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        raw_entries = split_entries(bai)
        if not raw_entries:
            await interaction.response.send_message(
                f'❌ Chưa nhập bài nào. Ví dụ: `bai:Túy Âm` hoặc `bai:{MUSIC_PREFIX} Túy Âm`',
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return
        if len(raw_entries) > MAX_ADD_PER_CALL:
            await interaction.response.send_message(
                f"❌ Một lần chỉ thêm được tối đa {MAX_ADD_PER_CALL} bài "
                f"(mày nhập {len(raw_entries)}). Chia ra vài lần gọi nhé.",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        # Dòng lỗi được báo riêng chứ không làm hỏng cả lệnh: 1 dòng sai không
        # nên làm mất 24 dòng còn lại mà người dùng đã gõ.
        entries: list[str] = []
        invalid: list[str] = []
        for raw in raw_entries:
            try:
                entries.append(normalize_entry(raw))
            except PlaylistFormatError as exc:
                invalid.append(f"`{raw[:60]}` — {exc}")

        outcome = (
            await repo.add_items(self.db, playlist.id, entries, MAX_ITEMS_PER_PLAYLIST)
            if entries
            else repo.AddOutcome()
        )

        total = playlist.item_count + len(outcome.added)
        parts: list[str] = []
        if outcome.added:
            parts.append(
                f"✅ Đã thêm {len(outcome.added)} bài vào "
                f"**{discord.utils.escape_markdown(playlist.name)}** (tổng {total} bài):\n"
                + _render_capped(outcome.added, 1200)
            )
        else:
            parts.append("Không thêm được bài nào mới.")
        if outcome.duplicates:
            parts.append(f"↩️ Đã có sẵn, bỏ qua {len(outcome.duplicates)} bài: "
                         + ", ".join(f"`{e}`" for e in outcome.duplicates[:5])
                         + ("…" if len(outcome.duplicates) > 5 else ""))
        if outcome.rejected_full:
            parts.append(
                f"⚠️ Đầy playlist (trần {MAX_ITEMS_PER_PLAYLIST} bài), "
                f"{len(outcome.rejected_full)} bài không vào được."
            )
        if invalid:
            parts.append("❌ Bỏ qua dòng không hợp lệ:\n" + "\n".join(invalid[:5]))

        await interaction.response.send_message(
            "\n\n".join(parts)[:2000], ephemeral=True, allowed_mentions=NO_PING
        )

    @playlist.command(name="remove", description="Xoá một bài khỏi playlist của bạn")
    @app_commands.describe(
        ten="Playlist cần xoá bài",
        bai='Tên bài / "m!play ..." để so khớp, hoặc số thứ tự bài trong playlist',
    )
    @app_commands.autocomplete(ten=_autocomplete_name)
    async def remove(self, interaction: discord.Interaction, ten: str, bai: str):
        playlist = await self._resolve(interaction, ten, interaction.user.id)
        if playlist is None:
            return

        raw = bai.strip()
        removed: str | None = None

        # So khớp theo NỘI DUNG trước, chỉ coi input là số thứ tự khi không
        # khớp bài nào — nếu không thì playlist có bài tên đúng là "3" sẽ
        # không bao giờ xoá được bằng cách gõ tên nó.
        try:
            normalized = normalize_entry(raw)
        except PlaylistFormatError as exc:
            if not raw.isdigit():
                await interaction.response.send_message(
                    f"❌ {exc}", ephemeral=True, allowed_mentions=NO_PING
                )
                return
        else:
            removed = await repo.remove_item_by_key(
                self.db, playlist.id, entry_key(normalized)
            )

        if removed is None and raw.isdigit():
            removed = await repo.remove_item_at_index(self.db, playlist.id, int(raw))

        safe_name = discord.utils.escape_markdown(playlist.name)
        if removed is not None:
            left = await repo.count_items(self.db, playlist.id)
            await interaction.response.send_message(
                f"🗑️ Đã xoá khỏi **{safe_name}** (còn {left} bài):\n{render_block([removed])}",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        # Không khớp thì KHÔNG đoán rồi xoá hộ — chỉ gợi ý bài gần giống.
        items = await repo.get_items(self.db, playlist.id)
        message = f"Không tìm thấy bài này trong **{safe_name}**, không xoá gì cả."
        suggestions = self._close_matches(raw, items)
        if suggestions:
            message += "\nÝ mày là một trong mấy bài này?\n" + render_block(suggestions)
        await interaction.response.send_message(
            message, ephemeral=True, allowed_mentions=NO_PING
        )

    @staticmethod
    def _close_matches(raw: str, items: list[str]) -> list[str]:
        """Tìm tối đa SUGGESTION_COUNT bài gần giống input (so trên khoá đã bỏ dấu)."""
        if not items:
            return []
        by_key = {entry_key(content): content for content in items}
        keys = difflib.get_close_matches(
            entry_key(raw), list(by_key), n=SUGGESTION_COUNT, cutoff=0.6
        )
        return [by_key[key] for key in keys]

    @playlist.command(name="delete", description="Xoá hẳn một playlist của bạn")
    @app_commands.describe(ten="Playlist cần xoá")
    @app_commands.autocomplete(ten=_autocomplete_name)
    async def delete(self, interaction: discord.Interaction, ten: str):
        playlist = await self._resolve(interaction, ten, interaction.user.id)
        if playlist is None:
            return

        view = ConfirmDeleteView(self.db, playlist, interaction.user.id)
        await interaction.response.send_message(
            f"⚠️ Xoá playlist **{discord.utils.escape_markdown(playlist.name)}** "
            f"cùng {playlist.item_count} bài trong đó? Không hoàn tác được đâu.",
            view=view,
            ephemeral=True,
            allowed_mentions=NO_PING,
        )
        view.origin = interaction

    @playlist.command(name="show", description="Xem nội dung playlist (kèm nút copy)")
    @app_commands.describe(
        ten="Playlist cần xem",
        so_luong=f"Số bài hiển thị mỗi trang (mặc định {DEFAULT_PAGE_SIZE})",
        tat_ca="Hiện toàn bộ playlist, bỏ qua phân trang",
        cua="Xem playlist của thành viên khác (mặc định là của bạn)",
    )
    @app_commands.autocomplete(ten=_autocomplete_name)
    async def show(
        self,
        interaction: discord.Interaction,
        ten: str,
        so_luong: app_commands.Range[int, 1, 500] = DEFAULT_PAGE_SIZE,
        tat_ca: bool = False,
        cua: discord.Member | None = None,
    ):
        owner = cua or interaction.user
        playlist = await self._resolve(interaction, ten, owner.id)
        if playlist is None:
            return

        lines = await repo.get_items(self.db, playlist.id)
        safe_name = discord.utils.escape_markdown(playlist.name)
        if not lines:
            await interaction.response.send_message(
                f"Playlist **{safe_name}** đang trống.\n"
                f"Thêm bài: `/playlist add ten:{playlist.name} bai:Túy Âm`",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        owner_label = discord.utils.escape_markdown(owner.display_name)

        if tat_ca:
            await send_full_dump(interaction, playlist, owner_label, lines, ephemeral=False)
            return

        view = PlaylistShowView(
            playlist=playlist,
            owner_label=owner_label,
            lines=lines,
            page_size=so_luong,
            invoker_id=interaction.user.id,
        )
        await interaction.response.send_message(
            content=view.render(), view=view, allowed_mentions=NO_PING
        )
        view.message = await interaction.original_response()

    @playlist.command(name="list", description="Liệt kê các playlist của bạn trong server này")
    async def list_mine(self, interaction: discord.Interaction):
        playlists = await repo.list_playlists(
            self.db, interaction.guild.id, interaction.user.id
        )
        if not playlists:
            await interaction.response.send_message(
                "Mày chưa có playlist nào ở server này. Tạo bằng "
                "`/playlist create ten:Chill tối`.",
                ephemeral=True,
                allowed_mentions=NO_PING,
            )
            return

        rows = []
        for index, p in enumerate(playlists, start=1):
            name = discord.utils.escape_markdown(p.name)
            rows.append(
                f"{index}. **{name}** — {p.item_count} bài · cập nhật {self._relative(p.updated_at)}"
            )
        await interaction.response.send_message(
            f"🎵 Playlist của mày ({len(playlists)}/{MAX_PLAYLISTS_PER_USER}):\n"
            + "\n".join(rows)[:1800],
            ephemeral=True,
            allowed_mentions=NO_PING,
        )

    @staticmethod
    def _relative(iso_timestamp: str) -> str:
        """Timestamp ISO -> dạng tương đối của Discord (<t:...:R>), để mỗi
        người xem thấy theo đúng múi giờ của họ."""
        try:
            moment = datetime.fromisoformat(iso_timestamp)
        except ValueError:
            return "không rõ"
        return discord.utils.format_dt(moment, "R")


async def setup(bot: commands.Bot):
    await bot.add_cog(PlaylistCog(bot))
