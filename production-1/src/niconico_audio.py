"""Download Niconico audio with the extractor's access cookies intact."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlparse

_download_slots = asyncio.Semaphore(2)


def is_niconico_url(url):
    host = (urlparse(url).hostname or "").lower().rstrip(".")
    return host == "nicovideo.jp" or host.endswith(".nicovideo.jp")


def _downloaded_audio_file(directory: Path) -> Path:
    files = [
        path for path in directory.glob("audio.*")
        if path.suffix not in {".part", ".ytdl", ".tmp"} and path.is_file()
    ]
    if len(files) != 1 or not 0 < files[0].stat().st_size <= 256 * 1024 * 1024:
        raise RuntimeError("ニコニコ動画の音声を保存できませんでした（上限256MB）。")
    return files[0]


async def download_audio(url, *, ytdlp_path, ffmpeg_path):
    if not is_niconico_url(url):
        raise ValueError("ニコニコ動画のURLを指定してください。")
    async with _download_slots:
        return await _download_audio(url, ytdlp_path=ytdlp_path, ffmpeg_path=ffmpeg_path)


async def _download_audio(url, *, ytdlp_path, ffmpeg_path):
    directory = TemporaryDirectory(prefix="yomiage-niconico-")
    process = None
    try:
        process = await asyncio.create_subprocess_exec(
            ytdlp_path, "--ignore-config", "--no-playlist", "--no-progress",
            "--no-warnings", "--format", "bestaudio/best", "--max-filesize", "256M",
            "--socket-timeout", "15", "--retries", "2", "--fragment-retries", "2",
            "--abort-on-unavailable-fragments", "--ffmpeg-location", ffmpeg_path,
            "--output", str(Path(directory.name) / "audio.%(ext)s"), "--", url,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )
        await asyncio.wait_for(process.communicate(), timeout=180)
        if process.returncode:
            # Extractor errors may include signed URLs/cookies; do not expose them.
            raise RuntimeError("ニコニコ動画の音声を取得できませんでした。公開状態や視聴制限を確認してください。")
        return await asyncio.to_thread(_downloaded_audio_file, Path(directory.name)), directory
    except BaseException:
        if process is not None and process.returncode is None:
            process.kill()
            await process.communicate()
        directory.cleanup()
        raise
