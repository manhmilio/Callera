# DAVE (E2EE voice) và bot Callera — điều tra ngày 08/12/2026

Từ **3/2026** Discord bật **DAVE** (end-to-end encryption cho voice, dựa trên
MLS) mặc định trên gần như mọi kênh. Điều đó làm vỡ cả hai chiều audio của
bot, theo cùng một nguyên nhân gốc.

| Chiều | Trạng thái | Ghi chú |
|---|---|---|
| **Bot NÓI** (phát audio) | ✅ **Đã sửa** | Cần `services/dave_fix.py`. Không có patch đó thì không ai nghe được |
| **Bot NGHE** (nhận audio member) | ✅ **Đã sửa (09/12)** | Cần `services/voice_recv_fix.py`. Đo thật: decrypt 94.9% ok, undecodable **0%** (trước: 42%), lời nói phiên âm lại được rõ ràng |

Nguyên nhân gốc chung: **session DAVE không bao giờ đạt trạng thái ready**, vì
discord.py xử lý MLS transition ở tầng connection mà không signal xuống
`davey`. Chính code của họ ghi nhận ở `voice_state.py::_execute_transition`:

```python
# In the future, the session should be signaled too, but for now theres just v1
```

---

## Phần 1 — Bot NÓI: đã sửa

### Triệu chứng
Bot join voice, phát, rời. Log báo `ffmpeg process ... return code of 0`, y hệt
lúc hoạt động tốt. **Nhưng không ai nghe thấy gì.** Log không hề thể hiện lỗi —
đây là điểm làm bug này cực khó phát hiện.

### Cơ chế
`discord.py` chỉ mã hoá audio gửi ra khi `dave_session.ready == True`:

```python
# voice_state.py
can_encrypt = dave_protocol_version != 0 and dave_session != None and dave_session.ready

# voice_client.py::_get_voice_packet
packet = dave_session.encrypt_opus(data) if dave_session and can_encrypt else data
#                                                                             ^^^^ opus THÔ
```

`ready` không bao giờ True → bot bắn opus thô vào kênh E2EE → client khác loại
bỏ hết → im lặng.

### Cách sửa
`davey.DaveSession` có 2 method mà discord.py không gọi (signature đo trực tiếp
vì C extension không có docstring):

```
prepare_transition(transition_id, protocol_version) -> None
execute_transition(transition_id)                   -> bool
```

**`prepare_transition()` mới là thứ bật `ready=True`.** `execute_transition()`
gọi sau đó trả `False` vì prepare đã áp dụng xong — nên gọi `execute` một mình
là vô tác dụng (sai lầm ở lần thử đầu).

Transition tới theo 2 đường, patch cả hai — xem `services/dave_fix.py`:
1. Binary message `MLS_WELCOME` / `MLS_ANNOUNCE_COMMIT_TRANSITION`. Với
   `transition_id == 0` thì discord.py **bỏ qua hoàn toàn**, phải execute ngay.
2. Op 22 `DAVE_EXECUTE_TRANSITION` → `_execute_transition()`, cho các
   `transition_id > 0` (sinh ra khi có người vào/ra kênh).

### Cạm bẫy thứ hai: transition đang pending (phải vá thêm)

Bản vá đầu chỉ xử lý `transition_id == 0` và CHẠY ĐÚNG trong mọi lần test —
nhưng đó là ăn may về thời điểm. Khi dùng thật nó vỡ ngay:

```
[dave_fix] prepare_transition(3, 1): ready=True can_encrypt=False epoch=4
[ask] Không đọc được: ffmpeg lỗi khi phát audio: Failed to encrypt: NotReady
```

Hai điều học được:

1. **`transition_id > 0` là ca BÌNH THƯỜNG, không phải ca hiếm.** Bot join vào
   kênh đã có người / nhóm MLS đã sang epoch mới thì transition luôn > 0. Chỉ
   khi bot là người đầu tiên dựng nhóm mới ra `transition 0 / epoch 1`.
   Đo được: join/rời 5 lần liên tiếp ra transition 5, 7, 9, 11, 13, 15.

2. **`session.ready` KHÔNG phải cổng mã hoá.** Khi có transition pending,
   `ready` vẫn `True` mà `can_encrypt` là `False`, và `encrypt_opus()` ném
   `NotReady`. discord.py chỉ kiểm `ready` nên nó tưởng mã hoá được rồi nổ
   **giữa luồng phát, ở thread khác** — lỗi hiện ra dưới dạng "ffmpeg lỗi",
   cực khó lần ra. Cổng đúng là `session.can_encrypt`.

Nên `services/dave_fix.py` có 3 patch, không phải 1:
- `received_binary_message` — prepare, rồi execute LUÔN nếu sau prepare vẫn
  chưa mã hoá được (không chờ op 22, vì op đó có thể không tới).
