import re

from src.i18n import ui, ui_join


_DURATION_PATTERN = re.compile(r"(\d+(?:\.\d+)?)([smhd])")
_DURATION_MULTIPLIERS = {"s": 1, "m": 60, "h": 3600, "d": 86400}
_DEFAULT_MAX_SECONDS = 7 * 86400


def parse_timer_duration(value: str, max_seconds: int = _DEFAULT_MAX_SECONDS) -> int:
    """Parse a timer duration such as ``1h30m`` into seconds."""
    text = str(value).strip().lower()
    text = text.replace(ui("ui.0d7416e2e222"), "m")
    text = text.replace(ui("ui.09558b2cc685"), "h")
    text = text.replace(ui("ui.eb6aaba1a1ca"), "s")

    matches = _DURATION_PATTERN.findall(text)
    if not matches or ui_join("", (number + unit for number, unit in matches)) != text:
        raise ValueError(ui("ui.b5940e4cad9f"))

    seconds = sum(float(number) * _DURATION_MULTIPLIERS[unit] for number, unit in matches)
    if seconds <= 0 or seconds > max_seconds:
        raise ValueError(ui("ui.547de0d5e2b3"))
    return int(seconds)
