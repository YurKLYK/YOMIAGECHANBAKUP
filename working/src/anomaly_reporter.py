"""Rate-limited diagnostics sent to the bot administrator by DM."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
import re
import time
import traceback
from datetime import datetime, timezone
from typing import Any

import discord

from src.i18n import ui, ui_join, ui_send


logger = logging.getLogger(__name__)


_AUTH_HEADER_PATTERN = re.compile(
    r"(?im)(['\"]?(?:authorization|http_authorization|x-worker-token|x-yomiage-signature)['\"]?[ \t]*[:=][ \t]*)[^\r\n]+"
)
_SECRET_PATTERN = re.compile(
    r"(?i)(token|secret|password|api[_-]?key)(\s*[:=]\s*)([^\s,;]+)"
)
_URL_QUERY_PATTERN = re.compile(r"(https?://[^\s?]+)\?[^\s]+")


def _safe_text(value: Any, limit: int) -> str:
    text = str(value or "")
    text = _AUTH_HEADER_PATTERN.sub(r"\1[REDACTED]", text)
    text = _SECRET_PATTERN.sub(r"\1\2[REDACTED]", text)
    text = _URL_QUERY_PATTERN.sub(r"\1?[REDACTED]", text)
    text = ui_join(
        "",
        (character for character in text if character == "\n" or ord(character) >= 32),
    )
    return text[:limit] or "—"


class AdminAnomalyReporter:
    """Send actionable errors without flooding the administrator's DMs."""

    def __init__(self, client: Any, admin_user_id: int, *, cooldown_seconds: float = 900.0):
        self.client = client
        self.admin_user_id = int(admin_user_id)
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self._next_allowed: dict[str, float] = {}
        self._suppressed: dict[str, int] = {}
        self._watched_tasks: set[int] = set()
        self.supervisor_states: dict[str, dict[str, Any]] = {}
        self._disabled_supervisors: set[str] = set()

    def _fingerprint(self, kind: str, summary: str, error: BaseException | None) -> str:
        location = ""
        if error is not None and error.__traceback__ is not None:
            frame = traceback.extract_tb(error.__traceback__)[-1]
            location = f"{frame.filename}:{frame.name}:{frame.lineno}"
        source = ui_join("|", (kind, type(error).__name__ if error else "", summary, location))
        return hashlib.sha256(source.encode("utf-8", "replace")).hexdigest()[:12]

    def _build_context_lines(
        self, occurred_at, trace_code, guild, channel, suppressed: int
    ) -> list[str]:
        """Collect runtime context for the administrator report."""
        context_lines = [
            ui("ui.d69d1e9ec2cc", v0=occurred_at.isoformat(timespec="seconds")),
            ui("ui.0647bb515569", v0=trace_code),
        ]
        latency = getattr(self.client, "latency", None)
        if isinstance(latency, (int, float)):
            context_lines.append(ui("ui.c95c00154487", v0=round(latency * 1000)))

        guilds = getattr(self.client, "guilds", None)
        if guilds is not None:
            context_lines.append(ui("ui.e01ca4ab31a7", v0=len(guilds)))

        voice_clients = getattr(self.client, "voice_clients", None)
        if voice_clients is not None:
            connected_voice_clients = sum(
                1
                for voice_client in voice_clients
                if getattr(voice_client, "is_connected", lambda: False)()
            )
            context_lines.append(ui("ui.543f9f23f63e", v0=connected_voice_clients))

        if guild is not None:
            context_lines.append(
                ui(
                    "ui.ecd93576f927",
                    v0=_safe_text(getattr(guild, "name", ""), 80),
                    v1=getattr(guild, "id", "—"),
                )
            )
        if channel is not None:
            context_lines.append(
                ui(
                    "ui.ad9587f5380e",
                    v0=_safe_text(getattr(channel, "name", ""), 80),
                    v1=getattr(channel, "id", "—"),
                )
            )
        if suppressed:
            context_lines.append(ui("ui.db5d98b1f2e4", v0=suppressed))
        return context_lines

    async def report(
        self,
        kind: str,
        summary: str,
        *,
        error: BaseException | None = None,
        guild=None,
        channel=None,
        details: str = "",
    ) -> bool:
        fingerprint = self._fingerprint(kind, summary, error)
        safe_summary = _safe_text(summary, 1000)
        safe_details = _safe_text(details, 4000) if details else ""
        if error is None:
            logger.warning(
                "anomaly kind=%s fingerprint=%s summary=%s details=%s",
                kind,
                fingerprint,
                safe_summary,
                safe_details or "—",
            )
        else:
            trace = ui_join("", traceback.format_exception(type(error), error, error.__traceback__))
            safe_trace = _safe_text(trace, len(trace) + 1)
            logger.error(
                "anomaly kind=%s fingerprint=%s summary=%s details=%s\n%s",
                kind,
                fingerprint,
                safe_summary,
                safe_details or "—",
                safe_trace,
            )
        now = time.monotonic()
        if now < self._next_allowed.get(fingerprint, 0.0):
            self._suppressed[fingerprint] = self._suppressed.get(fingerprint, 0) + 1
            return False
        self._next_allowed[fingerprint] = now + self.cooldown_seconds
        suppressed = self._suppressed.pop(fingerprint, 0)
        occurred_at = datetime.now(timezone.utc)
        trace_code = ui('ui.0f5de9384248', v0=occurred_at.strftime('%Y%m%d%H%M%S'), v1=fingerprint)

        context_lines = self._build_context_lines(
            occurred_at, trace_code, guild, channel, suppressed
        )

        embed = discord.Embed(
            title=ui('ui.39e3e19f4af7'),
            description=safe_summary,
            color=discord.Color.red(),
            timestamp=occurred_at,
        )
        embed.add_field(name=ui('ui.f24d326beefc'), value=_safe_text(kind, 200), inline=True)
        embed.add_field(name=ui('ui.565823bed185'), value=ui_join("\n", context_lines), inline=False)
        if error is not None:
            embed.add_field(
                name=ui('ui.1d64b7da0909'),
                value=ui('ui.43d873afabb5', v0=safe_trace[-940:]),
                inline=False,
            )
        if details:
            embed.add_field(
                name=ui('ui.12d470debc6c'),
                value=ui('ui.43d873afabb5', v0=_safe_text(details, 940)),
                inline=False,
            )

        try:
            admin = self.client.get_user(self.admin_user_id)
            if admin is None:
                admin = await self.client.fetch_user(self.admin_user_id)
            if error is not None and len(safe_trace) > 940:
                attachment = discord.File(
                    io.BytesIO(safe_trace.encode("utf-8")),
                    filename=f"{trace_code}.txt",
                )
                await ui_send(admin.send, embed=embed, file=attachment)
            else:
                await ui_send(admin.send, embed=embed)
            logger.info("admin anomaly DM sent: code=%s kind=%s", trace_code, kind)
            return True
        except (discord.Forbidden, discord.HTTPException, AttributeError) as send_error:
            logger.error(
                "admin anomaly DM failed: code=%s error=%s: %s",
                trace_code,
                type(send_error).__name__,
                _safe_text(send_error, 500),
            )
            return False

    def watch_task(self, task: asyncio.Task, label: str) -> asyncio.Task:
        """Report a long-running task only when it exits with an exception."""

        identity = id(task)
        if identity in self._watched_tasks:
            return task
        self._watched_tasks.add(identity)

        def finished(completed: asyncio.Task) -> None:
            self._watched_tasks.discard(identity)
            if completed.cancelled():
                return
            try:
                error = completed.exception()
            except (asyncio.CancelledError, asyncio.InvalidStateError):
                return
            if error is not None and not self.client.is_closed():
                asyncio.create_task(
                    self.report(
                        "background_task_crash",
                        ui('ui.00cc987900b0', v0=label),
                        error=error,
                    ),
                    name=ui('ui.1188220adfea', v0=label),
                )

        task.add_done_callback(finished)
        return task

    def supervise(self, coroutine_factory, label: str, *, retry_delays=(5.0, 10.0, 20.0, 40.0)) -> asyncio.Task:
        """Restart a failed task a bounded number of times per process."""

        async def runner():
            if label in self._disabled_supervisors:
                return
            failures = 0
            restarts = 0
            while not self.client.is_closed():
                started = time.monotonic()
                state = self.supervisor_states.setdefault(label, {
                    "last_error": None, "last_failure_at": None,
                    "last_success_at": None, "stop_reason": None,
                })
                state.update(status="HEALTHY", consecutive_failures=failures,
                             restarts=restarts, next_retry_at=None,
                             last_started_at=time.time())
                try:
                    await coroutine_factory()
                    if self.client.is_closed():
                        state["last_success_at"] = time.time()
                        self.supervisor_states[label]["status"] = "DISABLED"
                        self.supervisor_states[label]["stop_reason"] = "client_closed"
                        return
                    raise RuntimeError(
                        ui('ui.93bd906f1441', v0=label)
                    )
                except asyncio.CancelledError:
                    self.supervisor_states[label]["status"] = "DISABLED"
                    self.supervisor_states[label]["stop_reason"] = "cancelled"
                    raise
                except Exception as error:
                    if time.monotonic() - started >= 300:
                        failures = 0
                    failures += 1
                    state = self.supervisor_states[label]
                    state["status"] = "DEGRADED"
                    state["consecutive_failures"] = failures
                    state["last_error"] = f"{type(error).__name__}: {_safe_text(error, 500)}"
                    state["last_failure_at"] = time.time()
                    exhausted = failures > len(retry_delays)
                    if exhausted:
                        state["status"] = "UNAVAILABLE"
                        state["stop_reason"] = "retry_limit"
                        self._disabled_supervisors.add(label)
                    else:
                        state["next_retry_at"] = time.time() + retry_delays[failures - 1]
                    try:
                        await self.report(
                            "background_task_stopped" if exhausted else "background_task_crash",
                            ui('ui.d95ef06b4882', v0=label),
                            error=error,
                            details=ui('ui.a795fea704e7', v0=failures),
                        )
                    except asyncio.CancelledError:
                        state["status"] = "DISABLED"
                        state["stop_reason"] = "cancelled"
                        raise
                    except Exception:
                        # 通知処理の失敗で、復旧を担う監視ループまで停止させない。
                        logger.exception(
                            "background task crash report failed: label=%s",
                            label,
                        )
                    if exhausted:
                        logger.error("Background task stopped after retry limit: label=%s", label)
                        return
                    try:
                        await asyncio.sleep(retry_delays[failures - 1])
                    except asyncio.CancelledError:
                        state["status"] = "DISABLED"
                        state["stop_reason"] = "cancelled"
                        raise
                    restarts += 1

        return asyncio.create_task(runner(), name=ui('ui.9d68f486b0a5', v0=label))
