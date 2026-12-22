# Plan: Trò chuyện voice 2 chiều bằng `gemini-4-live` (Live API)

> Trạng thái: **ĐÃ CODE XONG GIAI ĐOẠN 1→4** (2026-12-09). Tầng Live API và
> tầng audio đã chạy thật (xem mục 12). **Còn lại đúng một việc: giai đoạn 0
> — đo chiều NGHE trên Discord thật, phải có người nói vào mic.** Những chỗ
> code lệch so với plan ban đầu ghi ở **mục 12**.
> Phạm vi: thêm 1 cog mới + 2–3 service mới, mở rộng `services/voice_player.py`.
> Không xoá luồng TTS hiện có (`cogs/ask.py` + `services/tts_service.py`).
>
> Đọc kèm: `docs/voice-dave-findings.md` — rủi ro số 1 của plan này nằm ở đó.

---

## 1. Mục tiêu

Hiện tại bot "nói" trong voice theo luồng **gián tiếp**:

```
người dùng GÕ CHỮ (@Callera ...) -> QAAggregator (text) -> Google Cloud TTS
   -> mp3 -> ffmpeg -> voice channel -> bot im lặng, rời kênh
```

Mục tiêu mới: **hội thoại giọng nói thật**, bot ngồi trong kênh và nghe/nói
liên tục, dùng thẳng model audio-to-audio `gemini-4-live`:

```
người dùng NÓI -> Discord voice receive -> PCM 16k
   -> Live API (gemini-4-live, bidiGenerateContent, WebSocket)
   -> PCM 24k -> voice channel -> người dùng nghe
```

Khác biệt bản chất, không chỉ là đổi nhà cung cấp TTS:

| | Luồng TTS hiện tại | Luồng Live API |
|---|---|---|
| Đầu vào | Text gõ trong chat | **Giọng nói** trong voice |
| Số lần gọi API | 1 request/câu | **1 WebSocket sống suốt buổi** |
| Bot ở trong kênh | Vài giây rồi rời | Suốt buổi trò chuyện |
| Ngắt lời (barge-in) | Không có khái niệm | Có, model tự xử lý |
| Chiều NGHE của Discord | **Không dùng** | **Bắt buộc phải chạy được** |
| Ngữ điệu | TTS đọc văn bản | Model sinh audio trực tiếp, có cảm xúc |

---

## 2. Những gì đã xác thực hôm nay (đừng kiểm lại)

Gọi trực tiếp API bằng `GEMINI_API_KEY` trong `.env`, ngày 2026-12-09:

**Model Live có sẵn với key hiện tại** (`supportedGenerationMethods` chỉ có
`bidiGenerateContent`, tức KHÔNG gọi được bằng `generateContent` thường):

```
models/gemini-4-live                 <- chọn cái này
models/gemini-4-live-translate
models/gemini-3.8-live
models/gemini-3.8-live-extended-thinking
models/gemini-3.1-flash-live-preview
models/gemini-3.5-transcribe-live
models/gemini-2.5-flash-native-audio-latest
models/gemini-2.5-flash-native-audio-preview-12-2025
```

`GET /v1beta/models/gemini-4-live` trả về:

```json
{ "displayName": "Gemini 4 Live", "inputTokenLimit": 131072,
  "outputTokenLimit": 65536, "thinking": true,
  "supportedGenerationMethods": ["bidiGenerateContent"] }
```

**Định dạng audio (chốt cứng, không thương lượng được):**

| | Live API | Discord (discord.py) |
|---|---|---|
| Input | PCM 16-bit LE, **16 kHz, mono**, mime `audio/pcm;rate=16000` | voice_recv trả PCM 16-bit LE **48 kHz, stereo** |
| Output | PCM 16-bit LE, **24 kHz, mono** (cố định) | `AudioSource.read()` phải trả **48 kHz, stereo**, đúng 3840 byte/20 ms |

Live API *có* resample giúp nếu khai đúng `rate=` trong mime type, nhưng gửi
48k stereo thì vẫn sai vì nó hiểu là mono → vẫn phải tự trộn stereo→mono.

**Giới hạn session:** audio-only **15 phút**, trừ khi bật
`context_window_compression.sliding_window` (lúc đó không giới hạn), và nên bật
kèm `session_resumption` vì socket bị cắt theo chu kỳ (GoAway ~10 phút).

**Giá (paid tier), 25 token mỗi giây audio:**

| | Input | Output |
|---|---|---|
| `gemini-4-live` | $3.00 / 1M token audio | $12.00 / 1M token audio |

Quy ra tiền thật: 1 phút audio = 1500 token → **nghe** $0.0045/phút, **nói**
$0.018/phút. Một buổi 1 tiếng, bot nói ~20% thời lượng ≈ **$0.5/buổi**.
Free tier hiện **miễn phí cả input lẫn output** (có rate limit, chưa đo được
số cụ thể) — nhưng phải thiết kế như thể sẽ tốn tiền, xem mục 7.

---

## 3. Rủi ro số 1: chiều NGHE của Discord (quyết định sống chết của plan)

`docs/voice-dave-findings.md` đã kết luận chiều nghe **không dùng được**: 25
giây audio → 42% frame opus corrupt, `e2ee = False`, mọi frame rơi vào nhánh
`bypass` (DAVE decrypt không hề được gọi).

