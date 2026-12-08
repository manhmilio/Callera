# Plan: Tính năng Playlist nhạc (`/playlist`)

> Trạng thái: **ĐÃ CODE XONG GIAI ĐOẠN 1→5** (2026-11-26) — còn lại là chạy
> thử trên Discord thật, xem checklist mục 10.
> Ngày lập: 2026-11-26
> Phạm vi: thêm 1 cog mới + 1 repository mới + 1 helper mới vào bot Callera,
> không sửa logic của tính năng nào đang chạy.
>
> Những chỗ code lệch so với plan ban đầu được ghi ở **mục 12**.

---

## 1. Mục tiêu & bối cảnh

Server đã có một bot phát nhạc riêng (prefix `m!`, dạng `m!play <tên bài>`).
Vấn đề hiện tại: mỗi lần muốn nghe lại một "set" nhạc quen thuộc, người dùng
phải tự nhớ và gõ lại từng bài một.

Callera **không** phát nhạc, chỉ làm **sổ ghi chép playlist**: lưu danh sách
các dòng `m!play ...` theo từng thành viên, rồi hiển thị lại dưới dạng khối
text để người dùng **copy một lần và dán vào chat** cho bot nhạc thực thi.

Nguyên tắc thiết kế: Callera tuyệt đối không tự gửi `m!play` vào kênh chat.
Bot tự gọi bot là kiểu rất dễ tạo vòng lặp và dễ bị coi là spam — người dùng
tự dán là chủ ý rõ ràng, an toàn hơn.

---

## 2. Ràng buộc nền tảng cần biết trước (quan trọng)

### 2.1. Không thể đặt tên playlist ở GIỮA đường dẫn lệnh

Mong muốn ban đầu là `/playlist <tên> add <nội dung>`. Discord **không hỗ
trợ** kiểu này: cấu trúc slash command chỉ có tối đa 2 cấp tĩnh
(`/group subcommand` hoặc `/group subgroup subcommand`), mọi giá trị động
bắt buộc phải là **option** nằm sau tên lệnh.

Vì vậy hình dạng lệnh thực tế sẽ là:

| Mong muốn ban đầu | Lệnh thực tế |
|---|---|
| `/playlist create + tên` | `/playlist create ten:<tên>` |
| `/playlist <tên> add + nội dung` | `/playlist add ten:<tên> bai:<nội dung>` |
| `/playlist <tên> remove + nội dung` | `/playlist remove ten:<tên> bai:<nội dung>` |
| `/playlist delete + tên` | `/playlist delete ten:<tên>` |
| `/playlist <tên> show` | `/playlist show ten:<tên>` |

**Bù lại bằng autocomplete:** option `ten` sẽ có `@app_commands.autocomplete`
trả về danh sách playlist của chính người gõ lệnh. Nên trải nghiệm thực tế là
gõ `/playlist add` → Discord gợi ý sẵn tên playlist để bấm chọn → không phải
nhớ tên, gần như tương đương (và ít gõ hơn) so với ý tưởng gốc.

### 2.2. Discord không có API "copy vào clipboard" cho bot

Bot không thể ép clipboard của người dùng. Giải pháp 2 lớp, cả 2 đều dùng
cùng lúc:

1. **Nội dung playlist in ra dưới dạng code block 3 dấu backtick trong phần
   message content** (KHÔNG nhét vào embed). Client Discord trên desktop/web
   tự render **nút copy sẵn có ở góc code block** → 1 cú bấm là có toàn bộ
   text. Đây là lý do cố ý không dùng embed cho phần nội dung: code block
   trong embed không được client đối xử như code block "xịn".
2. **Nút `📋 Copy nội dung`** trong View: bấm → bot gửi **ephemeral** (chỉ
   người bấm thấy) một message chứa **duy nhất** khối text thô, không header,
   không chú thích. Mục đích: trên mobile (nơi nút copy của code block kém
   tin cậy hơn) thì bôi chọn/copy cả khối cực gọn; và không làm bẩn kênh chat
   vì message là ephemeral.
   - Nếu nội dung > ~1900 ký tự: tự chia thành nhiều message ephemeral liên
     tiếp, **kèm thêm 1 file `.txt`** đính kèm chứa đầy đủ playlist để copy
     một phát (message Discord hard limit 2000 ký tự).

