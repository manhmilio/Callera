"""Vá chiều NHẬN audio: giải mã DAVE cho `discord-ext-voice-recv`.

==============================================================================
TẠI SAO CẦN FILE NÀY
==============================================================================

`services/dave_fix.py` sửa chiều NÓI (bot phát ra tiếng nghe được). File này
sửa chiều NGHE — thứ mà `docs/voice-dave-findings.md` từng kết luận là "không
dùng được".

`discord-ext-voice-recv` được viết TRƯỚC khi Discord bật DAVE (3/2026) và
**không hề biết DAVE tồn tại**: grep cả package không có một chữ `dave` nào.
Nó chỉ giải mã lớp vận chuyển (transport, `PacketDecryptor.decrypt_rtp`), rồi
đưa thẳng payload cho bộ decode opus. Trong kênh E2EE, payload đó vẫn còn
được mã hoá bằng DAVE -> opus decoder nhận rác.

Đó chính là con số đo được lần trước: 42% frame `undecodable`, `e2ee = False`,
mọi frame rơi vào nhánh `bypass`.

Thiếu đúng một bước, giữa transport decrypt và opus decode:

    davey.DaveSession.decrypt(user_id, davey.MediaType.audio, data) -> bytes

(signature đo trực tiếp, C extension không có docstring.)

==============================================================================
CÁCH VÁ — 2 PATCH
==============================================================================

1. `AudioReader.__init__` -> bọc `reader.decryptor.decrypt_rtp` thêm bước gọi
   `session.decrypt()`. Bọc ở __init__ vì mỗi lần `listen()` là một reader
   mới, và `decryptor` là instance chứ không phải class.

2. `PacketDecoder._decode_packet` -> frame nào vẫn không decode được thì trả
   20 ms IM LẶNG thay vì để `OpusError` bay lên và giết luôn thread đọc
   packet. Một frame rác không được phép làm chết cả buổi trò chuyện.

Hai thứ phải xử lý đúng, nếu không sẽ ra kết quả "có nhận được nhưng toàn
rác" rất khó lần:

- **Padding RTP**: packet có bit padding thì byte cuối là số byte đệm, phải
  cắt TRƯỚC khi đưa cho DAVE, không thì decrypt fail 100%.
- **Khoá vận chuyển đổi giữa buổi**: Discord có thể gửi `secret_key` mới (vd
  sau một lần reconnect). `decrypt_rtp` ném `CryptoError` liên tục mà reader
  thì không tự lấy khoá mới -> tự đồng bộ lại từ voice client thay vì bắt
  người dùng rời kênh vào lại.

==============================================================================
PHỤ THUỘC & ĐIỀU KIỆN
==============================================================================

- `davey >= 0.2.0` — các bản trước giải mã lỗi.
- `services/dave_fix.py` PHẢI được install trước: nếu session không bao giờ
  `ready` thì nhánh decrypt ở đây không bao giờ chạy, y như lần đo trước.
- Bot bị **server-deafen** thì nhận 0 packet, không liên quan gì DAVE. Kiểm
  `guild.me.voice.deaf` trước khi kết luận patch này hỏng.

Cùng nguyên tắc với `dave_fix.py`: không vá được thì **log rồi bỏ qua**, chứ
không bao giờ làm vỡ kết nối voice. API thư viện đổi hình dạng -> bot vẫn chạy
(chỉ là chiều nghe im lặng như trước).

Ghi công: cách tiếp cận này đi theo
https://github.com/omarthailand2231/voice-recv-dave — viết lại ở đây để không
phải cài một package từ git vào production, và để khớp pattern vá của bot này.
"""

from __future__ import annotations

import logging
import threading

logger = logging.getLogger(__name__)

_installed = False
_install_lock = threading.Lock()

# Đếm gộp cho toàn bộ process. Dùng để trả lời đúng một câu hỏi: "bot có
# THỰC SỰ nghe được không?" — xem stats() và docs/voice-live-chat-plan.md
# (giai đoạn 0). Không có số này thì rất dễ tưởng là chạy được, vì khi giải mã
# thất bại lớp dưới vẫn trả frame PCM hợp lệ (toàn số 0).
_STATS = {
    "ok": 0,  # frame giải mã DAVE thành công
    "fail": 0,  # frame giải mã thất bại -> thay bằng im lặng
    "bypass": 0,  # kênh không bật E2EE (hoặc session chưa ready) -> đi thẳng
    "passthrough": 0,  # davey báo frame này cố ý không mã hoá
    "nouser": 0,  # chưa biết ssrc này là ai -> chưa giải mã được
    "padded": 0,  # packet có padding RTP, đã cắt
    "rekey": 0,  # số lần đồng bộ lại secret_key
    "undecodable": 0,  # opus decode thất bại sau khi đã giải mã
}


