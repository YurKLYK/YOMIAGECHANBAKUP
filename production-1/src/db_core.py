"""Shared SQLite connection policy for the bot's repositories."""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from pathlib import Path


def connect(path: Path, *, row_factory=None) -> sqlite3.Connection:
    """Open one short-lived SQLite connection with consistent safeguards."""

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    connection = sqlite3.connect(path, timeout=5.0)
    connection.execute("PRAGMA busy_timeout=5000")
    connection.execute("PRAGMA synchronous=NORMAL")
    connection.execute("PRAGMA foreign_keys=ON")
    if row_factory is not None:
        connection.row_factory = row_factory
    return connection


@contextmanager
def transaction(path: Path, *, immediate=False, row_factory=None):
    """Commit atomically or roll back and always close the connection."""

    connection = connect(path, row_factory=row_factory)
    try:
        if immediate:
            connection.execute("BEGIN IMMEDIATE")
        yield connection
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    finally:
        connection.close()
