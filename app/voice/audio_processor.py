"""Audio utilities shared by the telephony bridge: PCM16 framing for Exotel,
playback tracking for barge-in truncation, latency and silence tracking."""

from __future__ import annotations

import base64
import time
from collections import deque
from dataclasses import dataclass, field

BYTES_PER_SAMPLE = 2  # PCM16 mono

# Exotel AgentStream: outbound chunks must be multiples of 320 bytes,
# between 3,200 and 100,000 bytes (developer.exotel.com websocket protocol).
EXOTEL_CHUNK_MULTIPLE = 320
EXOTEL_MIN_CHUNK = 3_200
EXOTEL_MAX_CHUNK = 100_000


def pcm_duration_ms(num_bytes: int, sample_rate: int) -> float:
    return num_bytes / BYTES_PER_SAMPLE / sample_rate * 1000


def b64encode(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def b64decode(data: str) -> bytes:
    return base64.b64decode(data)


def chunk_bytes_for(sample_rate: int, chunk_ms: int = 100) -> int:
    """Bytes for ``chunk_ms`` of audio, rounded to Exotel's 320-byte grid and limits.

    8 kHz: 100 ms = 1,600 bytes -> raised to the 3,200-byte minimum (200 ms).
    16 kHz: 3,200 bytes. 24 kHz: 4,800 bytes.
    """
    raw = int(sample_rate * BYTES_PER_SAMPLE * chunk_ms / 1000)
    size = max(EXOTEL_MIN_CHUNK, (raw // EXOTEL_CHUNK_MULTIPLE) * EXOTEL_CHUNK_MULTIPLE)
    return min(size, EXOTEL_MAX_CHUNK)


class OutboundAudioBuffer:
    """Accumulates agent audio and emits Exotel-compliant chunks.

    Small chunks (~100 ms) keep barge-in snappy: ``clear`` only discards audio
    Exotel has not played yet, so the less we queue the faster we stop.
    """

    def __init__(self, sample_rate: int, chunk_ms: int = 100) -> None:
        self.sample_rate = sample_rate
        self.chunk_size = chunk_bytes_for(sample_rate, chunk_ms)
        self._buf = bytearray()

    def push(self, pcm: bytes) -> list[bytes]:
        self._buf.extend(pcm)
        out = []
        while len(self._buf) >= self.chunk_size:
            out.append(bytes(self._buf[: self.chunk_size]))
            del self._buf[: self.chunk_size]
        return out

    def flush(self) -> list[bytes]:
        """End of a response: pad the tail with silence to a valid chunk size."""
        if not self._buf:
            return []
        size = max(EXOTEL_MIN_CHUNK, -(-len(self._buf) // EXOTEL_CHUNK_MULTIPLE) * EXOTEL_CHUNK_MULTIPLE)
        tail = bytes(self._buf) + b"\x00" * (size - len(self._buf))
        self._buf.clear()
        return [tail]

    def clear(self) -> None:
        self._buf.clear()

    def __len__(self) -> int:
        return len(self._buf)


@dataclass
class _Sent:
    mark: str
    item_id: str | None
    duration_ms: float


class PlaybackTracker:
    """Tracks how much agent audio the candidate actually heard, using Exotel
    ``mark`` acknowledgements. Needed to truncate the model's memory of an
    interrupted reply to what was really played (conversation.item.truncate)."""

    def __init__(self) -> None:
        self._pending: deque[_Sent] = deque()
        self._played_ms: dict[str, float] = {}
        self._seq = 0

    def sent(self, item_id: str | None, duration_ms: float) -> str:
        self._seq += 1
        mark = f"a{self._seq}"
        self._pending.append(_Sent(mark, item_id, duration_ms))
        return mark

    def acked(self, mark: str) -> None:
        while self._pending:
            s = self._pending.popleft()
            if s.item_id:
                self._played_ms[s.item_id] = self._played_ms.get(s.item_id, 0.0) + s.duration_ms
            if s.mark == mark:
                break

    @property
    def is_playing(self) -> bool:
        return bool(self._pending)

    def played_ms(self, item_id: str) -> int:
        return int(self._played_ms.get(item_id, 0.0))

    def clear(self) -> None:
        self._pending.clear()


@dataclass
class LatencyTracker:
    """End-of-candidate-speech -> first agent audio, in milliseconds."""

    samples: list[float] = field(default_factory=list)
    _speech_end: float | None = None

    def candidate_stopped(self, at: float | None = None) -> None:
        self._speech_end = at if at is not None else time.monotonic()

    def candidate_started(self) -> None:
        self._speech_end = None

    def agent_audio_started(self, at: float | None = None) -> float | None:
        if self._speech_end is None:
            return None
        latency = ((at if at is not None else time.monotonic()) - self._speech_end) * 1000
        self._speech_end = None
        self.samples.append(latency)
        return latency
