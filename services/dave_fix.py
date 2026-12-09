"""Vá lỗ hổng DAVE của discord.py 2.7.1 để bot phát ra tiếng nghe được.

==============================================================================
TẠI SAO CẦN FILE NÀY
==============================================================================

Từ 3/2026 Discord bật DAVE (end-to-end encryption cho voice, dựa trên MLS)
mặc định trên gần như mọi kênh. Bot tham gia như một client bình thường và
PHẢI mã hoá audio gửi ra.

discord.py 2.7.1 chỉ mã hoá khi `dave_session.ready == True`:

    # discord/voice_state.py
    @property
    def can_encrypt(self) -> bool:
        return self.dave_protocol_version != 0 and self.dave_session != None \
               and self.dave_session.ready

    # discord/voice_client.py — _get_voice_packet()
    packet = (
        self._connection.dave_session.encrypt_opus(data)
        if self._connection.dave_session and self._connection.can_encrypt
        else data          # <- gửi opus THÔ
    )

Nhưng cờ `ready` đó KHÔNG BAO GIỜ lên True, vì discord.py xử lý transition ở
tầng connection mà không signal xuống davey session. Chính code của họ ghi
nhận điều này ở `voice_state.py::_execute_transition`:

    # In the future, the session should be signaled too, but for now theres just v1

Hệ quả: bot bắn opus THÔ vào kênh đã bật E2EE, client khác không giải mã được
và loại bỏ hết -> NGƯỜI NGHE THẤY IM LẶNG HOÀN TOÀN, trong khi log của bot
hiển thị "ffmpeg terminated with return code of 0" y như lúc hoạt động tốt.
Đây là lý do lỗi này rất khó phát hiện.

==============================================================================
ĐÃ LOẠI TRỪ NHỮNG GÌ (để sau này khỏi thử lại)
==============================================================================

- KHÔNG phải mute/deafen/suppress: đã đo mute=False self_mute=False
  deaf=False self_deaf=False suppress=False, quyền connect/speak đều True.
- KHÔNG phải pipe vs file: chạy A/B đúng code gốc `FFmpegPCMAudio(path)` của
  cogs/study_reminder.py cũng im lặng y như `FFmpegPCMAudio(BytesIO, pipe=True)`.
- KHÔNG opt-out được DAVE: khai `max_dave_protocol_version: 0` thì Discord
  đóng websocket voice với mã 1006, retry 5 lần đều thất bại.
- KHÔNG ép mã hoá được bằng cách bỏ qua cờ: gọi thẳng `encrypt_opus()` ném
  `ValueError: Failed to encrypt: NotReady` — davey TỰ NÓ từ chối, nên không
  phải chuyện discord.py đọc cờ sai.
- `set_passthrough_mode(True, N)` không đổi gì.
- Gọi `execute_transition()` một mình KHÔNG đủ — nó trả về False.
- Không có bản mới hơn để chờ: discord.py 2.7.1 và davey 0.2.0 đều là bản
  mới nhất trên PyPI, và nhánh master của discord.py vẫn còn nguyên dòng TODO.

==============================================================================
CÁCH VÁ
==============================================================================

davey.DaveSession có sẵn hai method mà discord.py không gọi (signature đã đo
trực tiếp vì C extension không có docstring):

    prepare_transition(transition_id, protocol_version) -> None
    execute_transition(transition_id)                   -> bool

`prepare_transition()` MỚI là thứ bật `ready=True`; `execute_transition()`
sau đó trả False vì prepare đã áp dụng xong. Gọi thiếu prepare là vô tác dụng.

Transition tới theo HAI đường, patch cả hai:
1. Binary message MLS_WELCOME / MLS_ANNOUNCE_COMMIT_TRANSITION — đường thực
   tế quan sát được. Với `transition_id == 0`, discord.py bỏ qua hoàn toàn
   (không đăng ký pending, không execute), nên phải execute ngay tại đây.
2. Op 22 DAVE_EXECUTE_TRANSITION -> `_execute_transition()` cho các
   transition_id > 0 (sinh ra khi có người vào/ra kênh).

Kết quả đo sau khi vá: `attempts=601 successes=601 failures=0` cho 12 giây
audio (50 frame/giây x 12s = 600 frame, khớp). Trước khi vá: `attempts=0`.

==============================================================================
KHI NÀO BỎ FILE NÀY
==============================================================================

Khi discord.py tự signal session. Cách kiểm tra:

    grep -n "prepare_transition" .../discord/voice_state.py .../discord/gateway.py

Có kết quả -> upstream đã sửa, xoá file này và bỏ lời gọi install() trong
bot.py. install() cũng tự bỏ qua (không vá, chỉ log) nếu cấu trúc API của
discord.py/davey đổi, nên một lần nâng cấp thư viện không thể làm bot vỡ.
"""

