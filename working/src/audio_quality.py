"""Shared PCM quality effects for music and radio."""

from array import array
import sys

from src.audio_mixer import PCM_FRAME_BYTES


def radioize_pcm_frame(pcm, *, strong=False):
    """Give 48 kHz stereo PCM a mild, intelligible radio character.

    Stereo samples are averaged into mono while keeping Discord's required
    48 kHz stereo frame layout. Normal mode has a 24 kHz-equivalent character;
    strong mode is 12 kHz-equivalent with mild quantisation. This deliberately
    avoids added noise or hard clipping, which becomes tiring over time.
    """
    samples = array("h")
    samples.frombytes(pcm[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0"))
    if sys.byteorder != "little":
        samples.byteswap()
    # PCM is interleaved L/R. The normal effect averages two consecutive
    # stereo pairs (24 kHz equivalent). The official music station deliberately
    # uses four pairs (12 kHz equivalent) plus mild quantisation for a much more
    # obvious old-radio character without adding tiring artificial noise.
    block_size = 8 if strong else 4
    for offset in range(0, len(samples), block_size):
        block = samples[offset:offset + block_size]
        value = sum(block) // max(1, len(block))
        if strong:
            value = round(value / 64) * 64
        samples[offset:offset + block_size] = array(
            "h", [value] * len(block)
        )
    if sys.byteorder != "little":
        samples.byteswap()
    return samples.tobytes()
