"""SQLite telemetry rollups; all callers run outside the bot/event loop.

Histograms use log1p buckets (5% spacing), merged by counts, never percentiles.
Gauge sums are sample sums, not integrals. Times are UTC epochs; weeks are JST.
"""

from datetime import datetime, timedelta, timezone
from contextlib import nullcontext
import csv
import io
import json
import math
import os
import time

from . import congestion

JST = timezone(timedelta(hours=9))
RESOLUTIONS = (300, 3600, 86400, 604800)
GAUGES = (
    "cpu_percent",
    "memory_used_percent",
    "memory_used_bytes",
    "bot_process_memory_bytes",
    "bot_process_cpu_percent",
    "bot_uptime_seconds",
    "event_loop_delay_ms",
    "bot.guild_count",
    "bot.voice_connections",
    "bot.tts_pending",
    "bot.tts_waiting",
    "bot.music_voice_connections",
    "bot.mixing_voice_connections",
    "bot.ambient_voice_connections",
    "bot.ambient_layers",
    "bot.task_degraded",
    "bot.task_unavailable",
    "bot.task_restarts",
    "ambient.cache_bytes",
    "ambient.process_cpu_seconds",
    "ambient.process_peak_rss_bytes",
    "bot.gateway_latency_ms",
    "congestion.state_normal",
    "congestion.state_busy",
    "congestion.state_congested",
    "congestion.state_critical",
    "congestion.state_degraded",
    "congestion.state_unknown",
    "congestion.mode_off",
    "congestion.mode_monitor",
    "congestion.mode_dry_run",
    "congestion.mode_active",
    "network_rx_bytes_per_second",
    "network_tx_bytes_per_second",
)
EVENTS = (
    "generation_ms",
    "queue_wait_ms",
    "total_ms",
    "tts_requests",
    "tts_errors",
    "playback_errors",
    "audio_glitches",
    "ambient_mix_ms",
    "ambient_errors",
    "ambient_underruns",
    "cache_hit",
    "cache_lookup",
    "tts_playbacks",
)


def week_start(stamp):
    day = datetime.fromtimestamp(stamp, JST).replace(hour=0, minute=0, second=0, microsecond=0)
    return int((day - timedelta(days=day.weekday())).timestamp())


def bucket_start(stamp, resolution):
    if resolution == 604800:
        return week_start(stamp)
    return (stamp + 32400) // resolution * resolution - 32400


def empty():
    return {"count": 0, "sum": 0.0, "min": None, "max": None, "hist": {}}


def merge(target, source):
    target["count"] += source["count"]
    target["sum"] += source["sum"]
    for key, fn in [("min", min), ("max", max)]:
        if source.get(key) is not None:
            target[key] = source[key] if target[key] is None else fn(target[key], source[key])
    for key, count in source["hist"].items():
        target["hist"][key] = target["hist"].get(key, 0) + count


def stats(item):
    if item is None:
        return None
    if not item["count"]:
        return {
            "count": 0,
            "sum": 0,
            **{key: None for key in ("mean", "min", "max", "median", "p95", "p99")},
        }
    result = {key: item[key] for key in ("count", "sum", "min", "max")}
    result["mean"] = item["sum"] / item["count"]
    for name, fraction in [("median", 0.5), ("p95", 0.95), ("p99", 0.99)]:
        threshold = math.ceil(item["count"] * fraction)
        running = 0
        for key, count in sorted(item["hist"].items(), key=lambda pair: int(pair[0])):
            running += count
            if running >= threshold:
                estimate = math.expm1(int(key) * math.log(1.05))
                result[name] = (
                    max(item["min"], min(item["max"], estimate))
                    if item.get("min") is not None and item.get("max") is not None
                    else estimate
                )
                break
    return result