---

## 3. Đặc tả hành vi từng lệnh

Tất cả lệnh đều **chỉ dùng trong server** (cần `guild_id` để phân vùng dữ
liệu). Gọi trong DM → trả lời ephemeral "Lệnh này chỉ dùng được trong server."

### 3.1. `/playlist create ten:<tên>`

- Tạo playlist rỗng thuộc sở hữu của người gọi, trong guild hiện tại.
- Validate tên: 1–64 ký tự, **không chặn bất kỳ ký hiệu nào** — dấu câu,
  emoji, backtick, `|`, markdown, chữ mọi ngôn ngữ đều hợp lệ (`Lofi 2.0`,
  `K-Pop & US-UK: tập 1!`, ``a`b`c``, `Nhạc 100% ~*_>#@`). Chỉ còn 2 điều
  kiện, cả hai đều là độ dài chứ không phải loại ký hiệu: không rỗng và
  ≤ 64 ký tự. Ký tự điều khiển (newline/tab) được đổi thành khoảng trắng —
  đây là giữ định dạng "mỗi bài một dòng", không phải chặn ký hiệu.
  → Hệ quả bắt buộc: tên playlist in ra message content có thể chứa
  `@everyone`, nên mọi message của cog phải gửi kèm `AllowedMentions.none()`
  (`escape_markdown` chỉ chặn markdown, KHÔNG chặn mention).
- Chống trùng: so khớp theo `name_key` = `normalize_text(tên)` (bỏ dấu +
  lowercase, dùng `utils/text.py` đã có sẵn). Nên "Chill Tối" và "chill toi"
  bị coi là CÙNG một playlist → báo "Mày đã có playlist tên này rồi".
- Giới hạn: tối đa **20 playlist / người / server**.
- Phản hồi: ephemeral, kèm gợi ý lệnh tiếp theo (`/playlist add ten:...`).

### 3.2. `/playlist add ten:<tên> bai:<nội dung>`

- `ten` có autocomplete (playlist của chính người gọi).
- `bai` nhận linh hoạt, tự chuẩn hoá về đúng 1 dạng `m!play <query>`:
  - `m!play Túy Âm` → giữ nguyên
  - `Túy Âm` (thiếu prefix) → tự thêm → `m!play Túy Âm`
  - `M!PLAY Túy Âm`, `m!p Túy Âm`, `!play Túy Âm`, `/play Túy Âm` → nhận và
    quy về `m!play Túy Âm`
  - Gộp khoảng trắng thừa, trim 2 đầu.
- **Thêm nhiều bài 1 lần:** tách `bai` theo dấu `|` và theo newline. Lý do có
  `|`: input của slash command là ô 1 dòng, không gõ được Enter, nên `|` là
  cách duy nhất thực tế để nhập nhiều bài một lượt.
  `bai: Túy Âm | Lạc Trôi | m!play Chạy Ngay Đi` → thêm 3 bài.
  Giới hạn 25 bài / lần gọi.
  Bài nào có dấu `|` trong chính tên nó thì gõ `\|`:
  `bai: Pressure \| Remix` → 1 bài tên `Pressure | Remix`. Nhờ vậy `|` tuy
  có nghĩa đặc biệt nhưng vẫn không bị chặn hẳn.
- **Chống trùng trong cùng playlist:** so theo `content_key` (= `normalize_text`
  của phần query sau prefix). Bài đã có thì bỏ qua, không báo lỗi, chỉ liệt kê
  ở phần "đã có sẵn, bỏ qua" trong phản hồi.
- Giới hạn: 300 bài / playlist; mỗi dòng tối đa 200 ký tự.
- Bài mới luôn **nối vào cuối** (`position = max(position) + 1`) → giữ đúng
  thứ tự người dùng xây playlist.
- Phản hồi (ephemeral): "Đã thêm N bài vào **tên**, giờ có tổng M bài", kèm
  khối text liệt kê các dòng vừa thêm, mỗi bài 1 hàng — đúng format trình bày
  đã yêu cầu.

