"""メニュー操作の一覧と、保存済みの個人レイアウトとの互換処理。"""

# サーバー設定の選択肢とメニューのショートカットボタンで共有する。
from src.custom_emojis import render as ui_emoji
from src.i18n import ui
from src.tsukemono_mode import tsukemono_mode


SETTING_OPTIONS = (
    {"label": ui("language.title"), "value": "language", "emoji": "🌐"},
    {'label': ui('ui.5d95a1639962'), 'value': 'tts_engine', 'emoji': '⚙️'},
    {'label': ui('ui.e4a6297f42ce'), 'value': 'voice', 'emoji': '🔊'},
    {'label': ui('ui.c5d927f2e6a5'), 'value': 'speech_volume', 'emoji': '🔊', 'description': ui('ui.4d8be5a7d226')},
    {'label': ui('ui.38ce0110f240'), 'value': 'join_notice', 'emoji': '🚪', 'description': ui('ui.a33624555dc3')},
    {'label': ui('ux.read_channel'), 'value': 'read_channel', 'emoji': '💬', 'description': ui('ux.read_channel_description')},
    {'label': ui('ui.d4eaeaf2517b'), 'value': 'autojoin', 'emoji': '🚪'},
    {'label': ui('ui.4367719b5ccb'), 'value': 'overlap', 'emoji': '⚡', 'description': ui('ui.7806fc889a23')},
    {'label': ui('ui.877908ded3ef'), 'value': 'voice_message', 'emoji': '🎙️', 'description': ui('ui.7806fc889a23')},
    {'label': ui('ui.c177eac81215'), 'value': 'message_sources', 'emoji': '💬'},
    {'label': ui('ui.e73fbbaf70da'), 'value': 'emoji_names', 'emoji': '😀', 'description': ui('ui.79790667d846')},
    {'label': ui('ui.3a91719fda29'), 'value': 'bert_pronunciation', 'emoji': '🧠', 'description': ui('ui.3d8fa6cc9c3e')},
    {'label': ui('ui.3196ce1c96de'), 'value': 'user_mute', 'emoji': '🔇'},
    {'label': ui('ui.489236d7d4ff'), 'value': 'mix', 'emoji': '🎚️', 'description': ui('ui.824ab53756b2')},
    {'label': 'ラジオ局設定', 'value': 'radio', 'emoji': '📻', 'description': '自分の局やサーバーのラジオ設定'},
    {'label': ui('ui.137fbb699704'), 'value': 'music_title', 'emoji': '🎶', 'description': ui('ui.97fb8684ba00')},
    {'label': ui('ui.a10dd0e36e88'), 'value': 'eew', 'emoji': '⚠️'},
    {'label': ui('ui.c65b02ce4252'), 'value': 'notifications', 'emoji': '📢', 'description': ui('ui.7753556a6fff')},
    {'label': ui('ui.45e061500a82'), 'value': 'dictionary', 'emoji': '📖'},
    {'label': ui('ui.8305972794b7'), 'value': 'global_dictionary', 'emoji': '🌐', 'description': ui('ui.6088580beb5f')},
    {'label': ui('ui.9753de7d5b83'), 'value': 'audio', 'emoji': '🎵', 'description': ui('ui.d4a1b7a99baf')},
    {'label': ui('ui.54b25f6a1e79'), 'value': 'pinned_menu', 'emoji': '📌', 'description': ui('ui.80aae87ae4c0')},
    {'label': ui('ui.4c241cbf12b9'), 'value': 'ccfolia', 'emoji': '🎲', 'description': ui('ui.a2b3788c5cdc')},
)

