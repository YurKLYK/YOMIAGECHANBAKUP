"""おひたしEdition の統合設定画面。

Tsukemonoモード専用。自動音量調整（ダッキング）・サーバー設定・
個人設定を1つの入口（ホーム）にまとめ、カテゴリを選ぶと同一
メッセージ内で各セクションへ切り替わる。各セクションの実体は
既存View（ダッキング設定 / サーバー設定 / 個人設定）を再利用し、
ここではナビゲーション（設定トップへの戻り導線）だけを足す。

権限: 自動音量調整とサーバー設定は管理者のみ、個人設定は本人のみ。
通常モードでは使わない。
"""
from __future__ import annotations

import discord

from src.custom_emojis import render as ui_emoji
from tsukemono.discord_adapter import (
    ducking_settings_embed,
    make_ducking_settings_view,
)

SECTIONS = ("home", "ducking", "server", "personal")
_ADMIN_SECTIONS = frozenset({"ducking", "server"})

_SECTION_LABELS = {
    "home": "設定トップ",
    "ducking": "自動音量調整",
    "server": "サーバー設定",
    "personal": "個人設定",
}
_SECTION_EMOJIS = {
    "home": "📋",
    "ducking": "🎚️",
    "server": "⚙️",
    "personal": "👤",
}
_SECTION_DESCRIPTIONS = {
    "ducking": "読み上げBot・人間の発話に合わせて音量を下げる設定",
    "server": "音量・入室通知・自動参加・ラジオ局など",
    "personal": "表示言語とメニューのショートカット",
}


def _mode_label(settings) -> str:
    mode = getattr(settings, "mode", "bot")
    return {
        "off": "OFF", "bot": "Botのみ",
        "human": "人間のみ", "both": "両方",
    }.get(mode, str(mode))


def unified_home_embed(ducking_settings, *, is_admin: bool):
    embed = discord.Embed(
        title="読み上げちゃん おひたしEdition β — 設定",
        description=(
            "自動音量調整・サーバー設定・個人設定をここにまとめました。"
            "変更したいカテゴリを選んでください。"
        ),
    )
    if ducking_settings is not None:
        embed.add_field(
            name="自動音量調整（ダッキング）",
            value=(
                f"{'ON' if ducking_settings.enabled else 'OFF'} / "
                f"対象: {_mode_label(ducking_settings)}"
                + ("" if is_admin else "（変更は管理者のみ）")
            ),
            inline=False,
        )
    embed.add_field(
        name="サーバー設定",
        value=(
            "言語 / 入室通知 / 自動参加 / 音量設定 / ラジオ局設定 / "
            "緊急地震速報 / 運営通知 / 音声トリガー・時報"
            + ("" if is_admin else "（変更は管理者のみ）")
        ),
        inline=False,
    )
    embed.add_field(
        name="個人設定",
        value="表示言語 / メニューのショートカット",
        inline=False,
    )
    return embed


