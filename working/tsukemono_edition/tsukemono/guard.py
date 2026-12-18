"""Proof that the Tsukemono startup path never loads TTS machinery.

Spec sections 1-2: no VOICEVOX CORE / ENGINE, no model loading, no related
subprocesses. Importing this package must not pull any of these in; the
beta launcher asserts this at startup and tests assert it in CI.
"""
from __future__ import annotations

import sys

FORBIDDEN_MODULE_PREFIXES = (
    "voicevox_core",
    "pyopenjtalk",
    "torch",
    "transformers",
    "faster_whisper",
    "gradio_client",
    "fugashi",
    "unidic",
    # Existing bot TTS modules (working/src/*)
    "src.voicevox_core_tts",
    "src.lightweight_tts",
    "src.voice_service",
    "src.bert_pronunciation",
    "src.voice_message_transcriber",
)


def loaded_tts_modules() -> list[str]:
    return sorted(
        name for name in sys.modules
        if any(name == p or name.startswith(p + ".")
               for p in FORBIDDEN_MODULE_PREFIXES)
    )


def assert_no_tts_loaded() -> None:
    loaded = loaded_tts_modules()
    if loaded:
        raise RuntimeError(
            "Tsukemono Edition must not load TTS modules, found: "
            + ", ".join(loaded))
