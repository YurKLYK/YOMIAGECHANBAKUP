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
        # Human speech state: user_id -> last packet time. Bounded by
        # VC membership; entries expire via hold timeout / leave.
        self._human_last_packet: dict[int, float] = {}
        # Aggregate continuous-conversation onset tracking: when the
        # current run of human speech (any human, gaps < hold) began,
        # and whether it has lasted long enough to engage ducking.
        self._human_speech_since: float | None = None
        self._human_engaged = False
        # Last emitted desired state, for change detection and for the
        # adapter/status display (reason + ramp parameters).
        self._emitted: tuple | None = None
        self.reason: str | None = None  # "bot" / "human" / "both"
        self.current_attack_seconds = settings.attack_seconds
        self.current_release_seconds = settings.release_seconds
        self.current_music_ratio = 1.0
        self.current_ambient_ratio = 1.0

    # -- properties -----------------------------------------------------
    @property
    def active(self) -> bool:
        return self._active

    @property
    def queued(self) -> int:
        return len(self._queue)

    @property
    def human_speaking(self) -> int:
        return len(self._human_last_packet)

    def human_waiting(self, now: float | None = None) -> bool:
        """Humans are speaking but onset delay has not elapsed yet."""
        if not self.settings.human_ducking:
            return False
        now = time.monotonic() if now is None else now
        self._refresh_human(now)
        return self._human_speech_since is not None and not self._human_engaged

    # -- inputs ---------------------------------------------------------
    def handle_message(self, text: str, now: float | None = None) -> bool:
        """Register a message that the external bot will presumably read."""
        if self._closed or not self.settings.bot_ducking:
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
        if self._closed or not self.settings.bot_ducking:
            return
        now = time.monotonic() if now is None else now
        if self._speech_start is None:
            self._speech_start = now
            self._match_job(now)
        self._last_packet = now
        self._update(now)

    def handle_human_packet(self, user_id: int,
                            now: float | None = None) -> None:
        """A voice packet from a human VC member arrived.

        Arrival only: payload is never decrypted/decoded/stored.
        Speaking state = packets within the hold window.
        """
        if self._closed or not self.settings.human_ducking:
            return
        now = time.monotonic() if now is None else now
        # A gap of at least the hold window since the last packet from
        # anyone means the previous conversation ended: restart onset.
        if self._human_last_packet and now - max(
                self._human_last_packet.values()) \
                >= self.settings.human_hold_seconds:
            self._human_speech_since = None
            self._human_engaged = False
        if self._human_speech_since is None:
            self._human_speech_since = now
        self._human_last_packet[int(user_id)] = now
        self._update(now)

    def handle_human_left(self, user_id: int,
                          now: float | None = None) -> None:
        """Human left / muted / deafened: clear speaking state."""
        if int(user_id) in self._human_last_packet:
            del self._human_last_packet[int(user_id)]
            now = time.monotonic() if now is None else now
            if not self._human_last_packet:
                self._human_speech_since = None
                self._human_engaged = False
            self._update(now)

    def handle_external_bot_left(self, now: float | None = None) -> None:
        """Target bot left the VC: release ducking immediately (spec 5)."""
        now = time.monotonic() if now is None else now
        self._queue.clear()
        self._speech_start = None
        self._last_packet = None
        self._matched_job = None
        self._update(now)

    def close(self, now: float | None = None) -> None:
        """VC disconnect / shutdown: release everything (spec 7)."""
        now = time.monotonic() if now is None else now
        self._human_last_packet.clear()
        self._human_speech_since = None
        self._human_engaged = False
        self.handle_external_bot_left(now)
        # _update may keep ducking for humans; close always releases.
        self._queue.clear()
        self._speech_start = None
        self._last_packet = None
        self._emit(False, 1.0, 1.0, now)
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
        if self._human_last_packet:
            candidates.append(
                max(self._human_last_packet.values())
                + self.settings.human_hold_seconds)
            if self._human_speech_since is not None \
                    and not self._human_engaged:
                candidates.append(
                    self._human_speech_since
                    + self.settings.human_onset_delay_seconds)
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
        if self._human_last_packet:
            hold = self.settings.human_hold_seconds
            expired = [u for u, t in self._human_last_packet.items()
                       if now - t >= hold]
            for user_id in expired:
                del self._human_last_packet[user_id]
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

    def _bot_should_duck(self, now: float) -> bool:
        s = self.settings
        if not s.bot_ducking or not s.target_bot_ids:
            return False
        if self._speech_start is not None and self._last_packet is not None:
            if now - self._last_packet < s.silence_threshold_seconds:
                return True
            if self._queue:
                return True
        for job in self._queue:
            if job.est_start - s.attack_seconds <= now \
                    <= job.est_end + s.end_margin_seconds:
                return True
            if job.est_start - s.attack_seconds > now:
                if self._active and job.est_start - now <= s.end_margin_seconds:
                    return True
                break
        return False

    def _refresh_human(self, now: float) -> bool:
        """Update aggregate onset state; return aggregate speaking.

        Continuity is aggregate across humans: one person stopping
        while another speaks (gap shorter than hold) keeps the same
        conversation run. Once engaged, ducking stays until aggregate
        speech stops (hold expiry), then onset must be earned again.
        """
        if not self.settings.human_ducking:
            self._human_speech_since = None
            self._human_engaged = False
            return False
        hold = self.settings.human_hold_seconds
        speaking = any(
            now - t < hold for t in self._human_last_packet.values())
        if not speaking:
            self._human_speech_since = None
            self._human_engaged = False
            return False
        if self._human_speech_since is None:
            # Defensive: packets normally set this in handle_human_packet.
            self._human_speech_since = min(self._human_last_packet.values())
        if now - self._human_speech_since \
                >= self.settings.human_onset_delay_seconds:
            self._human_engaged = True
        return True

    def _human_should_duck(self, now: float) -> bool:
        return self._refresh_human(now) and self._human_engaged

    def _desired(self, now: float):
        """(active, music_ratio, ambient_ratio, attack, release, reason).

        Bot and human ducking combine by taking the lower ratio per
        source -- never multiplying (no double-ducking). Restore
        happens only when every selected target has stopped.
        """
        s = self.settings
        if not s.configured:
            return (False, 1.0, 1.0, s.attack_seconds, s.release_seconds, None)
        # Failsafe: never stay ducked forever without observed speech.
        if (self._active and self._active_since is not None
                and now - self._active_since >= s.max_duck_seconds
                and self._speech_start is None
                and not self._human_should_duck(now)):
            return (False, 1.0, 1.0, s.attack_seconds, s.release_seconds, None)
        bot = self._bot_should_duck(now)
        human = self._human_should_duck(now)
        if not bot and not human:
            return (False, 1.0, 1.0, s.attack_seconds, s.release_seconds, None)
        music = 1.0
        ambient = 1.0
        if bot:
            music = min(music, s.music_duck_ratio)
            ambient = min(ambient, s.ambient_duck_ratio)
        if human:
            if s.human_apply_music:
                music = min(music, s.human_duck_ratio)
            if s.human_apply_ambient:
                ambient = min(ambient, s.human_ambient_duck_ratio)
        # Ramp: faster attack / slower release of the active triggers
        # so re-attack during release stays smooth (the mixer ramps
        # from its current ratio).
        attacks = ([s.attack_seconds] if bot else []) + \
            ([s.human_attack_seconds] if human else [])
        releases = ([s.release_seconds] if bot else []) + \
            ([s.human_release_seconds] if human else [])
        reason = "both" if bot and human else ("bot" if bot else "human")
        return (True, music, ambient, min(attacks), max(releases), reason)

    def _update(self, now: float) -> None:
        active, music, ambient, attack, release, reason = self._desired(now)
        self.reason = reason
        self.current_attack_seconds = attack
        self.current_release_seconds = release
        if active:
            self.current_music_ratio = music
            self.current_ambient_ratio = ambient
        self._emit(active, music, ambient, now)

    def _emit(self, active: bool, music: float, ambient: float,
              now: float) -> None:
        # On release, emit the last duck ratios (not 1.0): the mixer
        # derives its release ramp span from the stored ratio.
        emit_music = music if active else self.current_music_ratio
        emit_ambient = ambient if active else self.current_ambient_ratio
        state = (active, emit_music, emit_ambient,
                 self.current_attack_seconds, self.current_release_seconds)
        if state == self._emitted:
            return
        was_active = self._active
        self._active = active
        if active and not was_active:
            self._active_since = now
        elif not active:
            self._active_since = None
        self._emitted = state
        try:
            self._on_gain_change(emit_music, emit_ambient, active)
        except Exception as exc:  # noqa: BLE001 - recovery path, spec 5
            self.last_callback_error = exc
            if active:
                self._active = False
                self._active_since = None
                self._emitted = None
