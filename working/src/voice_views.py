import sys

import discord

from src.custom_emojis import render as ui_emoji
from src.i18n import ui, ui_send, locale_context
from src.menu_button_config import (
    BUTTON_LABELS, TSUKEMONO_HIDDEN_MENU_BUTTONS,
    TSUKEMONO_HIDDEN_SETTING_VALUES, available_button_order, button_emoji,
    default_button_order, validate_layout,
)
from src.tsukemono_mode import tsukemono_mode


def create_command_menu_view(
    *,
    join,
    leave,
    normalize_read_text,
    ignore_check,
    schedule_play_text,
    music_menu,
    timer,
    ambient_menu=None,
    personal_settings,
    settings,
    help_callback,
    music_mix_join=None,
    status=None,
    vote=None,
    feedback=None,
    radio_start=None,
    radio_listen=None,
    radio_manage=None,
    letter_menu=None,
    settings_action=None,
    menu_customization=None,
    personal_menu=None,
    ducking_settings=None,
    show_settings=False,
    show_personal_settings=True,
    show_say=True,
    show_feedback=None,
    confirm_reading_switch=None,
    menu_custom_id="yomiage_command_menu_v1",
    show_web_settings=False,
    button_layout=None,
    owner_id=None,
    owner_guild_id=None,
) -> discord.ui.View:
    """操作メニューとその Modal を、渡されたコマンドへ接続する。"""
    tsukemono = tsukemono_mode()
    if tsukemono:
        # 読み上げ前提の入口は Tsukemono では出さない（古い部品対策は
        # run_action 側でも行う）。
        show_say = False
        show_web_settings = False
        vote = None
        confirm_reading_switch = False

    if button_layout is not None:
        button_layout = validate_layout(button_layout)
        if owner_id is None:
            raise ValueError(ui('ui.25ac7ea6ac49'))
    if owner_id is not None:
        menu_custom_id = ui('ui.8fe2a6488870', v0=menu_custom_id, v1=owner_id)

    if show_feedback is None:
        show_feedback = show_personal_settings
    if show_feedback and feedback is None:
        from src.cogs.feedback_cog import open_feedback_modal

        feedback = open_feedback_modal

    def is_music_mode(interaction):
        if confirm_reading_switch is not None:
            return bool(confirm_reading_switch)
        runtime = sys.modules.get("__main__")
        return bool(
            runtime is not None
            and interaction.guild is not None
            and interaction.guild.id in getattr(runtime, "music_mode_guilds", set())
        )

    class MenuSpeakModal(discord.ui.Modal, title=ui('ui.0aaeb3336848')):
        text = discord.ui.TextInput(
            label=ui('ui.909c00224387'),
            style=discord.TextStyle.paragraph,
            max_length=500,
        )

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            if interaction.guild is None or interaction.guild.voice_client is None:
                await ui_send(interaction.response.send_message, ui('ui.b9385ac116f1'), ephemeral=True)
                return
            content = normalize_read_text(
                str(self.text.value), interaction.guild.id, interaction.user.id
            )
            if ignore_check(content):
                await ui_send(interaction.response.send_message, ui('ui.b4860f6923ad'), ephemeral=True)
                return
            if not schedule_play_text(interaction.guild, content, user_id=interaction.user.id):
                await ui_send(interaction.response.send_message, ui('ui.9351cf6e8dd0'), ephemeral=True)
                return
            await ui_send(interaction.response.send_message, ui('ui.a53a2f597648'), ephemeral=True)

    class MenuTimerCreateModal(discord.ui.Modal, title=ui('ui.050598955bd9')):
        duration = discord.ui.TextInput(
            label=ui('ui.09558b2cc685'),
            placeholder=ui('ui.d74cc18f811e'),
            max_length=30,
        )
        label = discord.ui.TextInput(
            label=ui('ui.7296cbf4078f'),
            placeholder=ui('ui.e0b09aa944c2'),
            required=False,
            max_length=50,
        )
        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            duration = str(self.duration.value).strip()
            label = str(self.label.value).strip() or None
            await timer(interaction, duration, label)

    class MenuTimerCancelModal(discord.ui.Modal, title=ui('ui.6be6f33e09ac')):
        timer_id = discord.ui.TextInput(
            label=ui('ui.5a22bedd803a'),
            placeholder=ui('ui.cac4bf5074f5'),
            max_length=10,
        )

        @locale_context
        async def on_submit(self, interaction: discord.Interaction):
            try:
                timer_id = int(str(self.timer_id.value).strip())
            except ValueError:
                await ui_send(interaction.response.send_message, ui('ui.5442ea69d271'), ephemeral=True)
                return
            await timer(interaction, cancel=timer_id)

    class TimerPanelView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=600)

        @discord.ui.button(label=ui('ui.aec344de806d'), emoji=ui_emoji("➕"), style=discord.ButtonStyle.success)
        @locale_context
        async def create(self, interaction: discord.Interaction, _button):
            await ui_send(interaction.response.send_modal, MenuTimerCreateModal())

        @discord.ui.button(label=ui('ui.8dd9980a93bd'), emoji=ui_emoji("📋"), style=discord.ButtonStyle.secondary)
        @locale_context
        async def list(self, interaction: discord.Interaction, _button):
            await timer(interaction)

        @discord.ui.button(label=ui('ui.269b0f92e460'), emoji=ui_emoji("🗑️"), style=discord.ButtonStyle.danger)
        @locale_context
        async def cancel(self, interaction: discord.Interaction, _button):
            await ui_send(interaction.response.send_modal, MenuTimerCancelModal())

    class ReadingSwitchConfirmView(discord.ui.View):
        def __init__(self, user_id):
            super().__init__(timeout=60)
            self.user_id = user_id

        @locale_context
        async def interaction_check(self, interaction: discord.Interaction):
            if interaction.user.id != self.user_id:
                await ui_send(interaction.response.send_message, ui('ui.ecc5db284f22'), ephemeral=True)
                return False
            return True

        @discord.ui.button(
            label=ui('ui.595b2c95f60e'),
            emoji=ui_emoji("🔊"),
            style=discord.ButtonStyle.danger,
        )
        @locale_context
        async def confirm(self, interaction: discord.Interaction, _button):
            await join(interaction, None)

        @discord.ui.button(label=ui('ui.18ca8614b70f'), style=discord.ButtonStyle.secondary)
        @locale_context
        async def cancel(self, interaction: discord.Interaction, _button):
            await ui_send(interaction.response.edit_message, content=ui('ui.d6e31a778e2a'), view=None)

    class MenuSelect(discord.ui.Select):
        def __init__(self):
            options = [
                discord.SelectOption(label=ui('ui.6376c974631e'), value="music", emoji=ui_emoji("🎵"), description=ui('ui.2624b282337c')),
                discord.SelectOption(label=ui('ui.89c25303ace0'), value="timer", emoji=ui_emoji("⏱️"), description=ui('ui.1cee86443891')),
                discord.SelectOption(label=ui('ui.c38ffdc43144'), value="help", emoji=ui_emoji("❓"), description=ui('ui.5167f3ae0597')),
                discord.SelectOption(label=ui('ui.ed21379a122c'), value="leave", emoji=ui_emoji("🚪"), description=ui('ui.7884c719520d')),
            ]
            if not tsukemono:
                options.insert(0, discord.SelectOption(
                    label=(
                        ui('ui.d6cf4c124398')
                        if confirm_reading_switch
                        else ui('ui.53f409a1be50')
                    ),
                    value="join",
                    emoji=ui_emoji("🔊"),
                    description=(
                        ui('ui.ebe78ca30eaa')
                        if confirm_reading_switch
                        else ui('ui.26de45791cf1')
                    ),
                ))
            if ambient_menu is not None:
                options.insert(2, discord.SelectOption(label="環境音", value="ambient", emoji=ui_emoji("🎧"),
                    description="環境音・プリセット・ランダム再生"))
            if music_mix_join is not None:
                options.insert(2, discord.SelectOption(
                    label="同時再生" if tsukemono else "音楽と読み上げを同時再生",
                    value="music_mix_join",
                    emoji=ui_emoji("🎚️"),
                    description=(
                        "参加中のVCで音楽と環境音を同時に再生"
                        if tsukemono else "参加中のVCで音楽と読み上げを同時に再生"
                    ),
                ))
            if status is not None:
                options.insert(0, discord.SelectOption(
                    label="現在の状態", value="status", emoji=ui_emoji("📋"),
                    description=(
                        "接続先・再生状態・ダッキング状態を確認"
                        if tsukemono else "接続先・再生モード・曲・読み上げ先を確認"
                    ),
                ))
            if letter_menu is not None:
                options.insert(3, discord.SelectOption(
                    label=ui('ui.88a02bb7cb50'), value="letter", emoji=ui_emoji("📮"),
                    description=ui('ui.4a34c56107cd'),
                ))
            for callback, value, label, description in (
                (radio_start, "radio_start", "ラジオ", "放送・視聴・退出を操作"),
                (radio_listen, "radio_listen", "ラジオを聞く", "放送中の局を選んで参加中VCで聞く"),
                (radio_manage, "radio_manage", "自分の局を管理", "音楽ラジオ局の作成・リンク変更・削除"),
            ):
                if callback is not None:
                    options.insert(-2, discord.SelectOption(
                        label=label, value=value, emoji=ui_emoji("📻"), description=description,
                    ))
            if vote is not None:
                options.insert(-1, discord.SelectOption(
                    label="投票特典", value="vote", emoji=ui_emoji("✅"),
                    description="現在の特典を確認して投票する",
                ))
            if show_say:
                options.insert(
                    1,
                    discord.SelectOption(
                        label=ui('ui.0aaeb3336848'), value="say", emoji=ui_emoji("💬"), description=ui('ui.165995f3e710')
                    ),
                )
            if show_personal_settings and not tsukemono:
                options.insert(
                    -2,
                    discord.SelectOption(
                        label=ui('ui.2c99b40c734f'),
                        value="personal_settings",
                        emoji=ui_emoji("👤"),
                        description=ui('ui.18ced470181a'),
                    ),
                )
            if menu_customization is not None:
                options.insert(-2, discord.SelectOption(
                    label="ショートカット設定", value="menu_customization", emoji=ui_emoji("🎚️"),
                    description="メニューのボタンを表示・非表示・並べ替え",
                ))
            if personal_menu is not None:
                options.insert(-2, discord.SelectOption(
                    label="自分用パネルを開く", value="personal_menu", emoji=ui_emoji("👤"),
                    description="保存したショートカットの並びで操作",
                ))
            if tsukemono and ducking_settings is not None:
                # 統合設定画面（自動音量調整・サーバー設定・個人設定）。
                options.insert(-2, discord.SelectOption(
                    label="設定", value="ducking_settings",
                    emoji=ui_emoji("⚙️"),
                    description="自動音量調整・サーバー設定・個人設定をまとめて変更",
                ))
            if show_settings and not tsukemono:
                options.insert(
                    -2 if show_personal_settings else -1,
                    discord.SelectOption(
                        label=ui('ui.44c803526d69'),
                        value="settings",
                        emoji=ui_emoji("⚙️"),
                        description="サーバー設定・自分のラジオ局設定",
                    ),
                )
            if show_feedback and feedback is not None:
                options.insert(
                    -1,
                    discord.SelectOption(
                        label=ui('ui.cccb437dde5b'),
                        value="feedback",
                        emoji=ui_emoji("💭"),
                        description=ui('ui.9fcfbecab78f'),
                    ),
                )
            options.append(discord.SelectOption(
                label=ui('ux.menu_language'), value="language", emoji=ui_emoji("🌐"),
            ))
            super().__init__(
                placeholder=(
                    ui('ui.0fbdfe78d73a')
                    if show_settings
                    else ui('ui.09823292f22a')
                ),
                min_values=1,
                max_values=1,
                options=options,
                custom_id=menu_custom_id,
            )

        @locale_context
        async def callback(self, interaction: discord.Interaction):
            await self.run_action(interaction, self.values[0])

        @locale_context
        async def run_action(self, interaction: discord.Interaction, action: str):
            if tsukemono and (
                # settings / personal_settings は統合設定画面へ寄せるため
                # ここでは弾かない（下の分岐で処理する）。
                action in TSUKEMONO_HIDDEN_MENU_BUTTONS
                - {"settings", "personal_settings"}
                or (
                    action.startswith("setting:")
                    and action.removeprefix("setting:")
                    in TSUKEMONO_HIDDEN_SETTING_VALUES
                )
            ):
                await ui_send(
                    interaction.response.send_message,
                    "この機能はおひたしEditionでは使えません。",
                    ephemeral=True,
                )
                return
            if action == "ducking_settings" and ducking_settings is not None:
                await ducking_settings(interaction)
            elif (
                tsukemono and ducking_settings is not None
                and action in ("settings", "personal_settings")
            ):
                # 統合前の古い部品からの操作も統合設定画面へ寄せる。
                await ducking_settings(interaction)
            elif action == "language":
                if interaction.guild is not None and interaction.user.guild_permissions.administrator:
                    from src.language_views import open_server_language
                    await open_server_language(interaction)
                else:
                    from src.language_views import LanguageView
                    await ui_send(interaction.response.send_message,
                                  ui('language.personal_open'),
                                  view=LanguageView(personal=True, owner_id=interaction.user.id),
                                  ephemeral=True)
            elif action == "join":
                if is_music_mode(interaction):
                    await ui_send(interaction.response.send_message, ui('ui.adf522889c60'), view=ReadingSwitchConfirmView(interaction.user.id), ephemeral=True)
                else:
                    await join(interaction, None)
            elif action == "leave":
                await leave(interaction)
            elif action == "say":
                await ui_send(interaction.response.send_modal, MenuSpeakModal())
            elif action == "music":
                await music_menu(interaction)
            elif action == "ambient" and ambient_menu is not None:
                await ambient_menu(interaction)
            elif action == "music_mix_join" and music_mix_join is not None:
                await music_mix_join(interaction)
            elif action == "status" and status is not None:
                await status(interaction)
            elif action == "letter" and letter_menu is not None:
                await letter_menu(interaction)
            elif action == "radio_start" and radio_start is not None:
                await radio_start(interaction)
            elif action == "radio_listen" and radio_listen is not None:
                await radio_listen(interaction)
            elif action == "radio_manage" and radio_manage is not None:
                await radio_manage(interaction)
            elif action == "vote" and vote is not None:
                await vote(interaction)
            elif action == "timer":
                await ui_send(interaction.response.send_message, ui('ui.85d8ea9ad466'), view=TimerPanelView(), ephemeral=True)
            elif action == "personal_settings":
                await personal_settings(interaction)
            elif action == "menu_customization" and menu_customization is not None:
                await menu_customization(interaction)
            elif action == "personal_menu" and personal_menu is not None:
                await personal_menu(interaction)
            elif action == "settings" or action.startswith("setting:"):
                if action == "settings":
                    await settings(interaction)
                    return
                if action == "setting:language":
                    from src.language_views import open_server_language
                    await open_server_language(interaction)
                    return
                if interaction.guild is None or not interaction.user.guild_permissions.administrator:
                    await ui_send(interaction.response.send_message, ui('ui.f6f338f1b7e8'), ephemeral=True)
                    return
                if settings_action is not None:
                    await settings_action(interaction, action.removeprefix("setting:"))
                else:
                    await ui_send(interaction.response.send_message, ui('ui.3e1a99e3b8a7'), ephemeral=True)
            elif action == "feedback":
                await feedback(interaction)
            else:
                await help_callback(interaction)

    class CommandMenuView(discord.ui.View):
        def __init__(self):
            super().__init__(timeout=600 if owner_id is not None else None)
            self.menu_select = MenuSelect()
            self.message = None
            self.page = 0
            self.render_buttons()

        def render_buttons(self):
            self.clear_items()
            self.add_item(self.menu_select)
            controls = {
                "join": (ui('ui.60ae149f9f55') if confirm_reading_switch else ui('ui.53f409a1be50'), ui_emoji("🔊"), discord.ButtonStyle.success),
                "music": (ui('ui.7d85f040ddbe'), ui_emoji("🎵"), discord.ButtonStyle.primary),
                "leave": (ui('ui.ed21379a122c'), ui_emoji("🚪"), discord.ButtonStyle.secondary),
            }
            order = button_layout["order"] if button_layout is not None else default_button_order()
            hidden = button_layout["hidden"] if button_layout is not None else ()
            available = available_button_order()
            visible = [action for action in order
                       if action in available and action not in hidden
                       and (action != "web" or show_web_settings)]
            for action, callback in (("radio_start", radio_start), ("radio_listen", radio_listen), ("radio_manage", radio_manage)):
                if callback is not None and action not in visible and action not in hidden:
                    visible.append(action)
            visible = [action for action in visible if not (
                (action == "music_mix_join" and music_mix_join is None)
                or (action == "ambient" and ambient_menu is None)
                or (action == "status" and status is None)
                or (action == "vote" and vote is None)
                or (action == "radio_start" and radio_start is None)
                or (action == "radio_listen" and radio_listen is None)
                or (action == "radio_manage" and radio_manage is None)
                or (action == "menu_customization" and menu_customization is None)
                or (action == "ducking_settings" and ducking_settings is None)
            )]
            page_size = 15 if len(visible) > 20 else 20
            self.page_count = max(1, (len(visible) + page_size - 1) // page_size)
            self.page = min(self.page, self.page_count - 1)
            self._add_shortcut_buttons(visible, page_size, controls)
            self._add_page_buttons()

        def _add_shortcut_buttons(self, visible, page_size, controls):
            row_counts = [0, 0, 0, 0, 0]
            for index, action in enumerate(visible[self.page * page_size:(self.page + 1) * page_size]):
                preferred = (1 + index // 5 if button_layout is not None else
                             (2 if action.startswith("radio_") or action == "web" else 1))
                # A select fills row 0. Reserve row 4 for navigation on a
                # paginated menu, then spill shortcuts into the next free row.
                row = next((candidate for candidate in range(preferred, 4 if self.page_count > 1 else 5)
                            if row_counts[candidate] < 5), None)
                if row is None:
                    raise ValueError("Menu shortcuts exceed Discord's five-row component limit")
                if action == "web":
                    if show_web_settings:
                        self.add_item(discord.ui.Button(
                            label=ui('ui.77989624fbb8'), emoji=ui_emoji("🌐"),
                            url="https://yomiagechan.party/dashboard/",
                            row=row,
                        ))
                        row_counts[row] += 1
                    continue
                label, emoji, style = controls.get(action, (
                    BUTTON_LABELS[action], button_emoji(action), discord.ButtonStyle.secondary
                ))
                button = discord.ui.Button(label=label, emoji=emoji, style=style, row=row,
                                           custom_id=f"{menu_custom_id}:{action}")

                @locale_context
                async def on_click(interaction, selected=action):
                    await self.menu_select.run_action(interaction, selected)

                button.callback = on_click
                self.add_item(button)
                row_counts[row] += 1


        def _add_page_buttons(self):
            if self.page_count > 1:
                for direction, label, disabled in (
                    (-1, ui('ui.a849dd7dfb66'), self.page == 0),
                    (1, ui('ui.d87dd927620f'), self.page == self.page_count - 1),
                ):
                    button = discord.ui.Button(
                        label=ui('ui.e05ad59e9925', v0=label, v1=self.page + 1, v2=self.page_count), row=4,
                        disabled=disabled, custom_id=f"{menu_custom_id}:page:{direction}",
                    )
                    @locale_context
                    async def turn(interaction, step=direction):
                        if not await self.interaction_check(interaction):
                            return
                        self.page = max(0, min(self.page_count - 1, self.page + step))
                        self.render_buttons()
                        await ui_send(interaction.response.edit_message, view=self)
                    button.callback = turn
                    self.add_item(button)

        @locale_context
        async def interaction_check(self, interaction):
            if owner_id is not None and (
                interaction.user.id != owner_id
                or (owner_guild_id is not None and (
                    interaction.guild is None or interaction.guild.id != owner_guild_id
                ))
            ):
                await ui_send(interaction.response.send_message, ui('ui.2e7a36540d89'), ephemeral=True)
                return False
            return True

        async def on_timeout(self):
            for item in self.children:
                if not isinstance(item, discord.ui.Button) or item.url is None:
                    item.disabled = True
            if self.message is not None:
                try:
                    await ui_send(self.message.edit, view=self)
                except discord.HTTPException:
                    pass

    return CommandMenuView()