def initialize(db):
    db.executescript("""
        CREATE TABLE IF NOT EXISTS performance_migrations (version INTEGER PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS performance_rollups (
          machine_id TEXT NOT NULL, resolution INTEGER NOT NULL, started_at INTEGER NOT NULL,
          payload_json TEXT NOT NULL, PRIMARY KEY(machine_id,resolution,started_at));
        CREATE INDEX IF NOT EXISTS performance_rollups_time ON performance_rollups(resolution,started_at);
        CREATE TABLE IF NOT EXISTS performance_cursors (
          machine_id TEXT PRIMARY KEY, minute INTEGER NOT NULL, boot_id TEXT, events_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS performance_reports (
          machine_id TEXT NOT NULL, week INTEGER NOT NULL, payload_json TEXT NOT NULL,
          PRIMARY KEY(machine_id,week));
        CREATE TABLE IF NOT EXISTS performance_deployments (
          machine_id TEXT NOT NULL, boot_id TEXT NOT NULL, started_at INTEGER NOT NULL, version TEXT,
          PRIMARY KEY(machine_id,boot_id));
    """)

    db.execute("BEGIN IMMEDIATE")
    if db.execute("SELECT 1 FROM performance_migrations WHERE version=1").fetchone():
        return
    # Idempotent upgrade of the pre-existing minute samples before retention.
    rows = db.execute(
        "SELECT * FROM performance_samples ORDER BY recorded_at,machine_id"
    ).fetchall()
    for row in rows:
        payload = json.loads(row["payload_json"])
        if "metrics" not in payload:
            payload["collected_at"] = row["recorded_at"]
            ingest(db, payload, row["recorded_at"])
    db.execute("INSERT OR IGNORE INTO performance_migrations VALUES (1)")


def ingest(db, payload, received=None):
    if (
        not isinstance(payload, dict)
        or not payload.get("available")
        or not isinstance(payload.get("machine_id"), str)
    ):
        return
    now = int(received if received is not None else time.time())
    stamp = payload.get("collected_at", now)
    if (
        not isinstance(stamp, (float, int))
        or not math.isfinite(stamp)
        or stamp > now + 60
        or stamp < now - 600
    ):
        return
    minute = int(stamp) // 60 * 60
    machine = payload["machine_id"][:100]
    if not machine or machine == "__fleet__":
        return
    congestion.record_observation(db, machine, payload.get("congestion"), int(stamp))
    previous = db.execute(
        "SELECT * FROM performance_cursors WHERE machine_id=?", (machine,)
    ).fetchone()
    if previous and minute <= previous["minute"]:
        return
    metrics = {}
    for name in GAUGES:
        value = payload
        for part in name.split("."):
            value = value.get(part) if isinstance(value, dict) else None
        if (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(value)
            and value >= 0
        ):
            metrics[name] = {
                "count": 1,
                "sum": value,
                "min": value,
                "max": value,
                "hist": {str(min(800, round(math.log1p(value) / math.log(1.05)))): 1},
            }
    boot = str(payload.get("boot_id", "legacy"))[:100]
    events = payload.get("events", {})
    old = json.loads(previous["events_json"]) if previous and previous["boot_id"] == boot else {}
    clean_events = dict(old)
    for name in EVENTS:
        item = events.get(name) if isinstance(events, dict) else None
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("hist"), dict)
            or len(item["hist"]) > 801
        ):
            continue
        try:
            hist = {
                str(int(k)): int(v)
                for k, v in item["hist"].items()
                if 0 <= int(k) <= 800 and int(v) >= 0
            }
            count, total = int(item["count"]), float(item["sum"])
            if count != sum(hist.values()) or not math.isfinite(total) or total < 0:
                continue
            prior = old.get(name, empty())
            delta = {k: v - prior["hist"].get(k, 0) for k, v in hist.items()}
            if (
                any(v < 0 for v in delta.values())
                or count < prior["count"]
                or total < prior["sum"]
                or sum(delta.values()) != count - prior["count"]
            ):
                continue
            clean_events[name] = {"hist": hist, "count": count, "sum": total}
            if name in ("tts_requests", "tts_errors", "tts_playbacks", "playback_errors", "audio_glitches", "ambient_errors", "ambient_underruns"):
                metrics[name] = empty()
            if count > prior["count"]:
                keys = [int(k) for k, v in delta.items() if v]
                metrics[name] = {
                    "count": count - prior["count"],
                    "sum": total - prior["sum"],
                    "min": max(0, math.expm1((min(keys) - 0.5) * math.log(1.05))),
                    "max": math.expm1((max(keys) + 0.5) * math.log(1.05)),
                    "hist": delta,
                }
                if name in (
                    "tts_requests",
                    "tts_errors",
                    "tts_playbacks",
                    "playback_errors",
                    "audio_glitches",
    "ambient_mix_ms",
    "ambient_errors",
    "ambient_underruns",
                    "cache_lookup",
                ):
                    metrics[name]["min"] = metrics[name]["max"] = 1
                elif name == "cache_hit":
                    metrics[name]["min"] = 0 if delta.get("0", 0) else 1
                    metrics[name]["max"] = 1 if any(v for k, v in delta.items() if k != "0") else 0
        except (ValueError, TypeError, KeyError, OverflowError):
            continue
    # Persist only numeric allowlisted metrics, not the incoming arbitrary payload.
    raw = {"machine_id": machine, "recorded_at": minute, "metrics": metrics}
    db.execute(
        "INSERT OR REPLACE INTO performance_samples VALUES (?,?,?)",
        (machine, minute, json.dumps(raw)),
    )
    persist_rollups(db, machine, minute, metrics)
    db.execute(
        "INSERT OR REPLACE INTO performance_cursors VALUES (?,?,?,?)",
        (machine, minute, boot, json.dumps(clean_events)),
    )
    if boot != "legacy":
        db.execute(
            "INSERT OR IGNORE INTO performance_deployments VALUES (?,?,?,?)",
            (machine, boot, minute, str(payload.get("version", "unknown"))[:100]),
        )