### 3.3. `/playlist remove ten:<tên> bai:<nội dung>`

- Chuẩn hoá `bai` giống `add`, rồi so khớp theo `content_key`.
- Có → xoá, báo đã xoá dòng nào. Không có → **không lỗi, không làm gì**, chỉ
  báo "Không tìm thấy bài này trong playlist".
- Thêm một chút tiện: khi không khớp, dùng `difflib.get_close_matches` trên
  các `content_key` trong playlist để gợi ý tối đa 3 bài gần giống
  ("Ý mày là một trong mấy bài này?"). Chỉ gợi ý, không tự xoá — tự đoán rồi
  xoá hộ là kiểu phá dữ liệu người khác.
- Hỗ trợ xoá theo **số thứ tự** như đường dự phòng: nếu `bai` là một số
  nguyên thuần (vd `3`) và playlist có bài ở vị trí đó → xoá bài thứ 3 theo
  đúng thứ tự đang hiển thị ở `/playlist show`. Tiện cho bài tên dài/khó gõ.
- Không đánh số lại DB sau khi xoá (để lỗ trong `position` là vô hại) — số
  hiển thị được tính lại lúc render bằng `enumerate`.

### 3.4. `/playlist delete ten:<tên>`

- Xoá cả playlist + toàn bộ bài trong đó.
- **Có bước xác nhận**: gửi ephemeral kèm View 2 nút `Xoá luôn` / `Thôi`,
  nêu rõ tên playlist và số bài sẽ mất. Hành động không hoàn tác được thì
  phải hỏi lại một lần.
- Chỉ chủ sở hữu xoá được playlist của mình (không cho xoá của người khác,
  kể cả admin — phạm vi này không cần quyền quản trị).

### 3.5. `/playlist show ten:<tên> [so_luong] [tat_ca] [cua]`

Options:

| Option | Kiểu | Mặc định | Ý nghĩa |
|---|---|---|---|
| `ten` | string + autocomplete | (bắt buộc) | tên playlist |
| `so_luong` | `Range[int, 1, 500]` | 20 | số bài hiển thị mỗi trang |
| `tat_ca` | bool | false | dump toàn bộ, bỏ qua phân trang |
| `cua` | `discord.Member` | chính mình | xem playlist của thành viên khác |

- Hiển thị dạng **đúng như yêu cầu**: mỗi bài một hàng, trong một khối code
  block, không thêm bullet/markdown làm nhiễu khi copy:

  ```
  m!play Túy Âm
  m!play Lạc Trôi
  m!play Chạy Ngay Đi
  ```

  - Khối copy giữ **nguyên văn, không có số thứ tự** — vì đây chính là text
    sẽ được dán vào bot nhạc, thêm `1.` vào là dán xong lệnh sai hết.
  - Số thứ tự hiển thị ở dòng header phía trên khối (vd "Bài 1–20 / 57"),
    không chen vào khối.
- Phân trang khi dài: View có nút `◀ Trước`, `Sau ▶`, `📋 Copy nội dung`,
  `📄 Hiện tất cả`.
  - Giới hạn mỗi trang: `min(so_luong, vừa 1 message)` — cắt theo **cả** số
    dòng **và** ngân sách ký tự (~1700 ký tự cho phần code block, chừa chỗ
    cho header + fence trong hạn mức 2000).
  - `tat_ca:true` hoặc nút `📄 Hiện tất cả`: nếu vẫn vừa 1 message thì gửi
    gọn 1 message; nếu không vừa → gửi nhiều message nối tiếp **và** đính
    kèm file `.txt` đầy đủ.
- Playlist rỗng → báo "Playlist này đang trống" + gợi ý `/playlist add`.
- Phân quyền trong View: nút điều hướng trang chỉ người gọi lệnh bấm được
  (tránh người khác lật trang làm người đang đọc mất chỗ); nút `📋 Copy` mở
  cho **mọi người** (chỉ đọc + ephemeral, lại đúng mục đích chia sẻ playlist).
- View timeout 300s, hết hạn thì disable toàn bộ nút (theo đúng pattern
  `ImageView` trong `cogs/photo.py`).

### 3.6. `/playlist list` (bổ sung — nên có)

