"""Fast, conservative common pronunciation dictionary for TTS.

The file is intentionally small and reviewed by humans.  External corpora are
not queried while a message is being read; deployments can replace this data
as an explicit, versioned update.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from threading import RLock


_ROOT = Path(__file__).resolve().parent.parent
_DATA_PATHS = (
    _ROOT / "data" / "pronunciation_dictionary.json",
    Path(__file__).resolve().parent / "pronunciation_dictionary.json",
)
_LOCK = RLock()
_CACHE: tuple[int, dict[str, str], re.Pattern[str] | None] | None = None


def _load() -> tuple[dict[str, str], re.Pattern[str] | None]:
    global _CACHE
    data_path = next((path for path in _DATA_PATHS if path.exists()), _DATA_PATHS[0])
    stamp = data_path.stat().st_mtime_ns if data_path.exists() else 0
    with _LOCK:
        if _CACHE is not None and _CACHE[0] == stamp:
            return _CACHE[1], _CACHE[2]
        entries: dict[str, str] = {}
        if data_path.exists():
            raw = json.loads(data_path.read_text(encoding="utf-8"))
            entries = {str(k): str(v) for k, v in raw.get("entries", {}).items() if str(k).strip() and str(v).strip()}
        pattern = None
        if entries:
            alternatives = sorted((re.escape(k) for k in entries), key=len, reverse=True)
            pattern = re.compile(r"(?<![A-Za-z0-9_])(?:" + "|".join(alternatives) + r")(?![A-Za-z0-9_])", re.IGNORECASE)
        _CACHE = (stamp, entries, pattern)
        return entries, pattern


def clear_cache() -> None:
    global _CACHE
    with _LOCK:
        _CACHE = None


def apply_common(text: str) -> str:
    """Apply reviewed common entries once, with longest-match semantics."""
    entries, pattern = _load()
    if not pattern:
        return text

    # Do not rewrite URLs or inline code.  Splitting keeps replacement output
    # out of the matcher, so substitutions cannot chain into another entry.
    protected = re.compile(r"https?://\S+|`[^`\n]*`")
    parts: list[str] = []
    cursor = 0
    for match in protected.finditer(text):
        parts.append(_replace(text[cursor:match.start()], entries, pattern))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(_replace(text[cursor:], entries, pattern))
    return "".join(parts)


def common_entries() -> dict[str, str]:
    """Return a snapshot for composing a higher-priority dictionary pass."""
    return dict(_load()[0])


def _replace(value: str, entries: dict[str, str], pattern: re.Pattern[str]) -> str:
    folded = {key.casefold(): reading for key, reading in entries.items()}
    return pattern.sub(lambda m: folded.get(m.group(0).casefold(), m.group(0)), value)