def stats() -> dict[str, int | bool]:
    """Bản chụp số đếm. `e2ee=True` nghĩa là lớp DAVE decrypt CÓ chạy."""
    snapshot: dict[str, int | bool] = dict(_STATS)
    snapshot["e2ee"] = _STATS["ok"] + _STATS["fail"] > 0
    return snapshot


def reset_stats() -> None:
    for key in _STATS:
        _STATS[key] = 0


def _should_log(n: int) -> bool:
    """Log thưa dần: 1, 25, 250 rồi mỗi 1000 lần.

    Mỗi giây có 50 frame mỗi người nói — log mọi lần là tự làm ngập log và
    làm chậm cả thread đọc packet.
    """
    return n in (1, 25, 250) or n % 1000 == 0


def strip_rtp_padding(data: bytes) -> bytes:
    """Cắt phần đệm của packet RTP có bit padding (byte cuối = số byte đệm)."""
    if not data:
        return data
    count = data[-1]
    if 0 < count <= len(data):
        return data[:-count]
    return data


def _preconditions_ok() -> bool:
    """API có đúng hình dạng patch này giả định không? Thà không vá còn hơn vá sai."""
    try:
        import davey
        from discord.ext.voice_recv import opus as vr_opus
        from discord.ext.voice_recv import reader as vr_reader
        from discord.ext.voice_recv import rtp as vr_rtp
        from discord.ext.voice_recv.voice_client import VoiceRecvClient
    except ImportError as exc:
        logger.warning(
            "[voice_recv_fix] Không import được (%s) — bỏ qua, không vá. "
            "Chiều NGHE sẽ không dùng được.",
            exc,
        )
        return False

    for name, owner in (
        ("decrypt", davey.DaveSession),
        ("audio", davey.MediaType),
        ("AudioReader", vr_reader),
        ("OPUS_SILENCE", vr_rtp),
        ("PacketDecoder", vr_opus),
        ("_get_id_from_ssrc", VoiceRecvClient),
    ):
        if not hasattr(owner, name):
            logger.warning(
                "[voice_recv_fix] %s.%s không tồn tại — thư viện đã đổi, bỏ qua, không vá.",
                getattr(owner, "__name__", owner),
                name,
            )
            return False

    if not hasattr(vr_opus.PacketDecoder, "_decode_packet"):
        logger.warning(
            "[voice_recv_fix] PacketDecoder._decode_packet không tồn tại — bỏ qua, không vá."
        )
        return False

    return True


def _resync_secret_key(reader, voice_client, state: dict) -> None:
    """Lấy lại `secret_key` từ voice client khi transport decrypt liên tục fail.

    Khoá cũ không bao giờ tự đúng trở lại; không đồng bộ lại thì cách duy
    nhất để chữa là rời kênh vào lại.
    """
    try:
        key = getattr(voice_client, "secret_key", None)
        if not key:
            return
        key = bytes(key)
        if key == state["key"]:
            state["crypto_errors"] += 1
            if _should_log(state["crypto_errors"]):
                logger.warning(
                    "[voice_recv_fix] Transport decrypt thất bại %d lần với khoá hiện "
                    "tại — đang chờ Discord gửi khoá mới.",
                    state["crypto_errors"],
                )
            return
        reader.update_secret_key(key)
        state["key"] = key
        state["crypto_errors"] = 0
        _STATS["rekey"] += 1
        logger.info(
            "[voice_recv_fix] Đã đồng bộ lại secret_key từ voice client (lần %d).",
            _STATS["rekey"],
        )
    except Exception:
        logger.debug("[voice_recv_fix] Không đồng bộ lại được secret_key.", exc_info=True)


