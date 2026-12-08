import ast
import json
from pathlib import Path

from src import custom_emojis
from src.menu_button_config import BUTTON_EMOJIS


def test_ambient_icons_exist_for_both_bot_applications():
    source = Path(__file__).resolve().parents[1] / "src" / "ambient_views.py"
    tree = ast.parse(source.read_text())
    icons = {BUTTON_EMOJIS["ambient"]}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "ui_emoji":
            if node.args and isinstance(node.args[0], ast.Constant):
                icons.add(node.args[0].value)
    # Layer controls keep their fixed icons in a tuple before calling ui_emoji.
    icons.update(("🔊", "🎚️", "🔇", "⏯️", "⏳", "🗑️"))
    data = json.loads(Path(custom_emojis.__file__).with_name("custom_emoji_profiles.json").read_text())
    for icon in icons:
        name = data["unicode_names"].get(icon.replace("\ufe0f", ""))
        assert name, icon
        for application, profile in data["applications"].items():
            assert profile.get(name), (application, icon)
