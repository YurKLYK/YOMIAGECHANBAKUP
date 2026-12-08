from src.i18n import ui, ui_join
import asyncio
import tempfile
from pathlib import Path
from threading import Lock


class VoiceMessageTranscriber:
    """Lazy faster-whisper wrapper for Discord voice-message attachments."""

    def __init__(self, config):
        self.config = config
        self._model = None
        self._model_lock = Lock()
        self._transcribe_lock = asyncio.Lock()

    def _get_model(self):
        if self._model is None:
            with self._model_lock:
                if self._model is None:
                    from faster_whisper import WhisperModel

                    self._model = WhisperModel(
                        self.config.whisper_model,
                        device=self.config.whisper_device,
                        compute_type=self.config.whisper_compute_type,
                    )
        return self._model

    def _transcribe_file(self, path):
        model = self._get_model()
        segments, _ = model.transcribe(
            str(path),
            language=self.config.whisper_language,
            beam_size=5,
            vad_filter=True,
            condition_on_previous_text=False,
        )
        return ui_join(" ", (segment.text.strip() for segment in segments if segment.text.strip())).strip()

    async def transcribe(self, attachment):
        size = int(attachment.size or 0)
        if size <= 0 or size > self.config.voice_message_max_bytes:
            raise ValueError(ui('ui.bfd48ff7dec4'))
        data = await attachment.read()
        if len(data) > self.config.voice_message_max_bytes:
            raise ValueError(ui('ui.bfd48ff7dec4'))
        suffix = Path(attachment.filename or "voice-message.ogg").suffix or ".ogg"
        with tempfile.NamedTemporaryFile(prefix="yomiage-voice-", suffix=suffix, delete=False) as temporary:
            path = Path(temporary.name)
            temporary.write(data)
        try:
            async with self._transcribe_lock:
                return await asyncio.to_thread(self._transcribe_file, path)
        finally:
            await asyncio.to_thread(path.unlink, missing_ok=True)
