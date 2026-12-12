"""Tsukemono Edition の音響特化 UI フィルタリングのテスト。"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord

from src import personal_settings_views, settings_views, voice_views
from src.menu_button_config import (
    BUTTON_LABELS, DEFAULT_BUTTON_ORDER, TSUKEMONO_DEFAULT_BUTTON_ORDER,
    TSUKEMONO_HIDDEN_MENU_BUTTONS, TSUKEMONO_HIDDEN_SETTING_VALUES,
    available_button_order, default_layout, setting_button_key,
    validate_layout, visible_setting_options,
)


def test_setting_options_filtered_only_in_tsukemono():
    normal = {option["value"] for option in visible_setting_options(False)}
    tsukemono = {option["value"] for option in visible_setting_options(True)}
    assert tsukemono == {
        "language", "join_notice", "autojoin", "mix", "radio", "eew",
        "notifications", "audio",
    }
    assert TSUKEMONO_HIDDEN_SETTING_VALUES <= normal
    assert not (TSUKEMONO_HIDDEN_SETTING_VALUES & tsukemono)


def test_menu_candidates_and_defaults():
    normal = available_button_order(False)
    tsukemono = available_button_order(True)
    assert "ducking_settings" not in normal
    assert "join" in normal and "web" in normal
    assert not (TSUKEMONO_HIDDEN_MENU_BUTTONS & set(tsukemono))
    assert "ducking_settings" in tsukemono
    for value in TSUKEMONO_HIDDEN_SETTING_VALUES:
        assert setting_button_key(value) not in tsukemono
    layout = default_layout(True)
    visible = [key for key in layout["order"] if key not in layout["hidden"]]
    assert visible == list(TSUKEMONO_DEFAULT_BUTTON_ORDER)
    normal_layout = default_layout(False)
    visible = [k for k in normal_layout["order"] if k not in normal_layout["hidden"]]
    assert set(visible) == set(DEFAULT_BUTTON_ORDER)


def test_saved_normal_layout_survives_tsukemono():
    saved = default_layout(False)
    converted = validate_layout(saved, tsukemono=True)
    assert not (TSUKEMONO_HIDDEN_MENU_BUTTONS & set(converted["order"]))
    assert "ducking_settings" in converted["order"]
    assert "ducking_settings" not in converted["hidden"]
    assert set(converted["order"]) == set(available_button_order(True))
    # Tsukemono で保存したレイアウトを通常モードで読んでも例外にしない
    # （必須ボタン不足として弾かれ、呼び出し側はデフォルトへ戻る）。
    try:
        validate_layout(converted, tsukemono=False)
    except ValueError:
        pass
    else:  # pragma: no cover
        raise AssertionError("normal mode must reject layout without join/web")


def _menu_view(monkeypatch, tsukemono):
    if tsukemono:
        monkeypatch.setenv("YOMIAGE_TSUKEMONO", "1")
    else:
        monkeypatch.delenv("YOMIAGE_TSUKEMONO", raising=False)
        monkeypatch.delenv("TSUKEMONO_EDITION", raising=False)
    noop = AsyncMock()
    return voice_views.create_command_menu_view(
        join=noop, leave=noop, normalize_read_text=lambda *a: "",
        ignore_check=lambda *a: False, schedule_play_text=lambda *a, **k: True,
        music_menu=noop, timer=noop, ambient_menu=noop,
        personal_settings=noop, settings=noop, help_callback=noop,
        music_mix_join=noop, status=noop, vote=noop,
        radio_start=noop, radio_listen=noop, radio_manage=noop,
        menu_customization=noop, ducking_settings=noop,
        show_settings=True, show_web_settings=True,
    )


def _button_labels(view):
    return [item.label for item in view.children
            if isinstance(item, discord.ui.Button) and item.label]


def _select_values(view):
    for item in view.children:
        if isinstance(item, discord.ui.Select):
            return [option.value for option in item.options]
    return []


def test_command_menu_tsukemono(monkeypatch):
    view = _menu_view(monkeypatch, True)
    labels = _button_labels(view)
    assert BUTTON_LABELS["join"] not in labels
    assert BUTTON_LABELS["say"] not in labels
    assert BUTTON_LABELS["web"] not in labels
    assert BUTTON_LABELS["vote"] not in labels
    assert "設定" in labels
    values = _select_values(view)
    assert "join" not in values and "say" not in values and "vote" not in values
    # 統合設定画面の入口だけを出し、個別の入口は出さない。
    assert "ducking_settings" in values
    assert "settings" not in values
    assert "personal_settings" not in values


def test_command_menu_normal_unchanged(monkeypatch):
    view = _menu_view(monkeypatch, False)
    labels = _button_labels(view)
    assert BUTTON_LABELS["join"] in labels
    assert "設定" not in labels
    assert "join" in _select_values(view)
    assert "settings" in _select_values(view)
    assert "personal_settings" in _select_values(view)


def test_stale_hidden_action_rejected(monkeypatch):
    view = _menu_view(monkeypatch, True)
    interaction = NS(
        guild=NS(id=1, voice_client=None), user=NS(id=42),
        response=NS(send_message=AsyncMock(), send_modal=AsyncMock()),
    )
    asyncio.run(view.menu_select.run_action(interaction, "say"))
    interaction.response.send_message.assert_awaited_once()
    interaction.response.send_modal.assert_not_awaited()


def test_settings_view_options(monkeypatch):
    monkeypatch.setenv("YOMIAGE_TSUKEMONO", "1")
    view = settings_views.create_settings_view(Mock(), [], AsyncMock())
    values = _select_values(view)
    assert set(values) == {o["value"] for o in visible_setting_options(True)}
    # Web ダッシュボードの URL ボタンも出さない。
    assert not any(
        isinstance(item, discord.ui.Button) and item.url
        for item in view.children
    )


def test_personal_panel_tsukemono(monkeypatch):
    monkeypatch.setenv("YOMIAGE_TSUKEMONO", "1")
    database = Mock()
    database.get_user_voice_settings.return_value = {
        "has_override": False, "speaker": 1, "speed": 1.0, "pitch": 0,
    }
    embed, view = personal_settings_views.create_personal_settings_panel(
        database, [], 1, 42,
    )
    labels = _button_labels(view)
    # 残るのはメニューボタン設定だけ（言語セレクトは別部品）。
    assert len(labels) == 1
    assert "話者" not in (embed.description or "")
    assert not embed.fields
