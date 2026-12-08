"""Audit both bot installations against the committed production source.

This never copies code or restarts a bot. ``--stamp`` records an already
verified file release after deployment; it does not claim the process restarted.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import sys
from datetime import datetime, timezone


ROOT = Path(__file__).resolve().parents[2]
SECONDARY = "/home/bot/yomiage-bot2"
HOST = "bot@192.168.0.3"
MANIFEST = ".deployment.json"
SOURCE_PREFIXES = ("src/", "assets/ambient/")
SOURCE_FILES = {"main.py", "requirements.txt", "pyproject.toml", "second-bot/run.py", "second-bot/.env.example"}
API_FILES = ("app.py", "store.py", "performance.py")


def run(*args: str, input_text: str | None = None) -> str:
    result = subprocess.run(args, input=input_text, text=True, capture_output=True, timeout=30, check=True)
    return result.stdout


def tracked_files() -> list[str]:
    names = run("git", "-C", str(ROOT), "ls-files").splitlines()
    return [name for name in names if name in SOURCE_FILES or name.startswith(SOURCE_PREFIXES)]


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def expected_hashes(commit: str, names: list[str]) -> dict[str, str]:
    return {name: digest(subprocess.check_output(["git", "-C", str(ROOT), "show", f"{commit}:{name}"])) for name in names}


def local_hashes(names: list[str]) -> dict[str, str | None]:
    return {name: digest((ROOT / name).read_bytes()) if (ROOT / name).is_file() else None for name in names}


REMOTE_READ = '''import hashlib,json,pathlib,sys
root=pathlib.Path(sys.argv[1]); names=json.load(sys.stdin)
actual={"main.py","requirements.txt","pyproject.toml","second-bot/run.py","second-bot/.env.example"}
actual.update(str(p.relative_to(root)) for p in (root/"src").rglob("*") if p.is_file() and p.suffix in {".py",".json"})
actual.update(str(p.relative_to(root)) for p in (root/"assets"/"ambient").rglob("*") if p.is_file() and p.suffix in {".opus",".json",".md"})
print(json.dumps({"hashes":{name:hashlib.sha256((root/name).read_bytes()).hexdigest() if (root/name).is_file() else None for name in names},"extra":sorted(actual-set(names))}))'''


def remote_hashes(names: list[str]) -> dict:
    command = f"python3 -c {shlex.quote(REMOTE_READ)} {shlex.quote(SECONDARY)}"
    return json.loads(run("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", HOST,
                          command, input_text=json.dumps(names)))


def env_values(text: str) -> dict[str, str]:
    return {key: value.strip().strip('"\'') for line in text.splitlines()
            if not line.lstrip().startswith("#") and "=" in line
            for key, value in [line.split("=", 1)]}


def config_checks() -> dict[str, bool]:
    primary = env_values((ROOT / ".env").read_text())
    secondary = env_values(run("ssh", "-o", "BatchMode=yes", HOST,
                               "cat", f"{SECONDARY}/second-bot/.env"))
    return {
        "distinct_discord_applications": bool(primary.get("DISCORD_APPLICATION_ID") and secondary.get("DISCORD_APPLICATION_ID")
                                              and primary["DISCORD_APPLICATION_ID"] != secondary["DISCORD_APPLICATION_ID"]),
        "distinct_discord_tokens": bool(primary.get("DISCORD_ACCESS_TOKEN") and secondary.get("DISCORD_ACCESS_TOKEN")
                                        and primary["DISCORD_ACCESS_TOKEN"] != secondary["DISCORD_ACCESS_TOKEN"]),
        "secondary_uses_primary_settings_db": secondary.get("YOMIAGE_SHARED_SETTINGS_API", "").lower() in {"1", "true", "yes", "on"},
    }


def schema_hash() -> str:
    database = ROOT / "data/bot.db"
    with sqlite3.connect(f"file:{database}?mode=ro", uri=True) as db:
        rows = db.execute("SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall()
    return digest(json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode())


def read_manifest(path: Path) -> dict | None:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return None


def remote_manifest() -> dict | None:
    try:
        return json.loads(run("ssh", "-o", "BatchMode=yes", HOST,
                              "cat", f"{SECONDARY}/{MANIFEST}"))
    except (subprocess.CalledProcessError, ValueError):
        return None


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stamp", action="store_true", help="record a verified deployed commit on both hosts")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args()
    commit = run("git", "-C", str(ROOT), "rev-parse", "HEAD").strip()
    names = tracked_files()
    expected = expected_hashes(commit, names)
    primary = local_hashes(names)
    remote = remote_hashes(names)
    secondary = remote["hashes"]
    actual = set(SOURCE_FILES)
    actual.update(str(path.relative_to(ROOT)) for path in (ROOT / "src").rglob("*")
                  if path.is_file() and path.suffix in {".py", ".json"})
    actual.update(str(path.relative_to(ROOT)) for path in (ROOT / "assets" / "ambient").rglob("*")
                  if path.is_file() and path.suffix in {".opus", ".json", ".md"})
    api_work = Path(__file__).resolve().parents[1] / "api_server"
    api_live = Path("/opt/yomiage-api/api_server")
    api_drift = [name for name in API_FILES if digest((api_work / name).read_bytes()) != digest((api_live / name).read_bytes())]
    checks = config_checks()
    schema = schema_hash()
    result = {
        "commit": commit, "files": len(names),
        "primary_drift": sorted(name for name in names if primary[name] != expected[name]),
        "secondary_drift": sorted(name for name in names if secondary.get(name) != expected[name]),
        "primary_extra": sorted(actual - set(names)),
        "secondary_extra": remote["extra"],
        "api_monitoring_drift": api_drift,
        "config_checks": checks,
        "settings_schema_sha256": schema,
    }
    okay = not any(result[key] for key in ("primary_drift", "secondary_drift", "primary_extra", "secondary_extra", "api_monitoring_drift")) and all(checks.values())
    if args.stamp and okay:
        manifest = {"commit": commit, "deployed_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                    "file_count": len(names), "settings_schema_sha256": schema,
                    "note": "Files verified; bot restart is managed by the user."}
        payload = json.dumps(manifest, ensure_ascii=False, indent=2) + "\n"
        (ROOT / MANIFEST).write_text(payload)
        remote_write = 'import pathlib,sys; pathlib.Path(sys.argv[1]).write_text(sys.stdin.read())'
        command = f"python3 -c {shlex.quote(remote_write)} {shlex.quote(f'{SECONDARY}/{MANIFEST}')}"
        run("ssh", "-o", "BatchMode=yes", HOST, command, input_text=payload)
        result["stamped"] = True
    elif args.stamp:
        result["stamped"] = False
    local_manifest = read_manifest(ROOT / MANIFEST)
    second_manifest = remote_manifest()
    result["manifest_matches_head"] = bool(
        local_manifest and second_manifest
        and local_manifest.get("commit") == second_manifest.get("commit") == commit
    )
    result["schema_matches_stamp"] = bool(
        local_manifest and second_manifest
        and local_manifest.get("settings_schema_sha256") == second_manifest.get("settings_schema_sha256") == schema
    )
    if not args.stamp:
        okay = okay and result["manifest_matches_head"] and result["schema_matches_stamp"]
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"commit={commit[:12]} files={len(names)} primary_drift={len(result['primary_drift'])} secondary_drift={len(result['secondary_drift'])} primary_extra={len(result['primary_extra'])} secondary_extra={len(result['secondary_extra'])} api_monitoring_drift={len(result['api_monitoring_drift'])}")
        print("config=" + json.dumps(checks, ensure_ascii=False))
        print(f"manifest_matches_head={result['manifest_matches_head']} schema_matches_stamp={result['schema_matches_stamp']}")
        for key in ("primary_drift", "secondary_drift", "primary_extra", "secondary_extra", "api_monitoring_drift"):
            for name in result[key]:
                print(f"{key}: {name}")
        if args.stamp:
            print("release stamp written" if result["stamped"] else "release stamp refused: drift or config failure")
    return 0 if okay else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired, sqlite3.Error) as exc:
        print(f"audit failed: {type(exc).__name__}", file=sys.stderr)
        raise SystemExit(2) from exc