def create_unified_settings(
    *,
    guild_id: int,
    user_id: int,
    is_admin: bool,
    ducking_settings,
    save_ducking_settings,
    on_ducking_changed=None,
    server_view_factory,
    personal_panel_factory,
    section: str = "home",
):
    """統合設定の (embed, view) を作る。

    ``server_view_factory(nav_items_factory)`` はサーバー設定Viewを、
    ``personal_panel_factory(nav_items_factory)`` は個人設定の
    (embed, view) を返す。``nav_items_factory()`` は各セクションに
    足すナビゲーションボタンのリストを返す。
    """
    if section not in SECTIONS:
        raise ValueError(f"unknown settings section: {section}")

    class UnifiedSettings:
        """セクション遷移の状態を持つ（View自体はセクションごとに作る）。"""

        def __init__(self):
            self.ducking_settings = ducking_settings
            self.section = section

        # -- navigation -------------------------------------------------
        def nav_items(self, current: str, row: int, targets=None):
            if targets is None:
                targets = ("home", "ducking", "server", "personal")
            items = []
            for target in targets:
                if target == current:
                    continue
                button = discord.ui.Button(
                    label=_SECTION_LABELS[target],
                    emoji=ui_emoji(_SECTION_EMOJIS[target]),
                    style=discord.ButtonStyle.secondary,
                    row=row,
                    disabled=(
                        target in _ADMIN_SECTIONS and not is_admin
                    ),
                )
                button.callback = self._make_nav_callback(target)
                items.append(button)
            return items

        def _make_nav_callback(self, target: str):
            async def _callback(interaction):
                await self.show(interaction, target)

            return _callback

        async def show(self, interaction, target: str):
            if interaction.user.id != user_id:
                await interaction.response.send_message(
                    "この設定画面は開いた本人だけが操作できます。",
                    ephemeral=True,
                )
                return
            if target in _ADMIN_SECTIONS and not is_admin:
                await interaction.response.send_message(
                    "管理者権限が必要です。", ephemeral=True
                )
                return
            embed, view = self.render(target)
            await interaction.response.edit_message(embed=embed, view=view)
            view.message = interaction.message

        # -- sections ---------------------------------------------------
        def render(self, target: str):
            self.section = target
            if target == "ducking":
                return self._render_ducking()
            if target == "server":
                return self._render_server()
            if target == "personal":
                return self._render_personal()
            return self._render_home()

        def _render_home(self):
            view = HomeView(self)
            return (
                unified_home_embed(
                    self.ducking_settings, is_admin=is_admin
                ),
                view,
            )

        def _render_ducking(self):
            async def _rebuild(interaction, new_settings):
                self.ducking_settings = new_settings
                embed, view = self._render_ducking()
                await interaction.response.edit_message(
                    embed=embed, view=view
                )
                view.message = interaction.message

            view = make_ducking_settings_view(
                guild_id=guild_id,
                settings=self.ducking_settings,
                save_settings=save_ducking_settings,
                on_settings_changed=on_ducking_changed,
                on_rebuild=_rebuild,
                nav_items=self.nav_items(
                    "ducking", row=3, targets=("home",)
                ),
            )
            return ducking_settings_embed(self.ducking_settings), view

        def _render_server(self):
            view = server_view_factory(
                lambda: self.nav_items("server", row=1)
            )
            embed = discord.Embed(
                title="読み上げちゃん おひたしEdition β — 設定 / サーバー設定",
                description=(
                    "変更したい項目を選んでください。"
                    "音声トリガーと時報もここで管理できます。"
                ),
            )
            return embed, view

        def _render_personal(self):
            embed, view = personal_panel_factory(
                lambda: self.nav_items("personal", row=0)
            )
            return embed, view

    class HomeView(discord.ui.View):
        def __init__(self, unified: UnifiedSettings):
            super().__init__(timeout=1800)
            self.unified = unified
            self.message = None
            select = discord.ui.Select(
                placeholder="設定カテゴリを選ぶ",
                options=[
                    discord.SelectOption(
                        label=_SECTION_LABELS[name],
                        value=name,
                        emoji=ui_emoji(_SECTION_EMOJIS[name]),
                        description=_SECTION_DESCRIPTIONS[name],
                    )
                    for name in ("ducking", "server", "personal")
                ],
                row=0,
            )
            select.callback = self._on_select
            self.add_item(select)
            for name in ("ducking", "server", "personal"):
                button = discord.ui.Button(
                    label=_SECTION_LABELS[name],
                    emoji=ui_emoji(_SECTION_EMOJIS[name]),
                    style=discord.ButtonStyle.primary,
                    row=1,
                    disabled=name in _ADMIN_SECTIONS and not is_admin,
                )
                button.callback = unified._make_nav_callback(name)
                self.add_item(button)

        async def _on_select(self, interaction):
            await self.unified.show(
                interaction, interaction.data["values"][0]
            )

        async def interaction_check(self, interaction) -> bool:
            if interaction.user.id == user_id:
                return True
            await interaction.response.send_message(
                "この設定画面は開いた本人だけが操作できます。",
                ephemeral=True,
            )
            return False

        async def on_timeout(self):
            for item in self.children:
                item.disabled = True
            if self.message is not None:
                try:
                    await self.message.edit(view=self)
                except discord.HTTPException:
                    pass

    unified = UnifiedSettings()
    return unified.render(section)
