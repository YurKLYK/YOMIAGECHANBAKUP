"""Private, signed SQLite transport for the second bot's settings database.

The API process runs beside the canonical bot database. Sessions preserve SQLite
transactions across requests; abandoned sessions are rolled back on expiry.
"""

from __future__ import annotations

import base64
import asyncio
import os
import secrets
import sqlite3
import socket
import threading
import time
from pathlib import Path

from aiohttp import web


MAX_SESSIONS = 64
SESSION_IDLE_SECONDS = 60
MAX_RESULT_ROWS = 10000


def wire_value(value):
    if isinstance(value, bytes):
        return {"__sqlite_bytes__": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (list, tuple)):
        return [wire_value(item) for item in value]
    if isinstance(value, dict):
        return {key: wire_value(item) for key, item in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise ValueError("Unsupported SQLite value")


def unwire_value(value):
    if isinstance(value, dict):
        if set(value) == {"__sqlite_bytes__"}:
            return base64.b64decode(value["__sqlite_bytes__"], validate=True)
        return {key: unwire_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [unwire_value(item) for item in value]
    return value


class BotDatabaseRPC:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.RLock()
        self._sessions: dict[str, tuple[sqlite3.Connection, float]] = {}

    def _expire(self):
        now = time.monotonic()
        for token, (connection, touched) in list(self._sessions.items()):
            if now - touched > SESSION_IDLE_SECONDS:
                connection.close()  # An uncommitted transaction rolls back.
                del self._sessions[token]

    def _connection(self, token: str) -> sqlite3.Connection:
        entry = self._sessions.get(token)
        if entry is None:
            raise ValueError("Database session expired")
        connection, _ = entry
        self._sessions[token] = connection, time.monotonic()
        return connection

    def call(self, body: dict) -> dict:
        operation = body.get("op")
        with self._lock:
            self._expire()
            if operation == "open":
                if len(self._sessions) >= MAX_SESSIONS:
                    raise ValueError("Too many database sessions")
                # The API user must have access to the primary bot's database.
                connection = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
                connection.row_factory = sqlite3.Row
                connection.execute("PRAGMA busy_timeout=5000")
                connection.execute("PRAGMA synchronous=NORMAL")
                connection.execute("PRAGMA foreign_keys=ON")
                token = secrets.token_hex(16)
                self._sessions[token] = connection, time.monotonic()
                return {"session": token}
            token = body.get("session")
            if not isinstance(token, str) or len(token) != 32:
                raise ValueError("Invalid database session")
            connection = self._connection(token)
            if operation == "close":
                connection.close()
                del self._sessions[token]
                return {"ok": True}
            if operation == "commit":
                connection.commit()
                return {"ok": True}
            if operation == "rollback":
                connection.rollback()
                return {"ok": True}
            if operation not in {"execute", "executemany"}:
                raise ValueError("Invalid database operation")
            sql = body.get("sql")
            if not isinstance(sql, str) or not sql.strip() or len(sql) > 65536:
                raise ValueError("Invalid SQL statement")
            parameters = unwire_value(body.get("params", []))
            if not isinstance(parameters, (list, dict)):
                raise ValueError("Invalid SQL parameters")
            if operation == "executemany":
                if not isinstance(parameters, list) or len(parameters) > 10000:
                    raise ValueError("Invalid SQL parameter batch")
                cursor = connection.executemany(sql, parameters)
            else:
                cursor = connection.execute(sql, parameters)
            if cursor.description:
                rows = cursor.fetchmany(MAX_RESULT_ROWS + 1)
                if len(rows) > MAX_RESULT_ROWS:
                    raise ValueError("Database result too large")
                columns = [column[0] for column in cursor.description]
                values = [wire_value(tuple(row)) for row in rows]
            else:
                columns, values = [], []
            return {"columns": columns, "rows": values,
                    "rowcount": cursor.rowcount, "lastrowid": cursor.lastrowid}

    def close(self):
        with self._lock:
            for connection, _ in self._sessions.values():
                connection.close()
            self._sessions.clear()


async def run_database_bridge(path: Path, socket_path: Path):
    """Serve the canonical DB over the existing private control socket group."""
    path, socket_path = Path(path), Path(socket_path)
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        probe = socket.socket(socket.AF_UNIX)
        try:
            probe.connect(str(socket_path))
        except (ConnectionRefusedError, FileNotFoundError):
            socket_path.unlink(missing_ok=True)
        else:
            raise RuntimeError("Settings database socket is already active")
        finally:
            probe.close()
    database = BotDatabaseRPC(path)

    async def call(request: web.Request):
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError("Invalid database request")
            result = await asyncio.to_thread(database.call, body)
            return web.json_response(result)
        except (ValueError, TypeError, sqlite3.Error) as error:
            return web.json_response({"error": str(error)[:160]}, status=422)

    application = web.Application(client_max_size=128 * 1024)
    application.router.add_post("/db", call)
    runner = web.AppRunner(application)
    await runner.setup()
    try:
        site = web.UnixSite(runner, str(socket_path))
        await site.start()
        os.chmod(socket_path, 0o660)
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        database.close()
        socket_path.unlink(missing_ok=True)
