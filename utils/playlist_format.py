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
import unicodedata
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

# Tên playlist 64 ký tự là để vừa nhãn autocomplete của Discord: nhãn gợi ý
# là "<tên> (<n> bài)" và Discord chặn cứng nhãn ở 100 ký tự.
MAX_NAME_LENGTH = 64
MAX_ENTRY_LENGTH = 200

# Tách nhiều bài trong 1 lần nhập: theo newline hoặc dấu |. Ô nhập của slash
# command là 1 dòng (không gõ được Enter) nên dấu | là cách khả thi duy nhất
# để thêm nhiều bài một lượt; vẫn hỗ trợ newline cho trường hợp dán từ ngoài.
_SPLIT_PATTERN = re.compile(r"[\n|]+")

# Dấu | là KÝ HIỆU DUY NHẤT có nghĩa đặc biệt khi nhập. Để nó vẫn không bị
# "chặn", gõ \| là lấy được dấu | nguyên văn vào tên bài. Chỗ giữ tạm dùng
# \x00 — an toàn vì _sanitize() đã dọn sạch mọi ký tự điều khiển, nên không
# bao giờ đụng dữ liệu thật của người dùng.
_ESCAPED_PIPE = "\\|"
_PIPE_PLACEHOLDER = "\x00"

_WHITESPACE_PATTERN = re.compile(r"\s+")

# Dãy 3 backtick trở lên: đúng chuỗi đóng/mở code block của Discord, lọt vào
# giữa nội dung là vỡ khối đang in. Không chặn ở input (dữ liệu lưu nguyên
# văn), chỉ chèn ký tự vô hình lúc RENDER — xem _escape_fence().
_FENCE_PATTERN = re.compile(r"`{3,}")

# Zero-width space dùng để cắt dãy backtick cho Discord không coi đó là
# chuỗi đóng code block. Viết bằng chr() thay vì dán ký tự thật vào source,
# để người đọc file này còn thấy là nó tồn tại.
_ZERO_WIDTH = chr(0x200B)


class PlaylistFormatError(ValueError):
    """Input của người dùng không hợp lệ. Message đã là tiếng Việt, cog chỉ
    cần hiển thị thẳng cho người dùng chứ không phải dịch lại."""


def _collapse(raw: str) -> str:
    """Gộp mọi khoảng trắng liên tiếp thành 1 space, trim 2 đầu."""
    return _WHITESPACE_PATTERN.sub(" ", raw).strip()


def _sanitize(raw: str) -> str:
    """KHÔNG bỏ bất kỳ ký hiệu nào — dấu câu, emoji, backtick, chữ của mọi
    ngôn ngữ đều được giữ nguyên y như người dùng nhập.

    Việc duy nhất hàm này làm: đổi **ký tự điều khiển** (newline, tab,
    \\x00...) thành khoảng trắng rồi để _collapse() gộp lại. Đây không phải
    chặn ký hiệu mà là giữ đúng định dạng "mỗi bài một dòng": một dấu newline
    lọt vào giữa tên bài là dòng đó bị tách làm hai, dán sang bot nhạc thành
    2 lệnh sai. Đổi chứ không bỏ hẳn, vì bỏ hẳn thì "Bài A\\nBài B" dính liền
    thành "Bài ABài B".

    Riêng dãy ``` thì được xử lý ở tầng HIỂN THỊ (xem _escape_fence), không
    phải ở đây — dữ liệu lưu trong DB luôn là nguyên văn.
    """
    return "".join(
        " " if unicodedata.category(char) == "Cc" else char for char in raw
    )


def validate_name(raw: str) -> str:
    """Kiểm tra + trả về tên playlist đã chuẩn hoá khoảng trắng.

    Cố ý KHÔNG giới hạn ký hiệu: "Lofi 2.0", "K-Pop & US-UK", "Chill: tập 1",
    "Nhạc 🎵", "a`b`c" đều hợp lệ. Hai thứ duy nhất bị chặn là tên rỗng và
    tên quá dài — đều là giới hạn độ dài, không phải giới hạn ký hiệu.

    Lưu ý cho người gọi: tên playlist do người dùng tự đặt nên có thể chứa
    "@everyone"; mọi message in tên ra PHẢI gửi kèm AllowedMentions.none()
    (xem NO_PING trong cogs/playlist.py) — escape_markdown không chặn mention.
    """
    name = _collapse(_sanitize(raw))
    if not name:
        raise PlaylistFormatError("Tên playlist không được để trống.")
    if len(name) > MAX_NAME_LENGTH:
        raise PlaylistFormatError(
            f"Tên playlist dài quá ({len(name)} ký tự), tối đa {MAX_NAME_LENGTH} ký tự."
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
    query = _collapse(_sanitize(strip_prefix(raw)))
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
    """Tách input thành danh sách bài thô (chưa chuẩn hoá), bỏ phần tử rỗng.

    Tách theo dấu | và newline. Bài nào có dấu | trong chính tên nó thì gõ
    `\\|` để lấy dấu | nguyên văn — nhờ vậy không ký hiệu nào bị chặn hẳn,
    trong khi vẫn giữ được cách thêm nhiều bài trong 1 lần gọi.
    """
    protected = raw.replace(_ESCAPED_PIPE, _PIPE_PLACEHOLDER)
    parts = (p.strip() for p in _SPLIT_PATTERN.split(protected))
    return [part.replace(_PIPE_PLACEHOLDER, "|") for part in parts if part]


def _escape_fence(line: str) -> str:
    """Chèn ký tự vô hình vào giữa dãy 3+ backtick để nó không đóng code block.

    Chỉ đụng tới dãy 3 backtick trở lên — 1 hay 2 backtick nằm trong code
    block là vô hại nên được giữ NGUYÊN VĂN, tức tên bài kiểu "Don`t" vẫn copy
    ra đúng từng ký tự. Dữ liệu trong DB không bao giờ bị sửa, đây thuần là
    chuyện hiển thị.
    """
    return _FENCE_PATTERN.sub(lambda match: _ZERO_WIDTH.join(match.group()), line)


def has_fence(contents: Sequence[str]) -> bool:
    """Có dòng nào chứa dãy 3+ backtick (tức sẽ bị _escape_fence can thiệp)?

    Caller dùng cái này để biết khi nào cần đính kèm thêm file .txt — file là
    bản nguyên văn 100%, không qua escape, nên vẫn có đường copy chính xác.
    """
    return any(_FENCE_PATTERN.search(line) for line in contents)


def render_block(contents: Sequence[str]) -> str:
    """Bọc danh sách bài trong code block, mỗi bài đúng 1 dòng.

    Cố ý dùng code block KHÔNG khai báo ngôn ngữ và KHÔNG thêm số thứ tự:
    client Discord hiện nút copy sẵn ở góc code block, và thứ người dùng copy
    phải là lệnh nguyên văn — chèn "1." vào là dán xong lệnh sai hết.
    """
    body = "\n".join(_escape_fence(line) for line in contents)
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
