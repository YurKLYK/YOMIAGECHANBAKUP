"""Canonical filesystem locations used by the bot.

Keep paths independent from the process working directory. This matters when
the bot is started by systemd, a container, or a second shard host.
"""

import os
import shutil
import sys
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = PROJECT_ROOT / "data"
RUNTIME_DIR = Path(os.environ.get("YOMIAGE_RUNTIME_DIR") or PROJECT_ROOT)
TEMP_DIR = RUNTIME_DIR / "temp"
WAV_DIR = TEMP_DIR / "wav"
CUSTOM_AUDIO_DIR = PROJECT_ROOT / "temp" / "custom_audio"
HOURLY_CHIME_DIR = PROJECT_ROOT / "temp" / "hourly_chime"
TTS_CACHE_DIR = DATA_DIR / "tts-cache"
DB_PATH = DATA_DIR / "bot.db"
RESTART_VOICE_STATE_PATH = RUNTIME_DIR / "restart_voice_connections.json"


def ensure_runtime_directories() -> None:
    """Create directories that are needed during normal bot operation."""

    for directory in (DATA_DIR, WAV_DIR, CUSTOM_AUDIO_DIR, HOURLY_CHIME_DIR):
        directory.mkdir(parents=True, exist_ok=True)


def find_executable(name: str) -> str | None:
    """Find a tool on PATH or beside the Python executable running the bot.

    Looking beside ``sys.executable`` lets systemd and other launchers use
    console scripts installed in the active virtual environment even when the
    virtual environment's bin directory was not added to PATH.
    """

    found = shutil.which(name) or shutil.which(f"{name}.exe")
    if found:
        return found
    # Do not resolve symlinks here: virtualenv's ``python`` commonly points to
    # the system interpreter while its console scripts remain in ``.venv/bin``.
    python_bin_dir = Path(os.path.abspath(sys.executable)).parent
    for filename in (name, f"{name}.exe"):
        candidate = python_bin_dir / filename
        if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return str(candidate)
    return None
