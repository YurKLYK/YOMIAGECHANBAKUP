"""おひたしEdition 統合設定画面のテスト。"""
import asyncio
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from src import ohitashi_settings_views, personal_settings_views, settings_views
from src.menu_button_config import (
    BUTTON_LABELS, available_button_order, default_layout, validate_layout,
)
from tsukemono.settings import DuckingSettings


def _rows_ok(view):
    rows = {}
    for item in view.children:
        assert item.row is not None and 0 <= item.row <= 4
        rows.setdefault(item.row, []).append(item)
        if isinstance(item, (discord.ui.Select, discord.ui.UserSelect,
                             discord.ui.ChannelSelect)):
            assert len(rows[item.row]) == 1  # select fills its row
    assert all(len(items) <= 5 for items in rows.values())


def _labels(view):
    return [getattr(item, "label", None) for item in view.children]


def _factories(monkeypatch):
    monkeypatch.setenv("YOMIAGE_TSUKEMONO", "1")
    database = Mock()
    database.get_user_voice_settings.return_value = {
        "has_override": False, "speaker": 1, "speed": 1.0, "pitch": 0,
    }

    def server_factory(nav):
        return settings_views.create_settings_view(
            database, [], AsyncMock(), nav_items_factory=nav)

    def personal_factory(nav):
        return personal_settings_views.create_personal_settings_panel(
            database, [], 1, 42, nav_items_factory=nav)

    return server_factory, personal_factory


def _unified(monkeypatch, *, is_admin=True, section="home"):
    server_factory, personal_factory = _factories(monkeypatch)
    return ohitashi_settings_views.create_unified_settings(
        guild_id=1, user_id=42, is_admin=is_admin,
        ducking_settings=DuckingSettings(mode="both",
                                         target_bot_ids=(999,)),
        save_ducking_settings=lambda g, s: None,
        server_view_factory=server_factory,
        personal_panel_factory=personal_factory,
        section=section,
    )


def _interaction(user_id=42):
    return NS(
        guild=NS(id=1), user=NS(id=user_id), message=NS(),
        data={"values": ["ducking"]},
        response=NS(edit_message=AsyncMock(), send_message=AsyncMock()),
    )


def test_home_aggregates_categories(monkeypatch):
    embed, view = _unified(monkeypatch)
    _rows_ok(view)
    text = " ".join([embed.title or ""]
                    + [f"{f.name} {f.value}" for f in embed.fields])
    assert "自動音量調整" in text
    assert "サーバー設定" in text
    assert "個人設定" in text
    assert "ui." not in text
    labels = _labels(view)
    for label in ("自動音量調整", "サーバー設定", "個人設定"):
        assert label in labels
    selects = [i for i in view.children
               if isinstance(i, discord.ui.Select)]
    assert [o.value for o in selects[0].options] == [
        "ducking", "server", "personal"]


def test_home_non_admin_gates_admin_categories(monkeypatch):
    _embed, view = _unified(monkeypatch, is_admin=False)
    buttons = {i.label: i for i in view.children
               if isinstance(i, discord.ui.Button)}
    assert buttons["自動音量調整"].disabled
    assert buttons["サーバー設定"].disabled
    assert not buttons["個人設定"].disabled
    # Select 経由でも管理者カテゴリは開けない。
    select = next(i for i in view.children
                  if isinstance(i, discord.ui.Select))
    interaction = _interaction()
    asyncio.run(select.callback(interaction))
    interaction.response.send_message.assert_awaited_once()
    interaction.response.edit_message.assert_not_awaited()


def test_ducking_section_has_nav_and_selects(monkeypatch):
    embed, view = _unified(monkeypatch, section="ducking")
    _rows_ok(view)
    labels = _labels(view)
    assert "設定トップ" in labels
    assert any(isinstance(i, discord.ui.UserSelect) for i in view.children)
    assert any(isinstance(i, discord.ui.ChannelSelect)
               for i in view.children)
    # 人間適用先は1ボタンに集約され、現在値がラベルに出る。
    assert "人間適用先: 両方" in labels
    text = " ".join(f"{f.name} {f.value}" for f in embed.fields)
    assert "録音・文字起こし" in text  # privacy notice (mode=both)


def test_server_section_has_eight_items_and_nav(monkeypatch):
    _embed, view = _unified(monkeypatch, section="server")
    _rows_ok(view)
    select = next(i for i in view.children
                  if isinstance(i, discord.ui.Select))
    assert {o.value for o in select.options} == {
        "language", "join_notice", "autojoin", "mix", "radio", "eew",
        "notifications", "audio",
    }
    labels = _labels(view)
    for label in ("設定トップ", "自動音量調整", "個人設定"):
        assert label in labels


def test_personal_section_has_nav(monkeypatch):
    _embed, view = _unified(monkeypatch, section="personal")
    _rows_ok(view)
    labels = _labels(view)
    for label in ("設定トップ", "自動音量調整", "サーバー設定"):
        assert label in labels


def test_category_navigation_edits_same_message(monkeypatch):
    _embed, view = _unified(monkeypatch)
    button = next(i for i in view.children
                  if getattr(i, "label", None) == "サーバー設定")
    interaction = _interaction()
    asyncio.run(button.callback(interaction))
    interaction.response.edit_message.assert_awaited_once()
    kwargs = interaction.response.edit_message.await_args.kwargs
    assert "サーバー設定" in kwargs["embed"].title
    _rows_ok(kwargs["view"])
    # 戻り導線でホームへ戻れる。
    back = next(i for i in kwargs["view"].children
                if getattr(i, "label", None) == "設定トップ")
    interaction2 = _interaction()
    asyncio.run(back.callback(interaction2))
    kwargs2 = interaction2.response.edit_message.await_args.kwargs
    assert kwargs2["embed"].title.endswith("— 設定")


def test_other_user_cannot_operate(monkeypatch):
    _embed, view = _unified(monkeypatch)
    interaction = _interaction(user_id=7)
    assert asyncio.run(view.interaction_check(interaction)) is False
    interaction.response.send_message.assert_awaited_once()


def test_unknown_section_rejected(monkeypatch):
    with pytest.raises(ValueError):
        _unified(monkeypatch, section="nope")


def test_menu_candidates_unified_only_in_tsukemono():
    tsukemono = available_button_order(True)
    assert "ducking_settings" in tsukemono
    assert "settings" not in tsukemono
    assert "personal_settings" not in tsukemono
    assert BUTTON_LABELS["ducking_settings"] == "設定"
    normal = available_button_order(False)
    assert "settings" in normal and "personal_settings" in normal
    assert "ducking_settings" not in normal
    # 旧レイアウト（settings/personal_settings入り）でも壊れない。
    saved = default_layout(False)
    converted = validate_layout(saved, tsukemono=True)
    assert "settings" not in converted["order"]
    assert "personal_settings" not in converted["order"]
    assert "ducking_settings" in converted["order"]
    assert "ducking_settings" not in converted["hidden"]
