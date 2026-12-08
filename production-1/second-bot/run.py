"""Start a separate Discord application using the shared bot implementation."""

import os
import runpy
import sys
from pathlib import Path
from dotenv import dotenv_values, load_dotenv


HERE = Path(__file__).resolve().parent
PROJECT_ROOT = HERE.parent
ENV_FILE = HERE / ".env"


def main() -> None:
    if not ENV_FILE.is_file():
        raise SystemExit("second-bot/.env を .env.example から作成してください。")
    values = dotenv_values(ENV_FILE)
    for key in ("DISCORD_ACCESS_TOKEN", "DISCORD_APPLICATION_ID", "CONTROL_API_SECRET"):
        value = (values.get(key) or "").strip()
        if not value or value.startswith("replace-"):
            raise SystemExit(f"second-bot/.env の {key} を設定してください。")
        if key == "CONTROL_API_SECRET" and len(value) < 32:
            raise SystemExit("CONTROL_API_SECRET は32文字以上を設定してください。")
    endpoint = (values.get("CONTROL_API_URL") or "").strip().rstrip("/")
    if endpoint != "http://127.0.0.1:8767":
        raise SystemExit("CONTROL_API_URL はローカルFastAPI (http://127.0.0.1:8767) を指定してください。")
    truthy = {"1", "true", "yes", "on"}
    if (values.get("CONTROL_API_ENABLED") or "").strip().lower() not in truthy:
        raise SystemExit("CONTROL_API_ENABLED=true を設定してください。")
    if (values.get("CONTROL_API_ENTITLEMENTS_ONLY") or "").strip().lower() not in truthy:
        raise SystemExit("CONTROL_API_ENTITLEMENTS_ONLY=true を設定してください。")
    primary_values = dotenv_values(PROJECT_ROOT / ".env")
    if values["DISCORD_APPLICATION_ID"] == primary_values.get("DISCORD_APPLICATION_ID"):
        raise SystemExit("別のDiscordアプリケーションIDを指定してください。")
    if values["DISCORD_ACCESS_TOKEN"] == primary_values.get("DISCORD_ACCESS_TOKEN"):
        raise SystemExit("別のDiscord Botトークンを指定してください。")

    load_dotenv(ENV_FILE, override=True)
    os.environ["YOMIAGE_ENV_FILE"] = str(ENV_FILE)
    os.environ["YOMIAGE_RUNTIME_DIR"] = str(HERE)
    sys.path.insert(0, str(PROJECT_ROOT))
    os.chdir(PROJECT_ROOT)
    runpy.run_path(str(PROJECT_ROOT / "main.py"), run_name="__main__")


if __name__ == "__main__":
    main()
