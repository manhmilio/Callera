"""Chuẩn hoá và trình bày nội dung playlist (dùng bởi cogs/playlist.py).

Toàn bộ file này là hàm THUẦN — không import discord, không chạm DB — vì đây
là phần có nhiều edge case nhất của tính năng playlist (bóc prefix, so khớp
bỏ dấu, cắt trang theo giới hạn 2000 ký tự của Discord). Để thuần thì test
lại bằng REPL rất nhanh, không cần dựng cả bot.

Quy ước dữ liệu: mỗi bài trong playlist được lưu dưới dạng MỘT DÒNG LỆNH
HOÀN CHỈNH của bot nhạc, ví dụ `m!play Túy Âm`. Người dùng gõ thiếu/khác
prefix thì normalize_entry() tự quy về dạng chuẩn, nên nội dung playlist luôn
dán được thẳng vào chat cho bot nhạc chạy.
"""

import re
from collections.abc import Sequence

from .text import normalize_text

# Prefix chuẩn của bot nhạc đang dùng trong server (Jockie Music: `m!play`).
# Đổi bot nhạc thì sửa đúng 1 chỗ này (hoặc truyền từ config vào).
MUSIC_PREFIX = "m!play"

# Các prefix được CHẤP NHẬN khi người dùng nhập, sẽ bị bóc ra rồi gắn lại
# bằng MUSIC_PREFIX. Thứ tự QUAN TRỌNG: phải xếp dài trước ngắn, vì vòng lặp
# dừng ở prefix khớp đầu tiên ("m!p" mà xếp trước "m!play" thì "m!play X" sẽ
# bị bóc sai thành "lay X").
# Cố ý KHÔNG nhận prefix "play" trần: nhiều bài hát bắt đầu bằng chữ Play
# ("Play With Fire"), bóc đi là mất tên bài.
ACCEPTED_PREFIXES = ("m!play", "m!p", "m!", "!play", "!p", "/play", "/p")

MAX_NAME_LENGTH = 32
MAX_ENTRY_LENGTH = 200

# Tên playlist: chỉ chữ (có dấu tiếng Việt), số, khoảng trắng, gạch ngang,
# gạch dưới. \w ở chế độ unicode đã bao gồm chữ có dấu và dấu gạch dưới.
_NAME_PATTERN = re.compile(r"[\w \-]+", re.UNICODE)

# Tách nhiều bài trong 1 lần nhập: theo newline hoặc dấu |. Ô nhập của slash
# command là 1 dòng (không gõ được Enter) nên dấu | là cách khả thi duy nhất
# để thêm nhiều bài một lượt; vẫn hỗ trợ newline cho trường hợp dán từ ngoài.
_SPLIT_PATTERN = re.compile(r"[\n|]+")

_WHITESPACE_PATTERN = re.compile(r"\s+")


class PlaylistFormatError(ValueError):
    """Input của người dùng không hợp lệ. Message đã là tiếng Việt, cog chỉ
    cần hiển thị thẳng cho người dùng chứ không phải dịch lại."""


def _collapse(raw: str) -> str:
    """Gộp mọi khoảng trắng liên tiếp thành 1 space, trim 2 đầu."""
    return _WHITESPACE_PATTERN.sub(" ", raw).strip()


def _strip_backticks(raw: str) -> str:
    """Bỏ dấu backtick khỏi input người dùng.

    Nội dung playlist được hiển thị trong code block 3 backtick; để lọt 1 dấu
    backtick vào là vỡ cả khối, mà khối đó chính là thứ người dùng copy đi
    dán — vỡ khối nghĩa là copy ra lệnh sai.
    """
    return raw.replace("`", "")


def validate_name(raw: str) -> str:
    """Kiểm tra + trả về tên playlist đã chuẩn hoá khoảng trắng.

    Raise PlaylistFormatError kèm thông báo tiếng Việt nếu tên không hợp lệ.
    """
    name = _collapse(_strip_backticks(raw))
    if not name:
        raise PlaylistFormatError("Tên playlist không được để trống.")
    if len(name) > MAX_NAME_LENGTH:
        raise PlaylistFormatError(
            f"Tên playlist dài quá ({len(name)} ký tự), tối đa {MAX_NAME_LENGTH} ký tự."
        )
    if not _NAME_PATTERN.fullmatch(name):
        raise PlaylistFormatError(
            "Tên playlist chỉ được dùng chữ, số, khoảng trắng, gạch ngang và "
            "gạch dưới (không emoji, không ký tự đặc biệt)."
        )
    return name


def name_key(name: str) -> str:
    """Khoá so khớp tên playlist: bỏ dấu + lowercase.

    Nhờ khoá này mà "Chill Tối" và "chill toi" được coi là CÙNG một playlist —
    người dùng không bị tạo ra 2 playlist gần như trùng tên rồi tự lẫn.
    """
    return normalize_text(name)


