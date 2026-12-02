"""Voice modifier DSP for the "Modif.Golosa" joke mode.

The checkbox turns a normal microphone into a giant radioactive monster: the
pitch is shifted *down* for real (a length-preserving pitch shift — not a
sample-rate trick, which would also drag the frame timing with it) and the
signal is then pushed through a saturation / bit-crush / ring-modulation /
static chain that makes it sound like a nuclear reactor picked up the phone.

Everything here is pure NumPy and streaming.  ``process`` eats int16 PCM and
returns *exactly* the same number of samples in the same layout, so it can sit
inside the WebRTC capture path without disturbing frame timing or the Opus
encoder.
"""
from __future__ import annotations

try:
    import numpy as np

    FX_AVAILABLE = True
except ImportError:  # pragma: no cover - numpy is a hard dependency of voice
    np = None  # type: ignore
    FX_AVAILABLE = False


#: Pitch ratio of the effect.  0.62 drops the voice by roughly 8 semitones —
#: deep enough to sound like a giant, high enough to stay intelligible.
DEFAULT_PITCH = 0.62

#: Sweep range of the pitch-shifter delay line, in samples.  Larger values mean
#: a slower (less audible) crossfade warble, at the cost of added latency.
_SPAN = 4096

#: Minimum delay of the pitch shifter.  Keeps the read head strictly behind the
#: write head, so the effect never reads samples that have not arrived yet.
_DELAY_MIN = 256

#: Circular buffer size — a power of two so the wrap is a cheap mask.
_BUF_SIZE = 8192

#: Ring-modulator frequency — the metallic "monster" wobble.
_RING_HZ = 34.0

#: Bit depth of the "nuclear grit" quantiser.  Fewer bits = more radiation.
_CRUSH_BITS = 6

#: Amount of envelope-gated static mixed in.
_STATIC = 0.030


def _bandpass_taps(sample_rate: int, f_lo: float, f_hi: float, taps: int = 127):
    """Windowed-sinc band-pass FIR, normalised to unit gain at its centre.

    An FIR is used rather than a biquad on purpose: ``np.convolve`` runs in C,
    while a recursive filter would need a per-sample Python loop for every
    audio frame — far too slow for a 50 frames/second capture path.
    """
    assert np is not None
    taps = max(17, int(taps) | 1)
    n = np.arange(taps, dtype=np.float64) - (taps - 1) / 2.0

    def _ideal_lowpass(cutoff: float):
        return 2.0 * cutoff / sample_rate * np.sinc(2.0 * cutoff / sample_rate * n)

    coeffs = _ideal_lowpass(f_hi) - _ideal_lowpass(f_lo)
    coeffs *= np.hamming(taps)
    # A band-pass has zero DC gain by construction, so normalise on the centre
    # frequency instead of on the coefficient sum.
    centre = 2.0 * np.pi * (0.5 * (f_lo + f_hi)) / sample_rate
    response = complex(np.sum(coeffs * np.exp(-1j * centre * np.arange(taps))))
    gain = abs(response)
    if gain > 1e-9:
        coeffs /= gain
    return coeffs.astype(np.float32)


class _PitchShifter:
    """Real-time, length-preserving pitch shifter built on a delay line.

    A read head walks through a circular buffer of the incoming audio at a rate
    of ``ratio`` samples per output sample; because it lags the write head by a
    slowly growing amount, the signal it replays is stretched in time and its
    pitch scales by exactly ``ratio`` — while the output still produces one
    sample per input sample, so nothing downstream notices.

    The delay ramp has to wrap eventually, and a wrap is a click.  Two read
    taps are therefore kept half a sweep apart and crossfaded with
    ``sin^2(pi*phi)`` / ``cos^2(pi*phi)`` weights: each tap is silent at its own
    wrap point, and the two weights always sum to one, so the level never dips.

    This is the classic "Doppler" octaver used by cheap hardware harmonisers.
    It is not a phase vocoder, so a slow warble remains — which, for a voice
    that is supposed to sound like a radioactive giant, is a feature.
    """

    def __init__(self, ratio: float, span: int = _SPAN, delay_min: int = _DELAY_MIN) -> None:
        assert np is not None
        self.ratio = float(min(2.0, max(0.25, ratio)))
        self.span = float(max(64, int(span)))
        self.delay_min = float(max(8, int(delay_min)))
        self.size = _BUF_SIZE
        self.buf = np.zeros(self.size, dtype=np.float32)
        self.write = 0
        self.phase = 0.0
        #: Phase advance per sample: the read head must move at ``ratio``
        #: relative to the write head, so the delay grows at ``1 - ratio``.
        self.step = (1.0 - self.ratio) / self.span

    def process(self, x):
        """Shift the pitch of ``x`` (float32 mono); returns the same length."""
        assert np is not None
        n = int(len(x))
        out = np.zeros(n, dtype=np.float32)
        if n == 0:
            return out

        values = np.asarray(x, dtype=np.float32)
        slots = (self.write + np.arange(n)) & (self.size - 1)
        self.buf[slots] = values

        index = np.arange(n, dtype=np.float64)
        base = self.write + index
        phase0 = np.mod(self.phase + self.step * index, 1.0)
        phase1 = np.mod(phase0 + 0.5, 1.0)

        # sin^2(pi*p) + cos^2(pi*p) == 1, and both terms vanish at their own
        # wrap point, so the crossfade is click-free and level-stable.
        for phase in (phase0, phase1):
            weight = np.sin(np.pi * phase) ** 2
            delay = self.delay_min + phase * self.span
            position = np.mod(base - delay, float(self.size))
            floor = np.floor(position)
            low = floor.astype(np.int64) & (self.size - 1)
            high = (low + 1) & (self.size - 1)
            frac = (position - floor).astype(np.float32)
            out += (weight * (self.buf[low] * (1.0 - frac) + self.buf[high] * frac)).astype(np.float32)

        self.write = (self.write + n) & (self.size - 1)
        self.phase = float(np.mod(self.phase + self.step * n, 1.0))
        return out


