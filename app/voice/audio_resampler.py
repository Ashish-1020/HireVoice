"""Streaming PCM16 mono resampler (numpy, no native deps).

Used when the telephony stream rate (Exotel: 8/16/24 kHz) differs from the
model's rate (OpenAI Realtime PCM: 24 kHz only). With the default
EXOTEL_STREAM_SAMPLE_RATE=24000 no conversion is needed and audio passes
through untouched.

Down-sampling applies a windowed-sinc low-pass filter first (anti-aliasing);
up-sampling uses linear interpolation. Both keep state across chunks so there
are no clicks at chunk boundaries.
"""

from __future__ import annotations

import numpy as np


def _lowpass_kernel(cutoff: float, taps: int = 63) -> np.ndarray:
    """cutoff as a fraction of the input Nyquist (0..1)."""
    n = np.arange(taps) - (taps - 1) / 2
    h = cutoff * np.sinc(cutoff * n) * np.hamming(taps)
    return (h / h.sum()).astype(np.float64)


class StreamingResampler:
    def __init__(self, src_rate: int, dst_rate: int) -> None:
        if src_rate <= 0 or dst_rate <= 0:
            raise ValueError("sample rates must be positive")
        self.src_rate, self.dst_rate = src_rate, dst_rate
        self.ratio = dst_rate / src_rate
        self._pos = 0.0                    # fractional read position into the source stream
        self._tail = np.zeros(0, dtype=np.float64)  # samples carried over between chunks
        self._kernel = _lowpass_kernel(dst_rate / src_rate * 0.9) if dst_rate < src_rate else None
        self._fir_state = np.zeros(0 if self._kernel is None else len(self._kernel) - 1, dtype=np.float64)

    @property
    def passthrough(self) -> bool:
        return self.src_rate == self.dst_rate

    def process(self, pcm: bytes) -> bytes:
        if self.passthrough or not pcm:
            return pcm
        x = np.frombuffer(pcm[: len(pcm) - (len(pcm) % 2)], dtype="<i2").astype(np.float64)
        if self._kernel is not None:  # anti-alias before decimation
            padded = np.concatenate([self._fir_state, x])
            self._fir_state = padded[-(len(self._kernel) - 1):]
            x = np.convolve(padded, self._kernel, mode="valid")
        buf = np.concatenate([self._tail, x])
        if len(buf) < 2:
            self._tail = buf
            return b""
        step = 1.0 / self.ratio
        positions = np.arange(self._pos, len(buf) - 1, step)
        out = np.interp(positions, np.arange(len(buf)), buf)
        next_pos = (positions[-1] + step) if len(positions) else self._pos
        keep_from = int(np.floor(next_pos))
        self._tail = buf[keep_from:]
        self._pos = next_pos - keep_from
        return np.clip(np.round(out), -32768, 32767).astype("<i2").tobytes()

    def reset(self) -> None:
        self._pos = 0.0
        self._tail = np.zeros(0, dtype=np.float64)
        self._fir_state[:] = 0
