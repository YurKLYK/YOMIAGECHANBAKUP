"""Tsukemono Edition beta: discord.py wiring for external-bot ducking.

実Discord未検証 (not verified against real Discord yet).
---------------------------------------------------------
This module was written against the discord.py 2.7.1 API surface and the
research notes in ``research-speaking.md`` / ``research-repo.md``, but it
has **not** been run against a real Discord guild, a real external TTS
bot, or the beta VM. Everything below that touches a live voice
connection must be re-checked there before it is trusted.

Internal-API dependence (the fragile part)
------------------------------------------
discord.py has no public API for other members' speaking state, so
packet-arrival detection hooks two non-public surfaces, defensively:

* ``voice_client._connection.add_socket_listener(callback)`` -- raw UDP
  packets from the voice socket reader thread. We only read the RTP
  header SSRC (``tsukemono.packet.parse_rtp_ssrc``); payloads are never
  decrypted, decoded, or stored. DAVE/E2EE encrypts the payload, not
  the RTP header, so arrival detection is unaffected by it.
* the voice websocket hook (``_connection.hook`` for future reconnects
  and ``voice_client.ws._hook`` for the current connection) -- used to
  learn ``user_id -> ssrc`` from OP5 Speaking payloads. OP5 is a
  speaking-*mode* / SSRC-mapping notice, **not** a reliable
  start/stop event, and this module never treats it as one.

Either hook may change or vanish in a future discord.py release
(pin 2.7.1). ``attach_voice_client`` therefore never raises: if the
hooks are missing or registration fails it logs a warning and the
guild falls back to message-based estimation only, which is the
designed degradation path (see PLAN.md section 2).

Other preconditions / notes
---------------------------
* The bot must join voice with ``self_deaf=False`` or Discord will not
  send it other members' voice packets at all.
* Target-bot packets feed bot ducking; human packets feed human
  ducking only when the guild mode selects it (default off).
  Either way only RTP header SSRC + arrival time are used: payloads
  are never decrypted, decoded, recorded, or stored, and no speech
  recognition happens. Human *text* messages feed duration
  estimation for the external TTS bot. Bot-authored messages
  (including this bot's own) never feed estimation. This bot's own
  packets never trigger ducking.
* ``discord`` is imported lazily inside the UI factory functions, so
  importing this module succeeds without discord.py installed. The
  core ``tsukemono`` package (settings/controller/packet) is likewise
  imported lazily / injectable, so unit tests can substitute fakes.
* No database writes happen here: persistence is a caller-supplied
  callback. No billing/Stripe/plan code is touched.
"""

from __future__ import annotations

import asyncio
import inspect
import logging
import os
import time
import re
from dataclasses import dataclass, field, replace
from typing import Any, Callable

logger = logging.getLogger(__name__)

__all__ = [
    "TsukemonoDuckingManager",
    "make_ducking_settings_view",
    "ducking_settings_embed",
    "parse_id_list",
    "is_admin_interaction",
]


# ---------------------------------------------------------------------------
# Small pure helpers (no discord needed)
# ---------------------------------------------------------------------------

_ID_RE = re.compile(r"\d{5,25}")


def parse_id_list(text: str) -> tuple[int, ...]:
    """Parse IDs from free text: comma/space/newline separated, or mentions.

    Accepts raw snowflakes as well as ``<@123...>`` / ``<@!123...>`` /
    ``<#123...>`` mention syntax. Duplicates are dropped, order kept.
    Empty text yields ``()``.
    """
    seen: list[int] = []
    for match in _ID_RE.findall(text or ""):
        value = int(match)
        if value not in seen:
            seen.append(value)
    return tuple(seen)


def select_target_bot_ids(users) -> tuple[tuple[int, ...], tuple[str, ...]]:
    """Split UserSelect values into (bot IDs, skipped non-bot names).

    Only bots can be ducking targets; humans picked by mistake are
    reported back to the admin instead of being saved silently.
    """
    ids: list[int] = []
    skipped: list[str] = []
    for user in users or ():
        if getattr(user, "bot", False):
            if int(user.id) not in ids:
                ids.append(int(user.id))
        else:
            skipped.append(str(getattr(user, "display_name", None)
                               or getattr(user, "name", None)
                               or user.id))
    return tuple(ids), tuple(skipped)