Liệt kê các playlist của mình trong server: tên + số bài + lần cập nhật cuối.
Không có lệnh này thì người dùng quên tên playlist là mất đường vào (dù đã có
autocomplete, vẫn cần một chỗ xem tổng quan). Rẻ để làm, đáng làm.

---

## 4. Thiết kế dữ liệu

Dùng lại SQLite + `aiosqlite` sẵn có (`bot.db`), đúng pattern
`farewell_repository` / `feature_config_repository`. Không dùng file text
riêng: đã có DB được mount qua Docker volume, thêm file phẳng vừa phải tự xử
lý khoá/ghi đồng thời vừa dễ mất dữ liệu.

### 4.1. Schema — thêm vào `_SCHEMA` trong `db/connection.py`

```sql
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
```

Ghi chú: hai bảng này là `CREATE TABLE IF NOT EXISTS` nên DB cũ
(`data/bot.sqlite3` đang chạy) tự có bảng mới khi bot khởi động lại — không
cần migration script.

⚠️ SQLite **mặc định không enforce foreign key**; `ON DELETE CASCADE` ở trên
chỉ có hiệu lực nếu bật `PRAGMA foreign_keys = ON` cho connection. Sẽ thêm
pragma đó vào `init_db()`. Dù vậy, `delete_playlist()` vẫn **xoá item một
cách tường minh** trong cùng transaction — không treo tính đúng đắn của dữ
liệu vào một pragma dễ bị quên.

### 4.2. `db/playlist_repository.py` (file mới)

```python
async def create_playlist(db, guild_id, user_id, name) -> int | None   # None nếu trùng tên
async def get_playlist(db, guild_id, user_id, name_key) -> Row | None
async def list_playlists(db, guild_id, user_id) -> list[Row]           # kèm COUNT(items)
async def delete_playlist(db, playlist_id) -> None                     # xoá items + playlist
async def get_items(db, playlist_id) -> list[Row]                      # ORDER BY position, id
async def count_items(db, playlist_id) -> int
async def add_items(db, playlist_id, entries) -> tuple[list[str], list[str]]  # (đã thêm, trùng)
async def remove_item_by_key(db, playlist_id, content_key) -> str | None
async def remove_item_by_position_index(db, playlist_id, index) -> str | None
async def touch_playlist(db, playlist_id) -> None                      # cập nhật updated_at
```

Mọi hàm ghi tự `commit()`, giống các repository hiện có. Timestamp dùng
`datetime.now(timezone.utc).isoformat()` cho khớp `farewell_repository`.

---

## 5. Các file sẽ tạo / sửa

| File | Việc cần làm |
|---|---|
| `db/connection.py` | **sửa** — thêm 2 bảng vào `_SCHEMA`, thêm `PRAGMA foreign_keys = ON` trong `init_db()` |
| `db/playlist_repository.py` | **mới** — toàn bộ truy vấn CRUD ở mục 4.2 |
| `utils/playlist_format.py` | **mới** — chuẩn hoá & render (mục 6) |
| `utils/__init__.py` | **sửa** — export helper mới theo pattern hiện có |
| `cogs/playlist.py` | **mới** — `PlaylistCog` + `app_commands.Group` + các View |
| `bot.py` | **sửa** — thêm `"cogs.playlist"` vào `INITIAL_EXTENSIONS` (1 dòng) |
| `Readme.md` | **sửa** — thêm mục tính năng + cập nhật cây thư mục |
| `config.py` + `.env.example` | **sửa (tuỳ chọn)** — `MUSIC_PREFIX` đọc từ env, mặc định `m!play`, để sau này đổi bot nhạc không phải sửa code |

Không sửa file nào của tính năng đang chạy ngoài 2 chỗ thêm-dòng ở
`connection.py` và `bot.py`.

---

## 6. `utils/playlist_format.py` — các hàm thuần (dễ test)

