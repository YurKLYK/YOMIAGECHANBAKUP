"""Bundle only the FastAPI runtime source; never include credentials or BOT data."""

from pathlib import Path
from tarfile import open as tar_open


ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "release-staging" / "api-server-source.tar.gz"
SOURCES = [ROOT / "api-requirements.txt", *(ROOT / "api_server").glob("*.py"),
           *(ROOT / "src" / name for name in ("__init__.py", "plan_access.py",
                                                 "system_message_format.py", "i18n.py",
                                                 "congestion_policy.py")),
           *sorted((ROOT / "locales").glob("*.json"))]


if __name__ == "__main__":
    OUTPUT.parent.mkdir(exist_ok=True)
    with tar_open(OUTPUT, "w:gz") as archive:
        for path in SOURCES:
            if not path.is_file():
                raise SystemExit(f"Missing API source: {path}")
            archive.add(path, arcname=str(path.relative_to(ROOT)), recursive=False)
    print(f"Staged {len(SOURCES)} API source files: {OUTPUT}")