from __future__ import annotations

import logging
import struct

logger = logging.getLogger(__name__)

_installed = False


def session_can_encrypt(session) -> bool:
    """Cổng mã hoá THẬT của davey session.

    Vì sao không dùng `session.ready`: khi có transition đang pending (người
    vào/ra kênh làm nhóm MLS sang epoch mới), `ready` vẫn là True nhưng
    `can_encrypt` là False — và `encrypt_opus()` lúc đó ném
    "Failed to encrypt: NotReady".

    discord.py chỉ kiểm `ready` (voice_state.py::can_encrypt), nên nó tưởng
    mã hoá được rồi gọi encrypt_opus và NỔ GIỮA LUỒNG PHÁT — observed thật:
    bot join lúc nhóm đang ở epoch 4, transition_id 3.
    """
    if session is None:
        return False
    value = getattr(session, "can_encrypt", None)
    if isinstance(value, bool):
        return value
    # davey đổi API (can_encrypt thành method chẳng hạn) -> lùi về cờ cũ.
    return bool(getattr(session, "ready", False))


def _log_state(session, prefix: str, level: int = logging.DEBUG) -> None:
    logger.log(
        level,
        "%s ready=%s can_encrypt=%s status=%s epoch=%s",
        prefix,
        getattr(session, "ready", "?"),
        getattr(session, "can_encrypt", "?"),
        getattr(session, "status", "?"),
        getattr(session, "epoch", "?"),
    )


def _preconditions_ok() -> bool:
    """Kiểm tra API có đúng hình dạng mà patch này giả định không.

    Thà KHÔNG vá còn hơn vá sai: nếu discord.py/davey đổi cấu trúc thì bot
    vẫn chạy (chỉ là voice im lặng như trước), chứ không crash lúc gọi voice.
    """
    try:
        import davey
        from discord.gateway import DiscordVoiceWebSocket
        from discord.voice_state import VoiceConnectionState
    except ImportError as exc:
        logger.warning("[dave_fix] Không import được (%s) — bỏ qua, không vá.", exc)
        return False

    missing = [
        name
        for name, owner in (
            ("prepare_transition", davey.DaveSession),
            ("execute_transition", davey.DaveSession),
        )
        if not hasattr(owner, name)
    ]
    if missing:
        logger.warning(
            "[dave_fix] davey.DaveSession thiếu %s — API đã đổi, bỏ qua, không vá.",
            ", ".join(missing),
        )
        return False

    for name, owner in (
        ("received_binary_message", DiscordVoiceWebSocket),
        ("MLS_WELCOME", DiscordVoiceWebSocket),
        ("MLS_ANNOUNCE_COMMIT_TRANSITION", DiscordVoiceWebSocket),
        ("_execute_transition", VoiceConnectionState),
        ("can_encrypt", VoiceConnectionState),
    ):
        if not hasattr(owner, name):
            logger.warning(
                "[dave_fix] %s.%s không tồn tại — discord.py đã đổi, bỏ qua, không vá.",
                owner.__name__, name,
            )
            return False

    # Upstream đã sửa chưa? Nếu rồi thì không cần vá nữa.
    import inspect

    from discord import gateway as _gw
    from discord import voice_state as _vs

    for module in (_vs, _gw):
        try:
            if "prepare_transition" in inspect.getsource(module):
                logger.info(
                    "[dave_fix] %s đã tự gọi prepare_transition — upstream có vẻ đã "
                    "sửa, bỏ qua patch. Có thể xoá services/dave_fix.py.",
                    module.__name__,
                )
                return False
        except OSError:
            pass  # không đọc được source (vd đóng gói dạng zip) -> cứ vá

    return True


