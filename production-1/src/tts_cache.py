"""Persistent, process-local cache for synthesized speech.

The cache deliberately stores only opaque SHA-256 filenames.  Message text is
never written to the metadata database or included in logs.
"""

import asyncio
import hashlib
import json
import logging
import os
import sqlite3
import tempfile
import time
from collections import Counter
from contextlib import closing
from threading import RLock
from pathlib import Path


logger = logging.getLogger(__name__)


class CacheLease:
    """One queued/playing use of an audio file; cleanup is idempotent."""

    def __init__(self, cache, path):
        self.cache = cache
        self.path = os.fspath(path)
        self._lock = RLock()
        self._closed = False

    def cleanup(self):
        with self._lock:
            if not self._closed:
                self._closed = True
                self.cache.release_nowait(self.path)


class TTSCache:
    """SQLite metadata plus atomically-written audio files."""

    def __init__(self, directory, *, enabled=True, max_bytes=1_000_000_000,
                 ttl_seconds=30 * 24 * 60 * 60):
        self.directory = Path(directory).resolve()
        self.db_path = self.directory / "metadata.sqlite3"
        self.enabled = bool(enabled)
        self.max_bytes = max(0, int(max_bytes))
        self.ttl_seconds = max(0, float(ttl_seconds))
        self._db_lock = asyncio.Lock()
        self._active_paths = Counter()
        self._active_lock = RLock()
        self._initialized = False
        self._stats = {"hits": 0, "misses": 0, "lookup_seconds": 0.0}

    @staticmethod
    def make_key(*, engine, engine_version, speaker_id, speaker_style,
                 speed, pitch, intonation, volume, text, **parameters):
        payload = {
            "engine": str(engine), "engine_version": str(engine_version),
            "speaker_id": speaker_id, "speaker_style": speaker_style,
            "speed": speed, "pitch": pitch, "intonation": intonation,
            "volume": volume, "text": text, "parameters": parameters,
        }
        encoded = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    def _initialize_sync(self):
        self.directory.mkdir(parents=True, exist_ok=True)
        os.chmod(self.directory, 0o700)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS tts_cache (
                cache_key TEXT PRIMARY KEY, file_path TEXT NOT NULL,
                file_size INTEGER NOT NULL, created_at REAL NOT NULL,
                last_access_at REAL NOT NULL, expires_at REAL NOT NULL,
                audio_format TEXT NOT NULL, hit_count INTEGER NOT NULL DEFAULT 0
            )""")

    async def initialize(self):
        if self.enabled:
            await asyncio.to_thread(self._initialize_sync)
        self._initialized = True

    def _get_sync(self, key):
        now = time.time()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute(
                "SELECT file_path,file_size,expires_at FROM tts_cache WHERE cache_key=?",
                (key,),
            ).fetchone()
            if row is None:
                return None
            path = Path(row[0])
            if row[2] <= now or not path.is_file() or path.stat().st_size != row[1]:
                with self._active_lock:
                    if self._active_paths.get(os.fspath(path)):
                        return None
                    db.execute("DELETE FROM tts_cache WHERE cache_key=?", (key,))
                    path.unlink(missing_ok=True)
                return None
            db.execute(
                "UPDATE tts_cache SET last_access_at=?,hit_count=hit_count+1 WHERE cache_key=?",
                (now, key),
            )
        return path

    async def get(self, key, *, retain=False):
        if not self.enabled:
            return None
        if not self._initialized:
            await self.initialize()
        started = time.monotonic()
        async with self._db_lock:
            path = await self._run_sync(self._get_sync, key)
            if path is not None and retain:
                with self._active_lock:
                    self._active_paths[os.fspath(path)] += 1
        self._stats["lookup_seconds"] += time.monotonic() - started
        self._stats["hits" if path else "misses"] += 1
        return path

    def _put_sync(self, key, audio):
        now = time.time()
        path = self.directory / f"{key}.wav"
        fd, temporary = tempfile.mkstemp(prefix=f".{key}.", suffix=".tmp", dir=self.directory)
        try:
            with os.fdopen(fd, "wb") as output:
                output.write(audio)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
            with closing(sqlite3.connect(self.db_path)) as db, db:
                db.execute(
                    """INSERT INTO tts_cache
                    (cache_key,file_path,file_size,created_at,last_access_at,expires_at,audio_format)
                    VALUES (?,?,?,?,?,?,?)
                    ON CONFLICT(cache_key) DO UPDATE SET file_path=excluded.file_path,
                    file_size=excluded.file_size,created_at=excluded.created_at,
                    last_access_at=excluded.last_access_at,expires_at=excluded.expires_at,
                    audio_format=excluded.audio_format""",
                    (key, str(path), len(audio), now, now, now + self.ttl_seconds, "wav"),
                )
            return path
        finally:
            Path(temporary).unlink(missing_ok=True)

    async def _run_sync(self, function, *args):
        # Keep _db_lock held until a cancelled worker really finishes, so a
        # cleanup cannot race an in-flight file write or metadata transaction.
        task = asyncio.create_task(asyncio.to_thread(function, *args))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            await task
            raise

    async def put(self, key, audio, *, retain=False):
        if not self.enabled or not audio or len(audio) > self.max_bytes or self.ttl_seconds <= 0:
            return None
        if not self._initialized:
            await self.initialize()
        async with self._db_lock:
            path = await self._run_sync(self._put_sync, key, bytes(audio))
            # Protect the returned file while cleanup enforces the budget.
            with self._active_lock:
                self._active_paths[os.fspath(path)] += 1
                protected = set(self._active_paths)
            try:
                await self._run_sync(self._cleanup_sync, protected)
            except BaseException:
                self.release_nowait(path)
                raise
            if not retain:
                self.release_nowait(path)
            return path

    async def retain(self, path):
        async with self._db_lock:
            with self._active_lock:
                self._active_paths[os.fspath(path)] += 1

    def release_nowait(self, path):
        with self._active_lock:
            filename = os.fspath(path)
            count = self._active_paths.get(filename, 0)
            if count <= 1:
                self._active_paths.pop(filename, None)
            else:
                self._active_paths[filename] = count - 1

    async def release(self, path):
        self.release_nowait(path)

    def _cleanup_sync(self, protected):
        now = time.time()
        removed = 0
        with closing(sqlite3.connect(self.db_path)) as db, db:
            rows = db.execute(
                "SELECT cache_key,file_path,file_size,last_access_at,expires_at FROM tts_cache "
                "ORDER BY last_access_at"
            ).fetchall()
            total = sum(row[2] for row in rows)
            # Expire first, then evict the oldest remaining unprotected files.
            victims = sorted(rows, key=lambda row: row[4] > now)
            for key, filename, size, _access, expires in victims:
                if filename in protected or (expires > now and total <= self.max_bytes):
                    continue
                Path(filename).unlink(missing_ok=True)
                db.execute("DELETE FROM tts_cache WHERE cache_key=?", (key,))
                total -= size
                removed += 1
        return removed

    async def cleanup(self):
        if not self.enabled:
            return 0
        if not self._initialized:
            await self.initialize()
        async with self._db_lock:
            with self._active_lock:
                protected = set(self._active_paths)
            return await self._run_sync(self._cleanup_sync, protected)

    async def cleanup_loop(self, interval=60):
        while True:
            try:
                await self.cleanup()
            except Exception:
                logger.exception("TTS cache cleanup failed")
            await asyncio.sleep(interval)

    def upgrade_runtime_state(self):
        if not isinstance(self._active_paths, Counter):
            self._active_paths = Counter(self._active_paths)
            self._active_lock = RLock()

    def stats_snapshot(self):
        lookups = self._stats["hits"] + self._stats["misses"]
        return {
            "cache_hits": self._stats["hits"], "cache_misses": self._stats["misses"],
            "cache_hit_rate": round(self._stats["hits"] / lookups, 4) if lookups else 0.0,
            "cache_lookup_ms": round(self._stats["lookup_seconds"] * 1000, 2),
        }

    def _storage_snapshot_sync(self):
        if not self.db_path.exists():
            return {"cache_bytes": 0, "cache_files": 0}
        with closing(sqlite3.connect(self.db_path)) as db, db:
            row = db.execute(
                "SELECT COALESCE(SUM(file_size), 0), COUNT(*) FROM tts_cache"
            ).fetchone()
        return {"cache_bytes": int(row[0]), "cache_files": int(row[1])}

    async def storage_snapshot(self):
        if not self.enabled:
            return {"cache_bytes": 0, "cache_files": 0}
        if not self._initialized:
            await self.initialize()
        async with self._db_lock:
            return await asyncio.to_thread(self._storage_snapshot_sync)