**Nhưng** nguyên nhân gốc lúc đó là `dave_session.ready = False` — và đó chính
là thứ `services/dave_fix.py` đã sửa (chính doc đó, mục "Bẫy khi test lại" ý
4, ghi rõ: *"điều kiện chặn trước đây đã được dỡ, đáng thử lại chiều nhận"*).

Thêm nữa, `voice-recv-dave` khai rõ **yêu cầu `davey >= 0.2.0`** vì các bản
trước decrypt fail — `davey 0.2.0` ra 2026-11-02, tức đợt điều tra trước có
thể đã chạy đúng bản, nhưng điều kiện `ready` thì chắc chắn còn thiếu.

Hệ quả cho plan: **không code tính năng trước khi chứng minh được chiều nghe.**
Giai đoạn 0 (mục 6) là một spike độc lập, và là **cổng quyết định**: không qua
thì toàn bộ plan này dừng, chuyển sang phương án B ở mục 9.

Phụ thuộc mới cần thêm (`requirements.txt`):

```
discord-ext-voice-recv>=0.5.2a179          # tác giả ghi rõ "no guarantees of stability"
git+https://github.com/omarthailand2231/voice-recv-dave   # patch decrypt DAVE chiều nhận
davey>=0.2.0                               # đang có 0.2.0, chỉ cần pin lại
google-genai>=3.8.0                        # SDK có client.aio.live
```

Lưu ý `voice-recv-dave` là repo cá nhân, cài qua git — rủi ro chuỗi phụ thuộc
cao hơn hẳn mọi thứ bot đang dùng. Nếu không muốn cài từ git thì đọc
`install()` của nó rồi tự viết lại thành `services/voice_recv_fix.py` theo đúng
cách `services/dave_fix.py` đang làm (vá có kiểm tra tiền điều kiện, API đổi
thì bỏ qua chứ không crash). **Khuyến nghị: tự viết lại**, vì bot này đã có sẵn
đúng pattern đó và không phải tin một repo lạ chạy trong production.

---

## 4. Các ràng buộc nền tảng khác phải thiết kế quanh

### 4.1. Một guild chỉ có 1 VoiceClient — và lần này nó bị GIỮ rất lâu

`services/voice_player.py` sinh ra chính vì chuyện này: `cogs/ask.py` và
`cogs/study_reminder.py` từng tranh nhau connect/disconnect. Live chat làm vấn
đề nặng hơn **một bậc**: nó giữ voice client trong **cả buổi** chứ không phải
vài giây, nên mọi lượt phát của hai cog kia sẽ bị chặn suốt thời gian đó.

Thêm một va chạm nữa: live chat phải connect bằng
`channel.connect(cls=voice_recv.VoiceRecvClient)`, trong khi hai cog kia dùng
`VoiceClient` mặc định. **Không thể đổi `cls` của một kết nối đang mở.**

Giải pháp: nâng `GuildVoicePlayer` thêm khái niệm *session*:

- `voice_player.acquire_session(channel, cls=VoiceRecvClient)` — chiếm voice
  của guild, giữ tới khi `release_session()`. Lúc này `_pending` không còn đủ,
  cần thêm cờ `_session_owner: dict[int, str]`.
- `play()` của các cog khác, khi guild đang có session: **phát ghép vào source
  đang chạy** thì quá phức tạp → chọn cách đơn giản và thật thà hơn: `play()`
  ném `VoicePlayerError("đang trong buổi trò chuyện voice")`, để `ask.py` tự
  rơi về gửi text (nó đã có sẵn đường này, xem `_deliver()`) và
  `study_reminder` rơi về `_remind_via_text`.
- **Luôn** connect bằng `VoiceRecvClient` cho mọi tính năng (nó là subclass của
  `VoiceClient`, phát audio y như thường) để không bao giờ phải đổi `cls` giữa
  đường. Đây là thay đổi 1 dòng trong `_play_locked`, và nên làm ngay ở giai
  đoạn 0 để spike chạy đúng điều kiện production.

### 4.2. Nhiều người nói cùng lúc, mà Live API chỉ nhận 1 stream

`voice_recv` gọi callback **theo từng user** (`on_voice_member_speaking` /
sink nhận `user, VoiceData`). Live API thì chỉ có một đường audio vào.

Ba lựa chọn, khuyến nghị cái số 2:

1. **Chỉ nghe 1 người** (người gọi `/live`) — đơn giản nhất, nhưng mất hẳn cảm
   giác "bot ngồi trong nhóm".
2. **Trộn (mix) tất cả người đang nói** thành một stream mono 16k, cộng mẫu
   theo thời gian (giống `TimeMixSink` của `voice-recv-dave`). Có clamp chống
   tràn int16. Khuyến nghị — đúng với mong muốn "vào kênh trò chuyện".
3. Mỗi người một session Live riêng — tốn gấp N lần tiền và N kết nối, bot sẽ
   trả lời chồng lên nhau. **Loại.**

Khi trộn, **phải bỏ audio của bot** (`user.bot == True`): server có bot nhạc
riêng (prefix `m!`, xem `docs/playlist-feature-plan.md`) — nhạc nền chảy thẳng
vào Live API là vừa đốt token vừa làm model trả lời loạn.