class VoiceModifier:
    """The "giant + nuclear" microphone effect.

    ``process`` is the only entry point: int16 PCM in, int16 PCM out, identical
    shape.  Call :meth:`reset` when the effect is switched on so no stale audio
    from a previous session leaks into the first frame.
    """

    def __init__(self, sample_rate: int = 48000, pitch: float = DEFAULT_PITCH) -> None:
        self.sample_rate = int(sample_rate)
        self.pitch = float(pitch)
        self._shifter = _PitchShifter(self.pitch)
        nyquist = self.sample_rate * 0.5
        self._taps = _bandpass_taps(
            self.sample_rate, 62.0, min(3600.0, nyquist * 0.9), taps=127
        )
        self._tail = np.zeros(max(0, len(self._taps) - 1), dtype=np.float32)
        self._phase = 0.0
        self._rng = np.random.default_rng(0x51C0FFEE)

    # -- helpers -----------------------------------------------------------
    def set_sample_rate(self, sample_rate: int) -> None:
        """Rebuild the filters when the capture device runs at another rate."""
        sample_rate = int(sample_rate)
        if sample_rate == self.sample_rate or sample_rate <= 0:
            return
        self.sample_rate = sample_rate
        nyquist = sample_rate * 0.5
        self._taps = _bandpass_taps(sample_rate, 62.0, min(3600.0, nyquist * 0.9), taps=127)
        self._tail = np.zeros(max(0, len(self._taps) - 1), dtype=np.float32)

    def reset(self) -> None:
        """Drop all filter/pitch state (call when toggling the effect on)."""
        self._shifter = _PitchShifter(self.pitch)
        self._tail = np.zeros(max(0, len(self._taps) - 1), dtype=np.float32)
        self._phase = 0.0

    def _bandpass(self, x):
        """Streaming FIR band-pass (keeps a tail so frames join seamlessly)."""
        buf = np.concatenate([self._tail, x]) if len(self._tail) else x
        y = np.convolve(buf, self._taps, mode="valid").astype(np.float32)
        if len(self._tail):
            self._tail = buf[-len(self._tail) :].copy()
        if len(y) < len(x):
            y = np.concatenate([np.zeros(len(x) - len(y), dtype=np.float32), y])
        return y[-len(x) :]

    def _ring_modulate(self, x):
        """Metallic wobble — the "something is wrong with this creature" layer."""
        index = self._phase + np.arange(len(x), dtype=np.float64)
        self._phase = float(index[-1] + 1.0) if len(x) else self._phase
        wave = np.sin(2.0 * np.pi * _RING_HZ * index / self.sample_rate).astype(np.float32)
        return x * (0.62 + 0.38 * wave)

    def _chain(self, x):
        """Run the full effect on a mono float32 block in [-1, 1]."""
        y = self._shifter.process(x)
        y = self._bandpass(y)
        y = self._ring_modulate(y)

        # Nuclear overdrive: hard-ish saturation plus even-harmonic asymmetry,
        # which is what makes a cheap megaphone sound "radioactive".
        driven = np.tanh(y * 6.0)
        asymmetry = np.sign(y) * np.tanh(np.abs(y) * 3.0) ** 2
        y = 0.82 * driven + 0.18 * asymmetry

        # Radiation grit: quantise to a handful of levels.
        levels = float(2**_CRUSH_BITS)
        y = np.round(np.clip(y, -1.0, 1.0) * levels) / levels

        # Envelope-gated static, so silence stays silent and speech crackles.
        envelope = np.abs(y)
        kernel = 64
        if len(envelope) >= kernel:
            envelope = np.convolve(
                envelope, np.ones(kernel, dtype=np.float32) / kernel, mode="same"
            ).astype(np.float32)
        noise = self._rng.standard_normal(len(y)).astype(np.float32)
        y = y + noise * (_STATIC * np.clip(envelope * 4.0, 0.0, 1.0))

        # Soft limiter: loud, but never a painful digital clip.
        return np.tanh(y * 1.35)

    # -- public ------------------------------------------------------------
    def process(self, pcm):
        """Apply the effect to int16 PCM; the result has the same shape."""
        if np is None or pcm is None:
            return pcm
        arr = np.asarray(pcm)
        if arr.size == 0:
            return pcm
        channels = 1 if arr.ndim == 1 else int(arr.shape[1])

        frames = arr.reshape(arr.shape[0], -1)
        mono = frames.astype(np.float32) / 32768.0
        if mono.shape[1] > 1:
            # The capture path is mono; downmix defensively for anything else.
            mono = mono.mean(axis=1, keepdims=True)
        shaped = self._chain(np.ascontiguousarray(mono[:, 0]))
        shaped = np.nan_to_num(shaped, nan=0.0, posinf=1.0, neginf=-1.0)
        shaped = np.clip(shaped, -1.0, 1.0)
        out = (shaped * 32767.0).astype(np.int16)
        if channels > 1:
            out = np.repeat(out[:, None], channels, axis=1)
        return out.reshape(arr.shape)


def is_available() -> bool:
    """True when the effect can actually run (NumPy present)."""
    return bool(FX_AVAILABLE)
