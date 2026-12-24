# Callera — Discord Image Bot

Bot Discord chia sẻ ảnh theo từ khóa và các mini-game đoán địa danh, không lưu
trữ file ảnh nào lên server (chỉ dùng URL trực tiếp từ nguồn). Module lời tạm
biệt (`farewell`) là ngoại lệ duy nhất có lưu dữ liệu (SQLite) để lời tạm biệt
người dùng tự đặt không bị mất khi bot restart.

## Tính năng

### Chia sẻ ảnh
- `/photo tag:<từ khóa>` — lấy 1 ảnh khớp với tag (hỗ trợ cụm từ nhiều từ)
- `/random_photo` — lấy ảnh theo tag ngẫu nhiên trong danh sách có sẵn (71 tag)
- `/many_photos` — lấy nhiều ảnh cùng tag trong 1 lần gọi
- Nút "Ảnh khác 🔄" — lấy thêm ảnh khác cùng tag, tự vô hiệu hoá sau 5 phút
- Đa nguồn ảnh: **Unsplash**, **Pexels**, **Pixabay** — tự động fallback nếu
  1 nguồn lỗi, chỉ cần cấu hình tối thiểu 1 API key

### Mini-game
- Rating ảnh bằng reaction 👍/👎 + `/top_photos` — bảng xếp hạng theo tag
- `/photo_battle` — đấu ảnh, vote bằng reaction 🅰️/🅱️
- `/guess_location` — đoán địa danh qua ảnh (44 địa danh có sẵn)
- `/blur_guess` — đoán địa danh qua ảnh bị làm mờ (Pillow), tự reveal khi
  đoán đúng hoặc hết giờ

### Lời tạm biệt tự động (`farewell`)
- `/set_farewell message:<nội dung>` — đặt lời tạm biệt của riêng bạn
  (tối đa 200 ký tự)
- `/farewell` — xem lời tạm biệt hiện tại
- `/clear_farewell` — xoá lời tạm biệt
- Khi bạn rời **hẳn** khỏi voice channel (không còn ở kênh voice nào trong
  server), bot tự động tag bạn kèm lời tạm biệt đã đặt, gửi vào kênh chat
  **gần nhất** bạn vừa nhắn tin. Nếu chưa đặt lời tạm biệt hoặc chưa từng
  nhắn tin ở kênh nào, bot sẽ bỏ qua lặng lẽ.

### Hỏi đáp AI + đọc câu trả lời trong voice (`ask`)
- Tag bot kèm câu hỏi: `@Callera thủ đô của Nhật Bản là gì?` — bot trả lời
  bằng embed, nguồn trả lời tự fallback Gemini → Groq → Vyce
- `/quen_di` — xoá ngữ cảnh hội thoại tạm của bạn với bot
- **Nếu bạn đang ngồi trong voice channel**, bot sẽ vào kênh đó và **đọc câu
  trả lời** bằng giọng Chirp 3: HD tiếng Việt (Google Cloud TTS), xong thì tự
  rời. Câu trả lời text vẫn được gửi như bình thường — voice chỉ là thêm, TTS
  lỗi hay thiếu quyền Speak thì không ảnh hưởng gì tới phần trả lời text
- Không ở trong voice thì bot chỉ trả lời text, không tự vào kênh nào
- **Hai cờ bật/tắt riêng cho từng server**, kết hợp ra 3 kiểu dùng:

  | `voice_answer` | `text_answer` | Hành vi |
  |---|---|---|
  | BẬT | BẬT | Vừa gửi chữ vừa đọc (mặc định) |
  | BẬT | TẮT | **Chỉ vào voice đọc**, không làm bẩn kênh chat |
  | TẮT | — | Chỉ trả lời bằng chữ |

  ```
  /toggle_feature ten:text_answer bat:false     # chỉ đọc, khỏi gửi chữ
  /toggle_feature ten:voice_answer bat:false    # tắt hẳn phần đọc
  ```
- Tắt `text_answer` **không** làm bot im lặng được: nếu người hỏi không ở
  trong voice, hoặc TTS lỗi, hoặc bot thiếu quyền Speak, thì bot **vẫn gửi
  text** — câu hỏi không bao giờ rơi vào hư không