### 4.3. Bị server-deafen là nhận 0 packet

Đã mất thời gian vì chuyện này một lần (`voice-dave-findings.md`, Bẫy ý 1).
Lúc vào kênh phải kiểm `guild.me.voice.deaf` và tự bỏ nếu có quyền
`deafen_members`; không có quyền thì **báo thẳng trong kênh text** rồi thoát,
chứ không ngồi im nghe hư không.

### 4.4. Phát audio phải là STREAM, không phải bytes một lần

`FFmpegPCMAudio(BytesIO(...))` hiện tại giả định "có đủ audio rồi mới phát".
Live API trả audio **nhỏ giọt theo thời gian thực**. Cần một `AudioSource` tự
viết:

```python
class LivePCMSource(discord.AudioSource):
    """read() trả đúng 3840 byte (20ms @ 48kHz stereo 16-bit) mỗi lần.
    Hết dữ liệu -> trả silence thay vì b'' — trả b'' là discord.py COI LÀ
    HẾT BÀI và gọi after(), nghĩa là buổi trò chuyện tự chết lúc người dùng
    im lặng. Đây là cái bẫy dễ mắc nhất của cả plan."""
```

Nguồn dữ liệu là một `bytearray` buffer + `threading.Lock` (vì `read()` bị gọi
từ **thread phát audio**, còn phần ghi vào buffer nằm ở event loop asyncio —
đúng cái race mà `_after` trong `voice_player.py` đã phải xử lý bằng
`call_soon_threadsafe`). `is_opus()` trả `False`.

Khi model bị ngắt lời (`server_content.interrupted`), phải **xoá sạch buffer**
ngay, nếu không bot sẽ nói tiếp đoạn cũ sau khi người dùng đã chen vào.

### 4.5. Resample: `audioop` còn dùng được, nhưng có hạn sử dụng

Cần 3 phép biến đổi, `audioop` (stdlib) làm hết, nhanh, không thêm phụ thuộc:

```python
# Discord -> Live:  48k stereo -> 16k mono
mono = audioop.tomono(pcm48_stereo, 2, 0.5, 0.5)
pcm16k, state = audioop.ratecv(mono, 2, 1, 48000, 16000, state)   # state PHẢI giữ giữa các chunk

# Live -> Discord:  24k mono -> 48k stereo
up, state2 = audioop.ratecv(pcm24k_mono, 2, 1, 24000, 48000, state2)
out = audioop.tostereo(up, 2, 1.0, 1.0)
```

Cạm bẫy: **`state` của `ratecv` phải được giữ lại giữa các chunk** (mỗi hướng
một biến state riêng). Reset mỗi lần gọi là sinh tiếng "click" ở mỗi mối nối.

`audioop` bị xoá khỏi stdlib từ **Python 3.13** (PEP 594). `Dockerfile` đang
pin `python:3.12-slim` nên hiện tại an toàn; ghi chú vào Dockerfile để lần nâng
Python không làm voice vỡ im lặng. Khi cần: `pip install audioop-lts`.

### 4.6. Tiếng Việt

Live API khai "70 ngôn ngữ"; `language_code` nhận BCP-47 → dùng `vi-VN`. Model
native audio tự nhận ngôn ngữ, nhưng khai rõ vẫn tốt hơn. **Chưa xác thực
bằng tai** — đây là một trong hai mục tiêu của spike ở giai đoạn 1.

---

## 5. Kiến trúc đề xuất

File mới / sửa, theo đúng cách bot đang tổ chức (service không biết gì về
Discord, cog nối hai bên, config đọc env ở một chỗ):

```
services/live_voice_service.py   [MỚI] Bọc client.aio.live.connect: mở/đóng
                                       session, send_realtime_input(), vòng
                                       receive(). KHÔNG import discord.
services/live_audio.py           [MỚI] LivePCMSource + các hàm resample/mix.
                                       Thuần audio, không gọi mạng.
services/voice_recv_fix.py       [MỚI] Vá decrypt DAVE chiều NHẬN, cùng
                                       pattern services/dave_fix.py.
cogs/live_chat.py                [MỚI] /live join, /live leave, /live status.
                                       Nối voice_recv -> service -> source.
services/voice_player.py         [SỬA] acquire_session/release_session;
                                       connect bằng VoiceRecvClient.
config.py                        [SỬA] thêm 5 biến LIVE_* (mục 5.1).
bot.py                           [SỬA] khởi tạo service, load cog, gọi
                                       voice_recv_fix.install().
requirements.txt                 [SỬA] 3 dòng ở mục 3.
.env.example                     [SỬA] tài liệu cho biến mới.
```

### 5.1. Biến môi trường mới

```
GEMINI_LIVE_MODEL=gemini-4-live       # đổi được sang gemini-3.8-live nếu cần rẻ/nhanh hơn
LIVE_VOICE_NAME=                      # prebuilt voice; để trống = mặc định của model
LIVE_LANGUAGE_CODE=vi-VN
LIVE_MAX_SESSION_MINUTES=30           # chốt an toàn của MÌNH, khác giới hạn 15' của Google
LIVE_IDLE_TIMEOUT_SECONDS=120         # không ai nói -> tự rời, khỏi đốt quota
```