def persist_rollups(db, machine, minute, metrics):
    for resolution in RESOLUTIONS:
        start = bucket_start(minute, resolution)
        row = db.execute(
            "SELECT payload_json FROM performance_rollups WHERE machine_id=? AND resolution=? AND started_at=?",
            (machine, resolution, start),
        ).fetchone()
        aggregate = json.loads(row[0]) if row else {"samples": 0, "metrics": {}}
        aggregate["samples"] += 1
        for name, item in metrics.items():
            merge(aggregate["metrics"].setdefault(name, empty()), item)
        db.execute(
            "INSERT OR REPLACE INTO performance_rollups VALUES (?,?,?,?)",
            (machine, resolution, start, json.dumps(aggregate)),
        )


def safe_ingest(db, payload, received=None):
    # Telemetry failure must not reject the primary snapshot/heartbeat.
    db.execute("SAVEPOINT performance_ingest")
    try:
        ingest(db, payload, received)
        db.execute("RELEASE performance_ingest")
    except Exception:
        db.execute("ROLLBACK TO performance_ingest")
        db.execute("RELEASE performance_ingest")
        import logging

        logging.getLogger(__name__).exception("Performance sample rejected")


def query(store, start, end, machine=None, resolution=None, *, connection=None):
    duration = end - start
    resolution = resolution or (
        300 if duration <= 7 * 86400 else 3600 if duration <= 90 * 86400 else 86400
    )
    age = max(0, int(time.time()) - start)
    for candidate, default in [(300, 30), (3600, 180)]:
        days = int(os.getenv(f"PERFORMANCE_RETENTION_{candidate}_DAYS", str(default)))
        if resolution <= candidate and days > 0 and age >= days * 86400:
            resolution = 3600 if candidate == 300 else 86400
    requested_start, requested_end = start, end
    end = min(bucket_start(end - 1, resolution) + resolution, int(time.time()))
    start = bucket_start(start, resolution)
    duration = end - start
    params = [resolution, start, end]
    where = " AND machine_id=?"
    params.append(machine or "__fleet__")
    with nullcontext(connection) if connection is not None else store.connect() as db:
        rows = db.execute(
            "SELECT * FROM performance_rollups WHERE resolution=? AND started_at>=? AND started_at<?"
            + where
            + " ORDER BY started_at,machine_id",
            params,
        ).fetchall()
        deployments = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM performance_deployments WHERE started_at>=? AND started_at<?"
                + (" AND machine_id=?" if machine else ""),
                [start, end] + ([machine] if machine else []),
            ).fetchall()
        ]
    points, totals, by_machine = [], {}, {}
    for row in rows:
        data = json.loads(row["payload_json"])
        points.append(
            {
                "machine_id": row["machine_id"],
                "recorded_at": row["started_at"],
                "samples": data["samples"],
                "metrics": {name: stats(value) for name, value in data["metrics"].items()},
            }
        )
        by_machine[row["machine_id"]] = by_machine.get(row["machine_id"], 0) + data["samples"]
        for name, item in data["metrics"].items():
            merge(totals.setdefault(name, empty()), item)
    summary = {name: stats(item) for name, item in totals.items()}

    def ratio(a, b):
        return (
            summary[a]["sum"] / summary[b]["sum"]
            if a in summary and b in summary and summary[b]["sum"]
            else None
        )

    # Missing requests are not interpreted as a measured zero error count.
    error_rate = ratio("tts_errors", "tts_requests")
    cache_rate = ratio("cache_hit", "cache_lookup")
    expected = max(1, math.ceil(duration / 60))
    coverage = {key: min(1, count / expected) for key, count in by_machine.items()}
    return {
        "start": start,
        "end": end,
        "requested_start": requested_start,
        "requested_end": requested_end,
        "resolution": resolution,
        "series": points,
        "summary": summary,
        "error_rate": error_rate,
        "cache_hit_rate": cache_rate,
        "availability": coverage,
        "availability_definition": "received minute samples / expected minute samples; telemetry gaps include delivery failure",
        "percentile_method": "merged log1p histogram; 5% bucket spacing; event min/max approximate",
        "deployments": deployments,
        "provisional": requested_end > time.time(),
        "fleet_delay_seconds": 720 if not machine or machine == "__fleet__" else 0,
    }


