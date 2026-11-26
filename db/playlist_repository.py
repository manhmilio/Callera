"""
db/playlist_repository.py

CRUD cho 2 bảng `playlists` + `playlist_items` — playlist nhạc của từng
thành viên (xem cogs/playlist.py). Tách riêng khỏi cog theo đúng pattern của
farewell_repository: cog chỉ lo phần Discord, file này chỉ lo phần dữ liệu.

Phạm vi sở hữu: mỗi playlist thuộc về (guild_id, user_id) — hai người trong
cùng server đặt trùng tên playlist thì KHÔNG xung đột, nhưng một người không
thể có 2 playlist cùng tên (so khớp theo name_key: bỏ dấu + lowercase).

Hai bảng tương ứng được khai báo trong db/connection.py (khối _SCHEMA).
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone

import aiosqlite

from utils.playlist_format import entry_key, name_key


@dataclass(frozen=True, slots=True)
class Playlist:
    """1 dòng của bảng playlists, kèm số bài (tính qua JOIN khi cần)."""

    id: int
    guild_id: int
    user_id: int
    name: str
    created_at: str
    updated_at: str
    item_count: int = 0


@dataclass(frozen=True, slots=True)
class AddOutcome:
    """Kết quả của add_items() — tách 3 nhóm để cog báo lại cho người dùng
    biết chính xác bài nào vào được, bài nào không và vì sao."""

    added: list[str] = field(default_factory=list)
    duplicates: list[str] = field(default_factory=list)
    rejected_full: list[str] = field(default_factory=list)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _to_playlist(row: tuple, item_count: int = 0) -> Playlist:
    return Playlist(
        id=row[0],
        guild_id=row[1],
        user_id=row[2],
        name=row[3],
        created_at=row[4],
        updated_at=row[5],
        item_count=item_count,
    )


async def create_playlist(
    db: aiosqlite.Connection, guild_id: int, user_id: int, name: str
) -> Playlist | None:
    """Tạo playlist rỗng. Trả về None nếu người này đã có playlist trùng tên.

    Dựa vào ràng buộc UNIQUE (guild_id, user_id, name_key) của DB thay vì
    SELECT-rồi-INSERT, để 2 lệnh gọi gần như cùng lúc không tạo ra 2 bản ghi
    trùng nhau.
    """
    now = _now()
    try:
        cursor = await db.execute(
            """
            INSERT INTO playlists (guild_id, user_id, name, name_key, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (guild_id, user_id, name, name_key(name), now, now),
        )
    except aiosqlite.IntegrityError:
        return None
    await db.commit()
    return Playlist(
        id=cursor.lastrowid,
        guild_id=guild_id,
        user_id=user_id,
        name=name,
        created_at=now,
        updated_at=now,
        item_count=0,
    )


async def get_playlist(
    db: aiosqlite.Connection, guild_id: int, user_id: int, name: str
) -> Playlist | None:
    """Tìm playlist theo tên (so khớp bỏ dấu + không phân biệt hoa thường)."""
    async with db.execute(
        """
        SELECT p.id, p.guild_id, p.user_id, p.name, p.created_at, p.updated_at,
               (SELECT COUNT(*) FROM playlist_items i WHERE i.playlist_id = p.id)
        FROM playlists p
        WHERE p.guild_id = ? AND p.user_id = ? AND p.name_key = ?
        """,
        (guild_id, user_id, name_key(name)),
    ) as cursor:
        row = await cursor.fetchone()
    return _to_playlist(row, row[6]) if row else None


async def list_playlists(
    db: aiosqlite.Connection, guild_id: int, user_id: int
) -> list[Playlist]:
    """Toàn bộ playlist của 1 người trong 1 server, mới cập nhật lên trước."""
    async with db.execute(
        """
        SELECT p.id, p.guild_id, p.user_id, p.name, p.created_at, p.updated_at,
               (SELECT COUNT(*) FROM playlist_items i WHERE i.playlist_id = p.id)
        FROM playlists p
        WHERE p.guild_id = ? AND p.user_id = ?
        ORDER BY p.updated_at DESC, p.name COLLATE NOCASE
        """,
        (guild_id, user_id),
    ) as cursor:
        rows = await cursor.fetchall()
    return [_to_playlist(row, row[6]) for row in rows]


async def count_playlists(db: aiosqlite.Connection, guild_id: int, user_id: int) -> int:
    async with db.execute(
        "SELECT COUNT(*) FROM playlists WHERE guild_id = ? AND user_id = ?",
        (guild_id, user_id),
    ) as cursor:
        row = await cursor.fetchone()
    return row[0] if row else 0


async def delete_playlist(db: aiosqlite.Connection, playlist_id: int) -> None:
    """Xoá playlist + toàn bộ bài trong đó.

    Xoá item một cách TƯỜNG MINH dù bảng đã khai báo ON DELETE CASCADE: cascade
    của SQLite chỉ chạy khi `PRAGMA foreign_keys = ON` (bật trong init_db), mà
    treo tính đúng đắn của dữ liệu vào một pragma dễ bị quên thì không đáng.
    """
    await db.execute("DELETE FROM playlist_items WHERE playlist_id = ?", (playlist_id,))
    await db.execute("DELETE FROM playlists WHERE id = ?", (playlist_id,))
    await db.commit()