- Cần `GOOGLE_CONSOLE_TTS_API_KEY` trong `.env`; để trống thì tính năng đọc
  tự tắt. Đổi giọng bằng `TTS_VOICE_NAME` (có 30 giọng `vi-VN-Chirp3-HD-*`),
  đổi tốc độ bằng `TTS_SPEAKING_RATE`
- Bản đọc được cắt còn ~700 ký tự và bỏ hết markdown/emoji/link trước khi
  đọc (xem `utils/tts_text.py`) — câu trả lời dài sẽ bị đọc gọn lại

> **Lưu ý quan trọng:** phần nói được là nhờ `services/dave_fix.py` — vá một
> lỗ hổng DAVE (E2EE) của `discord.py` 2.7.1. **Không có patch đó thì bot phát
> audio mà KHÔNG AI NGHE ĐƯỢC, trong khi log vẫn báo phát thành công.** Đừng
> xoá file đó mà chưa đọc `docs/voice-dave-findings.md`.

### Trò chuyện voice 2 chiều (`live`) — `gemini-4-live`

Khác hẳn tính năng đọc câu trả lời ở trên: ở đây bot **nghe giọng nói** của
người trong kênh và **trả lời bằng giọng**, qua model `gemini-4-live` (Gemini
Live API). Không đi qua TTS, không cần gõ chữ.

```
/live join     # bot vào kênh voice bạn đang ở và chờ được gọi tên
/live leave    # kết thúc buổi — AI TRONG KÊNH CŨNG GỌI ĐƯỢC, không riêng người bật
/live status   # đang chạy bao lâu, tốn bao nhiêu token, đang nghe hay đang nói
```

**Gọi tên thì bot mới nghe:** "**My** ơi, mấy giờ rồi?".

1. Vào kênh xong bot chỉ nghe **tại chỗ**, dò tên mình bằng một model nhỏ chạy
   ngay trên máy (`services/wake_word.py`). Không gửi gì đi, **không tốn token**.
2. Nghe thấy tên thì mới mở Gemini Live và gửi cả câu vừa nói. Là câu hỏi hay
   yêu cầu thì trả lời. Chỉ nhắc tới tên ("con My hôm qua ngu thật") thì bỏ
   qua, đóng lại luôn.
3. Trả lời xong, trong `LIVE_FOLLOWUP_SECONDS` (5 giây) hỏi tiếp **không cần gọi
   tên**. Không ai nói gì nữa thì đóng Gemini Live, quay về bước 1. Lần gọi sau
   bot vẫn nhớ chuyện vừa nói, trừ khi đã quá 30 phút không ai gọi.

> Bộ nhận tên là model **tiếng Việt**, phân biệt được "My" với "mì", "Mỹ" nhờ dấu.
> Đổi tên gọi: sửa `HOTWORDS` và `WAKE_PATTERN` trong `services/wake_word.py`. Model tải về lúc build image (26 MB, ~180 MB RAM khi
> chạy), license CC-BY-NC-ND 4.0: **chỉ dùng phi thương mại**.

Hoặc **cứ bảo bot nghỉ** ("thôi nghỉ đi My", "you can go now"...) là bot
chào một câu rồi rời kênh, không cần gõ lệnh. **Không có từ khoá cứng:** model
tự hiểu ý câu nói rồi gọi hàm `end_live_session`. Bảo im tạm, bảo tắt nhạc hay
nói đùa thì bot không rời. Tắt bằng `LIVE_SMART_STOP=false`.

Hỏi tin mới, giá cả, tỉ số, thời tiết… thì bot **tự tìm trên web** rồi trả lời, và
in câu đã tìm vào phiên âm (`🔎 tìm web: …`). Dùng `GROQ_API_KEY`, free tier khoảng
200 lượt/ngày; hết lượt thì chỉ còn tiêu đề Google News. Tắt: `LIVE_WEB_SEARCH=false`.

- Nghe **tất cả** người trong kênh (trộn thành một dòng audio), **bỏ audio của
  bot khác** nên nhạc từ bot `m!play` không lọt vào.
