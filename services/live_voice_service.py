"""GeminiLiveService — hội thoại giọng nói 2 chiều với model `gemini-4-live`.

Khác hẳn `services/qa_service.py` (một request, một câu trả lời) và
`services/tts_service.py` (một request, một file mp3): ở đây là **một
WebSocket sống suốt buổi**, audio chảy liên tục cả hai chiều.

File này KHÔNG import discord — mọi thứ liên quan Discord nằm ở
`cogs/live_chat.py`, đổi byte PCM qua `services/live_audio.py`.

==============================================================================
ĐÃ XÁC THỰC TRỰC TIẾP VỚI API (2026-12-09) — đừng kiểm lại
==============================================================================

- `models/gemini-4-live` chỉ hỗ trợ `bidiGenerateContent`, KHÔNG gọi được
  bằng `generateContent` thường. inputTokenLimit 131072, `thinking: true`.
- Vào: PCM 16-bit LE **16 kHz mono**, mime `audio/pcm;rate=16000`.
  Ra: PCM 16-bit LE **24 kHz mono** (cố định).
- Đo được với giọng tiếng Việt: **0.56–0.62s** từ lúc hết câu tới byte audio
  đầu tiên. Tiếng Việt nghe tự nhiên, `input_audio_transcription` nhận đúng.
- Free tier hiện MIỄN PHÍ cả vào lẫn ra. Paid: $3 (vào) / $12 (ra) mỗi 1M
  token audio, **25 token = 1 giây audio** -> nghe $0.0045/phút, nói
  $0.018/phút. Vì vậy `cogs/live_chat.py` chỉ mở phiên khi có người gọi tên.

==============================================================================
HAI THỨ BẮT BUỘC CHO BUỔI DÀI
==============================================================================

1. `context_window_compression.sliding_window` — không bật thì session
   audio-only **chết ở phút thứ 15**.
2. `session_resumption` — Discord thì không sao, nhưng Google chủ động gửi
   `go_away` và đóng socket theo chu kỳ (~10 phút). Có handle thì nối lại
   được và model NHỚ nguyên ngữ cảnh; không có thì mất trí nhớ giữa buổi.

Nên lớp này tự nối lại khi mất kết nối, và phát `LiveEventType.RECONNECTED`
để cog biết mà thông báo (hoặc im lặng — chuyện đó là của cog).

==============================================================================
GỌI HÀM (function calling)
==============================================================================

Cog có thể khai `tools` lúc `open()`. Model muốn gọi hàm thì lớp này phát
`LiveEventType.TOOL_CALL` (mỗi hàm một sự kiện); trả kết quả bằng
`LiveConversation.send_tool_response()`. Hàm mặc định là BLOCKING: model
đứng chờ kết quả rồi mới nói tiếp, nên hàm nào không định đóng buổi thì
PHẢI trả lời, không là model ngồi im.

Công cụ có sẵn của Google (vd `google_search`) thì KHÁC: Google tự chạy ở
phía server, không có `tool_call` nào về đây. Lớp này chỉ báo lại model vừa
tìm gì (`LiveEventType.SEARCH`, lấy từ `grounding_metadata`).
"""

from __future__ import annotations

import asyncio
import contextlib
import enum
import logging
from dataclasses import dataclass, field

from google import genai
from google.genai import types

from services.live_audio import LIVE_IN_RATE

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-4-live"
AUDIO_MIME_TYPE = f"audio/pcm;rate={LIVE_IN_RATE}"

# Hàng chờ audio gửi lên. 100 frame = 2 giây. Đầy nghĩa là mạng/API đang
# nghẽn: lúc đó BỎ frame cũ nhất chứ không chờ, vì audio quá hạn 2 giây thì
# trả lời cũng đã lạc nhịp hội thoại.
UPLINK_QUEUE_FRAMES = 100

# Mỗi lượt trả lời tính tiền lại TOÀN BỘ ngữ cảnh, mà bot ngồi trong kênh cả
# ngày: để mặc định thì ngữ cảnh phình tới ~100k token. Riêng system prompt đã
# ~5k, nên quá mức trigger thì bỏ bớt chuyện cũ cho còn mức target.
CONTEXT_TRIGGER_TOKENS = 24_000
CONTEXT_TARGET_TOKENS = 12_000

