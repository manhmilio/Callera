"""Quản lý kết nối SQLite dùng chung cho toàn bộ module database.

File .sqlite3 được lưu trong thư mục `data/` — thư mục này sẽ được mount qua
Docker volume để dữ liệu không mất khi container bị xoá/rebuild.

Chỉ dùng 1 connection dùng chung (aiosqlite), phù hợp với quy mô dữ liệu nhỏ
của bot (vài trăm/nghìn dòng lời tạm biệt), không cần connection pool phức tạp.
"""

import aiosqlite

_SCHEMA = """
CREATE TABLE IF NOT EXISTS farewell_messages (
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    message    TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    PRIMARY KEY (guild_id, user_id)
);

CREATE TABLE IF NOT EXISTS study_reminder_config (
    id                 INTEGER PRIMARY KEY CHECK (id = 1),
    reminder_channel_id INTEGER,
    audio_file_path     TEXT
);

CREATE TABLE IF NOT EXISTS personality_config (
    guild_id INTEGER PRIMARY KEY,
    persona  TEXT NOT NULL DEFAULT 'lao'
);

CREATE TABLE IF NOT EXISTS feature_config (
    guild_id INTEGER NOT NULL,
    feature_name TEXT NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    PRIMARY KEY (guild_id, feature_name)
);

-- Playlist nhạc của từng thành viên (cogs/playlist.py). Callera KHÔNG phát
-- nhạc, chỉ lưu danh sách dòng "m!play ..." để người dùng copy dán cho bot
-- nhạc của server. Khoá UNIQUE gồm cả user_id -> hai người cùng đặt tên
-- playlist "chill" thì không xung đột nhau.
CREATE TABLE IF NOT EXISTS playlists (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    guild_id   INTEGER NOT NULL,
    user_id    INTEGER NOT NULL,
    name       TEXT    NOT NULL,   -- tên gốc user gõ (giữ hoa/thường + dấu)
    name_key   TEXT    NOT NULL,   -- normalize_text(name) — so khớp & chống trùng
    created_at TEXT    NOT NULL,
    updated_at TEXT    NOT NULL,
    UNIQUE (guild_id, user_id, name_key)
);

CREATE TABLE IF NOT EXISTS playlist_items (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    playlist_id INTEGER NOT NULL REFERENCES playlists(id) ON DELETE CASCADE,
    position    INTEGER NOT NULL,
    content     TEXT    NOT NULL,  -- dòng đầy đủ: "m!play Túy Âm"
    content_key TEXT    NOT NULL,  -- normalize phần query — dùng khi remove
    added_at    TEXT    NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_playlist_items_playlist
    ON playlist_items (playlist_id, position);
"""


async def init_db(db_path: str) -> aiosqlite.Connection:
    """Mở kết nối SQLite tại `db_path`, tạo bảng nếu chưa tồn tại.

    Gọi 1 lần lúc khởi động bot (trong bot.py), gán vào `bot.db`, rồi truyền
    xuống cho các cog cần dùng qua `self.bot.db`.
    """
    conn = await aiosqlite.connect(db_path)
    # SQLite MẶC ĐỊNH tắt kiểm tra foreign key, phải bật thủ công cho từng
    # connection, nếu không ON DELETE CASCADE ở bảng playlist_items chỉ là
    # ghi chú cho người đọc chứ không có tác dụng gì.
    await conn.execute("PRAGMA foreign_keys = ON")
    await conn.executescript(_SCHEMA)
    await conn.commit()
    return conn


async def close_db(conn: aiosqlite.Connection) -> None:
    """Đóng kết nối lúc bot tắt (gọi trong on_close / signal handler nếu có)."""
    await conn.close()