- Dùng chung persona với `/ask` (đổi bằng `/personality`), cộng thêm hướng dẫn
  riêng cho việc nói: trả lời ngắn, không markdown/emoji vì mọi thứ đều bị đọc.
- Phiên âm hai chiều được in ra kênh text, để "bot đang nghe gì" là chuyện
  nhìn thấy được.
- **Bán song công (mặc định BẬT):** trong lúc bot đang nói thì nó **không
  nghe**, nói xong mới nghe lại. Đây là cách chữa cho kênh đông người: nhiều
  người nói chồng lên nhau làm model bị kích hoạt liên tục, nó tự ngắt lời
  chính mình và trả lời dở câu, nghe như bot bị giật. Đổi lại thì **không ngắt
  lời bot được** — muốn ngắt lời thì `LIVE_HALF_DUPLEX=false`, nhưng chỉ nên
  dùng ở kênh ít người.
- **Ở lại kênh liên tục**, chỉ tự rời khi kênh không còn ai. Muốn giới hạn thì
  đặt `LIVE_IDLE_TIMEOUT_SECONDS` / `LIVE_MAX_SESSION_MINUTES`. Trong lúc bot ở
  trong kênh thì `/ask` chỉ trả lời chữ và nhắc giờ học không phát tiếng.
- Token chỉ tính trong lúc Gemini Live đang mở (25 token/giây audio mỗi chiều,
  cộng prompt mỗi lượt trả lời). `/live status` cho biết đã mở bao lâu.
