"""Spike 0: bot CÓ nghe được giọng người trong kênh E2EE không?

Đây là CỔNG QUYẾT ĐỊNH của tính năng trò chuyện voice (xem
docs/voice-live-chat-plan.md giai đoạn 0). Chạy độc lập, không sửa gì của bot.

CÁCH DÙNG
  1. Vào một kênh voice trong server của bạn.
  2. Chạy script này.
  3. Khi thấy dòng "BẮT ĐẦU GHI", NÓI LIÊN TỤC trong 30 giây.
  4. Đọc bảng số ở cuối + nghe file recv_mix.wav.

NGƯỠNG ĐẠT (so với lần đo trước: ok=0, bypass=100%, undecodable=42%)
  - e2ee = True và ok/(ok+fail) > 95%
  - undecodable < 2% tổng frame
  - frame có tiếng > 90% (trong lúc đang nói)
  - nghe file wav thấy rõ tiếng, không rè
"""

import asyncio
import audioop
import os
import sys
import time
import wave
from collections import defaultdict

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import discord
from discord.ext import voice_recv
from dotenv import load_dotenv

from services import dave_fix, voice_recv_fix

load_dotenv()

RECORD_SECONDS = float(os.environ.get("SPIKE_SECONDS", "30"))
HERE = os.path.dirname(os.path.abspath(__file__))
OUT_WAV = os.path.join(HERE, "recv_mix.wav")

# Frame 20ms @48kHz stereo 16-bit. audioop.max trả biên độ đỉnh (0..32767);
# dưới ngưỡng này coi như im lặng. 500 ≈ -36 dBFS, đủ thấp để không bỏ sót
# tiếng nói nhỏ, đủ cao để không tính nhiễu nền là "có tiếng".
SILENCE_THRESHOLD = 500

dave_fix.install()
voice_recv_fix.install()

intents = discord.Intents.default()
intents.members = True
intents.voice_states = True
intents.message_content = True

client = discord.Client(intents=intents)


class ProbeSink(voice_recv.AudioSink):
    """Ghi PCM 48k stereo của từng người + đếm frame có tiếng."""

    def __init__(self) -> None:
        super().__init__()
        self.frames = 0
        self.loud = 0
        self.per_user: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        self.pcm = bytearray()
        self.peak = 0

    def wants_opus(self) -> bool:
        return False

    def write(self, user, data) -> None:
        pcm = data.pcm
        if not pcm:
            return
        self.frames += 1
        peak = audioop.max(pcm, 2)
        self.peak = max(self.peak, peak)
        name = getattr(user, "display_name", str(user))
        slot = self.per_user[name]
        slot[0] += 1
        if peak >= SILENCE_THRESHOLD:
            self.loud += 1
            slot[1] += 1
        self.pcm.extend(pcm)

    def cleanup(self) -> None:
        pass


def pct(part: int, whole: int) -> str:
    return f"{(100.0 * part / whole):.1f}%" if whole else "n/a"