def install() -> bool:
    """Gắn patch. Trả True nếu đã vá, False nếu bỏ qua. An toàn khi gọi lại."""
    global _installed
    if _installed:
        return True
    if not _preconditions_ok():
        return False

    from discord.gateway import DiscordVoiceWebSocket as WS
    from discord.voice_state import VoiceConnectionState

    original_binary = WS.received_binary_message
    original_execute = VoiceConnectionState._execute_transition

    # Transition nào đã prepare rồi, để không log lặp và không prepare lại
    # cùng một id. Khoá theo id(session) vì DaveSession là C object không
    # hash được theo cách thông thường.
    prepared: dict[int, set[int]] = {}

    async def received_binary_message(self, msg: bytes):
        await original_binary(self, msg)

        op = msg[2]
        if op not in (WS.MLS_WELCOME, WS.MLS_ANNOUNCE_COMMIT_TRANSITION):
            return

        state = self._connection
        session = getattr(state, "dave_session", None)
        if session is None:
            return

        try:
            transition_id = struct.unpack_from(">H", msg, 3)[0]
            version = state.dave_protocol_version or 1

            seen = prepared.setdefault(id(session), set())
            first_time = transition_id not in seen
            seen.add(transition_id)

            session.prepare_transition(transition_id, version)
            _log_state(
                session,
                f"[dave_fix] prepare_transition({transition_id}, {version}):",
                logging.INFO if first_time else logging.DEBUG,
            )

            # Execute ngay trong 2 trường hợp:
            #
            # 1. transition_id == 0: discord.py bỏ qua hoàn toàn (không đăng ký
            #    pending, không execute) và Discord cũng không gửi op 22 kèm
            #    theo -> không execute ở đây là session đứng mãi chưa dùng được.
            #
            # 2. transition_id > 0 mà prepare xong vẫn chưa mã hoá được: nghĩa
            #    là transition đang pending và chặn mã hoá. Về lý thuyết op 22
            #    (DAVE_EXECUTE_TRANSITION) sẽ tới và mở nó ra, nhưng THỰC TẾ ĐO
            #    ĐƯỢC là op đó có thể không tới (bot join lúc nhóm đã ở epoch 4,
            #    transition_id 3) -> encrypt_opus ném NotReady giữa luồng phát.
            #    Welcome cho transition này đã nằm trong tay rồi, nên execute
            #    luôn là an toàn và cần thiết.
            if transition_id == 0 or not session_can_encrypt(session):
                applied = session.execute_transition(transition_id)
                _log_state(
                    session,
                    f"[dave_fix] execute_transition({transition_id}) -> {applied}:",
                    logging.INFO if transition_id != 0 else logging.DEBUG,
                )

            if first_time and not session_can_encrypt(session):
                logger.warning(
                    "[dave_fix] Đã prepare+execute transition %d mà vẫn chưa mã "
                    "hoá được — lượt phát sắp tới sẽ bị từ chối sớm thay vì "
                    "phát vào hư không (xem services/voice_player.py).",
                    transition_id,
                )
        except Exception:
            # Không bao giờ để patch làm vỡ kết nối voice: không vá được thì
            # quay về đúng hành vi cũ (im lặng), chứ không crash.
            logger.exception("[dave_fix] Lỗi khi prepare transition — bỏ qua lượt này.")

    async def _execute_transition(self, transition_id: int):
        await original_execute(self, transition_id)

        session = getattr(self, "dave_session", None)
        if session is None:
            return
        try:
            applied = session.execute_transition(transition_id)
            _log_state(
                session,
                f"[dave_fix] execute_transition({transition_id}) -> {applied}:",
            )
        except Exception:
            logger.exception(
                "[dave_fix] Lỗi khi execute transition %d — bỏ qua.", transition_id
            )

    # Patch 3: sửa cổng kiểm cho đúng.
    #
    # Bản gốc: `dave_protocol_version != 0 and dave_session != None and
    #           dave_session.ready`
    # Vấn đề: `ready` vẫn True khi có transition pending, nhưng lúc đó
    # encrypt_opus() ném NotReady -> nổ giữa luồng phát audio, ở thread khác,
    # thành "ffmpeg lỗi" rất khó lần ra. Cổng đúng là `session.can_encrypt`.
    def can_encrypt(self) -> bool:
        if getattr(self, "dave_protocol_version", 0) == 0:
            return False
        return session_can_encrypt(getattr(self, "dave_session", None))

    VoiceConnectionState.can_encrypt = property(can_encrypt)

    WS.received_binary_message = received_binary_message
    VoiceConnectionState._execute_transition = _execute_transition

    _installed = True

    import davey
    import discord

    logger.info(
        "[dave_fix] Đã vá DAVE send-side (discord.py %s, davey %s). "
        "Không có patch này thì bot phát audio KHÔNG ai nghe được.",
        discord.__version__,
        getattr(davey, "__version__", "?"),
    )
    return True
