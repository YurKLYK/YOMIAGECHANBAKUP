"""Reduce stored custom audio for free and LITE accounts."""

import asyncio
import os
import subprocess
import uuid
from pathlib import Path


COMPRESSED_PLANS = frozenset({"free", "light"})


class AudioCompressionError(RuntimeError):
    pass


def should_compress(plan_access, user_id) -> bool:
    return plan_access is not None and plan_access.plan_for(user_id) in COMPRESSED_PLANS


async def compress_if_needed(path, *, plan_access, user_id, ffmpeg_path):
    source = Path(path)
    if not should_compress(plan_access, user_id):
        return source
    if not ffmpeg_path:
        raise AudioCompressionError("音声圧縮に必要なffmpegが見つかりません。")

    output = source.with_name(f"{source.stem}_{uuid.uuid4().hex}.mp3")
    command = [
        ffmpeg_path, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(source), "-map", "0:a:0", "-vn", "-ac", "1", "-ar", "24000",
        "-codec:a", "libmp3lame", "-b:a", "48k", str(output),
    ]
    keep_output = False
    try:
        result = await asyncio.to_thread(
            subprocess.run, command, capture_output=True, timeout=45, check=False
        )
        if result.returncode != 0 or not await asyncio.to_thread(output.is_file):
            raise AudioCompressionError("音声ファイルを圧縮できませんでした。形式を確認してください。")
        compressed_size = (await asyncio.to_thread(output.stat)).st_size
        if compressed_size == 0:
            raise AudioCompressionError("音声ファイルを圧縮できませんでした。形式を確認してください。")
        source_size = (await asyncio.to_thread(source.stat)).st_size
        if compressed_size >= source_size:
            return source
        if source.suffix.lower() == ".mp3":
            await asyncio.to_thread(os.replace, output, source)
            return source
        await asyncio.to_thread(source.unlink)
        keep_output = True
        return output
    except subprocess.TimeoutExpired as error:
        raise AudioCompressionError("音声圧縮が時間内に終わりませんでした。") from error
    except OSError as error:
        raise AudioCompressionError("音声圧縮を開始できませんでした。") from error
    finally:
        if not keep_output:
            await asyncio.to_thread(output.unlink, missing_ok=True)
