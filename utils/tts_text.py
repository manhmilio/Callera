"""Chuyển câu trả lời của AI thành text ĐỌC ĐƯỢC cho TTS.

Vì sao cần file này: câu trả lời từ QAAggregator là markdown dành cho mắt
người đọc — `**in đậm**`, bullet `-`, code block, link, emoji. Đưa nguyên
chuỗi đó cho TTS thì nó đọc ra "dấu sao dấu sao in đậm dấu sao dấu sao",
đọc cả URL dài, đọc cả tên emoji. Nghe là bỏ luôn tính năng.

Nguyên tắc: dữ liệu gốc KHÔNG bị sửa. `answer` vẫn được gửi nguyên văn vào
embed cho người đọc; hàm ở đây chỉ tạo ra một BẢN SAO để đọc. Giống cách
utils/playlist_format.py xử lý dãy backtick ở tầng render chứ không ở tầng
lưu.
"""

from __future__ import annotations

import re

# Giới hạn độ dài bản đọc. 700 ký tự ≈ 45-60 giây giọng Chirp 3 HD ở
# speakingRate 1.0 — đủ dài để trả lời trọn ý, đủ ngắn để không ai phải ngồi
# nghe bot độc thoại trong voice.
#
# ĐÁNH ĐỔI ĐÃ BIẾT: đây là cắt bản text có sẵn, không phải sinh riêng một
# câu trả lời ngắn. Lợi là không tốn thêm 1 request LLM và không thêm độ trễ
# vào đúng lúc người dùng đang chờ; dở là câu trả lời dài bị cắt cụt ý. Nếu
# sau này thấy cụt nhiều quá thì hướng đúng là cho AskCog gọi LLM sinh riêng
# một bản "để nói", chứ không phải nâng số này lên.
MAX_SPEECH_LENGTH = 700

# Code block ``` ... ``` : đọc code thành tiếng là vô nghĩa, bỏ hẳn cả khối.
_CODE_BLOCK = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE = re.compile(r"`([^`]*)`")

# Link markdown [chữ](url) -> giữ lại chữ, bỏ url. URL trần thì bỏ luôn,
# vì đọc "https hai chấm gạch chéo gạch chéo..." là thảm hoạ.
_MD_LINK = re.compile(r"\[([^\]]+)\]\([^)]*\)")
_BARE_URL = re.compile(r"https?://\S+")

# Dấu nhấn markdown: ** __ * _ ~~ — bỏ ký hiệu, giữ chữ bên trong.
_EMPHASIS = re.compile(r"(\*\*|__|~~|\*|_)")

# Heading (#, ##...) và ký hiệu bullet đầu dòng (-, *, +, 1.).
_HEADING = re.compile(r"^\s{0,3}#{1,6}\s*", re.MULTILINE)
_BULLET = re.compile(r"^\s*([-*+]|\d+[.)])\s+", re.MULTILINE)
_BLOCKQUOTE = re.compile(r"^\s*>\s?", re.MULTILINE)

# Emoji + ký hiệu hình: TTS hoặc đọc tên emoji ra tiếng, hoặc im bặt giữa
# câu. Bỏ sạch theo DẢI UNICODE thay vì liệt kê từng cái.
_EMOJI = re.compile(
    "["
    "\U0001f000-\U0001faff"  # emoji, pictograph, symbol bổ sung
    "\U00002600-\U000027bf"  # misc symbols + dingbats
    "\U0000fe00-\U0000fe0f"  # variation selector
    "\U0001f1e6-\U0001f1ff"  # cờ các nước
    "\U00002190-\U000021ff"  # mũi tên
    "]+",
    flags=re.UNICODE,
)

# Custom emoji của Discord: <:ten:123> / <a:ten:123>, và mention <@123>,
# <#123>, <@&123> — đọc ra toàn số, phải bỏ.
_DISCORD_TOKEN = re.compile(r"<a?:\w+:\d+>|<[@#][!&]?\d+>")

_WHITESPACE = re.compile(r"\s+")

# Khoảng trắng đứng trước dấu câu — xem chú thích trong strip_for_speech().
_SPACE_BEFORE_PUNCT = re.compile(r"\s+([.,;:!?…])")

# Cắt ở ranh giới câu: ưu tiên . ! ? rồi mới tới , ; và khoảng trắng.
_SENTENCE_END = re.compile(r"[.!?…]")


def strip_for_speech(raw: str) -> str:
    """Bỏ markdown/emoji/link khỏi text để TTS đọc nghe tự nhiên."""
    text = _CODE_BLOCK.sub(" ", raw)
    text = _INLINE_CODE.sub(r"\1", text)
    text = _MD_LINK.sub(r"\1", text)
    text = _BARE_URL.sub(" ", text)
    text = _DISCORD_TOKEN.sub(" ", text)
    text = _HEADING.sub("", text)
    text = _BLOCKQUOTE.sub("", text)
    # Bullet thành ". " để TTS ngắt nhịp giữa các gạch đầu dòng, thay vì
    # đọc dính liền thành một câu dài vô tận.
    text = _BULLET.sub(". ", text)
    text = _EMPHASIS.sub("", text)
    text = _EMOJI.sub(" ", text)
    text = _WHITESPACE.sub(" ", text).strip()
    # Dán dấu câu trở lại chữ trước nó. Cần vì newline giữa các bullet bị gộp
    # thành khoảng trắng, nằm ngay trước dấu chấm mà _BULLET vừa chèn vào ->
    # "Một . Hai". TTS đọc "Một" rồi nghỉ sai nhịp.
    text = _SPACE_BEFORE_PUNCT.sub(r"\1", text)
    # Dọn ". ." sinh ra khi bullet nằm ngay sau một câu đã có dấu chấm.
    text = re.sub(r"(\.\s*){2,}", ". ", text)
    return text.strip(" .").strip() or ""


def truncate_for_speech(text: str, limit: int = MAX_SPEECH_LENGTH) -> str:
    """Cắt về <= limit ký tự, ưu tiên dừng ở hết câu cho đỡ cụt.

    Tìm dấu kết câu cuối cùng trong khoảng 60%-100% của limit. Không có thì
    lùi về khoảng trắng gần nhất — thà mất nửa câu còn hơn cắt giữa từ.
    """
    if len(text) <= limit:
        return text

    window = text[:limit]
    best = -1
    for match in _SENTENCE_END.finditer(window):
        if match.end() >= limit * 0.6:
            best = match.end()
    if best > 0:
        return window[:best].strip()

    space = window.rfind(" ")
    return (window[:space] if space > 0 else window).strip()


def to_speech_text(raw: str, limit: int = MAX_SPEECH_LENGTH) -> str:
    """Pipeline đầy đủ: bỏ markdown rồi cắt ngắn. Trả "" nếu không còn gì
    đáng đọc (vd câu trả lời chỉ gồm 1 code block)."""
    return truncate_for_speech(strip_for_speech(raw), limit)
