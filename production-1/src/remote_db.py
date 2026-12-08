"""Synchronous sqlite3-compatible connection over the signed local control API.

Only the second bot enables this. Network failures deliberately raise instead
of falling back to its stale local database.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import sqlite3
import time
import urllib.error
import urllib.request


PATH = "/v1/bot/db"


def _wire(value):
    if isinstance(value, bytes):
        return {"__sqlite_bytes__": base64.b64encode(value).decode("ascii")}
    if isinstance(value, (tuple, list)):
        return [_wire(item) for item in value]
    if isinstance(value, dict):
        return {key: _wire(item) for key, item in value.items()}
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    raise TypeError("Unsupported SQLite parameter")


def _unwire(value):
    if isinstance(value, dict) and set(value) == {"__sqlite_bytes__"}:
        return base64.b64decode(value["__sqlite_bytes__"], validate=True)
    if isinstance(value, list):
        return [_unwire(item) for item in value]
    return value


class RemoteRow:
    def __init__(self, columns, values):
        self._columns = tuple(columns)
        self._values = tuple(_unwire(value) for value in values)

    def keys(self):
        return list(self._columns)

    def __getitem__(self, key):
        if isinstance(key, str):
            return self._values[self._columns.index(key)]
        return self._values[key]

    def __iter__(self):
        return iter(self._values)

    def __len__(self):
        return len(self._values)


class RemoteCursor:
    def __init__(self, connection):
        self.connection = connection
        self.rowcount = -1
        self.lastrowid = None
        self._columns = []
        self._rows = []
        self._offset = 0

    def _execute(self, op, sql, params):
        result = self.connection._call({"op": op, "sql": sql, "params": _wire(params)})
        self.rowcount = result["rowcount"]
        self.lastrowid = result["lastrowid"]
        self._columns = result["columns"]
        self._rows = result["rows"]
        self._offset = 0
        return self

    def execute(self, sql, parameters=()):
        return self._execute("execute", sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        return self._execute("executemany", sql, list(seq_of_parameters))

    def _row(self, values):
        if self.connection.row_factory is sqlite3.Row:
            return RemoteRow(self._columns, values)
        return tuple(_unwire(value) for value in values)

    def fetchone(self):
        if self._offset >= len(self._rows):
            return None
        value = self._row(self._rows[self._offset])
        self._offset += 1
        return value

    def fetchall(self):
        values = [self._row(row) for row in self._rows[self._offset:]]
        self._offset = len(self._rows)
        return values

    def __iter__(self):
        while (row := self.fetchone()) is not None:
            yield row


class RemoteConnection:
    def __init__(self, base_url: str, secret: str):
        if not base_url.startswith("http://127.0.0.1:") or len(secret) < 32:
            raise ValueError("Shared database requires the signed loopback API")
        self._url = base_url.rstrip("/") + PATH
        self._secret = secret
        self._session = None
        self.row_factory = None
        self._session = self._call({"op": "open"})["session"]

    def _call(self, payload):
        if self._session is not None:
            payload = {**payload, "session": self._session}
        body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
        timestamp = str(int(time.time()))
        nonce = secrets.token_hex(16)
        canonical = "\n".join(("POST", PATH, timestamp, nonce, hashlib.sha256(body).hexdigest()))
        signature = hmac.new(self._secret.encode(), canonical.encode(), hashlib.sha256).hexdigest()
        request = urllib.request.Request(
            self._url, data=body, method="POST",
            headers={"Content-Type": "application/json", "X-Yomiage-Timestamp": timestamp,
                     "X-Yomiage-Nonce": nonce, "X-Yomiage-Signature": signature},
        )
        try:
            with urllib.request.urlopen(request, timeout=8) as response:
                result = json.load(response)
        except (OSError, ValueError, urllib.error.HTTPError) as error:
            raise sqlite3.OperationalError("Shared settings API unavailable") from error
        if not isinstance(result, dict):
            raise sqlite3.OperationalError("Invalid shared settings API response")
        return result

    def cursor(self):
        return RemoteCursor(self)

    def execute(self, sql, parameters=()):
        return self.cursor().execute(sql, parameters)

    def executemany(self, sql, seq_of_parameters):
        return self.cursor().executemany(sql, seq_of_parameters)

    def commit(self):
        self._call({"op": "commit"})

    def rollback(self):
        self._call({"op": "rollback"})

    def close(self):
        if self._session is not None:
            try:
                self._call({"op": "close"})
            finally:
                self._session = None

    def __enter__(self):
        return self

    def __exit__(self, error_type, *_):
        if error_type is None:
            self.commit()
        else:
            self.rollback()