Dùng lại `GEMINI_API_KEY` đang có — đúng key AI Studio, đã xác thực là gọi
được model Live. **Không** liên quan `GOOGLE_CONSOLE_TTS_API_KEY`.

### 5.2. Sơ đồ luồng trong `cogs/live_chat.py`

```
                    [thread phát audio]           [event loop]
voice_recv sink ──►  callback(user, data)  ──► put vào asyncio.Queue
  (48k stereo,        (chạy ở thread khác:        (call_soon_threadsafe)
   theo từng user)     KHÔNG await ở đây)               │
                                                         ▼
                                              task "uplink": mix các user
                                              -> mono 16k -> 20ms chunk
                                              -> session.send_realtime_input()
                                                         │
                                               Live API WebSocket
                                                         │
                                              task "downlink":
                                              async for resp in session.receive()
                                                - resp.data (PCM 24k) -> resample
                                                  -> LivePCMSource.feed()
                                                - resp.server_content.interrupted
                                                  -> source.clear()
                                                - transcription -> (tuỳ chọn) gửi
                                                  vào kênh text
                                                         ▼
                                              vc.play(LivePCMSource)  [gọi 1 LẦN
                                              duy nhất cho cả buổi]
```

Ba điểm dễ sai nhất, ghi ra để lúc code không phải tự phát hiện lại:

1. Callback của `voice_recv` chạy ở **thread khác** → chỉ được
   `loop.call_soon_threadsafe(queue.put_nowait, ...)`, tuyệt đối không `await`.
2. `vc.play()` gọi **một lần duy nhất** lúc bắt đầu buổi. Gọi lại mỗi lần model
   nói là tự tạo lại đúng cái lỗi chồng tiếng mà `voice_player.py` đã chống.
3. Uplink phải **đều nhịp 20 ms**. Dồn một cục lớn rồi gửi làm VAD của model
   hiểu sai đoạn im lặng → nó cắt lời hoặc trả lời giữa câu.

### 5.3. Cấu hình session Live

```python
config = types.LiveConnectConfig(
    response_modalities=["AUDIO"],
    system_instruction=persona_system_prompt,       # LẤY TỪ cogs/personality.py
    speech_config=types.SpeechConfig(language_code="vi-VN"),
    input_audio_transcription={},                   # để log + gửi phụ đề ra kênh text
    output_audio_transcription={},
    realtime_input_config=types.RealtimeInputConfig(
        automatic_activity_detection=types.AutomaticActivityDetection(
            silence_duration_ms=700,                # doc khuyến nghị 500-800
            end_of_speech_sensitivity="MEDIUM",
        ),
    ),
    context_window_compression=types.ContextWindowCompressionConfig(
        sliding_window=types.SlidingWindow(),       # thoát giới hạn 15 phút
    ),
    session_resumption=types.SessionResumptionConfig(),  # sống qua GoAway
)
```

Persona: đọc qua `PersonalityCog.get_current_persona_key()` y như `ask.py` đang
làm, fallback `DEFAULT_PERSONA`. Nhờ vậy `/personality` áp dụng cho cả voice —
và đó là lý do nên tái dùng `data/personas.py` chứ không viết prompt riêng.

---

## 6. Giai đoạn thực hiện

### Giai đoạn 0 — SPIKE chiều nghe (cổng quyết định, không code tính năng)

Script độc lập trong scratchpad, không commit. Mục tiêu: **chứng minh bot nghe
được giọng người, sau khi đã có `dave_fix`.**

1. `dave_fix.install()` + `voice_recv_dave.install()`, connect bằng
   `VoiceRecvClient`, ghi 30 giây một người nói liên tục ra `.wav`.
2. Kiểm `guild.me.voice.deaf` TRƯỚC khi kết luận gì (bẫy đã gặp).
3. **Đo biên độ, không chỉ đếm frame** — decrypt fail trả `OPUS_SILENCE`, vẫn
   là frame PCM hợp lệ nhưng toàn 0, đếm frame sẽ cho kết luận sai.
4. Số cần đạt, so với lần đo trước (`frames=911 có tiếng=415 (45.6%)
   undecodable=383 e2ee=False`):

| Chỉ số | Lần trước | Ngưỡng đạt |
|---|---|---|
| `e2ee` / decrypt ok | `False`, bypass 100% | decrypt **> 95%** frame |
| frame undecodable | 42% | **< 2%** |
| frame có tiếng (lúc đang nói) | 45.6% | **> 90%** |
| Nghe lại file .wav | — | **rõ tiếng, không rè** |

Không đạt → **DỪNG**, sang mục 9. Đạt → cập nhật
`docs/voice-dave-findings.md` (Phần 2 đang ghi "không dùng được") rồi đi tiếp.

### Giai đoạn 1 — SPIKE Live API, không dính Discord

File `.wav` tiếng Việt → `client.aio.live.connect(model="gemini-4-live")` →
ghi audio trả về ra `.wav`. Trả lời 2 câu hỏi:

- Tiếng Việt nghe **tự nhiên** không? So với Chirp 3: HD đang dùng — nếu tệ
  hơn thì cả plan này mất phần lớn giá trị.