def _wrap_reader(reader, davey, silence: bytes, crypto_error) -> None:
    """Chèn bước giải mã DAVE vào `reader.decryptor.decrypt_rtp` của 1 reader."""
    voice_client = reader.voice_client
    transport_decrypt = reader.decryptor.decrypt_rtp
    audio_media = davey.MediaType.audio

    key = getattr(voice_client, "secret_key", None)
    state = {
        "key": bytes(key) if key else None,
        "crypto_errors": 0,
        "announced": False,
    }

    def decrypt_rtp(packet):
        # Hàm này chạy ở THREAD đọc packet, mỗi frame 20ms một lần cho mỗi
        # người đang nói. Không log bừa, không chặn, không ném ra ngoài.
        try:
            data = transport_decrypt(packet)
        except crypto_error:
            _resync_secret_key(reader, voice_client, state)
            return silence
        state["crypto_errors"] = 0

        if getattr(packet, "padding", False) and data:
            data = strip_rtp_padding(data)
            _STATS["padded"] += 1
            if not data:
                return silence

        connection = getattr(voice_client, "_connection", None)
        session = getattr(connection, "dave_session", None)
        protocol_version = getattr(connection, "dave_protocol_version", 0)

        # Kênh không bật E2EE -> payload đã là opus thật, đi thẳng là ĐÚNG.
        if session is None or not protocol_version or not getattr(session, "ready", False):
            _STATS["bypass"] += 1
            return data

        # Frame im lặng do Discord sinh ra, không phải nội dung mã hoá.
        if data == silence:
            return data

        user_id = voice_client._get_id_from_ssrc(packet.ssrc)
        if user_id is None:
            # Chưa nhận được map ssrc -> user (op SPEAKING tới sau packet đầu).
            _STATS["nouser"] += 1
            return silence

        if not state["announced"]:
            state["announced"] = True
            logger.info(
                "[voice_recv_fix] Kênh có E2EE (DAVE v%s) — bắt đầu giải mã audio nhận được.",
                protocol_version,
            )

        try:
            decrypted = session.decrypt(user_id, audio_media, bytes(data))
        except Exception as exc:
            text = str(exc)
            if "Passthrough" in text or "Unencrypted" in text:
                # davey nói frame này cố ý không mã hoá -> dùng nguyên bản.
                _STATS["passthrough"] += 1
                return data
            _STATS["fail"] += 1
            if _should_log(_STATS["fail"]):
                logger.warning(
                    "[voice_recv_fix] DAVE decrypt thất bại (%d fail / %d ok): %s",
                    _STATS["fail"],
                    _STATS["ok"],
                    exc,
                )
            return silence

        _STATS["ok"] += 1
        if _STATS["ok"] == 1:
            logger.info("[voice_recv_fix] Frame DAVE ĐẦU TIÊN đã giải mã được.")
        return decrypted

    reader.decryptor.decrypt_rtp = decrypt_rtp


def _install_decrypt(davey, silence: bytes, crypto_error) -> bool:
    from discord.ext.voice_recv import reader as vr_reader

    cls = vr_reader.AudioReader
    if getattr(cls, "_callera_dave_recv", False):
        return True

    original_init = cls.__init__

    def __init__(self, *args, **kwargs):
        original_init(self, *args, **kwargs)
        try:
            _wrap_reader(self, davey, silence, crypto_error)
        except Exception:
            logger.exception(
                "[voice_recv_fix] Không gắn được lớp giải mã DAVE vào reader — "
                "chiều nghe sẽ không dùng được, nhưng bot vẫn chạy."
            )

    cls.__init__ = __init__
    cls._callera_dave_recv = True
    return True


def _install_decode_guard() -> None:
    """Frame opus không decode được -> 20ms im lặng, thay vì ném OpusError.

    Không có cái này thì một frame rác làm chết thread đọc packet, và buổi
    trò chuyện đứng im mà không có lỗi nào nhìn thấy được.
    """
    from discord.ext.voice_recv.opus import PacketDecoder
    from discord.opus import Decoder, OpusError

    if getattr(PacketDecoder, "_callera_decode_guard", False):
        return

    original = PacketDecoder._decode_packet
    silence_pcm = b"\x00" * Decoder.FRAME_SIZE

    def _decode_packet(self, packet):
        try:
            return original(self, packet)
        except OpusError as exc:
            _STATS["undecodable"] += 1
            if _should_log(_STATS["undecodable"]):
                logger.warning(
                    "[voice_recv_fix] Frame opus không decode được (#%d, ssrc=%s): %s "
                    "— thay bằng 20ms im lặng.",
                    _STATS["undecodable"],
                    getattr(self, "ssrc", "?"),
                    exc,
                )
            return packet, silence_pcm

    PacketDecoder._decode_packet = _decode_packet
    PacketDecoder._callera_decode_guard = True


def install() -> bool:
    """Gắn patch. Trả True nếu đã vá, False nếu bỏ qua. An toàn khi gọi lại."""
    global _installed
    with _install_lock:
        if _installed:
            return True
        if not _preconditions_ok():
            return False

        import davey
        from discord.ext import voice_recv
        from discord.ext.voice_recv.rtp import OPUS_SILENCE
        from nacl.exceptions import CryptoError

        _install_decode_guard()
        if not _install_decrypt(davey, OPUS_SILENCE, CryptoError):
            return False

        _installed = True
        logger.info(
            "[voice_recv_fix] Đã vá DAVE receive-side (voice_recv %s, davey %s). "
            "Không có patch này thì bot KHÔNG nghe được giọng ai trong kênh E2EE.",
            getattr(voice_recv, "__version__", "?"),
            getattr(davey, "__version__", "?"),
        )
        return True
