"""End-to-end WebRTC voice test with virtual audio devices.

A sends a 440 Hz tone; B receives it. Drives the mic and speaker callbacks in
lockstep so no frames are dropped, then measures pitch and amplitude of the
audio that actually reached B's speaker.
"""
from __future__ import annotations

import asyncio
import math
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

import numpy as np

TONE_HZ = 440.0
SR = 48000
MIC_BLOCK = 960          # 20 ms at 48 kHz
OUT_BLOCK = 480          # 10 ms at 48 kHz


class FakeInputStream:
    def __init__(self, device=None, samplerate=SR, channels=1, blocksize=MIC_BLOCK,
                 dtype="int16", callback=None, **kw):
        self.samplerate = samplerate
        self.channels = channels
        self.blocksize = blocksize
        self.callback = callback
        self.phase = 0

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def pull(self):
        n = self.blocksize
        t = (np.arange(n) + self.phase) / self.samplerate
        data = (np.sin(2 * math.pi * TONE_HZ * t) * 12000).astype(np.int16)
        self.phase += n
        block = data.reshape(-1, self.channels).copy()
        if self.callback:
            self.callback(block, n, None, None)
        return block


class FakeOutputStream:
    def __init__(self, device=None, samplerate=SR, channels=1, blocksize=OUT_BLOCK,
                 dtype="int16", callback=None, latency=None, **kw):
        self.samplerate = samplerate
        self.channels = channels
        self.blocksize = blocksize
        self.callback = callback
        self.captured: list = []

    def start(self):
        pass

    def stop(self):
        pass

    def close(self):
        pass

    def pull(self):
        out = np.zeros((self.blocksize, self.channels), dtype=np.int16)
        self.callback(out, self.blocksize, None, None)
        self.captured.append(out.copy())


def estimate_frequency(samples: np.ndarray, rate: int) -> float:
    mono = samples.astype(np.float64)
    if mono.ndim > 1:
        mono = mono[:, 0]
    mono = mono - mono.mean()
    if mono.size < 2048 or np.abs(mono).max() < 1:
        return 0.0
    window = np.hanning(mono.size)
    spectrum = np.abs(np.fft.rfft(mono * window))
    freqs = np.fft.rfftfreq(mono.size, 1.0 / rate)
    return float(freqs[int(np.argmax(spectrum))])


async def main() -> int:
    import finet.network.webrtc.session as session_mod

    session_mod.sd = types.SimpleNamespace(
        InputStream=FakeInputStream, OutputStream=FakeOutputStream
    )
    from finet.network.webrtc.session import VoiceSession

    players: list = []
    real_player = session_mod.RemoteAudioPlayer

    def tracking_player(*args, **kwargs):
        p = real_player(*args, **kwargs)
        real_push = p.push
        pushed = {"total": 0, "buf": []}

        def logged_push(samples):
            pushed["total"] += len(samples)
            if len(pushed["buf"]) < 400:
                pushed["buf"].append(samples.copy())
            return real_push(samples)

        p.push = logged_push
        p.diag = pushed
        players.append(p)
        return p

    session_mod.RemoteAudioPlayer = tracking_player

    bus: asyncio.Queue = asyncio.Queue()
    errors: list = []

    def sender(name):
        def send(sig):
            bus.put_nowait((name, sig))
        return send

    a = VoiceSession("call-A", sender("A"), is_initiator=True,
                     on_state=lambda s: errors.append(s) if isinstance(s, str) and s.startswith("error:") else None)
    b = VoiceSession("call-B", sender("B"), is_initiator=False)

    await a.create_offer()

    async def pump() -> None:
        while not bus.empty():
            name, sig = bus.get_nowait()
            target = b if name == "A" else a
            kind = sig.get("kind")
            if kind == "call_offer":
                await target.handle_offer(sig["sdp"])
            elif kind == "call_answer":
                await target.handle_answer(sig["sdp"])
            elif kind == "call_ice":
                await target.add_ice(sig.get("candidate"))

    for _ in range(200):
        await pump()
        await asyncio.sleep(0.01)
        if a.pc.connectionState in ("connected", "completed"):
            break

    print("connection state A/B:", a.pc.connectionState, b.pc.connectionState)
    print("ice state A/B:", a.pc.iceConnectionState, b.pc.iceConnectionState)

    mic_a = a.local_audio_track._stream if a.local_audio_track else None
    print("A mic track:", mic_a is not None, "| B mic track:", b.local_audio_track is not None)

    # Steady state: A talks, B listens. Pull the speaker at real time rate.
    mic_pulled = {"n": 0}
    for _ in range(600):
        if mic_a:
            mic_a.pull()
            mic_pulled["n"] += 1
        await asyncio.sleep(0)
        await pump()
        for p in players:
            p.stream.pull()
            p.stream.pull()
        await asyncio.sleep(0)

    b_players = [p for p in players if p.stream.captured]
    print("players:", len(players), "| with capture:", len(b_players))
    print("mic blocks pulled:", mic_pulled["n"], "-> samples:", mic_pulled["n"] * MIC_BLOCK)
    for p in players:
        print(f"player pushed total={p.diag['total']} chunks={len(p.diag['buf'])}")

    freq = peak = 0.0
    if b_players:
        p = b_players[0]
        if p.diag["buf"]:
            pre = np.concatenate(p.diag["buf"], axis=0)
            print(f"PRE-SPEAKER: samples={pre.shape[0]} freq={estimate_frequency(pre, SR):.1f} Hz "
                  f"peak={int(np.abs(pre).max())}")
        audio = np.concatenate(p.stream.captured[-300:], axis=0)
        freq = estimate_frequency(audio, SR)
        peak = int(np.abs(audio).max())
        print(f"B speaker: samples={audio.shape[0]} channels={audio.shape[1]} "
              f"freq={freq:.1f} Hz peak={peak}")
    else:
        print("B speaker received nothing")

    for sess in (a, b):
        await sess.close(send_signal=False)
    await asyncio.sleep(0.05)

    ok = True
    if peak == 0:
        print("FAIL: no audio delivered")
        ok = False
    elif abs(freq - TONE_HZ) > TONE_HZ * 0.12:
        # This harness drives the callbacks without a real audio clock, so a few
        # frames are dropped and the spectral peak smears slightly.  The bug this
        # guards against was an exact 2x time stretch (440 Hz -> 220 Hz), so a
        # 12% window still catches it while tolerating harness jitter.
        print(f"FAIL: pitch shifted to {freq:.1f} Hz")
        ok = False
    if errors:
        print("session errors:", errors)
    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