```python
MUSIC_PREFIX = "m!play"           # hoặc đọc từ config
ACCEPTED_PREFIXES = ("m!play", "m!p", "!play", "/play", "m!", "play")

def normalize_entry(raw: str) -> str
    """'  TÚY   âm ' -> 'm!play TÚY âm'; tự bóc prefix cũ rồi gắn lại prefix chuẩn.
    Raise ValueError nếu rỗng sau khi bóc prefix."""

def entry_key(content: str) -> str
    """Khoá so khớp: normalize_text(phần query sau prefix) -> bỏ dấu + lowercase."""

def split_entries(raw: str) -> list[str]
    """Tách theo newline và '|', bỏ phần tử rỗng."""

def validate_name(raw: str) -> str
    """Trả về tên đã trim, raise ValueError kèm thông báo tiếng Việt nếu sai."""

def render_block(contents: list[str]) -> str
    """Bọc danh sách trong code block, mỗi bài 1 dòng."""

def paginate(contents: list[str], per_page: int, char_budget: int) -> list[list[str]]
    """Cắt trang theo CẢ số dòng lẫn ngân sách ký tự."""

def chunk_for_messages(contents: list[str], limit: int = 1900) -> list[str]
    """Chia nội dung thành các khối vừa giới hạn 2000 ký tự của Discord."""
```

Tách riêng khỏi cog vì đây là phần logic duy nhất có nhiều edge case; để
thuần (không phụ thuộc `discord`) thì test bằng tay/REPL rất nhanh.

---

## 7. Các giới hạn (hằng số trong `cogs/playlist.py`)

```python
MAX_PLAYLISTS_PER_USER  = 20     # mỗi người / mỗi server
MAX_ITEMS_PER_PLAYLIST  = 300
MAX_ADD_PER_CALL        = 25
MAX_ENTRY_LENGTH        = 200    # ký tự / 1 dòng m!play
MAX_NAME_LENGTH         = 64     # vừa nhãn autocomplete "<tên> (<n> bài)" <= 100
DEFAULT_PAGE_SIZE       = 20
PAGE_CHAR_BUDGET        = 1700   # chừa chỗ cho header + fence trong hạn 2000
VIEW_TIMEOUT            = 300.0  # giống ImageView ở cogs/photo.py
AUTOCOMPLETE_LIMIT      = 25     # hard limit của Discord
```

Các con số này là chặn lạm dụng, không phải giới hạn kỹ thuật — chỉnh thoải
mái. Riêng `AUTOCOMPLETE_LIMIT` và `PAGE_CHAR_BUDGET` thì bị Discord ép, đừng
nâng.

---

## 8. Danh sách edge case phải xử lý