async def get_items(db: aiosqlite.Connection, playlist_id: int) -> list[str]:
    """Danh sách dòng `m!play ...` theo đúng thứ tự người dùng đã thêm."""
    async with db.execute(
        "SELECT content FROM playlist_items WHERE playlist_id = ? ORDER BY position, id",
        (playlist_id,),
    ) as cursor:
        rows = await cursor.fetchall()
    return [row[0] for row in rows]


async def count_items(db: aiosqlite.Connection, playlist_id: int) -> int:
    async with db.execute(
        "SELECT COUNT(*) FROM playlist_items WHERE playlist_id = ?", (playlist_id,)
    ) as cursor:
        row = await cursor.fetchone()
    return row[0] if row else 0


async def add_items(
    db: aiosqlite.Connection,
    playlist_id: int,
    entries: list[str],
    max_items: int,
) -> AddOutcome:
    """Thêm nhiều bài vào cuối playlist, bỏ qua bài đã có.

    `entries` phải là các dòng ĐÃ chuẩn hoá qua normalize_entry(). Chống trùng
    theo entry_key (bỏ dấu + lowercase) với cả bài đã có trong DB lẫn các bài
    trùng nhau trong chính lần nhập này.

    `max_items` là trần số bài của 1 playlist; phần vượt trần được trả về ở
    `rejected_full` để cog báo lại, chứ không âm thầm cắt bỏ.
    """
    async with db.execute(
        "SELECT content_key FROM playlist_items WHERE playlist_id = ?", (playlist_id,)
    ) as cursor:
        existing_keys = {row[0] for row in await cursor.fetchall()}

    async with db.execute(
        "SELECT COALESCE(MAX(position), 0) FROM playlist_items WHERE playlist_id = ?",
        (playlist_id,),
    ) as cursor:
        row = await cursor.fetchone()
    next_position = (row[0] if row else 0) + 1

    slots_left = max_items - len(existing_keys)

    outcome = AddOutcome()
    to_insert: list[tuple] = []
    now = _now()

    for entry in entries:
        key = entry_key(entry)
        if key in existing_keys:
            outcome.duplicates.append(entry)
            continue
        if slots_left <= 0:
            outcome.rejected_full.append(entry)
            continue
        existing_keys.add(key)
        slots_left -= 1
        to_insert.append((playlist_id, next_position, entry, key, now))
        next_position += 1
        outcome.added.append(entry)

    if to_insert:
        await db.executemany(
            """
            INSERT INTO playlist_items (playlist_id, position, content, content_key, added_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            to_insert,
        )
        await db.execute(
            "UPDATE playlists SET updated_at = ? WHERE id = ?", (now, playlist_id)
        )
        await db.commit()

    return outcome


async def remove_item_by_key(
    db: aiosqlite.Connection, playlist_id: int, content_key: str
) -> str | None:
    """Xoá bài khớp content_key. Trả về nội dung đã xoá, hoặc None nếu không có.

    Chỉ xoá 1 bản ghi (LIMIT 1 qua subquery) — về lý thuyết không có trùng key
    trong cùng playlist vì add_items đã chặn, nhưng cứ chặt tay cho chắc.
    """
    async with db.execute(
        """
        SELECT id, content FROM playlist_items
        WHERE playlist_id = ? AND content_key = ?
        ORDER BY position, id LIMIT 1
        """,
        (playlist_id, content_key),
    ) as cursor:
        row = await cursor.fetchone()

    if row is None:
        return None

    await db.execute("DELETE FROM playlist_items WHERE id = ?", (row[0],))
    await db.execute(
        "UPDATE playlists SET updated_at = ? WHERE id = ?", (_now(), playlist_id)
    )
    await db.commit()
    return row[1]


async def remove_item_at_index(
    db: aiosqlite.Connection, playlist_id: int, index: int
) -> str | None:
    """Xoá bài theo SỐ THỨ TỰ đang hiển thị ở /playlist show (bắt đầu từ 1).

    Dùng số thứ tự hiển thị chứ không dùng cột `position`: sau vài lần xoá thì
    `position` có lỗ (vd 1, 2, 5, 9) nên người dùng đếm trên màn hình sẽ không
    khớp với giá trị trong DB.
    """
    if index < 1:
        return None

    async with db.execute(
        """
        SELECT id, content FROM playlist_items
        WHERE playlist_id = ? ORDER BY position, id LIMIT 1 OFFSET ?
        """,
        (playlist_id, index - 1),
    ) as cursor:
        row = await cursor.fetchone()

    if row is None:
        return None

    await db.execute("DELETE FROM playlist_items WHERE id = ?", (row[0],))
    await db.execute(
        "UPDATE playlists SET updated_at = ? WHERE id = ?", (_now(), playlist_id)
    )
    await db.commit()
    return row[1]
