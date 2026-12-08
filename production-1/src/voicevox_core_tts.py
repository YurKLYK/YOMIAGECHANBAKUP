import asyncio
import multiprocessing
import os
from collections import OrderedDict
from pathlib import Path
from .tts_timing import stage


class VoicevoxCoreTTS:
    """Persistent in-process VOICEVOX CORE synthesizer."""

    def __init__(self, config):
        self.config = config
        self._synthesizer = None
        self._init_lock = asyncio.Lock()
        self._model_lock = asyncio.Lock()
        self._synthesis_lock = asyncio.Lock()
        self._loaded_models = OrderedDict()
        self._max_loaded_models = max(1, int(getattr(config, "voicevox_core_max_loaded_models", 2)))
        self._model_by_style = {}
        self._talk_style_ids = set()
        self._default_speaker_id = None

    def upgrade_runtime_state(self):
        """Discover models already loaded by an older instance during !ysync."""
        self._max_loaded_models = max(
            1, int(getattr(self.config, "voicevox_core_max_loaded_models", 2))
        )
        if not hasattr(self, "_loaded_models"):
            self._loaded_models = OrderedDict()
        if self._synthesizer is not None:
            for _path, model_id in self._model_by_style.values():
                if self._synthesizer.is_loaded_voice_model(model_id):
                    self._loaded_models.setdefault(model_id, None)

    @staticmethod
    def _is_talk_style(style):
        """Exclude singing/frame-decoder styles from Discord TTS choices."""
        style_type = str(getattr(style, "type", "") or "").strip().lower()
        return style_type not in {"frame_decode", "sing", "singing"}

    def _base_dir(self):
        return Path(self.config.voicevox_core_dir).resolve()

    def _dict_dir(self, base_dir):
        if self.config.voicevox_core_dict_dir:
            return Path(self.config.voicevox_core_dict_dir)
        return base_dir / "dict" / "open_jtalk_dic_utf_8-1.11"

    def _vvm_paths(self, base_dir):
        if self.config.voicevox_core_vvm_paths:
            return [
                Path(item.strip())
                for item in self.config.voicevox_core_vvm_paths.split(os.pathsep)
                if item.strip()
            ]
        return sorted((base_dir / "models" / "vvms").glob("*.vvm"))

    def _onnxruntime_path(self, base_dir):
        if self.config.voicevox_core_onnxruntime_path:
            return Path(self.config.voicevox_core_onnxruntime_path)
        lib_dir = base_dir / "onnxruntime" / "lib"
        # Linux release packages commonly ship a versioned shared object,
        # e.g. libvoicevox_onnxruntime.so.1.17.3, rather than a bare .so.
        patterns = (
            "*voicevox_onnxruntime*.dll",
            "*voicevox_onnxruntime*.so",
            "*voicevox_onnxruntime*.so.*",
            "*voicevox_onnxruntime*.dylib",
        )
        candidates = sorted(path for pattern in patterns for path in lib_dir.glob(pattern))
        if not candidates:
            raise FileNotFoundError("VOICEVOX COREのONNX Runtimeライブラリが見つかりません。")
        return candidates[0]

    async def normal_speaker_choices(self):
        """Read all talk styles named ノーマル from the installed VVM files."""
        try:
            from voicevox_core.asyncio import VoiceModelFile
        except ImportError as error:
            raise RuntimeError("voicevox_coreが未インストールです。") from error

        choices = []
        seen = set()
        base_dir = self._base_dir()
        for path in self._vvm_paths(base_dir):
            async with await VoiceModelFile.open(str(path)) as model:
                for speaker in model.metas:
                    for style in speaker.styles:
                        if (
                            str(getattr(style, "name", "")).strip() != "ノーマル"
                            or not self._is_talk_style(style)
                        ):
                            continue
                        style_id = int(style.id)
                        if style_id in seen:
                            continue
                        seen.add(style_id)
                        choices.append((style_id, f"{speaker.name} (ノーマル)"))
        return choices

    async def _initialize(self):
        if self._synthesizer is not None:
            return
        async with self._init_lock:
            if self._synthesizer is not None:
                return
            try:
                from voicevox_core.asyncio import (
                    Onnxruntime,
                    OpenJtalk,
                    Synthesizer,
                    VoiceModelFile,
                )
            except ImportError as error:
                raise RuntimeError(
                    "voicevox_coreが未インストールです。docs/voicevox-core.md のセットアップを実行してください。"
                ) from error

            base_dir = self._base_dir()
            dict_dir = self._dict_dir(base_dir)
            vvm_paths = self._vvm_paths(base_dir)
            if not dict_dir.is_dir():
                raise FileNotFoundError(f"Open JTalk辞書が見つかりません: {dict_dir}")
            if not vvm_paths:
                raise FileNotFoundError("VOICEVOX COREのVVM音声モデルが見つかりません。")

            onnxruntime = await Onnxruntime.load_once(
                filename=str(self._onnxruntime_path(base_dir))
            )
            synthesizer = Synthesizer(
                onnxruntime,
                await OpenJtalk.new(str(dict_dir)),
                acceleration_mode="AUTO",
                cpu_num_threads=max(multiprocessing.cpu_count(), 2),
            )
            # Reading model metadata is fast. Loading every VVM here used to
            # make the first utterance wait for all talk/song models. Build an
            # index now and load only the model containing the requested style.
            for path in vvm_paths:
                async with await VoiceModelFile.open(str(path)) as model:
                    for speaker in model.metas:
                        for style in speaker.styles:
                            if not self._is_talk_style(style):
                                continue
                            style_id = int(style.id)
                            self._model_by_style[style_id] = (path, model.id)
                            self._talk_style_ids.add(style_id)
                            if self._default_speaker_id is None:
                                self._default_speaker_id = style_id
            self._synthesizer = synthesizer
            print(f"VOICEVOX CORE ready: {len(vvm_paths)} model(s) indexed")

    async def _ensure_model_loaded(self, speaker_id):
        model_entry = self._model_by_style.get(int(speaker_id))
        if model_entry is None:
            raise ValueError(f"話者ID {speaker_id} を含むVVMモデルが見つかりません。")
        path, model_id = model_entry
        resolved = str(path.resolve())
        # synthesize() holds _synthesis_lock across loading and inference, so
        # eviction cannot unload a model that another utterance is using.
        async with self._model_lock:
            for loaded_id in list(self._loaded_models):
                if not self._synthesizer.is_loaded_voice_model(loaded_id):
                    del self._loaded_models[loaded_id]
            if self._synthesizer.is_loaded_voice_model(model_id):
                self._loaded_models[model_id] = None
                self._loaded_models.move_to_end(model_id)
                while len(self._loaded_models) > self._max_loaded_models:
                    oldest_id = next(iter(self._loaded_models))
                    await asyncio.to_thread(self._synthesizer.unload_voice_model, oldest_id)
                    del self._loaded_models[oldest_id]
                return
            while len(self._loaded_models) >= self._max_loaded_models:
                oldest_id = next(iter(self._loaded_models))
                await asyncio.to_thread(self._synthesizer.unload_voice_model, oldest_id)
                del self._loaded_models[oldest_id]
            from voicevox_core.asyncio import VoiceModelFile
            async with await VoiceModelFile.open(resolved) as model:
                await self._synthesizer.load_voice_model(model)
            self._loaded_models[model_id] = None
            print(f"VOICEVOX CORE model loaded: {path.name}")

    async def synthesize(self, text, speaker_id, speed_scale=1.0, pitch_scale=0.0):
        with stage("core_init_ms"):
            await self._initialize()
        requested_speaker_id = int(speaker_id)
        if requested_speaker_id not in self._talk_style_ids:
            if self._default_speaker_id is None:
                raise ValueError("読み上げ可能な話者が見つかりません。")
            speaker_id = self._default_speaker_id
        with stage("core_wait_ms"):
            await self._synthesis_lock.acquire()
        try:
            with stage("model_load_ms"):
                await self._ensure_model_loaded(speaker_id)
            with stage("text_analysis_ms"):
                query = await self._synthesizer.create_audio_query(text, speaker_id)
            query.speed_scale = speed_scale
            query.pitch_scale = pitch_scale
            with stage("synthesis_ms"):
                return await self._synthesizer.synthesis(query, speaker_id)
        finally:
            self._synthesis_lock.release()
