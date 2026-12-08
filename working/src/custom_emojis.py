"""Resolve built-in UI icons to the current Discord application's emoji IDs.

Only literal, bot-authored text calls render(); user content is never rewritten.
Unknown applications and missing icons retain their Unicode fallback.
"""

import json
import os
import re
from functools import lru_cache
from pathlib import Path

from dotenv import dotenv_values

_ROOT = Path(__file__).resolve().parent.parent
_DATA = json.loads(Path(__file__).with_name('custom_emoji_profiles.json').read_text())
_NAMES = _DATA['unicode_names']
_PATTERN = re.compile('|'.join(re.escape(s) + '\ufe0f?' for s in sorted(_NAMES, key=len, reverse=True)))


@lru_cache(maxsize=1)
def _profile():
    if os.getenv('YOMIAGE_CUSTOM_EMOJIS_ENABLED', 'true').lower() in {'0', 'false', 'off', 'no'}:
        return {}
    application_id = os.getenv('DISCORD_APPLICATION_ID')
    if application_id is None:
        env_file = Path(os.getenv('YOMIAGE_ENV_FILE', str(_ROOT / '.env')))
        application_id = dotenv_values(env_file).get('DISCORD_APPLICATION_ID', '')
    return _DATA['applications'].get(str(application_id).strip(), {})


def render(text: str) -> str:
    """Render built-in literal icons as mentions, retaining unsupported glyphs."""
    profile = _profile()
    if not profile:
        return text

    def replace(match):
        name = _NAMES[match.group().replace('\ufe0f', '')]
        emoji_id = profile.get(name)
        return f'<:{name}:{emoji_id}>' if emoji_id else match.group()

    return _PATTERN.sub(replace, text)