def strip_prefix(raw: str) -> str:
    """Bóc prefix bot nhạc (nếu có) khỏi đầu chuỗi, trả về phần tên bài.

    Chỉ bóc khi prefix đứng riêng thành 1 token (phía sau là khoảng trắng hoặc
    hết chuỗi), nên "m!playlist của tao" KHÔNG bị bóc thành "list của tao".
    """
    text = raw.strip()
    lowered = text.lower()
    for prefix in ACCEPTED_PREFIXES:
        if not lowered.startswith(prefix):
            continue
        rest = text[len(prefix) :]
        if rest and not rest[0].isspace():
            continue  # dính liền chữ khác -> không phải prefix, giữ nguyên
        return rest.strip()
    return text


def normalize_entry(raw: str) -> str:
    """Quy mọi biến thể người dùng nhập về đúng 1 dòng `m!play <tên bài>`.

    Ví dụ, cả 4 input dưới đây đều cho ra `m!play Túy Âm`:
        "m!play Túy Âm" / "Túy Âm" / "M!PLAY  Túy   Âm" / "m!p Túy Âm"
    """
    query = _collapse(_strip_backticks(strip_prefix(raw)))
    if not query:
        raise PlaylistFormatError(
            f"Thiếu tên bài hát — nhập dạng `{MUSIC_PREFIX} Túy Âm` hoặc gõ luôn tên bài."
        )
    entry = f"{MUSIC_PREFIX} {query}"
    if len(entry) > MAX_ENTRY_LENGTH:
        raise PlaylistFormatError(
            f"Dòng này dài quá ({len(entry)} ký tự), tối đa {MAX_ENTRY_LENGTH} ký tự: "
            f"`{entry[:60]}...`"
        )
    return entry


def entry_key(content: str) -> str:
    """Khoá so khớp một bài: bỏ prefix, bỏ dấu, lowercase.

    Dùng cho cả chống trùng lúc add lẫn so khớp lúc remove — nhờ vậy
    `m!play tuy am` xoá được bài đã lưu là `m!play Túy Âm`.
    """
    return normalize_text(strip_prefix(content))


def split_entries(raw: str) -> list[str]:
    """Tách input thành danh sách bài thô (chưa chuẩn hoá), bỏ phần tử rỗng."""
    return [part for part in (p.strip() for p in _SPLIT_PATTERN.split(raw)) if part]


def render_block(contents: Sequence[str]) -> str:
    """Bọc danh sách bài trong code block, mỗi bài đúng 1 dòng.

    Cố ý dùng code block KHÔNG khai báo ngôn ngữ và KHÔNG thêm số thứ tự:
    client Discord hiện nút copy sẵn ở góc code block, và thứ người dùng copy
    phải là lệnh nguyên văn — chèn "1." vào là dán xong lệnh sai hết.
    """
    body = "\n".join(contents)
    return f"```\n{body}\n```"


def render_plain(contents: Sequence[str]) -> str:
    """Nội dung thô không bọc code block — dùng cho file .txt đính kèm."""
    return "\n".join(contents)


def paginate(contents: Sequence[str], per_page: int, char_budget: int) -> list[list[str]]:
    """Cắt danh sách bài thành các trang, chặn theo CẢ số dòng LẪN số ký tự.

    Phải chặn 2 chiều vì giới hạn thật của Discord là 2000 ký tự/message chứ
    không phải số dòng: 20 bài tên ngắn thì vừa thoải mái, nhưng 20 bài tên
    dài là tràn message và Discord từ chối gửi.

    Luôn trả về ít nhất 1 trang (trang rỗng nếu playlist trống) để caller
    không phải xử lý riêng trường hợp list rỗng.
    """
    pages: list[list[str]] = []
    current: list[str] = []
    current_len = 0

    for line in contents:
        cost = len(line) + 1  # +1 cho ký tự newline
        too_many_lines = len(current) >= per_page
        too_many_chars = current_len + cost > char_budget
        if current and (too_many_lines or too_many_chars):
            pages.append(current)
            current = []
            current_len = 0
        current.append(line)
        current_len += cost

    if current:
        pages.append(current)
    return pages or [[]]


def chunk_for_messages(contents: Sequence[str], char_budget: int) -> list[str]:
    """Chia nội dung thành các code block vừa giới hạn 1 message của Discord.

    Dùng khi dump toàn bộ playlist dài: trả về nhiều khối, caller gửi lần lượt.
    """
    return [render_block(page) for page in paginate(contents, per_page=len(contents) or 1, char_budget=char_budget)]
