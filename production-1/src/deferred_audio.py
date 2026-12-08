"""PCM sources that start FFmpeg only when playback consumes their first frame."""

from threading import Lock

import discord


class DeferredFFmpegAudio(discord.AudioSource):
    def __init__(self, path, *, executable):
        self.path = path
        self.executable = executable
        self._source = None
        self._closed = False
        self._lock = Lock()

    def read(self):
        with self._lock:
            if self._closed:
                return b""
            if self._source is None:
                self._source = discord.FFmpegPCMAudio(self.path, executable=self.executable)
            source = self._source
        return source.read()

    def is_opus(self):
        return False

    def cleanup(self):
        with self._lock:
            self._closed = True
            source, self._source = self._source, None
        if source is not None:
            source.cleanup()
