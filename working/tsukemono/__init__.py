"""読み上げちゃん Tsukemono Edition (provisional) beta.

Audio-only derivative: no speech synthesis. Coexists with other TTS bots
and ducks music/ambient while they speak. Core package is pure stdlib and
discord-free; see discord_adapter for the discord.py wiring.
"""
from .controller import GuildDuckingController
from .estimator import Estimate, estimate_duration
from .guard import assert_no_tts_loaded, loaded_tts_modules
from .packet import parse_rtp_ssrc, parse_speaking_payload
from .settings import DuckingSettings
from .stats import CorrectionStats

__all__ = [
    "GuildDuckingController",
    "Estimate",
    "estimate_duration",
    "assert_no_tts_loaded",
    "loaded_tts_modules",
    "parse_rtp_ssrc",
    "parse_speaking_payload",
    "DuckingSettings",
    "CorrectionStats",
]

__version__ = "0.1.0-beta"