# Số lần thử nối lại liên tiếp trước khi bỏ cuộc. Nối lại là chuyện BÌNH
# THƯỜNG (go_away theo chu kỳ), không phải lỗi.
MAX_RECONNECTS = 5
RECONNECT_BACKOFF_SECONDS = (0.5, 1.0, 2.0, 4.0, 8.0)


class LiveVoiceError(Exception):
    """Không mở/giữ được buổi trò chuyện: thiếu key, sai model, hết quota, mạng lỗi."""


class LiveEventType(enum.Enum):
    AUDIO = "audio"  # bot nói: PCM 24k mono
    USER_TEXT = "user_text"  # phiên âm lời NGƯỜI nói
    BOT_TEXT = "bot_text"  # phiên âm lời BOT nói
    INTERRUPTED = "interrupted"  # người dùng chen ngang -> phải xoá buffer phát
    TURN_COMPLETE = "turn_complete"
    RECONNECTED = "reconnected"
    TOOL_CALL = "tool_call"  # model gọi hàm: name / call_id / args
    SEARCH = "search"  # model vừa tra Google: text = câu tìm kiếm
    CLOSED = "closed"  # hết đường, không nối lại được nữa
    ERROR = "error"


@dataclass(slots=True)
class LiveEvent:
    type: LiveEventType
    audio: bytes = b""
    text: str = ""
    detail: str = ""
    # Chỉ dùng cho TOOL_CALL.
    name: str = ""
    call_id: str = ""
    args: dict = field(default_factory=dict)


@dataclass(slots=True)
class LiveUsage:
    """Đếm token để biết buổi này tốn bao nhiêu (hiển thị ở /live status)."""

    prompt_tokens: int = 0
    response_tokens: int = 0
    total_tokens: int = 0
    reconnects: int = 0
    dropped_frames: int = 0
    # Số lần phải đổi sang key AI Studio dự phòng trong buổi này (xem
    # GeminiLiveService.api_keys). > 0 nghĩa là key trước đó đã hết quota/lỗi.
    key_switches: int = 0
    _seen: set[int] = field(default_factory=set, repr=False)


