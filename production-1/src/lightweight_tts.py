"""Lightweight Japanese speech synthesis backed by Open JTalk."""

import asyncio
import importlib.util
import io
import json
from pathlib import Path
import sys
import wave

import numpy as np


class LightweightTTS:
    """Generate compact, non-neural Japanese speech as WAV bytes."""

    name = "OpenJTalk"

    def __init__(self):
        if importlib.util.find_spec("pyopenjtalk") is None:
            raise RuntimeError(
                "pyopenjtalkが未インストールです。requirements.txtを再インストールしてください。"
            )
        self._lock = asyncio.Lock()

    @staticmethod
    def _synthesize_sync(text, speed_scale, pitch_semitones):
        import pyopenjtalk

        labels = pyopenjtalk.extract_fullcontext(text)
        # ラベルが空だと HTS がネイティブ側でクラッシュし、Python では捕捉できない。
        if not labels:
            return b""
        waveform, sample_rate = pyopenjtalk.synthesize(
            labels,
            speed=max(0.5, min(2.0, float(speed_scale))),
            half_tone=max(-24.0, min(24.0, float(pitch_semitones))),
        )
        pcm = np.clip(waveform, -32768, 32767).astype("<i2", copy=False)
        output = io.BytesIO()
        with wave.open(output, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(int(sample_rate))
            wav.writeframes(pcm.tobytes())
        return output.getvalue()

    async def synthesize(self, text, speed_scale=1.0, pitch_semitones=0):
        # ネイティブ側の失敗で Discord Bot や音楽処理を停止させない。
        async with self._lock:
            process = await asyncio.create_subprocess_exec(
                sys.executable, str(await asyncio.to_thread(Path(__file__).resolve)),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            try:
                audio, _stderr = await asyncio.wait_for(
                    process.communicate(json.dumps(
                        [text, speed_scale, pitch_semitones]
                    ).encode("utf-8")),
                    timeout=30,
                )
            except (asyncio.CancelledError, TimeoutError):
                if process.returncode is None:
                    try:
                        process.kill()
                    except ProcessLookupError:
                        pass
                await process.communicate()
                raise
            if process.returncode:
                raise RuntimeError(
                    f"Open JTalk worker failed (exit={process.returncode})"
                )
            return audio


if __name__ == "__main__":
    from contextlib import redirect_stdout

    request = json.loads(sys.stdin.buffer.read())
        # 辞書初期化時の進捗表示が WAV に混ざらないよう、標準出力を分離する。
    with redirect_stdout(sys.stderr):
        audio = LightweightTTS._synthesize_sync(*request)
    sys.stdout.buffer.write(audio)