- `_execute_transition` — signal xuống session khi op 22 có tới.
- `VoiceConnectionState.can_encrypt` — đọc `session.can_encrypt` thay vì
  `session.ready`.

Và `services/voice_player.py` chờ `can_encrypt` tối đa 5s trước khi phát; hết
giờ thì **từ chối phát** kèm lý do rõ ràng, để `cogs/ask.py` gửi text dự
phòng. Thà không phát còn hơn phát ra thứ không ai nghe được — cái thứ hai
trông y như thành công trong log.

### Số liệu
| | Trước patch | Sau patch |
|---|---|---|
| `session.ready` | `False` | `True` |
| `can_encrypt` | `False` | `True` |
| `encrypt_opus()` | `ValueError: Failed to encrypt: NotReady` | OK, 50 byte → 65 byte |
| encryption stats (12s audio) | `attempts=0 successes=0` | `attempts=601 successes=601 failures=0` |

601 frame cho 12 giây khớp đúng 50 frame/giây. Và xác nhận bằng tai: nghe được.

### Những gì đã loại trừ (đừng thử lại)
- **Không** phải mute/deafen/suppress — đo được `mute=False self_mute=False
  deaf=False self_deaf=False suppress=False`, quyền `connect/speak` đều True.
- **Không** phải pipe vs file — chạy A/B đúng code gốc
  `FFmpegPCMAudio(path)` của `study_reminder` cũng im lặng y như
  `FFmpegPCMAudio(BytesIO, pipe=True)`.
- **Không opt-out được DAVE** — khai `max_dave_protocol_version: 0` thì Discord
  đóng websocket voice với mã **1006**, retry 5 lần đều chết.
- **Không ép mã hoá được** bằng cách bỏ qua cờ — `encrypt_opus()` ném
  `NotReady`, tức davey TỰ NÓ từ chối chứ không phải discord.py đọc cờ sai.
- `set_passthrough_mode(True, N)` không đổi gì.
- **Không có bản mới để chờ** — discord.py 2.7.1 và davey 0.2.0 đều là bản mới
  nhất trên PyPI, nhánh master của discord.py vẫn còn nguyên dòng TODO.

### Hệ quả cho tính năng đang có
`cogs/study_reminder.py` phát audio nhắc học tập trong voice **cũng đã im lặng
từ trước**, rất có thể từ 3/2026, chỉ là chưa ai để ý (`_remind_via_text` vẫn
chạy nên tính năng không chết hẳn). Patch này sửa luôn cả nó.

### Khi nào xoá patch
```
grep -n "prepare_transition" .../discord/voice_state.py .../discord/gateway.py
```
Có kết quả → upstream đã sửa, xoá `services/dave_fix.py` và bỏ `dave_fix.install()`
trong `bot.py`. `install()` cũng tự bỏ qua (chỉ log, không vá) nếu API đổi
hình dạng, nên nâng cấp thư viện không làm bot vỡ.

---

## Phần 2 — Bot NGHE: ĐÃ SỬA ĐƯỢC (09/12/2026)

> Phần dưới đây giữ nguyên bản điều tra 08/12 kết luận "không dùng được", để
> thấy đúng cái gì đã thay đổi. **Kết luận đó nay đã bị bác bỏ** bằng đo thật
> — xem mục "Đã sửa thế nào" ở cuối Phần 2.