1. Gọi lệnh trong DM → `interaction.guild is None` → chặn sớm, ephemeral.
2. Nội dung bài chứa dãy **3 backtick** → trùng đúng chuỗi đóng code block →
   **vỡ khối** đang in. Không chặn ở input (DB lưu nguyên văn); xử lý ở tầng
   hiển thị bằng `_escape_fence()`: chèn zero-width space vào giữa dãy đó.
   1–2 backtick vô hại nên giữ nguyên văn (tên kiểu ``Don`t`` copy ra đúng
   từng ký tự). Khi có escape, nút 📋 đính kèm thêm file `.txt` nguyên văn và
   nói rõ lý do — người dùng không bị copy ra lệnh sai mà không hiểu vì sao.
3. Tên playlist là `@everyone` / `@here` / `<@&role>` → **ping cả server** mỗi
   lần ai gõ `/playlist show` → mọi message gửi kèm `allowed_mentions=NO_PING`.
   Đây là đánh đổi trực tiếp của việc bỏ giới hạn loại ký tự ở tên.
4. `bai` chỉ có prefix (`m!play` rỗng phía sau) → báo lỗi, không lưu dòng rác.
5. Playlist rỗng khi `show` → thông báo riêng, không gửi code block trống.
6. Playlist 300 bài khi `show tat_ca:true` → ~5-6 message + file `.txt`.
7. Trùng tên playlist khác dấu/khác hoa thường → coi là trùng (`name_key`).
8. Hai người cùng tên playlist "chill" → **không** xung đột (khoá UNIQUE gồm
   `user_id`).
9. Autocomplete khi người dùng chưa có playlist nào → trả list rỗng + đừng
   để Discord báo lỗi; cog vẫn phải validate `ten` do người dùng gõ tay.
10. Bấm nút View sau khi bot restart → interaction chết (View không
    persistent). Chấp nhận: nút tự disable sau 300s, và người dùng chỉ cần gõ
    lại `/playlist show`. Không làm persistent view cho phạm vi này.
11. Người khác bấm nút lật trang → `interaction_check` chặn, báo ephemeral.
12. `cua:` trỏ tới người không có playlist tên đó → báo không tìm thấy, không
    tiết lộ playlist nào khác của họ.
13. `remove` với input là số (`3`) nhưng playlist có bài tên đúng là "3" →
    ưu tiên khớp theo nội dung trước, chỉ fallback sang số thứ tự khi không
    khớp nội dung nào.

---

## 9. Thứ tự thực hiện

**Giai đoạn 1 — Dữ liệu**
1. Thêm 2 bảng + pragma vào `db/connection.py`.
2. Viết `db/playlist_repository.py` đầy đủ các hàm mục 4.2.

**Giai đoạn 2 — Logic thuần**
3. Viết `utils/playlist_format.py` + export ở `utils/__init__.py`.

**Giai đoạn 3 — Lệnh cơ bản**
4. `cogs/playlist.py`: Group + `create` / `add` / `remove` / `delete` / `list`
   + autocomplete cho `ten`.
5. Thêm `"cogs.playlist"` vào `INITIAL_EXTENSIONS` trong `bot.py`.

**Giai đoạn 4 — Hiển thị**
6. `show` phiên bản 1 trang + code block.
7. `PlaylistView`: phân trang + `📋 Copy nội dung` + `📄 Hiện tất cả`.
8. View xác nhận cho `delete`.

**Giai đoạn 5 — Hoàn thiện**
9. Cập nhật `Readme.md`.
10. Chạy thử theo checklist mục 10.

---

## 10. Kiểm thử

### 10.1. Đã chạy tự động (175 assertion, pass hết)

Chạy bằng venv tạm có `discord.py 2.7.1` + `aiosqlite` (máy dev không cài sẵn
vì bot chạy trong Docker). Script test nằm ở thư mục scratchpad của session,
không commit vào repo — nội dung phủ:

- **Hàm thuần** (`utils/playlist_format.py`): bóc/gắn prefix mọi biến thể
  (`m!play`, `m!p`, `/play`, thiếu prefix), không bóc nhầm `m!playlist`, không
  bóc nhầm bài tên "Play With Fire", lọc backtick, so khớp bỏ dấu, tách `|` và
  newline, cắt trang theo cả số dòng lẫn ngân sách ký tự (mọi trang ≤ 2000 ký
  tự, không mất bài), validate tên; tên/bài nhận emoji + mọi ký hiệu
  (`Lofi 2.0`, `AC/DC - Thunderstruck`, `AMEE & RICKY: Anh Nhà Ở Đâu Thế?`,
  ``a`b`c``, `Nhạc 100% ~*_>#@`), `\|` cho ra dấu `|` nguyên văn trong tên
  bài, dãy 3 backtick chỉ bị chèn zero-width lúc render còn `render_plain`
  vẫn nguyên văn, ký tự điều khiển/newline đổi thành khoảng trắng.
- **Repository trên SQLite thật**: `PRAGMA foreign_keys` bật đúng; chống trùng
  tên theo `name_key`; 2 người/2 guild đặt trùng tên vẫn tạo được; thêm bài
  giữ thứ tự; chống trùng bài cả với DB lẫn trong cùng lần nhập; vượt trần →
  `rejected_full`; xoá theo nội dung bỏ dấu; xoá theo số thứ tự ĐANG HIỂN THỊ
  sau khi `position` đã có lỗ; xoá playlist không xoá lan sang playlist người
  khác.
- **Cog nạp bằng bot thật**: group `/playlist` đăng ký đủ 6 subcommand,
  `guild_only=True`, option của `show` đầy đủ + có autocomplete, mọi
  description ≤ 100 ký tự (giới hạn cứng của Discord), View tự bỏ nút điều
  hướng khi chỉ có 1 trang, biên disable `◀ ▶` đúng ở trang đầu/cuối, message
  mỗi trang ≤ 2000 ký tự, header đánh số bài đúng.
- **Callback từng lệnh** (Interaction giả + DB thật): add 3 bài bằng `|`, báo
  trùng, 1 dòng lỗi không làm mất các dòng còn lại, `tat_ca` chia nhiều
  message + kèm `.txt`, người lạ bị chặn lật trang nhưng vẫn copy được,
  `delete` bấm "Thôi" không xoá / "Xoá luôn" mất sạch cả items, và playlist
  tên `@everyone` in ra được nhưng message mang `AllowedMentions` tắt cả
  everyone/users/roles; playlist tên ``a`b`c | #1 ~*_`` tạo được, bài chứa
  dãy 3 backtick thêm được và `/playlist show` vẫn đúng 2 fence (khối không
  vỡ) trong khi nút 📋 đính kèm file nguyên văn kèm lời giải thích.

### 10.2. Còn phải thử tay trên Discord (không test tự động được)

Lệnh mới xuất hiện sau khi `on_ready` chạy `bot.tree.sync()` (đã có sẵn trong
`bot.py`) — sync global có thể trễ vài phút để client cập nhật.

- [ ] `/playlist create ten:Chill tối` → tạo được
- [ ] `/playlist create ten:chill TOI` → báo trùng (test `name_key`)
- [ ] `/playlist create ten:Lofi 2.0 🎵 (K-Pop & US-UK)` → tạo được bình thường
- [ ] `/playlist create ten:` + tên có chứa dấu backtick → tạo được, tên giữ
      nguyên cả dấu backtick
- [ ] `/playlist add` một bài có dãy 3 dấu backtick → thêm được, `/playlist
      show` không bị vỡ khung, nút 📋 kèm file .txt nguyên văn
- [ ] `/playlist add bai:Pressure \| Remix` → ra 1 bài tên `Pressure | Remix`
- [ ] Đặt playlist tên `@everyone` rồi `/playlist show` → in ra chữ
      `@everyone` nhưng **KHÔNG ping** ai
- [ ] `/playlist add ten:Chill tối bai:Túy Âm` → lưu thành `m!play Túy Âm`
- [ ] `/playlist add ... bai:m!play Lạc Trôi | Chạy Ngay Đi` → thêm 2 bài
- [ ] `/playlist add ... bai:tuy am` → báo trùng, bỏ qua (test `content_key`)
- [ ] `/playlist show ten:Chill tối` → đúng format mỗi bài 1 dòng, trong code
      block, có nút copy của client
- [ ] Bấm `📋 Copy nội dung` → ephemeral chỉ có text thô
- [ ] Thêm > 25 bài → phân trang hoạt động, nút `◀ ▶` đúng biên
- [ ] `tat_ca:true` với playlist dài → nhiều message + file `.txt`
- [ ] `/playlist remove ... bai:m!play Khong Co Bai Nay` → báo không tìm thấy,
      không xoá gì
- [ ] `/playlist remove ... bai:2` → xoá đúng bài thứ 2 đang hiển thị
- [ ] `/playlist delete ten:Chill tối` → hỏi xác nhận; bấm `Thôi` → còn
      nguyên; bấm `Xoá luôn` → mất cả playlist + items
- [ ] `/playlist show cua:@người_khác` → xem được playlist người khác
- [ ] Gọi bất kỳ lệnh trên trong DM → bị chặn gọn gàng
- [ ] Người khác bấm nút lật trang → bị chặn, nhưng bấm copy thì được
- [ ] Restart bot → dữ liệu playlist còn nguyên (test persistence SQLite)

---

## 11. Những thứ CỐ Ý không làm (phạm vi sau này nếu cần)

- **Bot tự gửi `m!play` vào kênh** để gọi hộ bot nhạc — rủi ro spam/vòng lặp,
  và dễ bị bot nhạc hoặc automod coi là hành vi bất thường. Người dùng tự dán.
- **Playlist dùng chung cho cả server** (ai cũng sửa được) — yêu cầu hiện tại
  là "của riêng từng thành viên". Muốn thêm sau thì mở rộng bằng cột
  `is_shared` + bảng cộng tác viên.
- **Persistent View** (nút còn sống sau khi bot restart) — cần `custom_id`
  cố định + `bot.add_view()` lúc setup, phức tạp hơn mức cần thiết cho một
  message tra cứu.
- **Sắp xếp lại thứ tự bài / `move`** — có thể thêm sau, cột `position` đã
  sẵn sàng cho việc đó.
- **Import playlist từ link Spotify/YouTube** — ngoài phạm vi.
- **Đưa `playlist` vào `/toggle_feature`** — lệnh đó dành cho các tính năng
  *tự động* (farewell, study_reminder); playlist là lệnh người dùng chủ động
  gọi, tắt/bật không có nhiều ý nghĩa.

---

## 12. Code đã lệch khỏi plan ở đâu (và vì sao)

1. **`MAX_NAME_LENGTH` / `MAX_ENTRY_LENGTH` nằm ở `utils/playlist_format.py`,
   không phải `cogs/playlist.py`** như mục 7 dự tính. Hai hằng này được chính
   `validate_name()` / `normalize_entry()` enforce, để cạnh hàm enforce nó thì
   không ai sửa một chỗ mà quên chỗ kia. Các hằng còn lại (số playlist, trần
   số bài, phân trang, timeout) vẫn ở cog đúng như plan.

2. **Nút `📄 Hiện tất cả` trả về ephemeral**, không sửa message chung. Plan
   không chốt rõ chỗ này. Lý do chọn ephemeral: với playlist dài, "hiện tất
   cả" nghĩa là 5-6 message liền nhau — một cú bấm vu vơ của người đi ngang
   không nên đẩy hết số đó vào kênh của cả server. Còn option
   `tat_ca:true` trên lệnh `/playlist show` thì vẫn gửi công khai, vì đó là
   người dùng chủ động yêu cầu.

3. **Bỏ hoàn toàn mọi giới hạn ký hiệu, cả tên playlist lẫn nội dung bài**
   (2026-11-26, theo yêu cầu sau khi dùng thử). Diễn biến 2 bước:
   - Bản đầu dùng whitelist chữ/số/space/`-`/`_` cho tên, hoá ra chặn oan
     hàng loạt tên hợp lý: `Lofi 2.0`, `Chill: tập 1`, `K-Pop & US-UK`,
     `Top 10!`, `Nhạc Việt (mới)`, `Chill 🎵` → bỏ whitelist, nâng độ dài
     32 → 64 ký tự.
   - Sau đó bỏ luôn việc lọc backtick. Lý do lọc ban đầu là sợ vỡ code
     block, nhưng vấn đề thật chỉ nằm ở dãy **3** backtick và đúng chỗ phải
     xử lý là tầng hiển thị (`_escape_fence`), không phải tầng input. Nhờ
     vậy DB luôn giữ nguyên văn và 1–2 backtick hiển thị/copy chính xác.
   - `|` vẫn là dấu tách nhiều bài (không có nó thì mất luôn cách thêm nhiều
     bài một lượt, vì ô nhập slash command không gõ được Enter), nhưng giờ gõ
     `\|` là lấy được dấu `|` nguyên văn vào tên bài → không ký hiệu nào bị
     chặn hẳn.
   - Đi kèm bắt buộc: `allowed_mentions=NO_PING` ở **cả 32 chỗ gửi** của cog
     (xem mục 8, ca 3).
   Những gì CÒN LẠI đều không phải giới hạn ký hiệu: độ dài (64 ký tự/tên,
   200 ký tự/dòng — dòng dài hơn ngân sách trang sẽ làm message vượt 2000 ký
   tự và Discord TỪ CHỐI gửi), và ký tự điều khiển bị đổi thành khoảng trắng
   để giữ định dạng mỗi bài một dòng.

4. **KHÔNG thêm biến môi trường `MUSIC_PREFIX`** (mục 5 ghi là "tuỳ chọn").
   Lý do: `utils/playlist_format.py` hiện không import `config`, nhờ vậy nó là
   module thuần và test được bằng REPL/script mà không cần `.env` hay dựng
   bot — đó chính là thứ cho phép chạy 93 assertion ở mục 10.1. Đổi bot nhạc
   thì sửa đúng 1 dòng `MUSIC_PREFIX = "m!play"` ở đầu file đó.
