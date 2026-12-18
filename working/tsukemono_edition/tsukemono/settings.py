"""Tsukemono Edition: external TTS bot ducking settings (spec section 6).

Pure stdlib, no discord import. One instance per guild.
"""
from __future__ import annotations

from dataclasses import asdict, dataclass, field


def _clamp(value: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, float(value)))


@dataclass
class DuckingSettings:
    """Per-guild settings. Ratios are multipliers of the normal gain."""

    enabled: bool = True
    target_bot_ids: tuple[int, ...] = ()
    text_channel_ids: tuple[int, ...] = ()  # empty = all channels the bot can see
    base_chars_per_second: float = 7.0
    start_delay_seconds: float = 0.8
    music_duck_ratio: float = 0.35
    ambient_duck_ratio: float = 0.32  # matches existing AmbientEngine duck=0.32
    attack_seconds: float = 0.15
    release_seconds: float = 0.8
    silence_threshold_seconds: float = 0.45
    end_margin_seconds: float = 0.6
    auto_correction: bool = True
    # Safety bounds (not user-facing in the panel, still configurable in code)
    max_queue_size: int = 50
    max_duck_seconds: float = 180.0

    def __post_init__(self) -> None:
        self.target_bot_ids = tuple(int(x) for x in self.target_bot_ids)
        self.text_channel_ids = tuple(int(x) for x in self.text_channel_ids)
        self.base_chars_per_second = _clamp(self.base_chars_per_second, 1.0, 30.0)
        self.start_delay_seconds = _clamp(self.start_delay_seconds, 0.0, 10.0)
        self.music_duck_ratio = _clamp(self.music_duck_ratio, 0.0, 1.0)
        self.ambient_duck_ratio = _clamp(self.ambient_duck_ratio, 0.0, 1.0)
        self.attack_seconds = _clamp(self.attack_seconds, 0.01, 5.0)
        self.release_seconds = _clamp(self.release_seconds, 0.01, 10.0)
        self.silence_threshold_seconds = _clamp(self.silence_threshold_seconds, 0.05, 5.0)
        self.end_margin_seconds = _clamp(self.end_margin_seconds, 0.0, 10.0)
        self.max_queue_size = max(1, min(500, int(self.max_queue_size)))
        self.max_duck_seconds = _clamp(self.max_duck_seconds, 5.0, 3600.0)

    @property
    def configured(self) -> bool:
        """Ducking can only run once at least one target bot is chosen."""
        return self.enabled and bool(self.target_bot_ids)

    def to_dict(self) -> dict:
        data = asdict(self)
        data["target_bot_ids"] = list(self.target_bot_ids)
        data["text_channel_ids"] = list(self.text_channel_ids)
        return data

    @classmethod
    def from_dict(cls, data: dict) -> "DuckingSettings":
        known = {f for f in cls.__dataclass_fields__}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in dict(data).items() if k in known})