### Lập trường của Discord
Discord **chưa bao giờ** document voice receive. Issue "document receiving" mở
từ 2017 chưa đóng; staff nói thẳng trong
[discord-api-docs#808](https://github.com/discord/discord-api-docs/issues/808)
rằng receive là *"not documented nor supported"*.

`discord.py` không có receive trong core
([RFC#1094](https://github.com/Rapptz/discord.py/issues/1094) vẫn là RFC sau
nhiều năm). Phải dùng
[`discord-ext-voice-recv`](https://github.com/imayhaveborkedit/discord-ext-voice-recv)
(bản `0.5.2a179`, 6/2025, tác giả ghi rõ "no guarantees of stability") cộng
patch [`voice-recv-dave`](https://github.com/omarthailand2231/voice-recv-dave).

### Kết quả đo (25s, 1 người nói liên tục)
```
frames = 911        có tiếng = 415 (45.6%)
undecodable = 383                               <- 42% frame opus corrupt
bypass = 917   ok = 0   fail = 0   e2ee = False <- DAVE decrypt KHÔNG hề chạy
```

Cùng nguyên nhân gốc: `session.ready = False` nên lớp giải mã DAVE không bao
giờ được gọi tới, mọi frame rơi vào nhánh `bypass`. **Nên `voice_recv_dave`
chưa được chứng minh là hỏng** — nó đơn giản không được gọi.

42% frame corrupt thì giả thuyết hợp lý nhất là payload vẫn E2EE mà bị cho đi
thẳng không giải mã — **chưa chứng minh được**, vì nếu vậy phải 100%. Log cũng
có packet loss thật nên có thể trộn hai nguyên nhân.

### Bẫy khi test lại
1. **Kiểm `guild.me.voice.deaf` TRƯỚC TIÊN.** Bot bị server-deafen là nhận 0
   packet, không liên quan gì DAVE. Lần test đầu mất công vì chuyện này. Bot tự
   bỏ được nếu có quyền Deafen Members (`me.edit(deafen=False)`).
2. **Đo biên độ, đừng chỉ đếm frame.** DAVE decrypt fail thì lớp patch trả
   `OPUS_SILENCE` — vẫn là frame PCM hợp lệ nhưng toàn số 0. Đếm frame sẽ thấy
   "có nhận được" và kết luận sai.
3. `urllib` bị Cloudflare chặn 403 (error 1010) khi gọi API Groq/Vyce để kiểm
   tra model — dùng `aiohttp` hoặc curl.
4. Giờ đã có `services/dave_fix.py` làm session ready, **đáng thử lại chiều
   nhận** — điều kiện chặn trước đây đã được dỡ.

### Đã sửa thế nào (09/12/2026)

Đọc source `discord-ext-voice-recv` 0.5.2a179: grep cả package **không có một
chữ `dave` nào**. Nó chỉ giải mã lớp vận chuyển (`PacketDecryptor.decrypt_rtp`)
rồi đưa thẳng payload cho opus decoder — trong kênh E2EE payload đó vẫn còn mã
hoá, nên 42% `undecodable` ở trên là hệ quả tất yếu, không phải packet loss.

Thiếu đúng một bước, và `davey` có sẵn:

```
DaveSession.decrypt(user_id, davey.MediaType.audio, data) -> bytes
```

`services/voice_recv_fix.py` chèn bước đó vào, cộng hai thứ dễ bỏ sót: cắt
padding RTP trước khi giải mã, và đồng bộ lại `secret_key` khi transport
decrypt fail liên tục. Kèm `stats()` để đo được `ok/fail/bypass/undecodable`.

### Số liệu đo thật (30s, kênh có 3 người nói tự nhiên)

| | 08/12 (trước patch) | 09/12 (sau patch) |
|---|---|---|
| `e2ee` (decrypt có chạy?) | **False** | **True** |
| `bypass` | 917 (100%) | **0** |
| `ok` / `fail` | 0 / 0 | **1807 (94.9%)** / 97 (5.1%) |
| `undecodable` (opus corrupt) | 383 (**42%**) | **0 (0.0%)** |
| `padded` (cắt padding RTP) | — | 17 |
| Nghe lại file ghi | rè, không ra chữ | **phiên âm lại được rõ ràng** |

Kiểm chứng khách quan thay cho "nghe bằng tai": đưa `recv_mix.wav` cho
`gemini-2.5-flash` phiên âm, ra câu tiếng Việt mạch lạc (nhận ra cả câu thơ
"Sóng bắt đầu từ gió, gió bắt đầu từ đâu"). Audio rác thì không thể ra như vậy.

Hai chỗ **chưa truy đến cùng**, ghi lại để khỏi tưởng là đã xong hẳn:

1. **`fail` 5.1%** (97 frame ≈ 2 giây). Chưa xác định được là dồn ở đầu lúc mới
   join (nhóm MLS đang ở epoch 33, rất nhiều lần chuyển epoch trước đó) hay
   rải đều cả buổi. Frame fail được thay bằng 20ms im lặng nên không làm rè,
   chỉ mất một chút tiếng. Muốn biết thì thêm dấu thời gian vào bộ đếm
   `_STATS` của `services/voice_recv_fix.py`.
2. **`biên độ đỉnh = 32768`** tức có clipping. Có thể do chính người nói to,
   có thể do trộn nhiều người ở `SpeakerMixer`. `audioop.add` đã chặn biên nên
   không lộn dấu, nhưng nếu nghe thấy rè lúc nhiều người nói cùng lúc thì chỗ
   cần sửa là hạ hệ số trộn trong `services/live_audio.py`.

### Bẫy trong CHÍNH script đo (đã sửa)

Bản đầu của `spike_voice_recv.py` đòi "frame có tiếng > 90%" — ngưỡng lấy từ
kịch bản MỘT người nói liên tục. Kênh thật 3 người ra 54.3% (ai cũng có khoảng
lặng giữa câu) nên script in **KHÔNG ĐẠT** dù audio hoàn toàn nghe được. Điều
cần đo là *giải mã có chạy và có thành công không*, không phải người trong
kênh nói nhiều hay ít. Ngưỡng đã được sửa lại thành bảng checklist.