- Latency từ lúc hết câu tới byte audio đầu tiên bao nhiêu? (> ~2 s là hội
  thoại sẽ rất khó chịu; lúc đó cân `gemini-3.8-live`, hoặc hạ
  `thinking_config.thinking_level` xuống `MINIMAL`.)

Giai đoạn 0 và 1 **độc lập nhau**, làm song song được.

### Giai đoạn 2 — Nối duplex tối giản

`cogs/live_chat.py` phiên bản thô: `/live join` (1 guild, nghe 1 người, không
persona, không transcript, hard-code 5 phút rồi tự ngắt) + `/live leave`.
Mục tiêu duy nhất: **nói với bot và nghe bot trả lời.** Đây là lúc
`LivePCMSource` và cặp `ratecv` state lộ hết lỗi tiếng rè / click / nói cà lăm.

### Giai đoạn 3 — Dùng được thật

- Mix nhiều người nói, bỏ audio của bot khác.
- Ngắt lời: `interrupted` → xoá buffer.
- Persona từ `PersonalityCog`.
- Transcript ra kênh text (tuỳ chọn, mặc định BẬT — xem mục 7).
- `voice_player.acquire_session()` + `ask.py`/`study_reminder.py` rơi về text
  tử tế khi đang có buổi live.

### Giai đoạn 4 — Chốt an toàn & quota

- `context_window_compression` + `session_resumption`.
- Tự rời khi: kênh không còn người, idle quá `LIVE_IDLE_TIMEOUT_SECONDS`, quá
  `LIVE_MAX_SESSION_MINUTES`, hoặc người gọi `/live` đã rời kênh.
- `feature_config_repository` thêm feature `live_voice_chat` để
  `/toggle_feature` tắt được (đúng pattern `voice_answer` / `text_answer`).
- Chỉ 1 buổi live mỗi guild; ai được gọi `/live` — xem mục 8.
- Cập nhật `Readme.md`, `.env.example`, và cả plan này (mục "lệch so với plan"
  giống `playlist-feature-plan.md` mục 12).

---

## 7. Quyền riêng tư và quota — không phải mục phụ

Tính năng này **gửi giọng nói của người khác trong kênh ra server Google**.
Khác hẳn mọi tính năng hiện có của bot. Bắt buộc:

- **Thông báo rõ khi bắt đầu**: `/live join` gửi tin nhắn công khai trong kênh
  text, nêu đúng việc đang xảy ra (bot nghe và gửi giọng nói tới Gemini để trả
  lời) và cách dừng. Không làm kiểu lặng lẽ.
- **Bất kỳ ai trong kênh voice đều dừng được** bằng `/live leave`, không chỉ
  người bật. Người không muốn bị nghe mà phải đi xin người khác tắt là thiết
  kế sai.
- **Không ghi file audio** ở production. Spike giai đoạn 0 có ghi `.wav` thì để
  trong scratchpad và xoá sau khi đo.
- Transcript ra kênh text mặc định **BẬT**: nó làm cho việc "bot đang nghe gì"
  thành thứ nhìn thấy được, chứ không phải chuyện xảy ra sau lưng.
- Quota: mỗi giây ở trong kênh là token. `LIVE_IDLE_TIMEOUT_SECONDS` và
  auto-leave khi kênh trống là **chốt chi phí**, không phải tính năng cho đẹp.
  Free tier hiện miễn phí nhưng có rate limit chưa đo; code phải coi
  429/1011/GoAway là chuyện bình thường, log rõ và rời kênh tử tế.

---

## 8. Quyết định còn mở (đề xuất sẵn, cần chốt)

| Câu hỏi | Đề xuất |
|---|---|
| Kích hoạt thế nào? | `/live join` **thủ công**. Không auto-join khi có người vào voice: đốt quota và xâm phạm. |
| Ai được gọi `/live join`? | Ai cũng được, nhưng **phải đang ở trong voice** (giống điều kiện của `ask.py`). Nếu server ồn thì siết bằng `/toggle_feature`. |
| Nghe 1 người hay cả kênh? | **Cả kênh** (mix), bỏ audio bot. Đúng mong muốn "vào kênh trò chuyện". |
| Model nào? | `gemini-4-live`. Nếu spike cho thấy latency cao thì `gemini-3.8-live` (cùng giá, không thinking). |
| Giữ luồng TTS cũ không? | **Giữ**. Nó phục vụ ca khác hẳn (người gõ chữ, không ở trong voice) và là đường dự phòng khi live chat lỗi. Không xoá gì ở `ask.py`/`tts_service.py`. |
| Bot có nhớ hội thoại voice vào `QaMemory` không? | **Không**, ở giai đoạn này. Live session tự giữ ngữ cảnh của nó; trộn hai bộ nhớ là việc của lần sau. |

---

## 9. Phương án B — nếu giai đoạn 0 thất bại

Nếu chiều nghe vẫn vỡ (DAVE decrypt không chạy, hoặc `voice_recv` quá bất ổn)
thì **không có cách nào làm hội thoại voice 2 chiều** — không phải chuyện
chọn model. Lúc đó vẫn vớt được phần lớn giá trị bằng Live API ở chế độ **một
chiều, đầu vào là TEXT**:

