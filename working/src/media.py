"""Shared media validation rules.

All upload and dashboard asset paths should use these constants so a new
feature cannot accidentally accept a different set of formats or size limit.
"""

from pathlib import Path


AUDIO_EXTENSIONS = frozenset({
    ".wav",
    ".mp3",
    ".m4a",
    ".aac",
    ".ogg",
    ".flac",
    ".opus",
})
AUDIO_MAX_BYTES = 10 * 1024 * 1024
MP3_MAX_BYTES = AUDIO_MAX_BYTES


def is_supported_audio_filename(filename: str) -> bool:
    return Path(filename or "").suffix.lower() in AUDIO_EXTENSIONS


def is_mp3_filename(filename: str) -> bool:
    return Path(filename or "").suffix.lower() == ".mp3"
