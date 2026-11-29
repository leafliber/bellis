"""Int16 LE loudness windows and Stage playback timing for VTube Studio."""

import math
import sys
from array import array
from collections.abc import Callable
from dataclasses import dataclass

from .stage import StageEvent

MAX_SPEAKING = 4


class LoudnessEnvelope:
    def __init__(self, sample_rate: int, window_ms: int = 20):
        if any(type(n) is not int or n <= 0 for n in (sample_rate, window_ms)):
            raise ValueError("expected positive integer sample rate and window duration")
        self.sample_rate = sample_rate
        self._width = max(1, sample_rate * window_ms // 1000)
        self._windows = array("d")
        self._count = self._squares = 0

    def append(self, pcm: bytes) -> None:
        samples = array("h")
        samples.frombytes(pcm)  # Rejects unaligned chunks before changing the envelope.
        if sys.byteorder != "little":
            samples.byteswap()
        offset = 0
        while offset < len(samples):
            take = min(self._width - self._count, len(samples) - offset)
            self._squares += sum(s * s for s in samples[offset : offset + take])
            self._count += take
            offset += take
            if self._count == self._width:
                self._windows.append(math.sqrt(self._squares / self._width) / 32768)
                self._count = self._squares = 0

    def rms_at(self, sample_index: int) -> float:
        window, offset = divmod(sample_index, self._width)
        if 0 <= window < len(self._windows):
            return self._windows[window]
        if window == len(self._windows) and offset < self._count:
            return math.sqrt(self._squares / self._count) / 32768
        return 0.0


def check_mouth_timing(floor: float, ceiling: float, extrapolate_ms: int) -> None:
    if any(type(n) not in (int, float) for n in (floor, ceiling)) or not 0 <= floor < ceiling <= 1:
        raise ValueError("expected 0 <= rms_floor < rms_ceiling <= 1")
    if type(extrapolate_ms) is not int or extrapolate_ms < 0:
        raise ValueError("expected nonnegative extrapolation limit")


@dataclass
class _Speaking:
    started_at: float
    at: float
    played: int
    envelope: LoudnessEnvelope | None
    stalled: bool = False
    ended_at: float | None = None


class MouthTracker:
    def __init__(
        self,
        envelope_lookup: Callable[[str], LoudnessEnvelope | None],
        *,
        rms_floor: float = 0.01,
        rms_ceiling: float = 0.2,
        extrapolate_max_ms: int = 200,
    ):
        check_mouth_timing(rms_floor, rms_ceiling, extrapolate_max_ms)
        self._lookup = envelope_lookup
        self._floor, self._span = rms_floor, rms_ceiling - rms_floor
        self._max_ms = extrapolate_max_ms
        self._speaking: dict[str, _Speaking] = {}

    def force_close(self) -> None:
        self._speaking.clear()

    def on_event(self, event: StageEvent, now_ms: float) -> bool:
        sid = event.sentence_id
        if event.kind == "muted":
            self.force_close()
        elif sid:
            if event.kind == "started":
                self._speaking.pop(sid, None)
                self._speaking[sid] = _Speaking(now_ms, now_ms, event.played, self._lookup(sid))
                if len(self._speaking) > MAX_SPEAKING:
                    del self._speaking[next(iter(self._speaking))]
            elif event.kind == "truncated":
                self._speaking.pop(sid, None)
            elif s := self._speaking.get(sid):
                if event.kind == "ended":
                    s.ended_at = now_ms
                elif event.kind in ("cursor", "underrun"):
                    s.stalled = event.kind == "underrun" or (s.stalled and event.played <= s.played)
                    if event.played >= s.played:
                        s.played, s.at = event.played, now_ms
        return event.kind in ("muted", "truncated", "underrun")

    def value(self, now_ms: float, *, lag_ms: float = 0.0) -> float:
        t = now_ms - max(0.0, lag_ms)
        for sid, sentence in tuple(self._speaking.items()):
            if sentence.ended_at is not None and sentence.ended_at <= t:
                del self._speaking[sid]
        for sid, s in reversed(self._speaking.items()):
            if s.started_at > t:
                continue
            if s.stalled:
                return 0.0
            s.envelope = s.envelope or self._lookup(sid)
            if s.envelope is None:
                return 0.0
            elapsed = min(t - s.at, self._max_ms)
            sample = max(0, int(s.played + elapsed * s.envelope.sample_rate / 1000))
            return min(1.0, max(0.0, (s.envelope.rms_at(sample) - self._floor) / self._span))
        return 0.0