class LiveConversation:
    """Một buổi trò chuyện. Tạo qua `GeminiLiveService.open()`.

    Dùng như sau (xem `cogs/live_chat.py`):

        conversation = await service.open(system_prompt=...)
        conversation.send_audio(pcm_16k)        # gọi bao nhiêu lần cũng được
        async for event in conversation.events():
            ...
        await conversation.close()
    """

    def __init__(
        self,
        clients: list[genai.Client],
        model: str,
        config: types.LiveConnectConfig,
        *,
        preroll: bytes = b"",
        resume_from: LiveConversation | None = None,
        usage: LiveUsage | None = None,
    ) -> None:
        # MỘT client cho MỖI key AI Studio, theo thứ tự ưu tiên (key chính
        # trước, rồi GEMINI_FALLBACK_1..4). Luôn có ít nhất 1 phần tử —
        # GeminiLiveService.open() đã chặn trường hợp không có key nào.
        self._clients = clients
        # Tiếp tục một phiên đã đóng thì phải dùng đúng key của nó: handle của
        # key này không mở được bằng key khác.
        self._key_index = resume_from._key_index if resume_from else 0
        self._model = model
        self._config = config
        self._outgoing: asyncio.Queue[bytes] = asyncio.Queue(maxsize=UPLINK_QUEUE_FRAMES)
        self._events: asyncio.Queue[LiveEvent] = asyncio.Queue()
        self._runner: asyncio.Task | None = None
        # WebSocket đang mở (None lúc đang nối lại) — để gửi kết quả hàm.
        self._session = None
        self._resumption_handle: str | None = (
            resume_from._resumption_handle if resume_from else None
        )
        # Audio thu TRƯỚC khi mở phiên, gửi một cục ngay khi nối được. Không đi
        # qua `_outgoing`: hàng đó đầy là bỏ frame cũ nhất, tức bỏ đúng đoạn này.
        self._preroll = preroll
        self._connected_once = False
        self._closing = False
        self._go_away = False
        self.usage = usage or LiveUsage()

    # ------------------------------------------------------------------ public

    @property
    def is_running(self) -> bool:
        return self._runner is not None and not self._runner.done()

    def send_audio(self, pcm_16k_mono: bytes) -> None:
        """Đẩy một frame audio lên. KHÔNG await — gọi được từ chỗ nhạy cảm thời gian.

        Hàng chờ đầy thì bỏ frame CŨ NHẤT: trong hội thoại thời gian thực,
        audio mới luôn có giá trị hơn audio cũ.
        """
        if self._closing or not pcm_16k_mono:
            return
        try:
            self._outgoing.put_nowait(pcm_16k_mono)
        except asyncio.QueueFull:
            with contextlib.suppress(asyncio.QueueEmpty):
                self._outgoing.get_nowait()
                self.usage.dropped_frames += 1
            with contextlib.suppress(asyncio.QueueFull):
                self._outgoing.put_nowait(pcm_16k_mono)

    async def send_tool_response(
        self, call_id: str, name: str, response: dict, *, silent: bool = False
    ) -> bool:
        """Trả kết quả một lần gọi hàm. False = không gửi được (đang nối lại/đã đóng).

        `silent`: model nhận kết quả mà không nói gì thêm. Chỉ có tác dụng với
        hàm khai `behavior=NON_BLOCKING`.
        """
        session = self._session
        if self._closing or session is None:
            return False
        try:
            await session.send_tool_response(
                function_responses=types.FunctionResponse(
                    id=call_id or None,
                    name=name,
                    response=response,
                    scheduling=(
                        types.FunctionResponseScheduling.SILENT if silent else None
                    ),
                )
            )
            return True
        except Exception as exc:
            logger.warning("[live] Không gửi được kết quả hàm %s: %s", name, exc)
            return False

    async def events(self):
        """Async iterator các `LiveEvent`, kết thúc sau khi phát CLOSED."""
        while True:
            event = await self._events.get()
            yield event
            if event.type is LiveEventType.CLOSED:
                return

    async def start(self) -> None:
        if self.is_running:
            return
        self._runner = asyncio.create_task(self._run(), name="live-conversation")

    async def close(self) -> None:
        self._closing = True
        if self._runner is not None:
            self._runner.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._runner
            self._runner = None

    # ----------------------------------------------------------------- internal

    def _emit(self, event: LiveEvent) -> None:
        self._events.put_nowait(event)

    async def _run(self) -> None:
        """Vòng đời của buổi: connect -> chạy -> mất kết nối -> nối lại."""
        attempt = 0
        # Có bao nhiêu key dự phòng thì cho thêm bấy nhiêu lượt thử, để việc
        # đổi key không ăn hết ngân sách nối lại dành cho sự cố mạng.
        max_attempts = MAX_RECONNECTS + len(self._clients) - 1
        detail = "Buổi trò chuyện đã kết thúc."
        try:
            while not self._closing:
                try:
                    await self._run_one_connection()
                    if self._closing:
                        break
                    # receive() kết thúc bình thường = server đóng session.
                    # Có handle thì nối lại được, không thì buổi kết thúc.
                    if self._resumption_handle is None:
                        detail = "Google đã đóng session và không có handle để nối lại."
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if self._closing:
                        break
                    attempt += 1
                    if attempt > max_attempts:
                        logger.warning(
                            "[live] Nối lại thất bại %d lần, dừng buổi: %s", attempt, exc
                        )
                        detail = f"Mất kết nối tới Gemini Live: {exc}"
                        break

                    # Lần hỏng ĐẦU TIÊN: giữ nguyên key và handle — phần lớn
                    # là mạng chớp hoặc socket vừa bị đóng, nối lại là xong và
                    # còn giữ nguyên ngữ cảnh. Từ lần thứ hai liên tiếp trở đi
                    # mới coi là key có vấn đề (hết quota/bị thu hồi) và đổi
                    # sang key dự phòng. Đổi key thì BẮT BUỘC bỏ resumption
                    # handle: handle thuộc session của key cũ, key mới không
                    # dùng được — hệ quả là MẤT ngữ cảnh hội thoại, nên không
                    # đổi key sớm hơn mức cần thiết.
                    switched = False
                    if attempt >= 2 and len(self._clients) > 1:
                        self._key_index = (self._key_index + 1) % len(self._clients)
                        self._resumption_handle = None
                        self.usage.key_switches += 1
                        switched = True
                        logger.warning(
                            "[live] Key AI Studio đang dùng bị lỗi (%s) — đổi sang "
                            "key thứ %d/%d (mất ngữ cảnh hội thoại).",
                            exc,
                            self._key_index + 1,
                            len(self._clients),
                        )

                    # Vừa đổi key thì thử lại NGAY, không chờ backoff: backoff
                    # là để chờ phía kia hồi, còn đây là đổi sang hạn mức khác
                    # hẳn — chờ 8 giây chỉ làm người trong kênh ngồi im thêm.
                    delay = (
                        0.0
                        if switched
                        else RECONNECT_BACKOFF_SECONDS[
                            min(attempt - 1, len(RECONNECT_BACKOFF_SECONDS) - 1)
                        ]
                    )
                    logger.info(
                        "[live] Mất kết nối (%s) — thử lại sau %.1fs (lần %d/%d).",
                        exc,
                        delay,
                        attempt,
                        max_attempts,
                    )
                    await asyncio.sleep(delay)
                    continue

                attempt = 0
        except asyncio.CancelledError:
            pass
        finally:
            # CHỈ phát CLOSED ở đây, đúng một lần, kể cả khi bị cancel —
            # cog dựa vào nó để dọn dẹp và rời kênh.
            self._emit(LiveEvent(LiveEventType.CLOSED, detail=detail))

    async def _run_one_connection(self) -> None:
        config = self._config
        if self._resumption_handle:
            # model_copy: KHÔNG sửa config gốc, vì nó dùng lại cho lần sau.
            config = self._config.model_copy(
                update={
                    "session_resumption": types.SessionResumptionConfig(
                        handle=self._resumption_handle
                    )
                }
            )

        resumed = self._resumption_handle is not None
        client = self._clients[self._key_index]
        async with client.aio.live.connect(model=self._model, config=config) as session:
            logger.info(
                "[live] Đã kết nối %s%s%s.",
                self._model,
                f" bằng key dự phòng {self._key_index}" if self._key_index else "",
                " (nối lại, giữ nguyên ngữ cảnh)" if resumed else "",
            )
            # Lần nối đầu của một phiên tiếp tục phiên cũ cũng dùng handle,
            # nhưng đó không phải là mất kết nối.
            if resumed and self._connected_once:
                self.usage.reconnects += 1
                self._emit(LiveEvent(LiveEventType.RECONNECTED))
            self._connected_once = True

            self._session = session
            uplink = asyncio.create_task(self._uplink(session), name="live-uplink")
            try:
                # `session.receive()` của SDK KẾT THÚC SAU MỖI LƯỢT hội thoại,
                # không phải khi mất kết nối:
                #
                #   while result := await self._receive():
                #       if _is_interaction_complete(result.server_content):
                #           yield result
                #           break          # <- hết lượt là thoát generator
                #
                # Nên phải gọi lại receive() cho lượt tiếp theo trên CÙNG một
                # WebSocket. Bản đầu của file này tưởng generator hết là mất
                # kết nối nên nối lại sau MỖI CÂU: tốn thêm ~0.6s mỗi lượt,
                # đốt một resumption handle mỗi lượt, và có cửa sổ mất audio
                # ngay lúc người ta đang nói tiếp.
                while not self._closing:
                    received = await self._downlink(session)
                    if received == 0:
                        # Không có message nào: socket đã đóng thật (hoặc sắp).
                        # Thoát ra để vòng ngoài nối lại bằng handle, thay vì
                        # quay vòng gọi receive() trên socket chết.
                        break
                    if self._go_away:
                        logger.info("[live] Hết lượt sau go_away — nối lại bằng handle.")
                        self._go_away = False
                        break
            finally:
                self._session = None
                uplink.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await uplink

    async def _uplink(self, session) -> None:
        """Bơm audio từ hàng chờ lên API. Không tự tạo nhịp — nhịp do cog giữ."""
        if self._preroll:
            await session.send_realtime_input(
                audio=types.Blob(data=self._preroll, mime_type=AUDIO_MIME_TYPE)
            )
            self._preroll = b""
        while True:
            chunk = await self._outgoing.get()
            await session.send_realtime_input(
                audio=types.Blob(data=chunk, mime_type=AUDIO_MIME_TYPE)
            )

    async def _downlink(self, session) -> int:
        """Nhận MỘT lượt hội thoại. Trả về số message đã nhận (0 = socket đóng)."""
        received = 0
        async for message in session.receive():
            received += 1
            if message.session_resumption_update is not None:
                update = message.session_resumption_update
                if update.resumable and update.new_handle:
                    self._resumption_handle = update.new_handle

            if message.go_away is not None:
                # Không phải lỗi: Google báo trước sắp đóng socket. Không ngắt
                # giữa câu — đánh dấu rồi nối lại khi hết lượt hiện tại.
                self._go_away = True
                logger.info(
                    "[live] Nhận go_away, còn %s — sẽ nối lại bằng handle.",
                    message.go_away.time_left,
                )

            if message.usage_metadata is not None:
                # Số của RIÊNG lượt này (đã đo 2026-12-22), nên phải cộng dồn.
                usage = message.usage_metadata
                self.usage.prompt_tokens += usage.prompt_token_count or 0
                self.usage.response_tokens += usage.response_token_count or 0
                self.usage.total_tokens += usage.total_token_count or 0

            if message.data:
                self._emit(LiveEvent(LiveEventType.AUDIO, audio=message.data))

            if message.tool_call is not None:
                for call in message.tool_call.function_calls or []:
                    self._emit(
                        LiveEvent(
                            LiveEventType.TOOL_CALL,
                            name=call.name or "",
                            call_id=call.id or "",
                            args=dict(call.args or {}),
                        )
                    )

            content = message.server_content
            if content is None:
                continue

            if content.input_transcription and content.input_transcription.text:
                self._emit(
                    LiveEvent(LiveEventType.USER_TEXT, text=content.input_transcription.text)
                )
            if content.output_transcription and content.output_transcription.text:
                self._emit(
                    LiveEvent(LiveEventType.BOT_TEXT, text=content.output_transcription.text)
                )
            grounding = content.grounding_metadata
            if grounding is not None:
                for query in grounding.web_search_queries or []:
                    if query:
                        self._emit(LiveEvent(LiveEventType.SEARCH, text=query))
            if content.interrupted:
                self._emit(LiveEvent(LiveEventType.INTERRUPTED))
            if content.turn_complete:
                self._emit(LiveEvent(LiveEventType.TURN_COMPLETE))

        return received