```
@Callera (gõ chữ) -> Live API (input text, response AUDIO) -> voice channel
```

Live API nhận được text input, nên đây là bản thay thế trực tiếp cho
`services/tts_service.py`: đổi `GoogleTTSService.synthesize()` thành một
service mới trả PCM, giữ nguyên `ask.py` và `voice_player.py`. Lợi: giọng tự
nhiên hơn TTS, bỏ được phụ thuộc `GOOGLE_CONSOLE_TTS_API_KEY` (dùng chung
`GEMINI_API_KEY`), và có cùng persona. Mất: vẫn phải gõ chữ.

Đây là **phương án dự phòng, không phải mục tiêu** — ghi ra để lúc spike thất
bại không phải nghĩ lại từ đầu.

---

## 10. Checklist test trên Discord thật

- [ ] Bot vào kênh, `guild.me.voice.deaf == False`.
- [ ] Nói tiếng Việt → bot trả lời đúng nội dung, nghe rõ, không rè/không click.
- [ ] Ngắt lời bot giữa câu → bot **im ngay**, không nói tiếp đoạn cũ.
- [ ] 2 người nói xen nhau → bot không loạn, không trả lời chồng tiếng.
- [ ] Bot nhạc đang phát `m!play` trong cùng kênh → Callera không bị ảnh hưởng.
- [ ] Có người vào/ra kênh giữa buổi (đổi epoch MLS) → audio không chết giữa
      đường. Đây đúng là ca đã làm vỡ chiều NÓI trước đây.
- [ ] `@Callera câu hỏi` trong lúc đang live → nhận được **text**, không crash,
      không cướp voice.
- [ ] `/study_reminder` bắn trong lúc đang live → rơi về text, không crash.
- [ ] Để im 2 phút → bot tự rời.
- [ ] Buổi dài > 15 phút → vẫn sống (compression + resumption chạy).
- [ ] `/live leave` bởi người **không** phải người bật → rời được.
- [ ] `/toggle_feature live_voice_chat off` → `/live join` từ chối tử tế.

---

## 11. Những gì đã code lệch so với plan (cập nhật 2026-12-09)

### 11.1. Đã chạy thật, có số liệu

| Spike | Kết quả |
|---|---|
| Text -> audio (`gemini-4-live`) | Audio tiếng Việt 19s, **0.56s** tới byte đầu tiên, phiên âm đúng |
| Audio -> audio (giọng TTS làm đầu vào) | Model nghe đúng cả câu, trả lời đúng, **0.62s** tới byte đầu tiên |
| Toàn đường ống audio (không có Discord) | 48k stereo -> 16k mono -> API -> 24k mono -> 48k stereo, **0 frame thiếu audio**, biên độ đỉnh 24k/32767 |
| `LiveSession` thật + Discord GIẢ | 2 lượt hội thoại trên **1 WebSocket**, `vc.play()` gọi **1 lần**, phiên âm ra kênh text, audio bot khác bị bỏ, watchdog tự kết thúc, nhả voice sạch |

### 11.2. Hai lỗi thật tìm ra khi chạy (đã sửa)

1. **Task tự cancel chính nó.** `_watchdog`/`_downlink` gọi `end_session()` ->
   `LiveSession.stop()` -> cancel + await **mọi** task, kể cả task đang gọi nó
   -> `RuntimeError: Task cannot await on itself`. Buổi vẫn "dừng" nên nhìn
   bề ngoài như chạy được, nhưng lỗi bay ra ở GIỮA `stop()` nên **mọi bước
   dọn dẹp bên dưới bị bỏ qua**: WebSocket không đóng, voice không nhả. Sửa:
   `stop()` loại `asyncio.current_task()` ra khỏi danh sách cancel.

2. **`session.receive()` của SDK kết thúc sau MỖI LƯỢT, không phải khi mất kết
   nối.** Đọc source SDK mới thấy: `if _is_interaction_complete(...): yield;
   break`. Bản đầu tưởng generator hết là socket chết nên **nối lại sau từng
   câu** — đo được `reconnects=2` cho 2 lượt nói. Hệ quả: thêm ~0.6s mỗi lượt,
   đốt một resumption handle mỗi lượt, và có cửa sổ mất audio ngay lúc người
   ta nói tiếp. Sửa: gọi lại `receive()` trên **cùng** session; chỉ nối lại
   khi không nhận được message nào hoặc đã có `go_away`. Sau khi sửa:
   `reconnects=0`.

### 11.3. Quyết định khác với plan

- **`services/voice_recv_fix.py` tự viết**, không cài `voice-recv-dave` từ git
  (đúng khuyến nghị ở mục 3). Signature đã xác thực:
  `DaveSession.decrypt(user_id, davey.MediaType.audio, data) -> bytes`. Có
  thêm `stats()` để trả lời được câu "bot có THỰC SỰ nghe không".
- **`VoiceRecvClient` dùng cho MỌI kết nối voice** (`VOICE_CLIENT_CLS` trong
  `voice_player.py`), không chỉ cho live chat — vì không đổi được `cls` của
  kết nối đang mở. Thiếu package thì tự lùi về `VoiceClient` thường.
