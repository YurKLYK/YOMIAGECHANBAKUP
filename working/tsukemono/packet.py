"""Lightweight external-bot speech detection helpers (spec section 4.2).

Only the plain-text RTP header is inspected: no decryption, no Opus decode,
no speech recognition, and packet payloads are never stored. DAVE (E2EE)
encrypts the payload, not the RTP header, so SSRC arrival detection is
unaffected by it. See research-speaking.md for evidence and limits.
"""
from __future__ import annotations

import struct


def parse_rtp_ssrc(data: bytes) -> int | None:
    """Extract the SSRC from an RTP packet header, or None if not RTP-like.

    RTP fixed header: byte0 = V(2)|P|X|CC, byte1 = M|PT, bytes 2-3 seq,
    4-7 timestamp, 8-11 SSRC. Discord voice uses version 2.
    RTCP packets (PT 192-223 in byte1 without marker semantics) are rejected
    by requiring a plausible payload type for Opus (Discord uses PT 120,
    but we accept the dynamic range 96-127 to stay version tolerant).
    """
    if not data or len(data) < 12:
        return None
    if (data[0] >> 6) != 2:  # RTP version must be 2
        return None
    payload_type = data[1] & 0x7F
    if not (96 <= payload_type <= 127):
        return None
    return struct.unpack_from(">I", data, 8)[0]


def parse_speaking_payload(payload: dict) -> tuple[int, int] | None:
    """Parse a Voice Gateway OP5 (Speaking) payload -> (user_id, ssrc).

    OP5 primarily maps SSRC to user_id; it is not a reliable speech
    start/stop signal (see research-speaking.md).
    """
    try:
        d = payload.get("d", payload)
        user_id = int(d["user_id"])
        ssrc = int(d["ssrc"])
    except (KeyError, TypeError, ValueError, AttributeError):
        return None
    return user_id, ssrc