class GeminiLiveService:
    """Nhà máy tạo `LiveConversation`. Một instance dùng chung cho cả bot."""

    name = "Gemini Live (audio 2 chiều)"

    def __init__(
        self,
        api_key: str | None,
        model: str = DEFAULT_MODEL,
        language_code: str = "vi-VN",
        voice_name: str | None = None,
        fallback_keys: list[str] | None = None,
    ) -> None:
        self.api_key = api_key
        # Thứ tự thử key: key chính trước, rồi các key dự phòng
        # (GEMINI_FALLBACK_1..4 — xem config.GEMINI_LIVE_API_KEYS). Lọc rỗng
        # và trùng để không thử lại đúng key vừa hết quota.
        self.api_keys: list[str] = []
        for key in [api_key, *(fallback_keys or [])]:
            cleaned = (key or "").strip()
            if cleaned and cleaned not in self.api_keys:
                self.api_keys.append(cleaned)
        self.model = model
        self.language_code = language_code
        self.voice_name = voice_name or None
        self._clients: list[genai.Client] | None = None

    def is_configured(self) -> bool:
        return bool(self.api_keys)

    def _get_clients(self) -> list[genai.Client]:
        """Một client cho mỗi key, tạo một lần rồi dùng lại cho mọi buổi.

        Dựng sẵn cả danh sách (chứ không lazy từng cái) vì `genai.Client()`
        chỉ là object cục bộ, không gọi mạng — tốn vài micro giây, đổi lại
        lúc đang mất kết nối giữa buổi thì đổi key là xong, không phải khởi
        tạo gì thêm.
        """
        if self._clients is None:
            # api_version v1beta: bidiGenerateContent chỉ có ở đây.
            self._clients = [
                genai.Client(api_key=key, http_options={"api_version": "v1beta"})
                for key in self.api_keys
            ]
        return self._clients

    @staticmethod
    def _voice_config(voice_name: str) -> types.VoiceConfig:
        """Khai giọng đúng dạng — API có HAI dạng và không dùng lẫn được.

        Đã thử trực tiếp cả 2 dạng cho cả 2 loại tên (2026-12-09):

        | Loại giọng | Số lượng | Dạng khai |
        |---|---|---|
        | "Cổ điển": `Kore`, `Puck`, `Zephyr`... | 30 | `prebuilt_voice_config.voice_name` |
        | Thư viện mở rộng: `vi-vn-tutor-5`... | 2150 | `voice_config.voice` |

        Phân biệt bằng dấu gạch ngang: tên thư viện mở rộng luôn có dạng
        `<ngôn-ngữ>-<vai>-<số>`, tên cổ điển là một từ. Đây là quy tắc ĐO
        ĐƯỢC, không phải doc nói — doc chỉ nói "browse in AI Studio".

        Liệt kê toàn bộ: `GET /v1beta/voices?type=prebuilt&pageSize=1000`
        (có phân trang, 2150 giọng / 53 ngôn ngữ, riêng `vi-vn-*` có 40 giọng).
        """
        if "-" in voice_name:
            return types.VoiceConfig(voice=voice_name)
        return types.VoiceConfig(
            prebuilt_voice_config=types.PrebuiltVoiceConfig(voice_name=voice_name)
        )

    def build_config(
        self,
        system_prompt: str,
        *,
        language_code: str | None = None,
        voice_name: str | None = None,
        tools: list[types.Tool] | None = None,
    ) -> types.LiveConnectConfig:
        """Config cho một buổi.

        `language_code` / `voice_name` cho phép từng buổi chọn khác mặc định
        của service (vd chế độ tiếng Anh của cogs/live_chat.py). None = dùng
        giá trị lúc khởi tạo service. `tools`: hàm cho model gọi (xem mục
        GỌI HÀM ở đầu file), None = không có.
        """
        speech_config = types.SpeechConfig(
            language_code=language_code or self.language_code
        )
        chosen_voice = voice_name or self.voice_name
        if chosen_voice:
            speech_config.voice_config = self._voice_config(chosen_voice)

        return types.LiveConnectConfig(
            response_modalities=["AUDIO"],
            system_instruction=system_prompt,
            speech_config=speech_config,
            tools=tools or None,
            # Phiên âm cả hai chiều: để cog in ra kênh text. Đây cũng là thứ
            # làm "bot đang nghe gì" thành chuyện nhìn thấy được, chứ không
            # phải xảy ra sau lưng mọi người (xem mục 7 của plan).
            input_audio_transcription=types.AudioTranscriptionConfig(),
            output_audio_transcription=types.AudioTranscriptionConfig(),
            realtime_input_config=types.RealtimeInputConfig(
                automatic_activity_detection=types.AutomaticActivityDetection(
                    # 700ms im lặng mới coi là hết câu — doc khuyến nghị
                    # 500-800. Thấp hơn thì bot hay chen ngang lúc người ta
                    # đang nghĩ giữa câu.
                    silence_duration_ms=700,
                    end_of_speech_sensitivity=types.EndSensitivity.END_SENSITIVITY_HIGH,
                ),
            ),
            # Bắt buộc cho buổi dài hơn 15 phút.
            context_window_compression=types.ContextWindowCompressionConfig(
                trigger_tokens=CONTEXT_TRIGGER_TOKENS,
                sliding_window=types.SlidingWindow(target_tokens=CONTEXT_TARGET_TOKENS),
            ),
            # Bắt buộc để sống qua go_away mà không mất ngữ cảnh.
            session_resumption=types.SessionResumptionConfig(),
        )

    async def open(
        self,
        system_prompt: str,
        *,
        language_code: str | None = None,
        voice_name: str | None = None,
        tools: list[types.Tool] | None = None,
        preroll: bytes = b"",
        resume_from: LiveConversation | None = None,
        usage: LiveUsage | None = None,
    ) -> LiveConversation:
        """Mở một phiên mới và chạy nền. Ném LiveVoiceError nếu chưa cấu hình.

        `preroll`: audio (16 kHz mono) đã thu trước khi mở phiên, gửi đầu tiên.
        `resume_from`: phiên ĐÃ ĐÓNG cần tiếp tục, model nhớ những gì đã nói.
        `usage`: bộ đếm token dùng chung cho nhiều phiên của cùng một buổi.
        """
        if not self.is_configured():
            raise LiveVoiceError(
                "Chưa cấu hình GEMINI_LIVE_API_KEY (hoặc GEMINI_API_KEY) trong .env."
            )

        conversation = LiveConversation(
            self._get_clients(),
            self.model,
            self.build_config(
                system_prompt,
                language_code=language_code,
                voice_name=voice_name,
                tools=tools,
            ),
            preroll=preroll,
            resume_from=resume_from,
            usage=usage,
        )
        await conversation.start()
        return conversation