def _clamp01(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _settings_snapshot(settings: Any) -> Any:
    """Comparable snapshot of a DuckingSettings, for change detection."""
    to_dict = getattr(settings, "to_dict", None)
    if callable(to_dict):
        try:
            return to_dict()
        except Exception:
            logger.exception("tsukemono: settings.to_dict() failed")
    return settings


def _default_controller_factory(settings: Any, on_gain_change: Callable) -> Any:
    # Lazy import: keeps this module importable without the core package
    # (and lets tests inject a fake factory instead).
    from tsukemono.controller import GuildDuckingController

    return GuildDuckingController(settings, on_gain_change)


def _parse_rtp_ssrc(data: bytes):
    from tsukemono.packet import parse_rtp_ssrc

    return parse_rtp_ssrc(data)


def _parse_speaking_payload(payload: dict):
    from tsukemono.packet import parse_speaking_payload

    return parse_speaking_payload(payload)


def packet_detection_enabled() -> bool:
    """A/B isolation switch: TSUKEMONO_PACKET_DETECTION=0 disables the
    socket listener + voice-ws hook entirely (estimation-only ducking),
    so silent-audio reports can split hook interference from DAVE."""
    return os.environ.get("TSUKEMONO_PACKET_DETECTION", "1").strip().lower() not in (
        "0", "false", "off", "no",
    )


def _dave_state(connection: Any) -> tuple:
    """(protocol, session_ready, can_encrypt, mode) snapshot, defensive."""
    session = getattr(connection, "dave_session", None)
    return (
        getattr(connection, "dave_protocol_version", None),
        getattr(session, "ready", None),
        getattr(connection, "can_encrypt", None),
        getattr(connection, "mode", None),
    )


_DAVE_BINARY_CLASS_LOGGING = False


def install_dave_binary_class_logging() -> bool:
    """Class-level DAVE/MLS binary-frame logging (op/length only).

    Gated by TSUKEMONO_DAVE_DEBUG=1. Instance-level wrapping at
    attach time is too late: the initial MLS key-package send and
    external-sender receive happen during connect, before
    attach_voice_client runs. Patching the discord.py voice
    websocket class once (diagnostic only) captures the full
    sequence. Payloads are never logged or retained; originals are
    called with identical arguments and exceptions propagate.
    """
    global _DAVE_BINARY_CLASS_LOGGING
    if _DAVE_BINARY_CLASS_LOGGING:
        return True
    if os.environ.get("TSUKEMONO_DAVE_DEBUG", "").strip().lower() not in (
        "1", "true", "on", "yes",
    ):
        return False
    try:
        from discord.gateway import DiscordVoiceWebSocket
    except Exception:
        logger.debug("tsukemono: dave binary logging unavailable", exc_info=True)
        return False

    def _guild_of(ws) -> Any:
        try:
            return ws._connection.guild.id
        except Exception:
            return None

    original_received = DiscordVoiceWebSocket.received_binary_message
    if not getattr(original_received, "_tsukemono_wrapped", False):
        async def received_binary_message(self, msg):
            op = msg[2] if isinstance(msg, (bytes, bytearray)) and len(msg) > 2 else None
            transition_id = (
                int.from_bytes(msg[3:5], "big")
                if op in (29, 30) and len(msg) >= 5 else None
            )
            logger.info(
                "tsukemono: dave binary recv guild=%s op=%s len=%s transition_id=%s",
                _guild_of(self), op,
                len(msg) if hasattr(msg, "__len__") else None,
                transition_id,
            )
            try:
                await original_received(self, msg)
            except Exception:
                logger.warning(
                    "tsukemono: dave binary recv handler failed guild=%s op=%s",
                    _guild_of(self), op, exc_info=True,
                )
                raise
            session = getattr(getattr(self, "_connection", None), "dave_session", None)
            logger.info(
                "tsukemono: dave binary recv done guild=%s op=%s dave_state=%s "
                "session_status=%s epoch=%s",
                _guild_of(self), op,
                _dave_state(getattr(self, "_connection", None)),
                getattr(session, "status", None),
                getattr(session, "epoch", None),
            )

        received_binary_message._tsukemono_wrapped = True  # type: ignore[attr-defined]
        DiscordVoiceWebSocket.received_binary_message = received_binary_message  # type: ignore[method-assign]
    original_send = DiscordVoiceWebSocket.send_binary
    if not getattr(original_send, "_tsukemono_wrapped", False):
        async def send_binary(self, opcode, data):
            logger.info(
                "tsukemono: dave binary send guild=%s op=%s len=%s",
                _guild_of(self), opcode,
                len(data) if hasattr(data, "__len__") else None,
            )
            await original_send(self, opcode, data)

        send_binary._tsukemono_wrapped = True  # type: ignore[attr-defined]
        DiscordVoiceWebSocket.send_binary = send_binary  # type: ignore[method-assign]
    original_received_json = DiscordVoiceWebSocket.received_message
    if not getattr(original_received_json, "_tsukemono_wrapped", False):
        async def received_message(self, msg):
            op = msg.get("op") if isinstance(msg, dict) else None
            if isinstance(op, int) and 21 <= op <= 31:
                data = msg.get("d") if isinstance(msg.get("d"), dict) else {}
                logger.info(
                    "tsukemono: dave json recv guild=%s op=%s "
                    "transition_id=%s protocol_version=%s epoch=%s",
                    _guild_of(self), op,
                    data.get("transition_id"),
                    data.get("protocol_version"),
                    data.get("epoch"),
                )
            await original_received_json(self, msg)
            if isinstance(op, int) and 21 <= op <= 31:
                session = getattr(
                    getattr(self, "_connection", None), "dave_session", None
                )
                logger.info(
                    "tsukemono: dave json recv done guild=%s op=%s "
                    "dave_state=%s session_status=%s epoch=%s",
                    _guild_of(self), op,
                    _dave_state(getattr(self, "_connection", None)),
                    getattr(session, "status", None),
                    getattr(session, "epoch", None),
                )

        received_message._tsukemono_wrapped = True  # type: ignore[attr-defined]
        DiscordVoiceWebSocket.received_message = received_message  # type: ignore[method-assign]
    _DAVE_BINARY_CLASS_LOGGING = True
    logger.info("tsukemono: dave binary class logging installed")
    return True


# ---------------------------------------------------------------------------
# Per-guild state
# ---------------------------------------------------------------------------


@dataclass
class _GuildState:
    guild_id: int
    settings: Any = None
    settings_snapshot: Any = None
    controller: Any = None
    # SSRCs learned from OP5, keyed by target bot user_id.
    ssrc_by_user: dict[int, int] = field(default_factory=dict)
    # Human SSRCs learned from OP5 (only populated/used when the
    # guild mode includes human ducking).
    human_ssrc_by_user: dict[int, int] = field(default_factory=dict)
    # user_id -> is_bot, from member scan / voice-state / guild cache.
    member_is_bot: dict[int, bool] = field(default_factory=dict)
    # None = presence unknown (estimation allowed); otherwise the set of
    # target bots currently known to be in a voice channel.
    present_target_ids: set[int] | None = None
    voice_client: Any = None
    connection: Any = None
    socket_listener: Callable | None = None
    packet_detection_ok: bool = False
    # Originals of the hooks we wrapped, for restoration on detach.
    wrapped_connection_hook: Any = None
    original_connection_hook: Any = None
    wrapped_ws: Any = None
    wrapped_ws_hook: Any = None
    original_ws_hook: Any = None
    # DAVE binary-frame diagnostic wrappers (op/length logging only).
    wrapped_binary_ws: Any = None
    original_received_binary: Any = None
    wrapped_received_binary: Any = None
    original_send_binary: Any = None
    wrapped_send_binary: Any = None
    warned_no_mixer_method: bool = False
    last_gain_active: bool | None = None
    # Event-driven controller ticking (see GuildDuckingController.tick).
    tick_task: Any = None
    dave_watch_task: Any = None
    last_dave_state: tuple | None = None
    wake_event: Any = None
    loop: Any = None

    @property
    def target_ssrcs(self) -> set[int]:
        return set(self.ssrc_by_user.values())

    def ssrc_owner(self, ssrc: int):
        """('bot'|'human', user_id) for a learned SSRC, else None."""
        for user_id, value in self.ssrc_by_user.items():
            if value == ssrc:
                return ("bot", user_id)
        for user_id, value in self.human_ssrc_by_user.items():
            if value == ssrc:
                return ("human", user_id)
        return None


# ---------------------------------------------------------------------------
# Manager
# ---------------------------------------------------------------------------


class TsukemonoDuckingManager:
    """Owns one GuildDuckingController per guild and wires Discord events.

    Parameters are injected so ``main.py`` keeps ownership of settings
    storage and mixer lookup:

    * ``get_settings(guild_id) -> DuckingSettings | None``
    * ``get_mixer(guild_id) -> MusicSpeechMixer | iterable | None`` --
      the patched mixer(s) for that guild (music/radio/ambient may
      live on more than one mixer instance), or None when nothing is
      playing there.
    * ``own_user_id`` -- this bot's user id, or a zero-arg callable
      returning it (useful before login completes).
    * ``controller_factory(settings, on_gain_change)`` -- override for
      tests; defaults to ``tsukemono.controller.GuildDuckingController``.
      Inject a factory here to preload persisted EMA stats.
    * ``on_stats(guild_id, stats)`` -- optional persistence hook called
      when a controller closes.

    The controller is event-driven: this manager runs one asyncio task
    per guild that calls ``controller.tick()`` at
    ``controller.next_deadline()`` (no polling). It therefore needs a
    running event loop when messages/voice events arrive, which is
    always true inside discord.py handlers.

    Event handlers are coroutines matching discord.py's signatures so
    they can be called from the existing ``on_message`` /
    ``on_voice_state_update`` handlers in main.py (preferred, avoids
    double registration) or registered via ``register_listeners``.
    """

    def __init__(
        self,
        *,
        get_settings: Callable[[int], Any],
        get_mixer: Callable[[int], Any],
        own_user_id: int | Callable[[], int | None] | None = None,
        controller_factory: Callable | None = None,
        on_stats: Callable[[int, Any], None] | None = None,
    ) -> None:
        self._get_settings = get_settings
        self._get_mixer = get_mixer
        self._own_user_id = own_user_id
        self._controller_factory = controller_factory or _default_controller_factory
        # Optional: persist controller.stats (EMA learning) when a
        # controller is closed/rebuilt, e.g. TsukemonoStore.save_stats.
        self._on_stats = on_stats
        self._guilds: dict[int, _GuildState] = {}
        install_dave_binary_class_logging()

    # -- introspection ----------------------------------------------------

    def _own_id(self) -> int | None:
        value = self._own_user_id
        if callable(value):
            try:
                value = value()
            except Exception:
                logger.exception("tsukemono: own_user_id callable failed")
                return None
        return int(value) if value else None

    def controller_for(self, guild_id: int) -> Any:
        state = self._guilds.get(int(guild_id))
        return state.controller if state else None

    def packet_detection_ok(self, guild_id: int) -> bool:
        state = self._guilds.get(int(guild_id))
        return bool(state and state.packet_detection_ok)

    # -- controller lifecycle ---------------------------------------------

    def _state_for(self, guild_id: int) -> _GuildState:
        guild_id = int(guild_id)
        state = self._guilds.get(guild_id)
        if state is None:
            state = _GuildState(guild_id=guild_id)
            self._guilds[guild_id] = state
        return state

    def _load_settings(self, guild_id: int) -> Any:
        try:
            return self._get_settings(int(guild_id))
        except Exception:
            logger.exception("tsukemono: get_settings failed guild=%s", guild_id)
            return None

    @staticmethod
    def _settings_usable(settings: Any) -> bool:
        if settings is None:
            return False
        configured = getattr(settings, "configured", None)
        if configured is not None:
            return bool(configured)
        return bool(
            getattr(settings, "enabled", False)
            and getattr(settings, "target_bot_ids", ())
        )

    def ensure_controller(self, guild_id: int) -> Any:
        """Create/refresh the guild controller from current settings.

        Returns the controller, or None when ducking is disabled or no
        target bot is configured. If settings changed since the
        controller was built it is closed and rebuilt (the core API has
        no in-place update); learned EMA stats therefore reset on a
        settings change unless the core persists them itself.
        """
        state = self._state_for(guild_id)
        settings = self._load_settings(guild_id)
        if not self._settings_usable(settings):
            if state.controller is not None:
                self._close_controller(state)
            state.settings = settings
            state.settings_snapshot = _settings_snapshot(settings)
            return None
        snapshot = _settings_snapshot(settings)
        if state.controller is not None and snapshot == state.settings_snapshot:
            state.settings = settings
            return state.controller
        if state.controller is not None:
            self._close_controller(state)
        state.settings = settings
        state.settings_snapshot = snapshot

        def on_gain_change(music_ratio, ambient_ratio, active, _gid=state.guild_id):
            self._apply_gain(_gid, music_ratio, ambient_ratio, active)

        try:
            state.controller = self._controller_factory(settings, on_gain_change)
        except Exception:
            logger.exception(
                "tsukemono: controller creation failed guild=%s", guild_id
            )
            state.controller = None
        return state.controller

    def refresh_guild(self, guild_id: int) -> None:
        """Call after settings are saved from the settings UI."""
        self.ensure_controller(guild_id)

    # -- controller ticking -------------------------------------------------

    def _ensure_tick_task(self, state: _GuildState) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return  # no loop (sync test harness): caller drives tick()
        state.loop = loop
        if state.wake_event is None:
            state.wake_event = asyncio.Event()
        if state.tick_task is None or state.tick_task.done():
            state.tick_task = loop.create_task(
                self._tick_loop(state), name=f"tsukemono-tick-{state.guild_id}"
            )
        state.wake_event.set()

    def _wake_tick(self, state: _GuildState, *, from_thread: bool = False) -> None:
        event, loop = state.wake_event, state.loop
        if event is None or loop is None:
            return
        if from_thread:
            try:
                loop.call_soon_threadsafe(event.set)
            except RuntimeError:
                pass  # loop closed during shutdown
        else:
            event.set()

    def _stop_tick_task(self, state: _GuildState) -> None:
        task, state.tick_task = state.tick_task, None
        if task is not None and not task.done():
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task is not current:
                task.cancel()

    async def _tick_loop(self, state: _GuildState) -> None:
        try:
            while self._guilds.get(state.guild_id) is state:
                controller = state.controller
                if controller is None:
                    return
                deadline = None
                next_deadline = getattr(controller, "next_deadline", None)
                if callable(next_deadline):
                    try:
                        deadline = next_deadline()
                    except Exception:
                        logger.exception(
                            "tsukemono: next_deadline failed guild=%s",
                            state.guild_id,
                        )
                timeout = (
                    None
                    if deadline is None
                    else max(0.0, float(deadline) - time.monotonic())
                )
                state.wake_event.clear()
                try:
                    await asyncio.wait_for(state.wake_event.wait(), timeout)
                    continue  # woken by a new event: recompute deadline
                except asyncio.TimeoutError:
                    pass
                tick = getattr(controller, "tick", None)
                if callable(tick):
                    try:
                        tick()
                    except Exception:
                        logger.exception(
                            "tsukemono: controller.tick failed guild=%s",
                            state.guild_id,
                        )
                # Guard against a controller whose deadline never
                # advances turning this into a busy loop.
                await asyncio.sleep(0.01)
        except asyncio.CancelledError:
            raise

    def _close_controller(self, state: _GuildState) -> None:
        self._stop_tick_task(state)
        controller, state.controller = state.controller, None
        if controller is not None and self._on_stats is not None:
            stats = getattr(controller, "stats", None)
            if stats is not None:
                try:
                    self._on_stats(state.guild_id, stats)
                except Exception:
                    logger.exception(
                        "tsukemono: on_stats failed guild=%s", state.guild_id
                    )
        if controller is not None:
            try:
                controller.close()
            except Exception:
                logger.exception(
                    "tsukemono: controller.close failed guild=%s", state.guild_id
                )
        self._clear_mixer_ducking(state.guild_id)

    def close_guild(self, guild_id: int) -> None:
        """Full teardown for one guild (own bot left / disconnected)."""
        state = self._guilds.pop(int(guild_id), None)
        if state is None:
            self._clear_mixer_ducking(int(guild_id))
            return
        self._detach_voice_client(state)
        if state.controller is not None:
            self._close_controller(state)
        else:
            self._clear_mixer_ducking(state.guild_id)

    def close_all(self) -> None:
        for guild_id in list(self._guilds):
            self.close_guild(guild_id)

    # -- mixer application --------------------------------------------------

    def _mixers(self, guild_id: int) -> list:
        try:
            result = self._get_mixer(int(guild_id))
        except Exception:
            logger.exception("tsukemono: get_mixer failed guild=%s", guild_id)
            return []
        if result is None:
            return []
        if isinstance(result, (list, tuple, set)):
            return [m for m in result if m is not None]
        return [result]

    def _apply_gain(self, guild_id, music_ratio, ambient_ratio, active) -> None:
        """Controller callback -> patched mixer. Never raises.

        The controller is expected to emit *target* ratios on
        transitions; the mixer's own per-frame ramp (attack/release
        seconds from settings) smooths them. On release we pass the
        settings' duck ratios rather than whatever ratio the callback
        carries, because the mixer derives its release ramp span from
        the stored ratio -- passing 1.0 there would snap back instantly.
        """
        state = self._guilds.get(int(guild_id))
        if state is not None:
            state.last_gain_active = bool(active)
        settings = state.settings if state else self._load_settings(guild_id)
        mixers = self._mixers(guild_id)
        if not mixers:
            logger.debug("tsukemono: no mixer guild=%s (ducking skipped)", guild_id)
            return
        # Controller emits the last duck ratios also on release, so
        # the mixer release ramp span is correct for bot/human alike.
        music = _clamp01(music_ratio)
        ambient = _clamp01(ambient_ratio)
        controller = state.controller if state else None
        attack = float(getattr(controller, "current_attack_seconds", None)
                       or getattr(settings, "attack_seconds", 0.15))
        release = float(getattr(controller, "current_release_seconds", None)
                        or getattr(settings, "release_seconds", 0.8))
        for mixer in mixers:
            set_ducking = getattr(mixer, "set_external_ducking", None)
            if not callable(set_ducking):
                if state is not None and not state.warned_no_mixer_method:
                    state.warned_no_mixer_method = True
                    logger.warning(
                        "tsukemono: mixer guild=%s has no "
                        "set_external_ducking (unpatched audio_mixer?); "
                        "ducking disabled there",
                        guild_id,
                    )
                continue
            try:
                set_ducking(
                    bool(active),
                    music_ratio=music,
                    ambient_ratio=ambient,
                    attack_seconds=attack,
                    release_seconds=release,
                )
            except Exception:
                logger.exception(
                    "tsukemono: set_external_ducking failed guild=%s", guild_id
                )

    def _clear_mixer_ducking(self, guild_id: int) -> None:
        for mixer in self._mixers(guild_id):
            clear = getattr(mixer, "clear_external_ducking", None)
            if callable(clear):
                try:
                    clear()
                except Exception:
                    logger.exception(
                        "tsukemono: clear_external_ducking failed guild=%s",
                        guild_id,
                    )

    # -- message estimation -------------------------------------------------

    async def on_message(self, message: Any) -> bool:
        """Feed a text message to duration estimation. Returns True if used.

        Filters: guild messages only; configured text channels only
        (empty setting = all channels); bot authors excluded (self,
        target bots, and every other bot -- their messages are not what
        gets read aloud, and this also prevents feedback loops); empty
        content excluded. Human voice is never used anywhere.
        """
        guild = getattr(message, "guild", None)
        if guild is None:
            return False
        guild_id = int(guild.id)
        author = getattr(message, "author", None)
        if author is None or getattr(author, "bot", False):
            return False
        if self._own_id() is not None and int(author.id) == self._own_id():
            return False
        # Only ordinary messages / replies are read aloud; join notices,
        # pins, etc. are system messages. discord.MessageType values:
        # default=0, reply=19. Checked by value to avoid importing discord.
        msg_type = getattr(message, "type", None)
        type_value = getattr(msg_type, "value", msg_type)
        if type_value is not None and type_value not in (0, 19):
            return False
        content = getattr(message, "content", "") or ""
        if not content.strip():
            return False
        controller = self.ensure_controller(guild_id)
        if controller is None:
            return False
        state = self._guilds[guild_id]
        if not getattr(state.settings, "bot_ducking", True):
            return False  # human-only / off mode: no estimation
        channel_ids = tuple(getattr(state.settings, "text_channel_ids", ()) or ())
        channel = getattr(message, "channel", None)
        if channel_ids and (channel is None or int(channel.id) not in channel_ids):
            return False
        if state.present_target_ids is not None and not state.present_target_ids:
            # We know no target bot is in voice; nothing will be read.
            return False
        try:
            controller.handle_message(content)
            self._ensure_tick_task(state)
        except Exception:
            logger.exception(
                "tsukemono: controller.handle_message failed guild=%s", guild_id
            )
            return False
        return True

    # -- voice state ----------------------------------------------------------

    async def on_voice_state_update(self, member: Any, before: Any, after: Any) -> None:
        """Track target-bot presence; tear down when this bot disconnects."""
        guild = getattr(member, "guild", None)
        if guild is None:
            return
        guild_id = int(guild.id)
        member_id = int(member.id)
        before_channel = getattr(before, "channel", None)
        after_channel = getattr(after, "channel", None)

        own_id = self._own_id()
        me = getattr(guild, "me", None)
        is_self = (own_id is not None and member_id == own_id) or (
            me is not None and member_id == int(me.id)
        )
        if is_self:
            if after_channel is None and before_channel is not None:
                self.close_guild(guild_id)
            return

        state = self._guilds.get(guild_id)
        settings = state.settings if state and state.settings else self._load_settings(guild_id)
        target_ids = tuple(getattr(settings, "target_bot_ids", ()) or ())
        is_bot = bool(getattr(member, "bot", False))
        state = self._state_for(guild_id)
        state.member_is_bot[member_id] = is_bot
        if member_id not in target_ids:
            # Human (or unrelated bot): clear speaking state on
            # leave / move-away / mute / deafen. Unrelated bots are
            # never tracked as speakers.
            if not is_bot and state.controller is not None:
                bot_channel = getattr(
                    getattr(state.voice_client, "channel", None), "id", None)
                muted = bool(getattr(after, "self_mute", False)
                             or getattr(after, "mute", False)
                             or getattr(after, "self_deaf", False)
                             or getattr(after, "deaf", False))
                left = after_channel is None or (
                    bot_channel is not None
                    and int(after_channel.id) != int(bot_channel))
                if left or muted:
                    state.human_ssrc_by_user.pop(member_id, None)
                    try:
                        state.controller.handle_human_left(member_id)
                        self._wake_tick(state)
                    except Exception:
                        logger.exception(
                            "tsukemono: handle_human_left failed guild=%s",
                            guild_id)
            elif after_channel is None:
                state.human_ssrc_by_user.pop(member_id, None)
            return
        if state.present_target_ids is None:
            state.present_target_ids = set()
        if after_channel is not None:
            state.present_target_ids.add(member_id)
            return
        # Target bot left voice.
        state.present_target_ids.discard(member_id)
        state.ssrc_by_user.pop(member_id, None)
        if not state.present_target_ids and state.controller is not None:
            try:
                state.controller.handle_external_bot_left()
                self._wake_tick(state)
            except Exception:
                logger.exception(
                    "tsukemono: handle_external_bot_left failed guild=%s", guild_id
                )
            # Belt and braces: if the controller did not emit a release
            # callback, do not leave the mixer ducked forever.
            if state.last_gain_active:
                self._clear_mixer_ducking(guild_id)

    # -- packet detection wiring (internal discord.py APIs, defensive) -------

    def attach_voice_client(self, guild_id: int, voice_client: Any) -> bool:
        """Hook OP5 + UDP packet arrival for this guild's voice client.

        Returns True when packet detection was installed. On any
        failure logs a warning and returns False; estimation-only
        ducking keeps working. Call after connecting (and after every
        reconnect / channel move) with ``self_deaf=False``.
        """
        guild_id = int(guild_id)
        state = self._state_for(guild_id)
        if state.voice_client is voice_client and state.packet_detection_ok:
            return True
        self._detach_voice_client(state)
        state.voice_client = voice_client
        self.ensure_controller(guild_id)
        # DAVE binary logging runs in both modes (also under the
        # packet-detection A/B switch): op/length only, payload is
        # never logged or retained, original called unchanged.
        # Skipped when class-level logging already covers it.
        if not _DAVE_BINARY_CLASS_LOGGING:
            self._install_dave_binary_logging(state, voice_client)
        if not packet_detection_enabled():
            state.packet_detection_ok = False
            logger.info(
                "tsukemono: packet detection disabled by "
                "TSUKEMONO_PACKET_DETECTION guild=%s; estimation only "
                "dave_state=%s",
                guild_id,
                _dave_state(getattr(voice_client, "_connection", None)),
            )
            self._start_dave_watch(state, voice_client)
            return False
        self._scan_voice_members(state, voice_client)
        self._warn_if_self_deaf(state, voice_client)
        try:
            connection = getattr(voice_client, "_connection", None)
            add_listener = getattr(connection, "add_socket_listener", None)
            if connection is None or not callable(add_listener):
                raise AttributeError("voice_client._connection.add_socket_listener missing")

            def socket_listener(data: bytes, _gid=guild_id) -> None:
                # Runs on discord.py's socket-reader thread. Keep it
                # tiny: header SSRC check only, no payload retention.
                try:
                    st = self._guilds.get(_gid)
                    if st is None or st.controller is None:
                        return
                    if not st.ssrc_by_user and not st.human_ssrc_by_user:
                        return
                    ssrc = _parse_rtp_ssrc(data)
                    if ssrc is None:
                        return
                    owner = st.ssrc_owner(ssrc)
                    if owner is None:
                        return
                    kind, user_id = owner
                    settings = st.settings
                    if kind == "bot":
                        if not getattr(settings, "bot_ducking", True):
                            return
                    elif not getattr(settings, "human_ducking", False):
                        return  # human detection off: ignore packets
                    was_active = bool(getattr(st.controller, "active", False))
                    if kind == "bot":
                        st.controller.handle_packet()
                    else:
                        st.controller.handle_human_packet(user_id)
                    # While already ducking, the scheduled tick
                    # recomputes from the latest packet, so only wake
                    # the loop on the idle -> speaking edge (avoids
                    # 50 wakeups/sec from this thread). Human hold
                    # expiry is scheduled via next_deadline.
                    if not was_active:
                        self._wake_tick(st, from_thread=True)
                except Exception:
                    logger.debug(
                        "tsukemono: socket listener error guild=%s",
                        _gid,
                        exc_info=True,
                    )

            add_listener(socket_listener)
            state.connection = connection
            state.socket_listener = socket_listener
            self._install_speaking_hook(state, voice_client, connection)
            state.packet_detection_ok = True
            # Diagnostic: encryption/DAVE state at attach time, so a
            # "speaking ring lit but silent" report can be split into
            # transport-encryption vs mixer causes from logs alone.
            state.last_dave_state = _dave_state(connection)
            logger.info(
                "tsukemono: packet detection attached guild=%s "
                "dave_protocol=%s dave_ready=%s can_encrypt=%s mode=%s",
                guild_id,
                *state.last_dave_state,
            )
            self._start_dave_watch(state, voice_client)
            return True
        except Exception:
            state.packet_detection_ok = False
            state.socket_listener = None
            state.connection = None
            logger.warning(
                "tsukemono: packet detection unavailable guild=%s; "
                "falling back to message estimation only",
                guild_id,
                exc_info=True,
            )
            return False

    def detach_voice_client(self, guild_id: int) -> None:
        state = self._guilds.get(int(guild_id))
        if state is not None:
            self._detach_voice_client(state)

    def _detach_voice_client(self, state: _GuildState) -> None:
        if state.dave_watch_task is not None:
            state.dave_watch_task.cancel()
            state.dave_watch_task = None
        if state.connection is not None and state.socket_listener is not None:
            remove = getattr(state.connection, "remove_socket_listener", None)
            if callable(remove):
                try:
                    remove(state.socket_listener)
                except Exception:
                    logger.debug(
                        "tsukemono: remove_socket_listener failed guild=%s",
                        state.guild_id,
                        exc_info=True,
                    )
        # Restore hooks only if ours are still the installed ones.
        try:
            if (
                state.connection is not None
                and getattr(state.connection, "hook", None)
                is state.wrapped_connection_hook
            ):
                state.connection.hook = state.original_connection_hook
        except Exception:
            logger.debug("tsukemono: hook restore failed", exc_info=True)
        try:
            if (
                state.wrapped_ws is not None
                and getattr(state.wrapped_ws, "_hook", None) is state.wrapped_ws_hook
            ):
                state.wrapped_ws._hook = state.original_ws_hook
        except Exception:
            logger.debug("tsukemono: ws hook restore failed", exc_info=True)
        # Restore DAVE binary diagnostic wrappers.
        try:
            ws = state.wrapped_binary_ws
            if ws is not None:
                if getattr(ws, "received_binary_message", None) is state.wrapped_received_binary:
                    ws.received_binary_message = state.original_received_binary
                if getattr(ws, "send_binary", None) is state.wrapped_send_binary:
                    ws.send_binary = state.original_send_binary
        except Exception:
            logger.debug("tsukemono: binary wrapper restore failed", exc_info=True)
        state.voice_client = None
        state.connection = None
        state.socket_listener = None
        state.packet_detection_ok = False
        state.wrapped_connection_hook = None
        state.original_connection_hook = None
        state.wrapped_ws = None
        state.wrapped_ws_hook = None
        state.original_ws_hook = None
        state.wrapped_binary_ws = None
        state.original_received_binary = None
        state.wrapped_received_binary = None
        state.original_send_binary = None
        state.wrapped_send_binary = None
        state.ssrc_by_user.clear()
        state.human_ssrc_by_user.clear()

    def _install_dave_binary_logging(self, state: _GuildState, voice_client) -> None:
        """Log DAVE/MLS binary frames (opcode + length only).

        Binary MLS frames (25 external sender, 27 proposals, 29
        announce commit, 30 welcome; outbound 26 key package, 28
        commit/welcome) bypass the voice-ws JSON hook, so without
        this there is no evidence whether they arrive at all. The
        payload is never logged or retained; originals are called
        with identical arguments and exceptions propagate unchanged
        (after logging), preserving discord.py behavior.
        """
        ws = getattr(voice_client, "ws", None)
        if ws is None:
            return
        guild_id = state.guild_id
        try:
            original_received = getattr(ws, "received_binary_message", None)
            if callable(original_received) and not getattr(
                original_received, "_tsukemono_wrapped", False
            ):
                async def received_binary_message(msg, _orig=original_received):
                    op = msg[2] if isinstance(msg, (bytes, bytearray)) and len(msg) > 2 else None
                    logger.info(
                        "tsukemono: dave binary recv guild=%s op=%s len=%s",
                        guild_id, op, len(msg) if hasattr(msg, "__len__") else None,
                    )
                    try:
                        result = _orig(msg)
                        if inspect.isawaitable(result):
                            await result
                    except Exception:
                        logger.warning(
                            "tsukemono: dave binary recv handler failed "
                            "guild=%s op=%s", guild_id, op, exc_info=True,
                        )
                        raise
                    self._log_dave_state(state, f"binary-op{op}")

                received_binary_message._tsukemono_wrapped = True  # type: ignore[attr-defined]
                ws.received_binary_message = received_binary_message
                state.original_received_binary = original_received
                state.wrapped_received_binary = received_binary_message
                state.wrapped_binary_ws = ws
            original_send = getattr(ws, "send_binary", None)
            if callable(original_send) and not getattr(
                original_send, "_tsukemono_wrapped", False
            ):
                async def send_binary(opcode, data, _orig=original_send):
                    logger.info(
                        "tsukemono: dave binary send guild=%s op=%s len=%s",
                        guild_id, opcode,
                        len(data) if hasattr(data, "__len__") else None,
                    )
                    result = _orig(opcode, data)
                    if inspect.isawaitable(result):
                        await result

                send_binary._tsukemono_wrapped = True  # type: ignore[attr-defined]
                ws.send_binary = send_binary
                state.original_send_binary = original_send
                state.wrapped_send_binary = send_binary
                state.wrapped_binary_ws = ws
        except Exception:
            logger.debug(
                "tsukemono: dave binary logging install failed guild=%s",
                guild_id, exc_info=True,
            )

    def _log_dave_state(self, state: _GuildState, reason: str) -> tuple:
        connection = state.connection
        if connection is None and state.voice_client is not None:
            connection = getattr(state.voice_client, "_connection", None)
        current = _dave_state(connection)
        if current != state.last_dave_state:
            logger.info(
                "tsukemono: dave state guild=%s reason=%s "
                "dave_protocol=%s dave_ready=%s can_encrypt=%s mode=%s",
                state.guild_id,
                reason,
                *current,
            )
            state.last_dave_state = current
        return current

    def _start_dave_watch(self, state: _GuildState, voice_client) -> None:
        """Log DAVE readiness for ~60s after attach.

        dave_ready=False at attach is expected (MLS handshake runs
        after SESSION_DESCRIPTION); what matters is whether
        can_encrypt ever becomes True. Binary MLS frames never pass
        through the voice-ws hook, so poll the session state on a
        short bounded schedule and log transitions only.
        """
        if state.dave_watch_task is not None:
            state.dave_watch_task.cancel()
            state.dave_watch_task = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return

        async def watch() -> None:
            try:
                for delay in (1.0, 2.0, 3.0, 5.0, 10.0, 20.0, 20.0):
                    await asyncio.sleep(delay)
                    if state.voice_client is not voice_client:
                        return
                    current = self._log_dave_state(state, "watch")
                    if current[2]:  # can_encrypt
                        logger.info(
                            "tsukemono: dave ready guild=%s", state.guild_id
                        )
                        return
                logger.warning(
                    "tsukemono: dave still not ready ~60s after attach "
                    "guild=%s dave_state=%s; outgoing opus is NOT "
                    "DAVE-encrypted and receivers may hear silence",
                    state.guild_id,
                    state.last_dave_state,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.debug("tsukemono: dave watch failed", exc_info=True)

        state.dave_watch_task = loop.create_task(watch())

    def _install_speaking_hook(self, state: _GuildState, voice_client, connection) -> None:
        """Wrap the voice-ws hook to learn target SSRCs from OP5.

        Both ``connection.hook`` (used when the websocket is rebuilt on
        reconnect) and the live ``voice_client.ws._hook`` are wrapped;
        each path then calls our hook exactly once per message.
        """
        guild_id = state.guild_id

        def make_hook(original):
            async def hook(ws, msg):
                try:
                    self._handle_voice_gateway_message(guild_id, msg)
                except Exception:
                    logger.debug(
                        "tsukemono: voice gateway hook error guild=%s",
                        guild_id,
                        exc_info=True,
                    )
                if callable(original):
                    result = original(ws, msg)
                    if inspect.isawaitable(result):
                        await result

            hook._tsukemono_wrapped = True  # type: ignore[attr-defined]
            return hook

        original_connection_hook = getattr(connection, "hook", None)
        if not getattr(original_connection_hook, "_tsukemono_wrapped", False):
            wrapped = make_hook(original_connection_hook)
            connection.hook = wrapped
            state.original_connection_hook = original_connection_hook
            state.wrapped_connection_hook = wrapped
        ws = getattr(voice_client, "ws", None)
        if ws is not None and hasattr(ws, "_hook"):
            original_ws_hook = ws._hook
            if not getattr(original_ws_hook, "_tsukemono_wrapped", False):
                wrapped_ws = make_hook(original_ws_hook)
                ws._hook = wrapped_ws
                state.wrapped_ws = ws
                state.original_ws_hook = original_ws_hook
                state.wrapped_ws_hook = wrapped_ws

    def _handle_voice_gateway_message(self, guild_id: int, msg: Any) -> None:
        if not isinstance(msg, dict):
            return
        op = msg.get("op")
        state = self._guilds.get(int(guild_id))
        if state is None:
            return
        if isinstance(op, int) and 21 <= op <= 31:
            # DAVE/MLS JSON ops (prepare/execute transition, epoch).
            # This hook runs after discord.py's own handling, so the
            # logged state is post-op. Binary MLS frames (external
            # sender/proposals/commit/welcome) never reach this hook.
            data = msg.get("d") if isinstance(msg.get("d"), dict) else {}
            logger.info(
                "tsukemono: voice gateway dave op=%s guild=%s "
                "transition_id=%s protocol_version=%s epoch=%s",
                op, guild_id,
                data.get("transition_id"),
                data.get("protocol_version"),
                data.get("epoch"),
            )
            self._log_dave_state(state, f"op{op}")
            return
        if op == 5:  # Speaking: SSRC mapping only, not start/stop.
            parsed = _parse_speaking_payload(msg)
            if parsed is None:
                return
            user_id, ssrc = parsed
            if self._own_id() is not None and user_id == self._own_id():
                return  # own playback never triggers ducking
            target_ids = tuple(
                getattr(state.settings, "target_bot_ids", ()) or ()
            )
            if user_id in target_ids:
                if state.ssrc_by_user.get(user_id) != ssrc:
                    logger.info(
                        "tsukemono: learned target SSRC guild=%s user=%s",
                        guild_id,
                        user_id,
                    )
                state.ssrc_by_user[user_id] = ssrc
                if state.present_target_ids is None:
                    state.present_target_ids = set()
                state.present_target_ids.add(user_id)
                return
            # Human SSRC learning only when the mode selects it;
            # otherwise human packets are not even mapped.
            if not getattr(state.settings, "human_ducking", False):
                return
            is_bot = state.member_is_bot.get(user_id)
            if is_bot is None:
                is_bot = self._lookup_is_bot(state, user_id)
            if is_bot is False:
                state.human_ssrc_by_user[user_id] = ssrc
            # Bots (non-target) and unknown members: ignored.
        elif op == 13:  # Client Disconnect (defensive; unverified live).
            data = msg.get("d") or {}
            try:
                user_id = int(data.get("user_id"))
            except (TypeError, ValueError):
                return
            state.ssrc_by_user.pop(user_id, None)
            state.human_ssrc_by_user.pop(user_id, None)
            if state.controller is not None:
                try:
                    state.controller.handle_human_left(user_id)
                except Exception:
                    logger.debug("tsukemono: op13 human clear failed",
                                 exc_info=True)

    def _scan_voice_members(self, state: _GuildState, voice_client: Any) -> None:
        """Seed target presence from the channel we just joined."""
        try:
            channel = getattr(voice_client, "channel", None)
            members = getattr(channel, "members", None) if channel else None
            if members is None:
                return
            target_ids = set(
                getattr(state.settings, "target_bot_ids", ()) or ()
            )
            state.present_target_ids = {
                int(m.id) for m in members if int(m.id) in target_ids
            }
            for m in members:
                state.member_is_bot[int(m.id)] = bool(getattr(m, "bot", False))
        except Exception:
            logger.debug("tsukemono: voice member scan failed", exc_info=True)

    def _lookup_is_bot(self, state: _GuildState, user_id: int):
        """Resolve member bot flag from channel/guild cache, or None."""
        try:
            vc = state.voice_client
            channel = getattr(vc, "channel", None)
            for m in getattr(channel, "members", None) or ():
                if int(m.id) == int(user_id):
                    state.member_is_bot[int(user_id)] = bool(
                        getattr(m, "bot", False))
                    return state.member_is_bot[int(user_id)]
            guild = getattr(vc, "guild", None)
            get_member = getattr(guild, "get_member", None)
            member = get_member(int(user_id)) if callable(get_member) else None
            if member is not None:
                state.member_is_bot[int(user_id)] = bool(
                    getattr(member, "bot", False))
                return state.member_is_bot[int(user_id)]
        except Exception:
            logger.debug("tsukemono: member lookup failed", exc_info=True)
        return None

    def _warn_if_self_deaf(self, state: _GuildState, voice_client: Any) -> None:
        try:
            guild = getattr(voice_client, "guild", None)
            me = getattr(guild, "me", None) if guild else None
            voice = getattr(me, "voice", None) if me else None
            if voice is not None and getattr(voice, "self_deaf", False):
                logger.warning(
                    "tsukemono: guild=%s joined self_deaf=True; Discord "
                    "will not send other members' packets, so packet "
                    "detection cannot work (estimation only). Join with "
                    "self_deaf=False.",
                    state.guild_id,
                )
        except Exception:
            logger.debug("tsukemono: self_deaf check failed", exc_info=True)

    # -- optional listener registration ---------------------------------------

    def register_listeners(self, bot: Any) -> None:
        """Register on a commands.Bot via add_listener.

        Prefer calling ``on_message`` / ``on_voice_state_update`` from
        main.py's existing handlers instead; registering both ways
        would double-feed estimation.
        """
        bot.add_listener(self.on_message, "on_message")
        bot.add_listener(self.on_voice_state_update, "on_voice_state_update")


# ---------------------------------------------------------------------------
# Settings UI (discord.ui View/Modal; discord imported lazily)
#
# Shape follows the existing aggregated /setting panel: one View with
# buttons, each opening a small Modal. Persistence is injected via
# save_settings(guild_id, settings) (sync or async); this module never
# writes to a database. All interactions require administrator.
# ---------------------------------------------------------------------------


def is_admin_interaction(interaction: Any) -> bool:
    user = getattr(interaction, "user", None)
    perms = getattr(user, "guild_permissions", None)
    return bool(perms is not None and getattr(perms, "administrator", False))


def ducking_settings_embed(settings: Any):
    """Summary embed for the settings view (requires discord.py)."""
    import discord

    def ids(values) -> str:
        values = tuple(values or ())
        return ", ".join(str(v) for v in values) if values else "（未設定）"

    mode = getattr(settings, "mode", "bot")
    mode_label = {
        "off": "OFF", "bot": "Botのみ",
        "human": "人間のみ", "both": "両方",
    }.get(mode, mode)
    embed = discord.Embed(
        title="読み上げちゃん おひたしEdition β — 自動音量調整（ダッキング）設定",
        description=(
            "読み上げBotや人間の発話中に音楽・環境音・ラジオを"
            "自動で下げる設定です。"
        ),
    )
    embed.add_field(name="有効", value="ON" if settings.enabled else "OFF")
    embed.add_field(name="ダッキング対象", value=mode_label)
    if mode in ("human", "both"):
        embed.add_field(
            name="人間の発話検知について",
            value=(
                "発話しているかどうか（音声パケットの到着）のみを"
                "利用します。録音・文字起こし・音声の保存は行いません。"
            ),
            inline=False,
        )
    embed.add_field(
        name="対象Bot",
        value=", ".join(f"<@{v}>" for v in settings.target_bot_ids)
        if settings.target_bot_ids else "（未設定）")
    embed.add_field(
        name="対象チャンネル",
        value=", ".join(f"<#{v}>" for v in settings.text_channel_ids)
        if settings.text_channel_ids else "全チャンネル",
    )
    embed.add_field(
        name="推定速度 / 開始遅延",
        value=f"{settings.base_chars_per_second:g} 文字/秒 / {settings.start_delay_seconds:g} 秒",
    )
    embed.add_field(
        name="ダッキング量（音楽 / 環境音）",
        value=(
            f"{settings.music_duck_ratio * 100:g}% / "
            f"{settings.ambient_duck_ratio * 100:g}%"
        ),
    )
    embed.add_field(
        name="attack / release",
        value=f"{settings.attack_seconds:g} 秒 / {settings.release_seconds:g} 秒",
    )
    embed.add_field(
        name="無音判定 / 余裕時間",
        value=(
            f"{settings.silence_threshold_seconds:g} 秒 / "
            f"{settings.end_margin_seconds:g} 秒"
        ),
    )
    embed.add_field(
        name="自動補正", value="ON" if settings.auto_correction else "OFF"
    )
    embed.add_field(
        name="人間発話時（音楽 / 環境音）",
        value=(
            f"{getattr(settings, 'human_duck_ratio', 0.3) * 100:g}% / "
            f"{getattr(settings, 'human_ambient_duck_ratio', 0.3) * 100:g}%"
        ),
    )
    embed.add_field(
        name="人間 onset / attack / hold / release",
        value=(
            f"{getattr(settings, 'human_onset_delay_seconds', 3.0):g} 秒続いたら / "
            f"{getattr(settings, 'human_attack_seconds', 0.1):g} 秒 / "
            f"{getattr(settings, 'human_hold_seconds', 0.6):g} 秒 / "
            f"{getattr(settings, 'human_release_seconds', 0.8):g} 秒"
        ),
    )
    apply_music = getattr(settings, "human_apply_music", True)
    apply_ambient = getattr(settings, "human_apply_ambient", True)
    targets = []
    if apply_music:
        targets.append("音楽・ラジオ")
    if apply_ambient:
        targets.append("環境音")
    embed.add_field(
        name="人間発話の適用先",
        value="、".join(targets) if targets else "なし",
    )
    return embed


def make_ducking_settings_view(
    *,
    guild_id: int,
    settings: Any,
    save_settings: Callable[[int, Any], Any],
    on_settings_changed: Callable[[int, Any], Any] | None = None,
    timeout: float = 300.0,
    on_rebuild: Callable[[Any, Any], Any] | None = None,
    nav_items: Any = (),
):
    """Build the /setting sub-view for Tsukemono ducking (needs discord.py).

    ``save_settings(guild_id, new_settings)`` persists (sync or async).
    ``on_settings_changed`` typically calls
    ``manager.refresh_guild(guild_id)``. Reset restores numeric
    defaults but keeps target bot / channel IDs so the feature does
    not silently unconfigure itself. ``on_rebuild(interaction,
    new_settings)`` lets the unified settings screen re-render this
    section inside its own chrome; ``nav_items`` are extra buttons
    placed on the toggle row (row 3, at most one fits).
    """
    import discord

    async def _persist(view, interaction, new_settings) -> bool:
        if not is_admin_interaction(interaction):
            await interaction.response.send_message(
                "管理者権限が必要です。", ephemeral=True
            )
            return False
        try:
            result = save_settings(int(guild_id), new_settings)
            if inspect.isawaitable(result):
                await result
            if on_settings_changed is not None:
                result = on_settings_changed(int(guild_id), new_settings)
                if inspect.isawaitable(result):
                    await result
        except Exception:
            logger.exception(
                "tsukemono: saving settings failed guild=%s", guild_id
            )
            await interaction.response.send_message(
                "設定の保存に失敗しました。ログを確認してください。",
                ephemeral=True,
            )
            return False
        view.settings = new_settings
        return True

    def _float_field(label, value, *, max_length=12):
        return discord.ui.TextInput(
            label=label,
            default=f"{value:g}",
            required=True,
            max_length=max_length,
        )

    class _BaseModal(discord.ui.Modal):
        def __init__(self, view, title):
            super().__init__(title=title)
            self._view = view

        async def _apply(self, interaction, **changes):
            new_settings = replace(self._view.settings, **changes)
            if await _persist(self._view, interaction, new_settings):
                await self._view._rebuild(interaction, new_settings)

        async def on_error(self, interaction, error):  # noqa: D102
            logger.exception("tsukemono: settings modal error", exc_info=error)
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "入力を確認してください（数値の形式など）。", ephemeral=True
                )

    class IdsModal(_BaseModal):
        """Fallback ID entry (selects above are the primary path)."""

        def __init__(self, view):
            super().__init__(view, "対象をIDで指定")
            self.bots = discord.ui.TextInput(
                label="対象BotのID（カンマ区切り、メンション可）",
                default=", ".join(
                    str(v) for v in view.settings.target_bot_ids),
                required=False, max_length=500,
                style=discord.TextStyle.paragraph)
            self.channels = discord.ui.TextInput(
                label="読み上げ対象チャンネルID（空欄=全チャンネル）",
                default=", ".join(
                    str(v) for v in view.settings.text_channel_ids),
                required=False, max_length=500,
                style=discord.TextStyle.paragraph)
            self.add_item(self.bots)
            self.add_item(self.channels)

        async def on_submit(self, interaction):
            await self._apply(
                interaction,
                target_bot_ids=parse_id_list(self.bots.value),
                text_channel_ids=parse_id_list(self.channels.value))

    class BotDetailModal(_BaseModal):
        def __init__(self, view):
            super().__init__(view, "Botダッキング詳細")
            s = view.settings
            self.cps = _float_field("推定速度（文字/秒）",
                                    s.base_chars_per_second)
            self.delay = _float_field("開始遅延（秒）",
                                      s.start_delay_seconds)
            self.music = _float_field("音楽を何%まで下げるか",
                                      s.music_duck_ratio * 100)
            self.ambient = _float_field("環境音を何%まで下げるか",
                                        s.ambient_duck_ratio * 100)
            self.attack = _float_field("attack（下げる速さ・秒）",
                                       s.attack_seconds)
            for item in (self.cps, self.delay, self.music,
                         self.ambient, self.attack):
                self.add_item(item)

        async def on_submit(self, interaction):
            await self._apply(
                interaction,
                base_chars_per_second=float(self.cps.value),
                start_delay_seconds=float(self.delay.value),
                music_duck_ratio=float(self.music.value) / 100.0,
                ambient_duck_ratio=float(self.ambient.value) / 100.0,
                attack_seconds=float(self.attack.value))

    class SilenceModal(_BaseModal):
        def __init__(self, view):
            super().__init__(view, "無音判定・余裕・release")
            s = view.settings
            self.silence = _float_field(
                "無音判定（秒）", s.silence_threshold_seconds
            )
            self.margin = _float_field("余裕時間（秒）", s.end_margin_seconds)
            self.release = _float_field("release（戻す速さ・秒）",
                                        s.release_seconds)
            self.add_item(self.silence)
            self.add_item(self.margin)
            self.add_item(self.release)

        async def on_submit(self, interaction):
            await self._apply(
                interaction,
                silence_threshold_seconds=float(self.silence.value),
                end_margin_seconds=float(self.margin.value),
                release_seconds=float(self.release.value),
            )

    class HumanModal(_BaseModal):
        def __init__(self, view):
            super().__init__(view, "人間の発話ダッキング詳細")
            s = view.settings
            self.ratio = _float_field(
                "音楽・ラジオを何%まで下げるか",
                getattr(s, "human_duck_ratio", 0.3) * 100)
            self.ambient = _float_field(
                "環境音を何%まで下げるか",
                getattr(s, "human_ambient_duck_ratio", 0.3) * 100)
            self.onset = _float_field(
                "発話が何秒続いたら下げるか（短い相槌では下げない）",
                getattr(s, "human_onset_delay_seconds", 3.0))
            for item in (self.ratio, self.ambient, self.onset):
                self.add_item(item)

        async def on_submit(self, interaction):
            await self._apply(
                interaction,
                human_duck_ratio=float(self.ratio.value) / 100.0,
                human_ambient_duck_ratio=float(self.ambient.value) / 100.0,
                human_onset_delay_seconds=float(self.onset.value),
            )

    class HumanTimingModal(_BaseModal):
        def __init__(self, view):
            super().__init__(view, "人間の発話ダッキングのタイミング")
            s = view.settings
            self.attack = _float_field(
                "attack（下げる速さ・秒）",
                getattr(s, "human_attack_seconds", 0.1))
            self.hold = _float_field(
                "hold（発話終了後の維持・秒）",
                getattr(s, "human_hold_seconds", 0.6))
            self.release = _float_field(
                "release（戻す速さ・秒）",
                getattr(s, "human_release_seconds", 0.8))
            for item in (self.attack, self.hold, self.release):
                self.add_item(item)

        async def on_submit(self, interaction):
            await self._apply(
                interaction,
                human_attack_seconds=float(self.attack.value),
                human_hold_seconds=float(self.hold.value),
                human_release_seconds=float(self.release.value),
            )

    class DuckingSettingsView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=timeout)
            self.settings = settings
            mode = getattr(settings, "mode", "bot")
            select = discord.ui.Select(
                placeholder="ダッキング対象（OFF / Botのみ / 人間のみ / 両方）",
                options=[
                    discord.SelectOption(
                        label="OFF", value="off", default=mode == "off",
                        description="自動音量調整なし"),
                    discord.SelectOption(
                        label="Botのみ", value="bot", default=mode == "bot",
                        description="指定した読み上げBotの発話に反応"),
                    discord.SelectOption(
                        label="人間のみ", value="human",
                        default=mode == "human",
                        description="人間の発話に反応（発話状態のみ利用）"),
                    discord.SelectOption(
                        label="両方", value="both", default=mode == "both",
                        description="読み上げBotと人間の両方に反応"),
                ],
                row=0,
            )
            select.callback = self._on_mode_select
            self.add_item(select)
            bot_select = discord.ui.UserSelect(
                placeholder="対象の読み上げBotを選ぶ（複数可・空=未設定）",
                min_values=0, max_values=10, row=1,
                default_values=[discord.Object(id=v) for v in
                                settings.target_bot_ids[:10]])
            bot_select.callback = self._on_bot_select
            self.add_item(bot_select)
            channel_select = discord.ui.ChannelSelect(
                placeholder="読み上げ対象チャンネルを選ぶ（複数可・空=全チャンネル）",
                channel_types=[discord.ChannelType.text],
                min_values=0, max_values=10, row=2,
                default_values=[discord.Object(id=v) for v in
                                settings.text_channel_ids[:10]])
            channel_select.callback = self._on_channel_select
            self.add_item(channel_select)
            _apply_music = getattr(settings, "human_apply_music", True)
            _apply_ambient = getattr(settings, "human_apply_ambient", True)
            _apply_label = {
                (True, True): "両方", (True, False): "音楽・ラジオのみ",
                (False, True): "環境音のみ", (False, False): "なし",
            }[(bool(_apply_music), bool(_apply_ambient))]
            self.cycle_human_apply.label = f"人間適用先: {_apply_label}"
            for item in nav_items:
                self.add_item(item)

        async def _rebuild(self, interaction, new_settings):
            if on_rebuild is not None:
                result = on_rebuild(interaction, new_settings)
                if inspect.isawaitable(result):
                    await result
                return
            fresh = make_ducking_settings_view(
                guild_id=guild_id, settings=new_settings,
                save_settings=save_settings,
                on_settings_changed=on_settings_changed, timeout=timeout)
            await interaction.response.edit_message(
                embed=ducking_settings_embed(new_settings), view=fresh)

        async def _on_bot_select(self, interaction):
            # values are resolved from the interaction payload; the
            # select item itself is the last UserSelect in the view.
            select = next(item for item in self.children
                          if isinstance(item, discord.ui.UserSelect))
            ids, skipped = select_target_bot_ids(select.values)
            new_settings = replace(self.settings, target_bot_ids=ids)
            if await _persist(self, interaction, new_settings):
                await self._rebuild(interaction, new_settings)
                if skipped:
                    await interaction.followup.send(
                        "Botではないため対象から外しました: "
                        + "、".join(skipped), ephemeral=True)

        async def _on_channel_select(self, interaction):
            select = next(item for item in self.children
                          if isinstance(item, discord.ui.ChannelSelect))
            ids = tuple(dict.fromkeys(int(c.id) for c in select.values))
            new_settings = replace(self.settings, text_channel_ids=ids)
            if await _persist(self, interaction, new_settings):
                await self._rebuild(interaction, new_settings)

        async def _on_mode_select(self, interaction):
            value = interaction.data["values"][0]
            new_settings = replace(self.settings, mode=value)
            if await _persist(self, interaction, new_settings):
                await self._rebuild(interaction, new_settings)
        async def interaction_check(self, interaction) -> bool:
            if is_admin_interaction(interaction):
                return True
            await interaction.response.send_message(
                "管理者権限が必要です。", ephemeral=True
            )
            return False

        async def _toggle(self, interaction, field_name):
            new_settings = replace(
                self.settings, **{field_name: not getattr(self.settings, field_name)}
            )
            if await _persist(self, interaction, new_settings):
                await self._rebuild(interaction, new_settings)

        @discord.ui.button(label="有効/無効", style=discord.ButtonStyle.primary, row=3)
        async def toggle_enabled(self, interaction, button):
            await self._toggle(interaction, "enabled")

        @discord.ui.button(label="自動補正 ON/OFF", style=discord.ButtonStyle.primary, row=3)
        async def toggle_auto(self, interaction, button):
            await self._toggle(interaction, "auto_correction")

        @discord.ui.button(label="人間適用先", style=discord.ButtonStyle.secondary, row=3)
        async def cycle_human_apply(self, interaction, button):
            # 両方 -> 音楽・ラジオのみ -> 環境音のみ -> なし -> 両方。
            # 統合設定画面のナビゲーション行を確保するため1ボタンに集約。
            music = getattr(self.settings, "human_apply_music", True)
            ambient = getattr(self.settings, "human_apply_ambient", True)
            order = [(True, True), (True, False), (False, True),
                     (False, False)]
            index = order.index((bool(music), bool(ambient)))
            new_music, new_ambient = order[(index + 1) % len(order)]
            new_settings = replace(
                self.settings,
                human_apply_music=new_music,
                human_apply_ambient=new_ambient,
            )
            if await _persist(self, interaction, new_settings):
                await self._rebuild(interaction, new_settings)

        @discord.ui.button(label="Botダッキング詳細", style=discord.ButtonStyle.secondary, row=4)
        async def edit_bot_detail(self, interaction, button):
            await interaction.response.send_modal(BotDetailModal(self))

        @discord.ui.button(label="IDで指定", style=discord.ButtonStyle.secondary, row=3)
        async def edit_ids(self, interaction, button):
            await interaction.response.send_modal(IdsModal(self))

        @discord.ui.button(label="無音判定・余裕・release", style=discord.ButtonStyle.secondary, row=4)
        async def edit_silence(self, interaction, button):
            await interaction.response.send_modal(SilenceModal(self))

        @discord.ui.button(label="人間発話の詳細", style=discord.ButtonStyle.secondary, row=4)
        async def edit_human(self, interaction, button):
            await interaction.response.send_modal(HumanModal(self))

        @discord.ui.button(label="人間発話タイミング", style=discord.ButtonStyle.secondary, row=4)
        async def edit_human_timing(self, interaction, button):
            await interaction.response.send_modal(HumanTimingModal(self))

        @discord.ui.button(label="数値をリセット", style=discord.ButtonStyle.danger, row=4)
        async def reset(self, interaction, button):
            # Defaults for numeric/toggle fields; keep target/channel IDs.
            defaults = type(self.settings)()
            new_settings = replace(
                defaults,
                mode=getattr(self.settings, "mode", "bot"),
                target_bot_ids=self.settings.target_bot_ids,
                text_channel_ids=self.settings.text_channel_ids,
            )
            if await _persist(self, interaction, new_settings):
                await self._rebuild(interaction, new_settings)

    return DuckingSettingsView()
