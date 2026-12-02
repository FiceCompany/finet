"""Deterministic round-trip test for the mic -> Opus -> speaker conversions.

No WebRTC, no timers: feeds a known 440 Hz tone into MicrophoneAudioTrack.recv()
and then applies the exact conversion used by VoiceSession._play_remote_audio,
checking that length and pitch are preserved.
"""
from __future__ import annotations

import math
import os
import sys
import types

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

import numpy as np

TONE_HZ = 440.0
SR = 48000
BLOCK = 960


class FakeInputStream:
    def __init__(self, device=None, samplerate=SR, channels=1, blocksize=BLOCK,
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


def decode_side_conversion(frame) -> tuple[np.ndarray, int, int]:
    """Use the real production helper so the test guards the shipped code."""
    from finet.network.webrtc.session import _frame_to_pcm
    return _frame_to_pcm(frame)


def main() -> int:
    import asyncio

    import finet.network.webrtc.session as session_mod

    session_mod.sd = types.SimpleNamespace(InputStream=FakeInputStream)
    from finet.network.webrtc.session import MicrophoneAudioTrack

    return asyncio.run(_run(MicrophoneAudioTrack))


async def _run(MicrophoneAudioTrack) -> int:
    track = MicrophoneAudioTrack(sample_rate=SR, channels=1, frame_samples=BLOCK)
    stream = track._stream

    print("--- reference tone ---")
    ref = np.concatenate([stream.pull()[:, 0] for _ in range(5)])
    print(f"ref samples={ref.size} freq={estimate_frequency(ref, SR):.1f} Hz "
          f"peak={int(np.abs(ref).max())}")

    # Push blocks into the track queue and pull encoded frames back out.
    frames = []
    for _ in range(5):
        stream.pull()
    for _ in range(5):
        frames.append(await track.recv())

    print("--- encoder output frames ---")
    for i, frame in enumerate(frames):
        arr = frame.to_ndarray()
        print(f"frame[{i}] shape={arr.shape} dtype={arr.dtype} "
              f"format={frame.format.name} layout={frame.layout.name} "
              f"sample_rate={frame.sample_rate} pts={frame.pts} "
              f"time_base={frame.time_base}")

    total_in = sum(f.samples for f in frames)
    print(f"total samples emitted={total_in} (expected {5 * BLOCK})")

    decoded = [decode_side_conversion(f) for f in frames]
    for i, (arr, rate, ch) in enumerate(decoded):
        print(f"decoded[{i}] shape={arr.shape} rate={rate} channels={ch}")

    # Round-trip through the real Opus codec to confirm end-to-end pitch.
    from aiortc.codecs import opus as aiortc_opus
    from aiortc.jitterbuffer import JitterFrame
    encoder = aiortc_opus.OpusEncoder()
    decoder = aiortc_opus.OpusDecoder()
    payloads = []
    for frame in frames:
        encoded, _pts = encoder.encode(frame)
        payloads.extend(encoded)
    out_frames = []
    ts = 0
    for payload in payloads:
        for decoded_frame in decoder.decode(JitterFrame(data=payload, timestamp=ts)):
            out_frames.append(decoded_frame)
            ts += getattr(decoded_frame, "samples", 0)

    if out_frames:
        parts = []
        for frame in out_frames:
            arr, rate, ch = decode_side_conversion(frame)
            parts.append(arr)
        audio = np.concatenate(parts, axis=0)
        freq = estimate_frequency(audio, SR)
        peak = int(np.abs(audio).max())
        print("--- full Opus round trip ---")
        print(f"out samples={audio.shape[0]} channels={audio.shape[1]} "
              f"freq={freq:.1f} Hz peak={peak}")
    else:
        freq, peak = 0.0, 0
        print("no decoded frames")

    ok = True
    if abs(freq - TONE_HZ) > 20:
        print(f"FAIL: pitch not preserved ({freq:.1f} Hz vs {TONE_HZ})")
        ok = False
    if peak == 0:
        print("FAIL: round trip produced silence")
        ok = False
    print("RESULT:", "PASS" if ok else "FAIL")
    track.stop()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
