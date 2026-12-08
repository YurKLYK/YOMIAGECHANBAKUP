"""Optional whole-message BERT pronunciation disambiguation."""

import asyncio
import logging
import threading
import time
from collections import OrderedDict

logger = logging.getLogger(__name__)


def _katakana_to_hiragana(value):
    return "".join(chr(ord(c) - 0x60) if "ァ" <= c <= "ヶ" else c for c in str(value or ""))


class BertPronunciationCorrector:
    """Rank UniDic N-best readings using the complete message as BERT context."""

    def __init__(self, model_name="tohoku-nlp/bert-base-japanese-v3", confidence_threshold=0.72,
                 cache_ttl=86400, cache_limit=2048, nbest=12, max_ambiguities=2):
        self.model_name = model_name
        # この NLI モデルは読み仮名変換専用ではない。
        # 古い環境で緩い閾値が設定されていても、安全側の下限を適用する。
        self.confidence_threshold = max(0.85, min(0.99, float(confidence_threshold)))
        self.cache_ttl = max(60, int(cache_ttl))
        self.cache_limit = max(32, int(cache_limit))
        self.nbest = max(2, min(32, int(nbest)))
        self.max_ambiguities = max(1, min(4, int(max_ambiguities)))
        self._cache = OrderedDict()
        self._load_lock = threading.Lock()
        self._tokenizer = self._model = self._torch = self._tagger = None
        self._unavailable = False
        self._last_load_failure = 0.0
        self._analysis_task = None
        self._analysis_text = None

    def upgrade_runtime_state(self):
        """Initialize new state without replacing a loaded model or running job."""
        if not hasattr(self, "_analysis_task"):
            self._analysis_task = None
            self._analysis_text = None

    @property
    def available(self):
        return not self._unavailable

    def _load(self):
        # Bot 稼働中に !ysync やデプロイで依存関係が更新されることがある。
        # 一度の import 失敗で次のプロセス再起動まで機能を無効にしない。
        if self._unavailable and time.monotonic() - self._last_load_failure >= 60:
            self._unavailable = False
        if self._model is not None or self._unavailable:
            return self._model is not None
        with self._load_lock:
            if self._model is not None or self._unavailable:
                return self._model is not None
            try:
                import fugashi
                import torch
                import unidic_lite
                from transformers import AutoModelForSequenceClassification, AutoTokenizer
                tokenizer = AutoTokenizer.from_pretrained(self.model_name)
                model = AutoModelForSequenceClassification.from_pretrained(
                    self.model_name
                ).eval()
                torch.set_num_threads(max(1, min(4, torch.get_num_threads())))
                tagger = fugashi.Tagger(f"-d {unidic_lite.DICDIR}")
                self._tokenizer, self._torch, self._tagger = tokenizer, torch, tagger
                self._model = model
                logger.info("Whole-message BERT pronunciation model ready: %s", self.model_name)
                return True
            except Exception:
                self._unavailable = True
                self._last_load_failure = time.monotonic()
                logger.exception("BERT pronunciation model could not be loaded")
                return False

    def _cached(self, text):
        item = self._cache.pop(text, None)
        if item is None:
            return None
        if time.monotonic() - item[0] > self.cache_ttl:
            return None
        self._cache[text] = item
        return item[1]

    def _remember(self, text, result):
        self._cache[text] = (time.monotonic(), result)
        self._cache.move_to_end(text)
        while len(self._cache) > self.cache_limit:
            self._cache.popitem(last=False)

    @staticmethod
    def _parse_nbest(raw):
        analyses, current = [], []
        for line in str(raw or "").splitlines():
            if line == "EOS":
                if current:
                    analyses.append(current)
                current = []
                continue
            fields = line.split("\t")
            if len(fields) >= 2:
                # UniDic の2列目は発音形（キョー）、3列目は通常の仮名形（キョウ）。
                # NLI では後者の方が適切に判定される。
                reading = fields[2] if len(fields) >= 3 and fields[2] else fields[1]
                current.append((fields[0], reading))
        if current:
            analyses.append(current)
        return analyses

    def _discover_ambiguities(self, text):
        analyses = self._parse_nbest(self._tagger.nbest(text, self.nbest))
        if not analyses:
            return []
        baseline = analyses[0]
        surfaces = tuple(token[0] for token in baseline)
        readings = [OrderedDict(((token[1], None),)) for token in baseline]
        for analysis in analyses[1:]:
            if tuple(token[0] for token in analysis) != surfaces:
                continue
            for index, (_surface, reading) in enumerate(analysis):
                readings[index][reading] = None
        offset, found = 0, []
        for index, (surface, baseline_reading) in enumerate(baseline):
            position = text.find(surface, offset)
            if position < 0:
                break
            offset = position + len(surface)
            candidates = tuple(dict.fromkeys(
                _katakana_to_hiragana(reading) for reading in readings[index]
                if reading and reading != "*"
            ))
            if len(candidates) > 1 and any("\u4e00" <= c <= "\u9fff" for c in surface):
                found.append((position, surface, _katakana_to_hiragana(baseline_reading), candidates))
        return found[:self.max_ambiguities]

    def _choose_reading(self, text, offset, surface, candidates):
        """Use Japanese NLI BERT to judge reading statements in full context."""
        tokenizer, model, torch = self._tokenizer, self._model, self._torch
        hypotheses = [
            f'この文の「{surface}」は「{reading}」と読みます。'
            for reading in candidates
        ]
        encoded = tokenizer(
            [text] * len(candidates),
            hypotheses,
            padding=True,
            truncation=True,
            max_length=128,
            return_tensors="pt",
        )
        label2id = {str(key).lower(): value for key, value in model.config.label2id.items()}
        entailment_id = label2id.get("entailment")
        if entailment_id is None:
            return None
        with torch.inference_mode():
            probabilities = model(**encoded).logits.softmax(dim=-1)[:, entailment_id].tolist()
        order = sorted(range(len(candidates)), key=probabilities.__getitem__, reverse=True)
        winner, runner_up = order[0], order[1]
        # NLI は読み仮名判定専用に学習されていないため、含意スコアの高さと
        # 次点との差の両方を確認し、弱い根拠で文章を書き換えない。
        if probabilities[winner] < self.confidence_threshold:
            return None
        if probabilities[winner] - probabilities[runner_up] < 0.30:
            return None
        return candidates[winner]

    def analyze_sync(self, text):
        text = str(text or "")
        cached = self._cached(text)
        if cached is not None:
            return cached
        if not text or not self._load():
            return text, []
        result, shift = text, 0
        feedback = []
        for original_offset, surface, baseline, candidates in self._discover_ambiguities(text):
            offset = original_offset + shift
            reading = self._choose_reading(result, offset, surface, candidates)
            selected = reading or baseline
            feedback.append({
                "surface": surface,
                "candidates": list(candidates),
                "selected": selected,
                "context": text[:200],
            })
            if not reading or reading == baseline:
                continue
            result = result[:offset] + reading + result[offset + len(surface):]
            shift += len(reading) - len(surface)
        value = (result, feedback)
        self._remember(text, value)
        return value

    def correct_sync(self, text):
        return self.analyze_sync(text)[0]

    # timeout= を指定する既存の呼び出しとの互換性を維持する。
    async def analyze(self, text, timeout=1.5):  # noqa: ASYNC109
        # Keep the actual worker alive until inference finishes. Cancelling
        # to_thread only cancels its waiter, not the native inference itself.
        task = self._analysis_task
        if task is not None and not task.done() and self._analysis_text != text:
            return text, []
        if task is None or task.done():
            task = asyncio.create_task(asyncio.to_thread(self.analyze_sync, text))
            self._analysis_task, self._analysis_text = task, text

            def finished(completed):
                if not completed.cancelled():
                    completed.exception()
                if self._analysis_task is completed:
                    self._analysis_task = None
                    self._analysis_text = None

            task.add_done_callback(finished)
        try:
            # tokenizer とモデルの初回読み込みは推論より時間がかかる。
            # 初回だけ待ち時間を延ばし、通常の短いタイムアウトで結果を捨てない。
            effective_timeout = max(10.0, float(timeout)) if self._model is None else max(0.1, float(timeout))
            return await asyncio.wait_for(
                asyncio.shield(task),
                timeout=effective_timeout,
            )
        except (asyncio.TimeoutError, Exception):
            logger.warning("BERT pronunciation analysis failed or timed out", exc_info=True)
            return text, []

    async def correct(self, text, timeout=1.5):  # noqa: ASYNC109
        try:
            return (await self.analyze(text, timeout=timeout))[0]
        except (asyncio.TimeoutError, Exception):
            logger.warning("BERT pronunciation correction failed or timed out", exc_info=True)
            return text
