"""Event-driven bridge from the local FastAPI queue to the Discord bot.

The API and bot are separate processes. SQLite is the durable transport;
the Unix datagram is only a wake-up hint. A 30-second reconciliation catches
missed hints, API restarts, and bot restarts without a long settings delay.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import secrets
import socket
import tempfile
import time
from pathlib import Path

import aiohttp


logger = logging.getLogger(__name__)
SNAPSHOT_PUBLISH_ATTEMPTS = 3
SNAPSHOT_RETRY_DELAYS = (0.25, 0.75)


def _write_asset_atomically(data: bytearray, target: Path) -> None:
    """一時ファイルに書いてから置き換え、途中までの音声を残さない。"""
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as output:
            temporary = output.name
            output.write(data)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, target)
        temporary = None
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)


async def download_asset(base_url: str, secret: str, asset_id: str,
                         destination: str, max_bytes: int = 10 * 1024 * 1024):
    if not base_url.startswith("http://127.0.0.1:") or len(asset_id) != 32 or any(c not in "0123456789abcdef" for c in asset_id):
        raise ValueError("Invalid local asset request")
    path = "/v1/bot/assets/" + asset_id
    headers = signed_headers(secret, "GET", path, b"")
    data = bytearray()
    async with aiohttp.ClientSession() as session:
        async with session.get(base_url.rstrip("/") + path, headers=headers,
                               timeout=aiohttp.ClientTimeout(total=30)) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(64 * 1024):
                data.extend(chunk)
                if len(data) > max_bytes:
                    raise ValueError("Audio asset is too large")
    await asyncio.to_thread(_write_asset_atomically, data, Path(destination))


def signed_headers(secret: str, method: str, path: str, body: bytes) -> dict[str, str]:
    timestamp = str(int(time.time()))
    nonce = secrets.token_hex(16)
    canonical = "\n".join((method, path, timestamp, nonce, hashlib.sha256(body).hexdigest()))
    signature = hmac.new(secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
    return {
        "X-Yomiage-Timestamp": timestamp,
        "X-Yomiage-Nonce": nonce,
        "X-Yomiage-Signature": signature,
        "Content-Type": "application/json",
    }


class ControlAPIClient:
    def __init__(self, base_url: str, secret: str, session: aiohttp.ClientSession):
        if not base_url.startswith("http://127.0.0.1:"):
            raise ValueError("Bot control API must use local loopback")
        self.base_url = base_url.rstrip("/")
        self.secret = secret
        self.session = session

    async def post(self, path: str, payload: dict) -> dict:
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        headers = signed_headers(self.secret, "POST", path, body)
        async with self.session.post(self.base_url + path, data=body, headers=headers,
                                     timeout=aiohttp.ClientTimeout(total=20)) as response:
            response.raise_for_status()
            value = await response.json()
            if not isinstance(value, dict):
                raise ValueError("Invalid control API response")
            return value

    async def get(self, path: str) -> dict:
        headers = signed_headers(self.secret, "GET", path, b"")
        async with self.session.get(self.base_url + path, headers=headers,
                                    timeout=aiohttp.ClientTimeout(total=20)) as response:
            response.raise_for_status()
            value = await response.json()
            if not isinstance(value, dict):
                raise ValueError("Invalid control API response")
            return value

    async def entitlements(self) -> dict:
        return await self.get("/v1/bot/entitlements")

    async def publish_snapshot(self, snapshot: dict):
        await self.post("/v1/bot/snapshot", snapshot)

    async def claim(self) -> list[dict]:
        value = await self.post("/v1/bot/commands/claim", {})
        commands = value.get("commands")
        if not isinstance(commands, list):
            raise ValueError("Invalid control API command list")
        return commands

    async def ack(self, command_id: str, success: bool, message: str):
        await self.post("/v1/bot/commands/ack", {
            "command_id": command_id, "success": success, "message": message[:300],
        })

    async def claim_ccfolia(self) -> list[dict]:
        value = await self.post("/v1/bot/ccfolia/claim", {})
        events = value.get("events")
        if not isinstance(events, list):
            raise ValueError("Invalid CCFOLIA event list")
        return events

    async def ack_ccfolia(self, event_id: str, result: str):
        await self.post("/v1/bot/ccfolia/ack", {
            "event_id": event_id, "result": result[:100],
        })


def _transient_control_api_error(error: Exception) -> bool:
    if isinstance(error, (aiohttp.ClientConnectionError, aiohttp.ServerTimeoutError)):
        return True
    return isinstance(error, aiohttp.ClientResponseError) and error.status >= 500


async def _publish_snapshot_with_retry(api, snapshot: dict) -> None:
    """Publish a snapshot with bounded retries for local API transport errors."""
    for attempt in range(SNAPSHOT_PUBLISH_ATTEMPTS):
        try:
            result = await api.publish_snapshot(snapshot)
            if attempt:
                logger.info("Control API snapshot recovered after %s retries", attempt)
            return result
        except asyncio.CancelledError:
            raise
        except Exception as error:
            if attempt + 1 >= SNAPSHOT_PUBLISH_ATTEMPTS or not _transient_control_api_error(error):
                raise
            delay = SNAPSHOT_RETRY_DELAYS[attempt]
            logger.warning(
                "Control API snapshot retry: attempt=%s/%s delay_seconds=%.2f error=%s",
                attempt + 2,
                SNAPSHOT_PUBLISH_ATTEMPTS,
                delay,
                type(error).__name__,
            )
            await asyncio.sleep(delay)


async def _apply_once(command, apply_command, result_store):
    """Apply a claimed command at most once after its durable result is saved."""
    command_id = str(command.get("id", ""))
    if not command_id:
        return None
    previous = result_store.get_dashboard_command_result(command_id)
    if previous is not None:
        return command_id, previous["success"], previous["message"]
    try:
        value = apply_command(command)
        if hasattr(value, "__await__"):
            value = await value
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("Control command failed: id=%s", command_id)
        success, message = False, "設定を反映できませんでした。"
    else:
        success, message = True, str(value or "設定を反映しました。")[:300]
    result_store.save_dashboard_command_result(command_id, success, message)
    return command_id, success, message


async def _apply_ccfolia_once(event, apply_ccfolia_message, result_store):
    """Reuse a saved CCFOLIA delivery result when a claim is replayed."""
    event_id = str(event.get("id", ""))
    if not event_id:
        return None
    result_key = "ccfolia:" + event_id
    previous = result_store.get_dashboard_command_result(result_key)
    if previous is not None:
        return event_id, previous["message"]
    try:
        value = apply_ccfolia_message(event)
        if hasattr(value, "__await__"):
            value = await value
        result = str(value or "internal_error")[:100]
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.exception("CCFOLIA event failed: id=%s", event_id)
        result = "internal_error"
    result_store.save_dashboard_command_result(
        result_key, result in {"queued", "queued_and_logged", "logged"}, result
    )
    return event_id, result


async def request_server_boost(base_url: str, secret: str, guild_id: int,
                               user_id: int, action: str = "status") -> dict:
    if action not in {"status", "assign", "release"}:
        raise ValueError("Unsupported BOOST action")
    async with aiohttp.ClientSession() as session:
        client = ControlAPIClient(base_url, secret, session)
        return await client.post("/v1/bot/boost", {
            "guild_id": str(guild_id), "user_id": str(user_id), "action": action,
        })


class WakeSocket:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.sock: socket.socket | None = None

    async def __aenter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            # 稼働中の listener は削除せず、残存した socket だけを掃除する。
            probe = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
            try:
                probe.sendto(b"probe", str(self.path))
            except (ConnectionRefusedError, FileNotFoundError):
                self.path.unlink(missing_ok=True)
            else:
                raise RuntimeError("Bot notification socket is already active")
            finally:
                probe.close()
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.sock.setblocking(False)
        self.sock.bind(str(self.path))
        # setgid 親ディレクトリと専用グループを使い、BOT のデータ領域を公開せずに
        # API サービスから起床通知だけを送れるようにする。
        os.chmod(self.path, 0o660)
        return self

    async def __aexit__(self, *_):
        if self.sock:
            self.sock.close()
        self.path.unlink(missing_ok=True)

    # 呼び出し側が timeout= を指定できる公開インターフェースを維持する。
    async def wait(self, timeout: float):  # noqa: ASYNC109
        assert self.sock is not None
        try:
            await asyncio.wait_for(asyncio.get_running_loop().sock_recv(self.sock, 32), timeout)
        except asyncio.TimeoutError:
            return False
        return True


async def run_control_loop(*, base_url: str, secret: str, socket_path: Path,
                           apply_command, build_snapshot, result_store,
                           update_entitlements=None,
                           apply_ccfolia_message=None,
                           reconcile_seconds: int = 30,
                           snapshot_seconds: int = 30):
    if reconcile_seconds < 30 or snapshot_seconds < 10:
        raise ValueError("Intervals are too small")
    async with aiohttp.ClientSession() as http:
        api = ControlAPIClient(base_url, secret, http)
        async with WakeSocket(socket_path) as wake:
            next_reconcile = 0.0
            next_snapshot = 0.0
            while True:
                now = time.monotonic()
                if now >= next_snapshot:
                    try:
                        snapshot = build_snapshot()
                        if hasattr(snapshot, "__await__"):
                            snapshot = await snapshot
                        await _publish_snapshot_with_retry(api, snapshot)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Control API snapshot failed")
                    next_snapshot = now + snapshot_seconds
                if now >= next_reconcile:
                    if update_entitlements is not None:
                        try:
                            state = await api.entitlements()
                            update_entitlements(state.get("entitlements", {}),
                                                state.get("server_boosts", {}),
                                                state.get("voter_priorities", {}))
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            # 移行中は課金連携が無効になることがある。
                            # その障害で、保存済み設定コマンドの処理を止めない。
                            logger.exception("Control API entitlement refresh failed")
                    try:
                        commands = await api.claim()
                        for command in commands:
                            outcome = await _apply_once(command, apply_command, result_store)
                            if outcome is None:
                                continue
                            command_id, success, message = outcome
                            await api.ack(command_id, success, message)
                        if apply_ccfolia_message is not None:
                            for event in await api.claim_ccfolia():
                                outcome = await _apply_ccfolia_once(
                                    event, apply_ccfolia_message, result_store
                                )
                                if outcome is None:
                                    continue
                                event_id, result = outcome
                                await api.ack_ccfolia(event_id, result)
                    except asyncio.CancelledError:
                        raise
                    except Exception:
                        logger.exception("Control API queue reconciliation failed")
                        next_reconcile = time.monotonic() + 10
                    else:
                        next_reconcile = time.monotonic() + reconcile_seconds
                timeout = max(0.1, min(next_reconcile, next_snapshot) - time.monotonic())
                if await wake.wait(timeout):
                    next_reconcile = 0.0


async def run_entitlement_loop(*, base_url: str, secret: str, update_entitlements,
                               interval_seconds: int = 60, build_status=None, application_id=None,
                               build_performance=None):
    """Refresh billing access without claiming primary-BOT work from the API."""
    if interval_seconds < 30:
        raise ValueError("Entitlement refresh interval is too small")
    async with aiohttp.ClientSession() as http:
        api = ControlAPIClient(base_url, secret, http)
        while True:
            try:
                state = await api.entitlements()
                update_entitlements(state.get("entitlements", {}),
                                    state.get("server_boosts", {}),
                                    state.get("voter_priorities", {}))
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Control API entitlement refresh failed")
            if build_status is not None and application_id == "1563048922199359589":
                try:
                    status = build_status()
                    if build_performance is not None:
                        status = {**status, "performance": build_performance()}
                    await api.post("/v1/bot/status", {
                        "application_id": application_id, **status,
                    })
                except asyncio.CancelledError:
                    raise
                except Exception:
                    logger.warning("Secondary bot public status update failed")
            await asyncio.sleep(interval_seconds)