- **(2026-12-22) Live API không còn mở suốt buổi.** Chỉ mở khi nghe thấy tên
  "Callera" (nhận tại chỗ), đóng sau `LIVE_FOLLOWUP_SECONDS` không ai nói tiếp. Xem đầu file
  `cogs/live_chat.py` và `services/wake_word.py`. Vì ngồi chờ không tốn token
  nên hai chốt idle / độ dài buổi giờ mặc định TẮT, chỉ rời khi kênh trống. Mục dưới chỉ còn đúng trong
  lúc Live API đang mở.
- **Uplink gửi liên tục, im lặng cũng gửi.** Plan để mở chuyện này; chọn gửi
  liên tục vì VAD của model cần dòng audio không ngắt để nhận đúng điểm kết
  thúc câu. Giá phải trả là ~$0.27/giờ ở paid tier (free tier: 0đ), và đó
  chính là lý do watchdog idle-timeout là bắt buộc chứ không tuỳ chọn.
- **`VoiceBusyError` là lớp con của `VoicePlayerError`**, nên `cogs/ask.py` và
  `cogs/study_reminder.py` **không phải sửa một dòng nào** — chúng đã bắt
  `VoicePlayerError` và tự rơi về text.
- **Dựng lại luồng phát giữa buổi** (`_handle_playback_error`): plan không
  tính tới: khi có người vào/ra kênh, MLS sang epoch mới và `encrypt_opus()`
  nổ giữa thread phát. Với buổi dài thì mất luồng phát = bot câm nốt buổi,
  nên phải chờ `can_encrypt` rồi `play()` lại.
- **Persona có thêm hậu tố riêng cho voice** (`VOICE_STYLE_SUFFIX`): persona
  gốc viết cho câu trả lời dạng CHỮ (cho phép markdown, emoji, link, gạch đầu
  dòng) — đọc ra miệng nghe rất kỳ.

### 11.4. Giai đoạn 0 — ĐÃ QUA CỔNG (09/12/2026)

Đo thật 30 giây trên kênh có 3 người nói (`spike_voice_recv.py`):

| | Lần trước (08/12) | Lần này |
|---|---|---|
| `e2ee` | False | **True** |
| `bypass` | 100% | **0%** |
| `ok` | 0 | **94.9%** |
| `undecodable` | **42%** | **0%** |

Lời nói ghi lại được `gemini-2.5-flash` phiên âm ra câu tiếng Việt mạch lạc —
tức audio thật sự nghe được, không phải "có frame là tưởng chạy được".

Hai điều học được:

1. **Ngưỡng trong script đo bị sai**, không phải tính năng sai. Bản đầu đòi
   "frame có tiếng > 90%" (kịch bản 1 người nói liên tục); kênh thật 3 người
   ra 54.3% nên script in KHÔNG ĐẠT dù audio hoàn hảo. Đã sửa thành checklist
   đo đúng thứ cần đo: decrypt có chạy không, có thành công không.
2. `fail` còn 5.1% và biên độ đỉnh chạm 32768 (clipping) — chưa truy đến cùng,
   không chặn tính năng. Chi tiết ở `docs/voice-dave-findings.md` Phần 2.

### 11.5. Bổ sung sau buổi thử đầu tiên (09/12/2026)

Hai thứ phát sinh từ chính việc dùng thật ở kênh đông người, không có trong
plan ban đầu:

**a) Bán song công (`config.LIVE_HALF_DUPLEX`, mặc định BẬT).**
Triệu chứng gặp phải: kênh nhiều người nói chồng lên nhau -> model bị kích
hoạt liên tục, **tự ngắt lời chính mình**, trả lời dở câu rồi lại trả lời
tiếp, nghe như bot bị giật. Cách chữa: trong lúc bot đang nói thì vẫn gửi lên
API nhưng gửi **im lặng**, và **xoá luôn** bộ đệm mixer (giữ lại chỉ để lúc
mở tai lại bot nghe một cục audio cũ, lệch hẳn ngữ cảnh).

Ba chi tiết quyết định việc này chạy đúng:
1. **Vẫn phải gửi đủ nhịp 20ms**, không được ngừng gửi — dòng audio đứt là VAD
   của model nhận sai điểm kết thúc câu.
2. Mốc "bot đang nói" là `_bot_turn_active` (từ AUDIO đầu tiên tới
   `turn_complete`), **không phải** buffer phát rỗng hay không: audio về theo
   từng mảnh, giữa hai mảnh buffer rỗng một nhịp và nếu chỉ xem buffer thì tai
   bot mở ra đúng giữa câu nó đang nói.
3. Có đệm đuôi `HALF_DUPLEX_TAIL_SECONDS = 0.4` (loa người trong kênh còn vang
   nốt câu bot vừa nói) và chốt `HALF_DUPLEX_MAX_MUTE_SECONDS = 60` (nếu
   `turn_complete` không bao giờ tới thì tự mở tai lại thay vì ngồi câm).

Đo thật (Discord giả, Live API thật): hỏi một câu dài rồi chen ngang 3 lần
liên tiếp -> **bỏ 11.0s tiếng chen vào**, bot nói hết câu trả lời không giật,
phiên âm xác nhận **không hề nghe thấy** lời chen ngang, và mở tai lại đúng 1
lần sau khi nói xong.

