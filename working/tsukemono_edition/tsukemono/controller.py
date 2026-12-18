"""Per-guild ducking state machine (spec sections 4.1-4.5, 5, 7).

Combines two signals, either of which alone is sufficient (fallback):
  * message-based estimation with a virtual queue (pre-ducking), and
  * observed speech packets from the external bot (confirmation / learning).

Event-driven: the caller feeds events and calls tick() at next_deadline();
there is no polling loop in here. All times are monotonic seconds supplied
by the caller (injectable clock for tests). One controller per guild, so
multiple VCs are fully independent.
"""
from __future__ import annotations

import time
from collections import deque
from dataclasses import dataclass

from .estimator import estimate_duration
from .settings import DuckingSettings
from .stats import CorrectionStats


@dataclass
class _Job:
    message_time: float
    est_start: float
    est_end: float
    effective_chars: float
    was_head: bool  # queue was empty: start delay is observable


class GuildDuckingController:
    """Decides when music/ambient should be ducked in one guild.

    on_gain_change(music_ratio, ambient_ratio, active) is called only when
    the active state flips; the mixer performs the smooth ramp itself, so
    playback position is preserved and FFmpeg is never restarted.
    """

    def __init__(self, settings: DuckingSettings, on_gain_change,
                 stats: CorrectionStats | None = None):
        self.settings = settings
        self._on_gain_change = on_gain_change
        self.stats = stats or CorrectionStats()
        self._queue: deque[_Job] = deque()
        self._active = False
        self._active_since: float | None = None
        self._closed = False
        self.dropped_messages = 0
        self.last_callback_error: Exception | None = None
        # Observed speech (packet arrival) state
        self._speech_start: float | None = None
        self._last_packet: float | None = None
        self._last_speech_end: float | None = None
        self._matched_job: _Job | None = None
        self._match_ambiguous = False

    # -- properties -----------------------------------------------------
    @property
    def active(self) -> bool:
        return self._active

    @property
    def queued(self) -> int:
        return len(self._queue)

    # -- inputs ---------------------------------------------------------
    def handle_message(self, text: str, now: float | None = None) -> bool:
        """Register a message that the external bot will presumably read."""
        if self._closed or not self.settings.configured:
            return False
        now = time.monotonic() if now is None else now
        cps = (self.stats.effective_cps(self.settings.base_chars_per_second)
               if self.settings.auto_correction
               else self.settings.base_chars_per_second)
        delay = (self.stats.effective_delay(self.settings.start_delay_seconds)
                 if self.settings.auto_correction
                 else self.settings.start_delay_seconds)
        est = estimate_duration(text, cps)
        if est.duration_seconds <= 0:
            return False
        if len(self._queue) >= self.settings.max_queue_size:
            self.dropped_messages += 1
            return False
        self._prune(now)
        was_head = not self._queue and self._speech_start is None
        earliest = now + delay
        if self._queue:
            earliest = max(earliest, self._queue[-1].est_end)
        elif self._last_packet is not None and self._speech_start is not None:
            earliest = max(earliest, self._last_packet)
        job = _Job(now, earliest, earliest + est.duration_seconds,
                   est.effective_chars, was_head)
        self._queue.append(job)
        self._update(now)
        return True

    def handle_packet(self, now: float | None = None) -> None:
        """A voice packet from the target external bot arrived."""
        if self._closed or not self.settings.configured:
            return
        now = time.monotonic() if now is None else now
        if self._speech_start is None:
            self._speech_start = now
            self._match_job(now)
        self._last_packet = now
        self._update(now)

    def handle_external_bot_left(self, now: float | None = None) -> None:
        """Target bot left the VC: release ducking immediately (spec 5)."""
        now = time.monotonic() if now is None else now
        self._queue.clear()
        self._speech_start = None
        self._last_packet = None
        self._matched_job = None
        self._set_active(False, now)

    def close(self, now: float | None = None) -> None:
        """VC disconnect / shutdown: release everything (spec 7)."""
        now = time.monotonic() if now is None else now
        self.handle_external_bot_left(now)
        self._closed = True

    # -- time -----------------------------------------------------------
    def next_deadline(self, now: float | None = None) -> float | None:
        """When tick() should next be called, or None if idle."""
        if self._closed:
            return None
        now = time.monotonic() if now is None else now
        candidates: list[float] = []
        if self._queue:
            head = self._queue[0]
            candidates.append(head.est_start - self.settings.attack_seconds)
            candidates.append(head.est_end + self.settings.end_margin_seconds)
        if self._last_packet is not None:
            candidates.append(
                self._last_packet + self.settings.silence_threshold_seconds)
        if self._active and self._active_since is not None:
            candidates.append(self._active_since + self.settings.max_duck_seconds)
        future = [c for c in candidates if c > now]
        return min(future) if future else (now if candidates else None)

    def tick(self, now: float | None = None) -> None:
        if self._closed:
            return
        now = time.monotonic() if now is None else now
        # Observed speech ended? (silence longer than threshold, spec 4.3)
        if (self._speech_start is not None and self._last_packet is not None
                and now - self._last_packet >= self.settings.silence_threshold_seconds):
            self._finish_utterance(self._last_packet)
        self._prune(now)
        self._update(now)

    # -- internals ------------------------------------------------------
    def _prune(self, now: float) -> None:
        # Jobs whose estimated window fully passed and which were never
        # matched to observed speech simply expire (estimation fallback).
        while self._queue and self._queue[0] is not self._matched_job:
            head = self._queue[0]
            if now > head.est_end + self.settings.end_margin_seconds \
                    and self._speech_start is None:
                self._queue.popleft()
            else:
                break

    def _match_job(self, speech_start: float) -> None:
        """Pair observed speech with a queued job, or mark ambiguous."""
        self._matched_job = None
        self._match_ambiguous = False
        candidates = [
            j for j in self._queue
            if j.message_time - 0.5 <= speech_start <= j.est_end + 2.0
        ]
        if len(candidates) == 1:
            self._matched_job = candidates[0]
        elif len(candidates) > 1:
            # Correspondence unclear: exclude from learning (spec 4.4).
            self._match_ambiguous = True

    def _finish_utterance(self, speech_end: float) -> None:
        start = self._speech_start
        job = self._matched_job
        gap = None
        if self._last_speech_end is not None and start is not None:
            gap = start - self._last_speech_end
        if (self.settings.auto_correction and start is not None
                and job is not None and not self._match_ambiguous):
            self.stats.observe_utterance(
                effective_chars=job.effective_chars,
                estimated_duration=job.est_end - job.est_start,
                observed_duration=speech_end - start,
                observed_delay=(start - job.message_time) if job.was_head else None,
                observed_gap=gap,
            )
        if job is not None:
            try:
                self._queue.remove(job)
            except ValueError:
                pass
            # Shift remaining estimates earlier if speech ended early.
            if self._queue and self._queue[0].est_start > speech_end:
                shift = self._queue[0].est_start - max(
                    speech_end, self._queue[0].message_time
                    + self.settings.start_delay_seconds)
                if shift > 0:
                    for j in self._queue:
                        j.est_start -= shift
                        j.est_end -= shift
        self._last_speech_end = speech_end
        self._speech_start = None
        self._last_packet = None
        self._matched_job = None
        self._match_ambiguous = False

    def _should_duck(self, now: float) -> bool:
        s = self.settings
        if not s.configured:
            return False
        # Failsafe: never stay ducked forever (spec 5).
        if (self._active and self._active_since is not None
                and now - self._active_since >= s.max_duck_seconds
                and self._speech_start is None):
            return False
        # Observed speech: duck while packets are recent. Short silences
        # below the threshold do not release (spec 4.3); tick() finalises
        # the utterance once the threshold passes.
        if self._speech_start is not None and self._last_packet is not None:
            if now - self._last_packet < s.silence_threshold_seconds:
                return True
            if self._queue:
                # More messages queued: speech likely continues.
                return True
        # Estimation window (also the sole signal in fallback mode, 4.5).
        for job in self._queue:
            if job.est_start - s.attack_seconds <= now \
                    <= job.est_end + s.end_margin_seconds:
                return True
            if job.est_start - s.attack_seconds > now:
                # Next job starts soon after previous margin: stay ducked
                # rather than pumping up and down between messages.
                if self._active and job.est_start - now <= s.end_margin_seconds:
                    return True
                break
        return False

    def _update(self, now: float) -> None:
        self._set_active(self._should_duck(now), now)

    def _set_active(self, active: bool, now: float) -> None:
        if active == self._active:
            return
        self._active = active
        self._active_since = now if active else None
        s = self.settings
        try:
            self._on_gain_change(
                s.music_duck_ratio if active else 1.0,
                s.ambient_duck_ratio if active else 1.0,
                active,
            )
        except Exception as exc:  # noqa: BLE001 - recovery path, spec 5
            # A broken mixer callback must not wedge the state machine;
            # force release so volume recovers and record the error.
            self.last_callback_error = exc
            if active:
                self._active = False
                self._active_since = None