MENU_BUTTONS = {
    "language": (ui('ux.menu_language'), "🌐"),
    "join": (ui('ui.53f409a1be50'), "🔊"),
    "music": (ui('ui.7d85f040ddbe'), "🎵"),
    "ambient": ("環境音", "🎧"),
    "leave": (ui('ui.ed21379a122c'), "🚪"),
    "web": (ui('ui.77989624fbb8'), "🌐"),
    "say": (ui('ui.0aaeb3336848'), "💬"),
    "timer": (ui('ui.89c25303ace0'), "⏱️"),
    "letter": (ui('ui.88a02bb7cb50'), "📮"),
    "personal_settings": (ui('ui.2c99b40c734f'), "👤"),
    "settings": (ui('ui.44c803526d69'), "⚙️"),
    "help": (ui('ui.c38ffdc43144'), "❓"),
    "feedback": (ui('ui.cccb437dde5b'), "💭"),
}
MENU_BUTTONS.update({
    "menu_customization": ("ショートカット設定", "🎚️"),
    "music_mix_join": ("同時再生", "🎚️"),
    "status": ("現在の状態", "📋"),
    "radio_start": ("ラジオ", "📻"),
    "radio_listen": ("ラジオを聞く", "📻"),
    "radio_manage": ("自分の局を管理", "🎶"),
    "vote": ("投票特典", "✅"),
    # Tsukemono Edition 専用。通常モードでは候補にも出さない。
    # 統合設定画面（自動音量調整・サーバー設定・個人設定）の入口。
    "ducking_settings": ("設定", "⚙️"),
})
BUTTON_LABELS = {key: item[0] for key, item in MENU_BUTTONS.items()}
BUTTON_EMOJIS = {key: item[1] for key, item in MENU_BUTTONS.items()}
for option in SETTING_OPTIONS:
    BUTTON_LABELS[ui('ui.3c9bcd8196fe', v0=option['value'])] = ui('ui.2c465301480c', v0=option['label'])
    BUTTON_EMOJIS[ui('ui.3c9bcd8196fe', v0=option['value'])] = option['emoji']
ALL_BUTTON_ORDER = tuple(BUTTON_LABELS)
DEFAULT_BUTTON_ORDER = ("join", "music", "ambient", "music_mix_join", "radio_listen", "radio_start", "leave", "menu_customization", "web")
TSUKEMONO_DEFAULT_BUTTON_ORDER = ("music", "ambient", "music_mix_join", "radio_listen", "radio_start", "leave", "ducking_settings", "menu_customization")

# Tsukemono Edition では読み上げ前提の項目を出さない（候補からも除く）。
# サーバー設定・個人設定は統合設定画面（ducking_settings キー）に集約する
# ため、個別の入口ボタンも候補から除く。
TSUKEMONO_HIDDEN_MENU_BUTTONS = frozenset({
    "join", "say", "web", "vote", "settings", "personal_settings",
})
TSUKEMONO_HIDDEN_SETTING_VALUES = frozenset({
    "tts_engine", "voice", "speech_volume", "read_channel", "overlap",
    "voice_message", "message_sources", "emoji_names",
    "bert_pronunciation", "user_mute", "music_title", "dictionary",
    "global_dictionary", "pinned_menu", "ccfolia",
})


def _mode(tsukemono):
    return tsukemono_mode() if tsukemono is None else bool(tsukemono)


def setting_button_key(value):
    """サーバー設定ショートカットのボタンキー。"""
    return ui('ui.3c9bcd8196fe', v0=value)


def visible_setting_options(tsukemono=None):
    """現在のモードで表示してよいサーバー設定の選択肢。"""
    if not _mode(tsukemono):
        return SETTING_OPTIONS
    return tuple(
        option for option in SETTING_OPTIONS
        if option["value"] not in TSUKEMONO_HIDDEN_SETTING_VALUES
    )


def available_button_order(tsukemono=None):
    """現在のモードでショートカット候補にしてよいボタン一覧。"""
    if _mode(tsukemono):
        hidden = TSUKEMONO_HIDDEN_MENU_BUTTONS | {
            setting_button_key(value)
            for value in TSUKEMONO_HIDDEN_SETTING_VALUES
        }
        return tuple(key for key in ALL_BUTTON_ORDER if key not in hidden)
    return tuple(key for key in ALL_BUTTON_ORDER if key != "ducking_settings")