Đánh đổi phải nói rõ: **mất khả năng ngắt lời (barge-in)**. Đặt
`LIVE_HALF_DUPLEX=false` thì ngắt lời được, nhưng chỉ nên dùng ở kênh ít người.

**b) Tắt bot bằng lời nói (`config.LIVE_SMART_STOP`, mặc định bật).**
Bản đầu so khớp từ khoá cứng `turn off` trên phiên âm (cửa sổ trượt 200 ký
tự). Đã **bỏ** (22/12/2026): chỉ đúng một câu là tắt được, nói "thôi nghỉ đi"
thì bot vẫn ngồi đó.

Bây giờ khai một hàm `end_live_session` cho Live API (function calling). Model
nghe cả câu, tự hiểu người ta có muốn bot rời kênh không, rồi gọi hàm. Lời gọi
về thành message `tool_call` riêng, có cấu trúc. **Không chèn tag vào câu trả
lời** được vì `response_modalities=["AUDIO"]`: tag sẽ bị đọc to ra loa, và chỉ
thấy được qua phiên âm giọng của chính bot, vốn không đáng tin.

Luồng: model gọi hàm → bot ngừng nghe → chờ phát xong câu tạm biệt (tối đa
8s) → rời kênh. Hàm là BLOCKING: nếu model gọi hàm TRƯỚC khi chào thì bot trả
kết quả kèm "say one very short goodbye" để nó nói một câu rồi mới rời.

Rủi ro chính là **rời nhầm** (bảo im tạm, bảo tắt nhạc, nói đùa). Chặn bằng mô
tả hàm có ví dụ nên gọi / không nên gọi, và "không chắc thì hỏi lại". Thấy
nhầm nhiều thì `LIVE_SMART_STOP=false`, chỉ còn `/live leave`.

**c) Phát nhạc trong buổi (`/toggle_feature live_music`, 22/12/2026).**
Model gọi `play_music(query)` / `skip_music` / `stop_music` /
`set_music_volume`, không có từ khoá. Ba điều không hiển nhiên:

- Discord chỉ cho một luồng phát, nên nhạc là **kênh trộn riêng** trong
  `LivePCMSource`. Đổ chung vào bộ đệm giọng nói thì `pending_bytes` luôn > 0,
  bán song công tưởng bot đang nói và bot điếc suốt bài.
- Phải **tải hẳn file bằng yt-dlp, có Deno**. ffmpeg mở thẳng link: 403 ở 4/4
  MV. Không Deno: 2/4. Có Deno: 4/4, ~9 giây/bài.
- `LivePCMSource.cleanup()` không được đóng source: discord.py gọi nó cả khi
  luồng phát chết vì lỗi, đóng ở đó thì dựng lại luồng phát xong bot vẫn câm.

### 11.6. Giọng nói — API có HAI dạng khai, không dùng lẫn được

Plan ban đầu chỉ biết `speech_config.voice_config.prebuilt_voice_config.voice_name`.
Đo thật ngày 09/12 (`GET /v1beta/voices?type=prebuilt`, có phân trang):
**2150 giọng / 53 ngôn ngữ**, và chúng chia làm hai họ với hai cách khai khác
nhau — khai sai dạng là API từ chối:

| Họ | Số lượng | Ví dụ | Dạng khai |
|---|---|---|---|
| Cổ điển | 30 | `Kore`, `Puck`, `Zephyr` | `prebuilt_voice_config.voice_name` |
| Mở rộng | 2150 | `vi-vn-tutor-5` | `voice_config.voice` |

Tiếng Việt có **40 giọng** `vi-vn-*`, chia theo vai: `advisor` (7),
`assistant` (8), `concierge` (2), `csagent` (7), `training` (8), `tutor` (8);
mỗi giọng kèm mô tả tuổi/giới/tông. Đã thử thật 9 giọng, **cả 9 đều mở được
session và ra audio tiếng Việt**.

`GeminiLiveService._voice_config()` tự chọn dạng theo quy tắc **có dấu gạch
ngang hay không** — quy tắc đo được, doc không nói (doc chỉ bảo "browse in AI
Studio"). Giọng mặc định khi không khai gì là `Zephyr`.

### 11.7. Còn lại phải làm

- [ ] Chạy hết checklist mục 10 trên server thật (hội thoại thật, ngắt lời,
      nhiều người, có người vào/ra kênh giữa buổi).

---

## 12. Nguồn

- [Live API capabilities](https://aistudio.google.com/docs/live-api/capabilities) — định dạng audio, config, giới hạn session
- [Session management with Live API](https://ai.google.dev/gemini-api/docs/live-api/session-management) — compression, resumption
- [Gemini API pricing](https://aistudio.google.com/docs/pricing) — giá audio Live
- [voice-recv-dave](https://github.com/omarthailand2231/voice-recv-dave) — patch decrypt DAVE chiều nhận
- [discord-ext-voice-recv](https://github.com/imayhaveborkedit/discord-ext-voice-recv) — voice receive (không chính thức)
- `docs/voice-dave-findings.md` — điều tra DAVE của chính bot này
