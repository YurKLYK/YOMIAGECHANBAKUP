"""Lightweight EMA auto-correction of estimates (spec section 4.4).

Only aggregates are kept (bounded memory). Observations whose correspondence
to a queued message is ambiguous must be excluded by the caller; this class
additionally rejects implausible values so a bad observation cannot poison
the averages.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass


@dataclass
class CorrectionStats:
    """Per (guild, external bot) exponential moving averages."""

    alpha: float = 0.2
    samples: int = 0
    chars_per_second: float | None = None
    start_delay_seconds: float | None = None
    silence_gap_seconds: float | None = None
    duration_error_seconds: float | None = None  # observed - estimated

    def _ema(self, current: float | None, value: float) -> float:
        if current is None:
            return float(value)
        return current + self.alpha * (float(value) - current)

    def observe_utterance(
        self,
        *,
        effective_chars: float,
        estimated_duration: float,
        observed_duration: float,
        observed_delay: float | None = None,
        observed_gap: float | None = None,
    ) -> bool:
        """Record one matched utterance. Returns False if rejected."""
        if observed_duration <= 0.2 or effective_chars <= 0:
            return False
        cps = effective_chars / observed_duration
        if not (1.0 <= cps <= 30.0):
            return False
        # Reject wild mismatches: likely a wrong message/utterance pairing.
        if estimated_duration > 0:
            ratio = observed_duration / estimated_duration
            if ratio < 0.25 or ratio > 4.0:
                return False
        self.chars_per_second = self._ema(self.chars_per_second, cps)
        self.duration_error_seconds = self._ema(
            self.duration_error_seconds, observed_duration - estimated_duration)
        if observed_delay is not None and 0.0 <= observed_delay <= 10.0:
            self.start_delay_seconds = self._ema(
                self.start_delay_seconds, observed_delay)
        if observed_gap is not None and 0.0 <= observed_gap <= 10.0:
            self.silence_gap_seconds = self._ema(
                self.silence_gap_seconds, observed_gap)
        self.samples += 1
        return True

    def effective_cps(self, base: float) -> float:
        return self.chars_per_second if self.chars_per_second else base

    def effective_delay(self, base: float) -> float:
        return self.start_delay_seconds if self.start_delay_seconds is not None else base

    def reset(self) -> None:
        alpha = self.alpha
        self.__init__(alpha=alpha)  # type: ignore[misc]

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict) -> "CorrectionStats":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in dict(data).items() if k in known})