- Tắt hẳn ở server: `/toggle_feature ten:live_voice_chat bat:false`.
- **Giọng clone** (mặc định TẮT): `LIVE_VOICE_CLONE=true` thì giọng của model được
  đổi sang giọng clone trước khi phát, ở container riêng `voice-clone` (xem
  [Giọng clone](#giọng-clone-tuỳ-chọn-cần-card-nvidia)). Container đó không chạy hoặc
  bị lỗi thì bot tự nói bằng giọng gốc. Mỗi lúc chỉ phục vụ một buổi `/live`; `/live status` cho biết đang dùng giọng nào.
- **Phát nhạc** (mặc định BẬT): ai muốn nghe nhạc thì **gọi tên rồi nói**
  ("My ơi, mở bài gì của Sơn Tùng đi"), nói kiểu gì cũng được. Bot tự hiểu,
  tìm trên YouTube, báo tên bài rồi phát sau khoảng 10 giây. Đang phát mà xin
  thêm thì xếp hàng chờ. Bỏ bài, tắt nhạc, to nhỏ cũng nói là được. Bot nói thì
  nhạc tự nhỏ lại. Bài dài quá `LIVE_MUSIC_MAX_MINUTES` bị bỏ qua. Không cần
  API key. Tắt: `/toggle_feature ten:live_music bat:false`.
  Tự nhiên **mọi bài đều không tải được** là do YouTube đổi cơ chế, nâng yt-dlp:
  `docker compose build --no-cache && docker compose up -d`.
- **Chế độ tiếng Anh** (mặc định TẮT): `/toggle_feature ten:live_english bat:true`.
  Từ lần `/live join` sau, bot **nói và nhắn mọi thứ thuộc `/live` bằng tiếng
  Anh** (thông báo, phiên âm, `/live status`). Người trong kênh vẫn nói tiếng
  Việt được, bot hiểu nhưng trả lời bằng tiếng Anh. Persona vẫn giữ nguyên tính
  cách. Buổi đang chạy không đổi, phải `/live leave` rồi join lại. Bảo bot nghỉ
  bằng tiếng Anh hay tiếng Việt đều được. Giọng dùng `LIVE_VOICE_NAME_EN` (mặc định `Zephyr`).

> **Quyền riêng tư:** từ lúc được gọi tên tới lúc đóng Gemini Live, giọng nói
> của mọi người trong kênh được gửi tới Google (gồm cả tối đa 8 giây ngay trước
> khi bot nhận ra tên). Vì vậy `/live join` thông báo công khai trong kênh text, ai trong
> kênh cũng dừng được bằng `/live leave`, và bot **không ghi âm, không lưu**
> nội dung hội thoại.
>
> **Chiều NGHE là phần mong manh nhất của bot.** Discord chưa bao giờ document
> voice receive; thư viện `discord-ext-voice-recv` là không chính thức, và
> trong kênh E2EE nó cần `services/voice_recv_fix.py` để giải mã DAVE — thiếu
> patch đó thì bot nhận được toàn frame rác. Chi tiết:
> `docs/voice-live-chat-plan.md` và `docs/voice-dave-findings.md`.

### Playlist nhạc (`playlist`)

Server đã có bot phát nhạc riêng (prefix `m!`); Callera chỉ làm **sổ ghi chép
playlist** để không phải đi tìm lại từng bài mỗi lần muốn nghe một set quen.
Callera cố ý **không** tự gửi `m!play` vào kênh — bot tự gọi bot dễ tạo vòng
lặp và dễ bị coi là spam, nên người dùng copy khối lệnh rồi tự dán.

- `/playlist create ten:<tên>` — tạo playlist của riêng bạn (tối đa 20
  playlist/người/server)
- `/playlist add ten:<tên> bai:<nội dung>` — thêm bài. Nhập `m!play Túy Âm`
  hoặc gõ thẳng `Túy Âm` đều được (tự chuẩn hoá về `m!play ...`). Nhiều bài
  một lượt thì cách nhau bằng dấu `|`; bài có dấu `|` trong tên thì gõ `\|`
- Tên playlist và tên bài **không chặn ký hiệu nào** — dấu câu, emoji,
  markdown, backtick đều được; chỉ giới hạn độ dài (64 ký tự/tên,
  200 ký tự/bài)
- `/playlist remove ten:<tên> bai:<nội dung>` — xoá bài theo so khớp **không
  phân biệt hoa thường và dấu** (`tuy am` khớp `Túy Âm`); không khớp thì không
  xoá gì, chỉ gợi ý bài gần giống. Cũng xoá được bằng số thứ tự
- `/playlist show ten:<tên> [so_luong] [tat_ca] [cua]` — xem nội dung dạng mỗi
  bài 1 dòng, mặc định 20 bài/trang, có nút `◀ ▶` lật trang; `tat_ca:true` để
  hiện toàn bộ, `cua:@ai_đó` để xem playlist người khác
- `/playlist list` — liệt kê playlist của bạn trong server
- `/playlist delete ten:<tên>` — xoá hẳn playlist (có bước xác nhận)
- **Nút `📋 Copy nội dung`** — gửi riêng cho bạn đúng khối text thô để copy
  một lần rồi dán cho bot nhạc. Playlist dài quá 1 message thì tự chia khối và
  đính kèm file `.txt` đầy đủ

Chi tiết thiết kế + lý do từng quyết định: xem `docs/playlist-feature-plan.md`.

## Cấu trúc dự án

```
discord-image-bot/
├── bot.py                   # Entry point — tạo bot, gắn ImageAggregator + DB, load cogs
├── config.py                 # Đọc toàn bộ biến môi trường (.env) ở 1 chỗ
├── requirements.txt
├── .env.example
├── Dockerfile
├── docker-compose.yml
├── voice-clone/              # Container đổi giọng (RVC, cần card NVIDIA)
│
├── data/                    # Data tag/địa danh (code) + file bot.sqlite3 (runtime, gitignore)
│   ├── random_tags.py
│   └── guess_locations.py
│
├── services/                # Strategy pattern — nguồn ảnh (Unsplash/Pexels/Pixabay)
│   ├── base.py
│   ├── unsplash.py
│   ├── pexels.py
│   ├── pixabay.py
│   ├── aggregator.py
│   ├── tts_service.py        # Google Cloud TTS (Chirp 3: HD) — text -> mp3
│   ├── voice_player.py       # Phát audio vào voice + giữ session, DÙNG CHUNG cho mọi cog
│   ├── dave_fix.py           # Vá DAVE/E2EE chiều NÓI — THIẾU LÀ KHÔNG AI NGHE ĐƯỢC
│   ├── voice_recv_fix.py     # Vá DAVE chiều NGHE — THIẾU LÀ BOT NHẬN TOÀN FRAME RÁC
│   ├── youtube_music.py      # Tìm + tải nhạc YouTube (yt-dlp, tiến trình riêng)
│   ├── live_music.py         # Hàng chờ nhạc của một buổi /live
│   ├── web_search.py         # Tìm web cho /live (Groq browser_search -> Google News)
│   ├── voice_clone.py        # Đổi giọng /live sang giọng clone (nối tới voice-clone/)
│   ├── live_audio.py         # Resample 48k/16k/24k + mix nhiều người + AudioSource stream
│   └── live_voice_service.py # Gemini Live API (gemini-4-live) — audio 2 chiều
│
├── db/                      # Lớp dữ liệu SQLite (farewell, playlist, config)
│   ├── connection.py         # init_db() — mở kết nối, tạo bảng nếu chưa có
│   ├── farewell_repository.py # get/set/clear_farewell()
│   └── playlist_repository.py # CRUD playlist + bài hát
│
├── utils/                   # Hàm dùng chung
│   ├── text.py                # normalize_text()
│   ├── image_processing.py    # download_image_bytes(), blur_image_bytes()
│   ├── embeds.py               # build_image_embed()
│   ├── playlist_format.py      # chuẩn hoá "m!play ...", cắt trang, render khối copy
│   ├── tts_text.py             # bỏ markdown/emoji/link + cắt ngắn để TTS đọc
│   └── last_channel_tracker.py # theo dõi kênh chat gần nhất mỗi user (RAM)
│
└── cogs/                    # Mỗi tính năng = 1 file
    ├── photo.py
    ├── rating.py
    ├── battle.py
    ├── guess.py
    ├── blur_guess.py
    ├── playlist.py
    ├── live_chat.py          # /live — trò chuyện voice 2 chiều bằng gemini-4-live
    └── farewell.py
```

Chi tiết kiến trúc: xem `KIEN_TRUC.md`. Danh sách tính năng đầy đủ: xem
`TINH_NANG_DA_LAM.md`. Đề xuất tính năng tương lai: xem `DE_XUAT_CHUC_NANG.md`.

## Yêu cầu hệ thống

- Python 3.12+ (nếu chạy local không qua Docker)
- Docker + Docker Compose (nếu chạy qua container — khuyến khích)
- Tài khoản Discord Developer + 1 trong 3 API key ảnh (Unsplash/Pexels/Pixabay)

## Cấu hình `.env`

Copy `.env.example` thành `.env` rồi điền giá trị thật:

| Biến | Bắt buộc | Ghi chú |
|---|---|---|
| `DISCORD_TOKEN` | Có | Token bot, lấy từ [Discord Developer Portal](https://discord.com/developers/applications) |
| `UNSPLASH_ACCESS_KEY` | Không* | Free 50/giờ (Demo) → 5000/giờ (Production) |
| `PEXELS_API_KEY` | Không* | Free 200/giờ, 20.000/tháng |
| `PIXABAY_API_KEY` | Không* | Free, không giới hạn request |
| `SQLITE_DB_PATH` | Không | Mặc định `data/bot.sqlite3`, dùng cho module farewell |
| `GEMINI_API_KEY` | Không** | Nguồn hỏi đáp ƯU TIÊN (có Google Search Grounding). Key **AI Studio**, lấy ở [aistudio.google.com/apikey](https://aistudio.google.com/apikey). Free tier hẹp: ~10 request/phút, 250 request/ngày |
| `GEMINI_FALLBACK_1` … `_4` | Không | Key AI Studio **dự phòng**, dùng lần lượt 1 → 4 khi key chính hết quota/lỗi. Không cần đủ 4, để trống thì bỏ qua. Dùng cho cả hỏi đáp (vắt hết key Gemini mới sang Groq) và `/live` (đổi key khi nối lại). Lưu ý: free tier tính quota **theo project**, nên key của cùng một project sẽ hết quota cùng lúc — muốn dự phòng thật thì tạo key ở project/tài khoản khác |
| `GEMINI_MODEL` | Không | Mặc định `gemini-3.5-flash`, dùng cho mọi key Gemini. **Đừng** đặt `gemini-2.5-flash`: key AI Studio mới tạo bị 404 `no longer available to new users`. Hạn mức rộng hơn: `gemini-3.5-flash-lite` |
| `GOOGLE_CONSOLE_TTS_API_KEY` | Không | Để bot **đọc** câu trả lời trong voice. Key **Google Cloud** (phải bật Cloud Text-to-Speech API cho project) — khác `GEMINI_API_KEY` là key AI Studio. Để trống thì bot chỉ trả lời text |
| `TTS_VOICE_NAME` | Không | Mặc định `vi-VN-Chirp3-HD-Achernar`. Có 30 giọng `vi-VN-Chirp3-HD-*`, liệt kê bằng `GET https://texttospeech.googleapis.com/v1/voices?languageCode=vi-VN&key=...` |
| `TTS_SPEAKING_RATE` | Không | Mặc định `1.0`. Chirp 3: HD **không** nhận `pitch` (API trả 400), chỉ đổi được tốc độ |
| `GEMINI_LIVE_API_KEY` | Không | Cho `/live` (trò chuyện voice 2 chiều). Key **AI Studio**, cùng loại `GEMINI_API_KEY`. Nên để key RIÊNG: voice tính token theo giây audio nên dễ làm hỏi đáp hết quota theo. Để trống thì tự lấy `GEMINI_API_KEY`; cả hai trống thì `/live` tự tắt. Các key `GEMINI_FALLBACK_*` cũng được dùng làm dự phòng cho `/live` |
| `GEMINI_LIVE_MODEL` | Không | Mặc định `gemini-4-live`. Khác: `gemini-3.8-live`. Liệt kê model Live: `GET https://generativelanguage.googleapis.com/v1beta/models?key=...` rồi lọc `bidiGenerateContent` |
| `LIVE_VOICE_NAME` | Không | Giọng của model, để trống = mặc định (`Zephyr`). **2150 giọng**, 2 họ: tên một từ (`Kore`, `Puck`, `Charon`…, 30 giọng cổ điển) và tên có gạch ngang (thư viện mở rộng, riêng tiếng Việt có **40 giọng** `vi-vn-*` như `vi-vn-assistant-8`, `vi-vn-tutor-5`, `vi-vn-assistant-3`). Liệt kê: `GET https://generativelanguage.googleapis.com/v1beta/voices?type=prebuilt&pageSize=1000&key=...`. KHÔNG dùng tên giọng Chirp 3: HD ở đây |
| `LIVE_LANGUAGE_CODE` | Không | Mặc định `vi-VN` |
| `LIVE_VOICE_NAME_EN` | Không | Giọng khi bật chế độ tiếng Anh (`live_english`). Mặc định `Zephyr`. Đừng dùng giọng `vi-vn-*`: sẽ ra tiếng Anh giọng Việt |
| `LIVE_LANGUAGE_CODE_EN` | Không | Mặc định `en-US`, dùng khi bật `live_english` |
| `LIVE_FOLLOWUP_SECONDS` | Không | Mặc định `5`. Bot trả lời xong mà không ai nói gì tiếp trong chừng này giây thì đóng Gemini Live, chờ gọi tên lại |
| `LIVE_WAKE_MODEL_DIR` | Không | Mặc định `models/wake-word-vi` (Dockerfile tải sẵn). Chỉ cần đặt khi chạy ngoài Docker |
| `LIVE_IDLE_TIMEOUT_SECONDS` | Không | Mặc định `0` (tắt). Đặt số giây để bot tự rời khi không ai nói quá lâu |
| `LIVE_MAX_SESSION_MINUTES` | Không | Mặc định `0` (tắt). Đặt số phút để giới hạn độ dài mỗi buổi |
| `LIVE_SMART_STOP` | Không | Mặc định `true`. Bảo bot nghỉ bằng lời (nói kiểu gì cũng được) là bot tự hiểu và rời kênh, không có từ khoá cứng. `false` = chỉ dừng bằng `/live leave` |
| `LIVE_WEB_SEARCH` | Không | Mặc định `true`. Bot tự tìm web khi được hỏi tin mới, giá cả, tỉ số… (chậm hơn 2–3 giây, câu tìm hiện trong phiên âm). Cần `GROQ_API_KEY`, không có thì chỉ đọc được tiêu đề Google News |
| `LIVE_MUSIC_VOLUME` | Không | Mặc định `35`. Âm lượng nhạc lúc đầu trong `/live`, 0–100 |
| `LIVE_MUSIC_MAX_MINUTES` | Không | Mặc định `15`. Bài dài hơn bị bỏ qua lúc tìm |
| `LIVE_HALF_DUPLEX` | Không | Mặc định `true` — lúc bot nói thì không nghe (chống chồng tiếng ở kênh đông). `false` để ngắt lời bot được |

*Cần ít nhất 1 trong 3 API key ảnh, không bắt buộc phải có đủ cả 3.

**Cần ít nhất 1 trong 3 key hỏi đáp (`GEMINI_API_KEY`, `GROQ_API_KEY`,
`VYCE_API_KEY`), không bắt buộc đủ cả 3.

### Đăng ký Discord Bot

1. Tạo application tại [Discord Developer Portal](https://discord.com/developers/applications)
2. Vào tab **Bot** → tạo token → dán vào `DISCORD_TOKEN`
3. Bật **MESSAGE CONTENT INTENT** ở tab Bot (bắt buộc, nếu không
   `/guess_location` và `/blur_guess` không đọc được nội dung tin nhắn đoán)
4. Vào tab **OAuth2 > URL Generator**, chọn scope `bot` + `applications.commands`,
   permissions tối thiểu: `Send Messages`, `Read Message History`,
   `Add Reactions`, `Embed Links`, `Attach Files`; thêm `Connect` + `Speak`
   nếu muốn bot đọc câu trả lời trong voice và nhắc học tập bằng audio
5. Dùng URL sinh ra để mời bot vào server

## Chạy local (không qua Docker)

```bash
# 1. Tạo virtual environment
python3 -m venv venv
source venv/bin/activate  # Windows: venv\Scripts\activate

# 2. Cài dependency
pip install -r requirements.txt

# 3. Cấu hình .env
cp .env.example .env
# ... điền DISCORD_TOKEN và ít nhất 1 API key ảnh

# 4. Chạy bot
python bot.py
```

File SQLite (`data/bot.sqlite3`) sẽ tự tạo ở lần chạy đầu tiên, không cần
setup gì thêm.

## Chạy bằng Docker (khuyến khích)

```bash
# 1. Cấu hình .env (giống bước trên)
cp .env.example .env

# 2. Build và chạy
docker compose up -d --build

# 3. Xem log
docker compose logs -f bot

# 4. Dừng bot
docker compose down
```

`docker-compose.yml` mount thư mục `./data` từ host vào `/app/data` trong
container — file `bot.sqlite3` được lưu bền vững trên host, không mất khi
container bị rebuild hoặc xoá.

### Giọng clone (tuỳ chọn, cần card NVIDIA)

1. Chép thư mục `voicemodel/` (`voicemodel.pth` + `voicemodel.index`) vào đây. Nó
   **không có trong git**: ai có nó cũng giả được giọng này.
2. Trong `.env` đặt `COMPOSE_PROFILES=voice-clone` và `LIVE_VOICE_CLONE=true`.
3. `docker compose up -d --build`. Lần đầu tải thêm vài GB.

Chờ `docker compose logs voice-clone` hiện `SẴN SÀNG`. Máy không có card NVIDIA thì
**đừng đặt** `COMPOSE_PROFILES`.

## Slash sync khi thêm/đổi lệnh

- **Guild-specific sync**: cập nhật gần như tức thì
- **Global sync** (mặc định trong `bot.py` hiện tại qua `bot.tree.sync()`):
  có thể mất tới 1 giờ để Discord cập nhật trên tất cả server
- Đổi tên command chỉ cần **restart bot**, không cần mời lại bot vào server

## Lưu ý kỹ thuật

- `403 error code 160002` khi bot cố gửi tin nhắn = thiếu quyền
  **Read Message History** ở role của bot trong server đó (lỗi cấp quyền
  guild, không phải cấu hình Developer Portal).
- Google Custom Search JSON API không dùng được cho project mới — đây là lý
  do bot dùng Unsplash/Pexels/Pixabay thay vì Google Images.
- Pinterest không có API search công khai theo từ khóa nên không được tích
  hợp làm nguồn ảnh thứ 4.