def compare(current, previous):
    result = {}
    for name, item in current["summary"].items():
        old = previous["summary"].get(name)
        if old:
            field = (
                "sum"
                if name in ("tts_requests", "tts_playbacks", "tts_errors", "playback_errors", "audio_glitches")
                else "mean"
            )
            delta = item[field] - old[field]
            result[name] = {
                "delta": delta,
                "percent": delta / old[field] * 100 if old[field] else None,
            }
    for key in ("error_rate", "cache_hit_rate"):
        a, b = current.get(key), previous.get(key)
        if a is not None and b is not None:
            result[key] = {"delta": (a - b) * 100, "percent": (a - b) / b * 100 if b else None}
    return result


def weekly(store, start, machine=None, elapsed=False, *, connection=None):
    start = week_start(start)
    now = int(time.time())
    end = min(start + 604800, now)
    resolution = 3600 if start >= now - 179 * 86400 else 86400
    current = query(store, start, end, machine, resolution, connection=connection)
    delay = 660 if not machine or machine == "__fleet__" else 0
    comparison_end = (
        max(start, (end - delay) // 3600 * 3600) if elapsed and end < start + 604800 else end
    )
    old_end = comparison_end - 604800 if elapsed else start
    previous = query(store, start - 604800, old_end, machine, resolution, connection=connection)
    comparison_current = (
        query(store, start, comparison_end, machine, resolution, connection=connection)
        if elapsed
        else current
    )
    current["comparison_end"] = comparison_end
    current.update(
        week=start,
        provisional=now < start + 604800,
        comparison=compare(comparison_current, previous),
        previous=previous,
        issues=detect(current, previous),
    )
    current["busiest"] = max(
        current["series"],
        key=lambda p: (p["metrics"].get("cpu_percent") or {}).get("mean", -1),
        default=None,
    )
    return current


def detect(current, previous):
    issues = []
    minimum = max(2, int(os.getenv("PERFORMANCE_ANOMALY_MIN_SAMPLES", "30")))
    increase = float(os.getenv("PERFORMANCE_ANOMALY_INCREASE_PERCENT", "20")) / 100
    tolerance = float(os.getenv("PERFORMANCE_VC_TOLERANCE", "1"))
    # Compare only matching instance and comparable VC-load bins.
    for metric in ("cpu_percent", "total_ms", "bot.tts_waiting"):
        pairs = []
        for data in (current, previous):
            groups = {}
            for p in data["series"]:
                vc, value = p["metrics"].get("bot.voice_connections"), p["metrics"].get(metric)
                if vc and value and value["count"] >= minimum:
                    key = (p["machine_id"], round(vc["mean"] / max(1, tolerance)))
                    groups.setdefault(key, []).append(value["mean"])
            pairs.append(groups)
        for key in pairs[0].keys() & pairs[1].keys():
            a, b = [sum(group[key]) / len(group[key]) for group in pairs]
            if b > 0 and a > b * (1 + increase):
                issues.append(
                    {
                        "metric": metric,
                        "machine_id": key[0],
                        "vc_bin": key[1],
                        "current": a,
                        "previous": b,
                        "threshold_percent": increase * 100,
                        "message": "同程度のVC負荷で増加傾向。原因の調査が必要です。",
                    }
                )
    memory_growth = float(os.getenv("PERFORMANCE_MEMORY_GROWTH_BYTES", str(100 * 1024 * 1024)))
    for machine in {p["machine_id"] for p in current["series"]}:
        points = [
            p
            for p in current["series"]
            if p["machine_id"] == machine
            and "bot_process_memory_bytes" in p["metrics"]
            and "bot_uptime_seconds" in p["metrics"]
        ]
        if len(points) >= 6:
            first, last = points[0]["metrics"], points[-1]["metrics"]
            uninterrupted = all(
                b["metrics"]["bot_uptime_seconds"]["min"]
                >= a["metrics"]["bot_uptime_seconds"]["max"]
                for a, b in zip(points, points[1:], strict=False)
            )
            if (
                uninterrupted
                and last["bot_process_memory_bytes"]["mean"]
                - first["bot_process_memory_bytes"]["mean"]
                > memory_growth
            ):
                increases = sum(
                    b["metrics"]["bot_process_memory_bytes"]["mean"]
                    > a["metrics"]["bot_process_memory_bytes"]["mean"]
                    for a, b in zip(points, points[1:], strict=False)
                )
                if increases >= (len(points) - 1) * 0.8:
                    issues.append(
                        {
                            "machine_id": machine,
                            "metric": "bot_process_memory_bytes",
                            "threshold_bytes": memory_growth,
                            "message": "連続稼働中のメモリ増加傾向。リークを断定するものではありません。",
                        }
                    )
    return issues


def fleet_rollups(db, now):
    """Finalize minute fleet totals after the allowed ten-minute delivery window."""
    row = db.execute(
        "SELECT minute FROM performance_cursors WHERE machine_id='__fleet__'"
    ).fetchone()
    after = row[0] if row else -1
    rows = db.execute(
        "SELECT * FROM performance_samples WHERE recorded_at IN (SELECT DISTINCT recorded_at FROM performance_samples WHERE recorded_at>? AND recorded_at<? ORDER BY recorded_at LIMIT 500) ORDER BY recorded_at,machine_id",
        (after, (now - 600) // 60 * 60),
    ).fetchall()
    minutes = {}
    for row in rows:
        item = json.loads(row["payload_json"])
        if "metrics" in item:
            minutes.setdefault(row["recorded_at"], []).append(item["metrics"])
    for minute, parts in minutes.items():
        metrics = {}
        for name in GAUGES:
            values = [
                part[name]["mean"]
                if "mean" in part[name]
                else part[name]["sum"] / part[name]["count"]
                for part in parts
                if name in part
            ]
            if len(values) != len(parts):
                continue  # Never turn an instance's unavailable measurement into zero.
            additive = (
                name.startswith("bot.")
                and name != "bot.gateway_latency_ms"
                or name == "bot_process_memory_bytes"
            )
            value = sum(values) if additive else sum(values) / len(values)
            metrics[name] = {
                "count": 1,
                "sum": value,
                "min": value,
                "max": value,
                "hist": {str(min(800, round(math.log1p(value) / math.log(1.05)))): 1},
            }
        for part in parts:
            for name in EVENTS:
                if name in part:
                    merge(metrics.setdefault(name, empty()), part[name])
        persist_rollups(db, "__fleet__", minute, metrics)
        db.execute(
            "INSERT OR REPLACE INTO performance_cursors VALUES ('__fleet__',?,'fleet','{}')",
            (minute,),
        )

    if len(minutes) < 500:
        db.execute(
            "INSERT OR REPLACE INTO performance_cursors VALUES ('__fleet__',?,'fleet','{}')",
            ((now - 600) // 60 * 60 - 60,),
        )


def maintain(store):
    now = int(time.time())
    with store.connect(write=True) as db:
        # BEGIN IMMEDIATE serializes maintenance across API workers.
        fleet_rollups(db, now)
    with store.connect(write=True) as db:
        firsts = db.execute(
            "SELECT machine_id,MIN(started_at) AS first_week FROM performance_rollups WHERE resolution=604800 GROUP BY machine_id"
        ).fetchall()
        weeks = []
        for item in firsts:
            for stamp in range(item["first_week"], week_start(now), 604800):
                weeks.append({"machine_id": item["machine_id"], "started_at": stamp})
        generated = 0
        for row in weeks:
            if row["started_at"] + 604800 > now - 720:
                continue
            exists = db.execute(
                "SELECT 1 FROM performance_reports WHERE machine_id=? AND week=?",
                (row["machine_id"], row["started_at"]),
            ).fetchone()
            if not exists and generated < 8:
                if row["machine_id"] == "__fleet__":
                    cursor = db.execute(
                        "SELECT minute FROM performance_cursors WHERE machine_id='__fleet__'"
                    ).fetchone()
                    if not cursor or cursor[0] < row["started_at"] + 604800 - 60:
                        continue
                report = weekly(store, row["started_at"], row["machine_id"], connection=db)
                db.execute(
                    "INSERT OR IGNORE INTO performance_reports VALUES (?,?,?)",
                    (row["machine_id"], row["started_at"], json.dumps(report)),
                )
                generated += 1
        for resolution, default in [(60, 7), (300, 30), (3600, 180), (86400, 0), (604800, 0)]:
            days = max(0, int(os.getenv(f"PERFORMANCE_RETENTION_{resolution}_DAYS", str(default))))
            if days:
                if resolution == 60:
                    cursor = db.execute(
                        "SELECT minute FROM performance_cursors WHERE machine_id='__fleet__'"
                    ).fetchone()
                    cutoff = min(now - days * 86400, cursor[0] + 60 if cursor else 0)
                    db.execute("DELETE FROM performance_samples WHERE recorded_at<?", (cutoff,))
                else:
                    db.execute(
                        "DELETE FROM performance_rollups WHERE resolution=? AND started_at<?",
                        (resolution, now - days * 86400),
                    )
        db.execute("DELETE FROM congestion_history WHERE observed_at<?", (now - 90 * 86400,))


def reports(store, machine=None):
    with store.connect() as db:
        rows = db.execute(
            "SELECT machine_id,week FROM performance_reports"
            + (" WHERE machine_id=?" if machine else "")
            + " ORDER BY week DESC LIMIT 624",
            [machine] if machine else [],
        ).fetchall()
    return [dict(row) for row in rows]


def report(store, machine, week):
    with store.connect() as db:
        row = db.execute(
            "SELECT payload_json FROM performance_reports WHERE machine_id=? AND week=?",
            (machine, week),
        ).fetchone()
    return json.loads(row[0]) if row else None


def export_csv(data):
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["metric", "count", "sum", "mean", "min", "max", "median", "p95", "p99"])
    for name, item in data["summary"].items():
        writer.writerow(
            [name]
            + [
                item.get(key)
                for key in ("count", "sum", "mean", "min", "max", "median", "p95", "p99")
            ]
        )

    def row(name, value):
        writer.writerow([name, "", "", value, "", "", "", "", ""])

    row("error_rate", data.get("error_rate"))
    row("cache_hit_rate", data.get("cache_hit_rate"))
    row("start_utc_epoch", data["start"])
    row("end_utc_epoch", data["end"])
    row("provisional", data.get("provisional"))
    for machine, value in data.get("availability", {}).items():
        safe_name = machine if not machine.startswith(("=", "+", "-", "@")) else "'" + machine
        row("availability:" + safe_name, value)
    for name, value in data.get("comparison", {}).items():
        row("previous_week_delta:" + name, value["delta"])
        row("previous_week_percent:" + name, value["percent"])
    if data.get("busiest"):
        row("busiest_cpu_period_utc_epoch", data["busiest"]["recorded_at"])
    for issue in data.get("issues", []):
        row("investigate:" + issue["metric"], issue.get("current", issue.get("threshold_bytes")))
    return output.getvalue()
