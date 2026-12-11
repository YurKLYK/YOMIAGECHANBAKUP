"""Message-based speech duration estimation (spec section 4.1).

No TTS engine is used. The estimate is: effective_chars / chars_per_second
+ punctuation / newline pauses. Special strings (URL, emoji, mentions,
code blocks) are normalised to roughly what a typical TTS bot would read
or skip, instead of counting their raw length.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

_URL_RE = re.compile(r"https?://[^\s<>]+|www\.[^\s<>]+")
_CUSTOM_EMOJI_RE = re.compile(r"<a?:([A-Za-z0-9_]+):\d+>")
_MENTION_RE = re.compile(r"<@[!&]?\d+>")
_CHANNEL_RE = re.compile(r"<#\d+>")
_CODE_BLOCK_RE = re.compile(r"```.*?```", re.DOTALL)
_INLINE_CODE_RE = re.compile(r"`([^`]*)`")
_MARKDOWN_RE = re.compile(r"[*_~|>#]")
# Broad unicode emoji / pictograph ranges (approximation, no external data).
_EMOJI_RE = re.compile(
    "[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0001F000-\U0001F2FF️]"
)
_REPEAT_RE = re.compile(r"(.)\1{3,}", re.DOTALL)

# Pause weights in seconds, added on top of the character time.
_PAUSES = {
    "。": 0.35, "！": 0.35, "？": 0.35, "!": 0.35, "?": 0.35,
    "、": 0.15, ",": 0.15, "，": 0.15,
    "…": 0.30, "・": 0.05,
    "\n": 0.30,
}

# Effective characters substituted for special strings.
_URL_CHARS = 6        # many bots read a short placeholder or the domain
_MENTION_CHARS = 4    # display name, unknown length -> small constant
_CHANNEL_CHARS = 4
_EMOJI_CHARS = 1
_CODE_BLOCK_MAX_CHARS = 20  # long code is usually skipped or truncated


@dataclass(frozen=True)
class Estimate:
    duration_seconds: float
    effective_chars: float
    pause_seconds: float


def normalise(text: str) -> tuple[str, float]:
    """Return (countable text, extra effective chars from substitutions)."""
    extra = 0.0

    def _code_block(m: re.Match) -> str:
        nonlocal extra
        inner = m.group(0)
        extra += min(len(inner), _CODE_BLOCK_MAX_CHARS)
        return ""

    text = _CODE_BLOCK_RE.sub(_code_block, text)
    text = _INLINE_CODE_RE.sub(lambda m: m.group(1), text)

    def _sub(pattern: re.Pattern, chars: float):
        def repl(_m: re.Match) -> str:
            nonlocal extra
            extra += chars
            return ""
        return repl

    text = _URL_RE.sub(_sub(_URL_RE, _URL_CHARS), text)
    # Custom emoji: bots often read the name; cap it.
    def _custom(m: re.Match) -> str:
        nonlocal extra
        extra += min(len(m.group(1)), 8)
        return ""
    text = _CUSTOM_EMOJI_RE.sub(_custom, text)
    text = _MENTION_RE.sub(_sub(_MENTION_RE, _MENTION_CHARS), text)
    text = _CHANNEL_RE.sub(_sub(_CHANNEL_RE, _CHANNEL_CHARS), text)
    text = _EMOJI_RE.sub(_sub(_EMOJI_RE, _EMOJI_CHARS), text)
    text = _MARKDOWN_RE.sub("", text)
    # Long runs of the same character are rarely read in full:
    # count 3 fully, the rest at a quarter rate, capped.
    def _repeat(m: re.Match) -> str:
        nonlocal extra
        extra += 3 + min((len(m.group(0)) - 3) * 0.25, 7.0)
        return ""
    text = _REPEAT_RE.sub(_repeat, text)
    return text, extra


def estimate_duration(
    text: str,
    chars_per_second: float,
    *,
    min_seconds: float = 0.4,
    max_seconds: float = 180.0,
) -> Estimate:
    """Estimate how long an external TTS bot will speak ``text``."""
    if chars_per_second <= 0:
        raise ValueError("chars_per_second must be positive")
    countable, extra = normalise(text or "")
    pause = sum(_PAUSES.get(ch, 0.0) for ch in countable)
    # Whitespace separates words but is not itself spoken.
    spoken = sum(1 for ch in countable if not ch.isspace())
    effective = spoken + extra
    if effective <= 0 and pause <= 0:
        return Estimate(0.0, 0.0, 0.0)
    duration = effective / chars_per_second + pause
    duration = max(min_seconds, min(max_seconds, duration))
    return Estimate(duration, effective, pause)