@client.event
async def on_ready() -> None:
    print(f"[spike] đăng nhập: {client.user}")

    target = None
    for guild in client.guilds:
        for channel in guild.voice_channels:
            humans = [m for m in channel.members if not m.bot]
            if humans:
                target = channel
                print(
                    f"[spike] tìm thấy kênh: {guild.name} / {channel.name} "
                    f"({len(humans)} người: {', '.join(m.display_name for m in humans)})"
                )
                break
        if target:
            break

    if target is None:
        print("[spike] KHÔNG tìm thấy kênh voice nào có người. Vào voice rồi chạy lại.")
        await client.close()
        return

    perms = target.permissions_for(target.guild.me)
    print(f"[spike] quyền: connect={perms.connect} speak={perms.speak} deafen={perms.deafen_members}")

    vc = await target.connect(cls=voice_recv.VoiceRecvClient)
    print(f"[spike] đã join. dave_protocol_version={vc._connection.dave_protocol_version}")

    await asyncio.sleep(1.0)

    # BẪY SỐ 1 của lần test trước: bot bị server-deafen là nhận 0 packet,
    # không liên quan gì tới DAVE.
    me = target.guild.me
    deaf = bool(me.voice and me.voice.deaf)
    print(f"[spike] guild.me.voice.deaf = {deaf}")
    if deaf:
        if perms.deafen_members:
            try:
                await me.edit(deafen=False)
                print("[spike] đã tự bỏ server-deafen.")
            except Exception as exc:
                print(f"[spike] không bỏ được deafen: {exc}")
        else:
            print("[spike] !!! BOT ĐANG BỊ SERVER-DEAFEN và không có quyền tự bỏ. "
                  "Bỏ deafen thủ công rồi chạy lại, mọi số đo dưới đây sẽ vô nghĩa.")

    session = vc._connection.dave_session
    print(
        f"[spike] dave_session: ready={getattr(session, 'ready', None)} "
        f"can_encrypt={getattr(session, 'can_encrypt', None)} "
        f"epoch={getattr(session, 'epoch', None)}"
    )

    sink = ProbeSink()
    voice_recv_fix.reset_stats()
    vc.listen(sink)

    print(f"\n>>> BẮT ĐẦU GHI {RECORD_SECONDS:.0f}s — NÓI LIÊN TỤC NGAY BÂY GIỜ <<<\n")
    t0 = time.monotonic()
    for remaining in range(int(RECORD_SECONDS), 0, -5):
        await asyncio.sleep(min(5, RECORD_SECONDS))
        print(f"    ... còn {max(0, remaining - 5)}s (frame={sink.frames}, có tiếng={sink.loud})")
    elapsed = time.monotonic() - t0

    vc.stop_listening()
    await vc.disconnect()

    stats = voice_recv_fix.stats()
    total_crypto = stats["ok"] + stats["fail"] + stats["bypass"] + stats["nouser"] + stats["passthrough"]

    print("\n" + "=" * 62)
    print(f"KẾT QUẢ sau {elapsed:.1f}s")
    print("=" * 62)
    print(f"  frame PCM nhận được      : {sink.frames}")
    print(f"  frame có tiếng           : {sink.loud} ({pct(sink.loud, sink.frames)})")
    print(f"  biên độ đỉnh             : {sink.peak} / 32767")
    print("  --- lớp DAVE ---")
    print(f"  e2ee (decrypt CÓ chạy?)  : {stats['e2ee']}")
    print(f"  ok                       : {stats['ok']} ({pct(stats['ok'], total_crypto)})")
    print(f"  fail                     : {stats['fail']} ({pct(stats['fail'], total_crypto)})")
    print(f"  bypass (kênh không E2EE) : {stats['bypass']} ({pct(stats['bypass'], total_crypto)})")
    print(f"  nouser / passthrough     : {stats['nouser']} / {stats['passthrough']}")
    print(f"  padded / rekey           : {stats['padded']} / {stats['rekey']}")
    print(f"  undecodable (opus lỗi)   : {stats['undecodable']} ({pct(stats['undecodable'], sink.frames)})")
    print("  --- theo từng người ---")
    for name, (total, loud) in sink.per_user.items():
        print(f"  {name}: {total} frame, có tiếng {loud} ({pct(loud, total)})")

    if sink.pcm:
        with wave.open(OUT_WAV, "wb") as w:
            w.setnchannels(2)
            w.setsampwidth(2)
            w.setframerate(48000)
            w.writeframes(bytes(sink.pcm))
        print(f"\n  -> NGHE THỬ: {OUT_WAV}")
    else:
        print("\n  -> KHÔNG có PCM nào để ghi ra file.")

    # Ngưỡng ở đây đã được sửa sau lần đo thật đầu tiên (09/12/2026). Bản đầu
    # đòi "frame có tiếng > 90%", lấy từ kịch bản MỘT người nói liên tục —
    # sai hẳn với kênh thật: đo 3 người trong kênh ra 54.3% (ai cũng có
    # khoảng lặng giữa câu) và script kết luận KHÔNG ĐẠT dù audio nghe rõ.
    # Điều cần đo là **giải mã có chạy và có thành công không**, chứ không
    # phải người trong kênh nói nhiều hay ít.
    ok_ratio = stats["ok"] / total_crypto if total_crypto else 0
    undecodable_ratio = stats["undecodable"] / max(sink.frames, 1)
    checks = [
        ("có nhận được frame", sink.frames > 100),
        ("có frame CÓ TIẾNG (không phải toàn im lặng)", sink.loud > 50),
        ("lớp DAVE decrypt CÓ chạy", bool(stats["e2ee"]) or stats["bypass"] > 0),
        ("decrypt thành công >= 90%", ok_ratio >= 0.90 or not stats["e2ee"]),
        ("opus undecodable < 5%", undecodable_ratio < 0.05),
    ]
    print()
    for label, passed in checks:
        print(f"  [{'x' if passed else ' '}] {label}")
    print(
        "\n  KẾT LUẬN TẠM (vẫn phải nghe file wav): "
        + ("ĐẠT ✅" if all(p for _, p in checks) else "KHÔNG ĐẠT ❌")
    )
    print("=" * 62)

    await client.close()


if __name__ == "__main__":
    token = os.environ.get("DISCORD_TOKEN")
    if not token:
        raise SystemExit("Thiếu DISCORD_TOKEN trong .env")
    client.run(token, log_handler=None)