def default_button_order(tsukemono=None):
    if _mode(tsukemono):
        return TSUKEMONO_DEFAULT_BUTTON_ORDER
    return DEFAULT_BUTTON_ORDER


def default_layout(tsukemono=None):
    available = available_button_order(tsukemono)
    defaults = default_button_order(tsukemono)
    if _mode(tsukemono):
        # 音響系を先頭に寄せた並びをそのまま初期レイアウトにする。
        order = list(defaults) + [key for key in available if key not in defaults]
    else:
        order = list(available)
    return {"order": order,
            "hidden": [key for key in available if key not in defaults]}


def validate_layout(layout, tsukemono=None):
    if not isinstance(layout, dict) or set(layout) != {"order", "hidden"}:
        raise ValueError(ui('ui.47e089e2cd70'))
    order, hidden = layout["order"], layout["hidden"]
    if (
        not isinstance(order, list) or not isinstance(hidden, list)
        or not all(isinstance(key, str) for key in (*order, *hidden))
        or len(order) != len(set(order))
        or not set(order).issubset(ALL_BUTTON_ORDER)
        or len(hidden) != len(set(hidden))
        or not set(hidden).issubset(ALL_BUTTON_ORDER)
    ):
        raise ValueError(ui('ui.d69313b2048d'))
    available = available_button_order(tsukemono)
    if not _mode(tsukemono) and not {"join", "music", "leave", "web"}.issubset(order):
        raise ValueError(ui('ui.d69313b2048d'))
    # 別モードで保存されたレイアウトでも壊れないよう、現在のモードで
    # 使えないボタンは落とし、不足分は非表示の候補として末尾へ追加する。
    # ただし Tsukemono のダッキング設定だけは既存レイアウトでも見せる。
    kept_order = [key for key in order if key in available]
    kept_hidden = [key for key in hidden if key in available]
    missing = [key for key in available if key not in kept_order]
    return {"order": kept_order + missing,
            "hidden": kept_hidden + [
                key for key in missing
                if key not in kept_hidden and key != "ducking_settings"
            ]}


# 絵文字レンダラーへ渡すのは、Bot 側で定義した固定の記号だけにする。
_EMOJI_RENDERERS = {
    '📻': lambda: ui_emoji('📻'),
    '🎧': lambda: ui_emoji('🎧'),
    '🔊': lambda: ui_emoji('🔊'),
    '🎵': lambda: ui_emoji('🎵'),
    '🚪': lambda: ui_emoji('🚪'),
    '🌐': lambda: ui_emoji('🌐'),
    '💬': lambda: ui_emoji('💬'),
    '⏱️': lambda: ui_emoji('⏱️'),
    '📮': lambda: ui_emoji('📮'),
    '👤': lambda: ui_emoji('👤'),
    '⚙️': lambda: ui_emoji('⚙️'),
    '❓': lambda: ui_emoji('❓'),
    '💭': lambda: ui_emoji('💭'),
    '⚡': lambda: ui_emoji('⚡'),
    '🎙️': lambda: ui_emoji('🎙️'),
    '😀': lambda: ui_emoji('😀'),
    '🧠': lambda: ui_emoji('🧠'),
    '🔇': lambda: ui_emoji('🔇'),
    '🎚️': lambda: ui_emoji('🎚️'),
    '🎶': lambda: ui_emoji('🎶'),
    '⚠️': lambda: ui_emoji('⚠️'),
    '📢': lambda: ui_emoji('📢'),
    '📖': lambda: ui_emoji('📖'),
    '📌': lambda: ui_emoji('📌'),
    '🎲': lambda: ui_emoji('🎲'),
    '✅': lambda: ui_emoji('✅'),
    '📋': lambda: ui_emoji('📋'),
}


def button_emoji(action):
    return _EMOJI_RENDERERS[BUTTON_EMOJIS[action]]()
