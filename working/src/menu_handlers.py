"""公開・固定・永続メニューを生成し、既存の操作に接続する。"""
import asyncio
import logging
import sqlite3

import discord

from src.i18n import ui, ui_send, locale_context
from src.tsukemono_mode import tsukemono_mode


logger = logging.getLogger(__name__)
SECOND_BOT_INVITE_URL = "https://discord.com/oauth2/authorize?client_id=1563048922199359589"


def _congestion_notice(snapshot, application_id):
    """Offer another instance only when this instance has measured congestion."""
    if str(application_id) == "1563048922199359589" or not isinstance(snapshot, dict):
        return ""
    if snapshot.get("mode") not in {"MONITOR", "DRY_RUN", "ACTIVE"}:
        return ""
    if snapshot.get("state") not in {"CONGESTED", "CRITICAL"}:
        return ""
    return f"混雑を検知しました。2号機なら空いている可能性があります：{SECOND_BOT_INVITE_URL}"


def _menu_mode(interaction, music_mode_guilds, mixed_mode_guilds, *, pinned):
    """接続状態に応じた表示文を返す。固定メニューは短い表記を使う。"""
    guild = interaction.guild
    voice_client = guild.voice_client if guild is not None else None
    if voice_client is None or not voice_client.is_connected():
        return ui('ui.7ea46c0315a1')
    if guild.id in mixed_mode_guilds:
        return ui('ui.17c841abc418') if pinned else ui('ui.5503b9fcd923')
    if guild.id in music_mode_guilds:
        return ui('ui.6376c974631e') if pinned else ui('ui.d4d661c81fb3')
    return ui('ui.a63c56cd6143') if pinned else ui('ui.9f2f10cd7a25')


def create_menu_handlers(
    *,
    client,
    user_data_db,
    voice_views,
    music_views,
    checker,
    feedback_cog,
    public_menu_rate,
    music_mode_guilds,
    mixed_mode_guilds,
    build_info_embed,
    join_command,
    leave_command,
    normalize_read_text,
    schedule_play_text,
    music_command,
    timer_command,
    personal_settings_command,
    setting_command,
    help_command,
    music_join_command,
    music_mix_join_command,
    music_mix_settings_command,
    music_play_command,
    music_queue_command,
    music_pause_command,
    music_resume_command,
    music_skip_command,
    music_stop_command,
    music_leave_command,
    music_loop_command,
    music_search_count_command=None,
    music_seamless_command=None,
    music_quality_command=None,
    ambient_menu=None,
    ambient_registry=None,
    letter_service=None,
    radio_manager=None,
    music_players=None,
    vote_command=None,
    congestion_observer=None,
    congestion_admission=None,
    application_id=None,
    ducking_settings=None,
    ducking_status=None,
):
    """公開・固定メニューの表示と永続 View 登録に使う操作を返す。"""
    async def personal_layout(user_id):
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(user_data_db.get_user_menu_buttons, user_id), timeout=1.0
            )
        except (TimeoutError, sqlite3.Error, OSError, AttributeError):
            logger.warning("Menu button preferences unavailable; using default controls")
            return None

    @locale_context
    async def public_music_menu(interaction):
        await music_command(interaction, show_mix_settings=True)

    @locale_context
    async def setting_shortcut(interaction, action):
        await setting_command(interaction, action=action)

    async def radio_menu(interaction):
        from src.radio_views import RadioPanel, station_embed
        await interaction.response.send_message(
            embed=station_embed(radio_manager), view=RadioPanel(radio_manager), ephemeral=True,
        )

    async def radio_listen_menu(interaction):
        from src.radio_views import open_radio_listen
        await open_radio_listen(radio_manager, interaction)

    async def radio_manage_menu(interaction):
        from src.radio_views import PlaylistRadioMenuView
        await interaction.response.send_message(
            "自分の音楽ラジオ局を作成・管理できます。",
            view=PlaylistRadioMenuView(radio_manager, interaction.user.id),
            ephemeral=True,
        )

    def status_text(interaction, details=None):
        guild = interaction.guild
        if guild is None:
            return "サーバー内で開くと、接続・再生状態を確認できます。"
        congestion_notice = _congestion_notice(
            getattr(congestion_observer, "snapshot", None), application_id,
        )
        voice = guild.voice_client
        if voice is None or not voice.is_connected():
            status = "接続先：なし / 再生状態：停止中"
            if tsukemono_mode() and ducking_status is not None:
                try:
                    ducking_line = ducking_status(guild.id)
                except Exception:
                    logger.exception("Tsukemono ducking status unavailable")
                    ducking_line = None
                if ducking_line:
                    status += "\n" + ducking_line
            return status + ("\n" + congestion_notice if congestion_notice else "")
        channel = getattr(voice, "channel", None)
        destination = channel.mention if channel is not None else "不明"
        if tsukemono_mode():
            lines = [f"接続先：{destination}"]
            player = (music_players or {}).get(guild.id)
            current = getattr(player, "current", None)
            if guild.id in music_mode_guilds or guild.id in mixed_mode_guilds:
                lines.append(f"音楽：{str(getattr(current, 'title', 'なし'))[:100] if current else 'なし'}")
                lines.append(f"待機中：{len(getattr(player, 'queue', ()))}曲" if player else "待機中：0曲")
            if ambient_registry is not None:
                ambient = ambient_registry.engines.get(guild.id)
                if ambient:
                    layers = ambient.status()["layers"]
                    if layers:
                        lines.append(f"環境音：{len(layers)}レイヤー再生中")
            if ducking_status is not None:
                try:
                    ducking_line = ducking_status(guild.id)
                except Exception:
                    logger.exception("Tsukemono ducking status unavailable")
                    ducking_line = None
                if ducking_line:
                    lines.append(ducking_line)
            if congestion_notice:
                lines.append(congestion_notice)
            return "\n".join(lines)
        mode = _menu_mode(interaction, music_mode_guilds, mixed_mode_guilds, pinned=False)
        lines = [f"接続先：{destination}", f"モード：{mode}"]
        player = (music_players or {}).get(guild.id)
        current = getattr(player, "current", None)
        if guild.id in music_mode_guilds:
            lines.append(f"再生中：{str(getattr(current, 'title', 'なし'))[:100] if current else 'なし'}")
            lines.append(f"待機中：{len(getattr(player, 'queue', ()))}曲" if player else "待機中：0曲")
        if ambient_registry is not None:
            ambient = ambient_registry.engines.get(guild.id)
            if ambient:
                layers = ambient.status()["layers"]
                if layers:
                    lines.append(f"環境音：{len(layers)}レイヤー再生中")
        if details is not None and (guild.id not in music_mode_guilds or guild.id in mixed_mode_guilds):
            read_channel_id = details[0]
            lines.append(f"読み上げ先：{'<#' + str(read_channel_id) + '>' if read_channel_id else '未指定'}")
        if details is not None and guild.id in mixed_mode_guilds:
            mix = details[1]
            lines.append(
                "音量：音楽 {music}% / 読み上げ {speech}%".format(
                    music=round(mix["music_volume"] * 100),
                    speech=round(mix["speech_volume"] * 100),
                )
            )
        if congestion_notice:
            lines.append(congestion_notice)
        return "\n".join(lines)

    class QueueStatusView(discord.ui.View):
        def __init__(self, owner_id, guild_id, request_id):
            super().__init__(timeout=600)
            self.owner_id = owner_id
            self.guild_id = guild_id
            self.request_id = request_id

        async def interaction_check(self, interaction):
            if (interaction.user.id != self.owner_id or interaction.guild is None
                    or interaction.guild.id != self.guild_id):
                await interaction.response.send_message("待機を登録した人だけが操作できます。", ephemeral=True)
                return False
            return True

        @discord.ui.button(label="順位を更新", style=discord.ButtonStyle.primary)
        async def refresh(self, interaction, _button):
            try:
                item = await congestion_admission._post("/v1/bot/congestion-waiters/status", {
                    "request_id": self.request_id, "guild_id": str(self.guild_id),
                })
            except RuntimeError:
                await interaction.response.send_message("待機情報を取得できません。", ephemeral=True)
                return
            if item["status"] in {"pending", "claimed"}:
                text = f"現在の待機順位: {item['position']}番。上位プランの登録により変動します。"
            else:
                text = "この待機要求は終了しました。"
            await interaction.response.send_message(text, ephemeral=True)

        @discord.ui.button(label="待機を取り消す", style=discord.ButtonStyle.secondary)
        async def cancel(self, interaction, _button):
            try:
                result = await congestion_admission._post("/v1/bot/congestion-waiters/cancel", {
                    "request_id": self.request_id, "guild_id": str(self.guild_id),
                    "reason": "利用者が取り消し",
                })
            except RuntimeError:
                await interaction.response.send_message("待機を取り消せませんでした。後で再試行してください。", ephemeral=True)
                return
            await interaction.response.send_message(
                "待機を取り消しました。" if result.get("cancelled") else "この待機はすでに終了しています。",
                ephemeral=True,
            )

    async def status_menu(interaction):
        details = None
        if interaction.guild is not None:
            guild_id = interaction.guild.id
            try:
                details = await asyncio.wait_for(asyncio.to_thread(
                    lambda: (
                        user_data_db.get_guild_read_channel(guild_id),
                        user_data_db.get_guild_mix_settings(guild_id),
                    )
                ), timeout=2.0)
            except (TimeoutError, sqlite3.Error, OSError, KeyError, ValueError):
                logger.warning("Menu status settings unavailable for guild %s", guild_id)
        queue = None
        if (interaction.guild is not None and congestion_admission is not None
                and congestion_observer is not None
                and getattr(congestion_observer, "policy", None) is not None
                and congestion_observer.policy["mode"] == "ACTIVE"):
            try:
                result = await congestion_admission._post("/v1/bot/congestion-waiters/for-user", {
                    "machine_id": congestion_observer.machine_id,
                    "guild_id": str(interaction.guild.id),
                    "user_id": str(interaction.user.id),
                })
                queue = result.get("request")
            except RuntimeError:
                logger.exception("Menu queue status unavailable")
        text = status_text(interaction, details)
        if queue is not None:
            text += (f"\n接続待機: {queue['position']}番 / {queue['plan']}プラン"
                     "（順位は変動します。2号機の空きも保証されません）")
        await interaction.response.send_message(
            text, ephemeral=True,
            view=QueueStatusView(interaction.user.id, interaction.guild.id, queue["request_id"])
            if queue is not None else None,
            allowed_mentions=discord.AllowedMentions.none(),
        )

    @locale_context
    async def menu_customization(interaction):
        if interaction.guild is None:
            await ui_send(interaction.response.send_message, "サーバー内でメニューを開いてください。", ephemeral=True)
            return
        from src.menu_customization_views import MenuCustomizationView

        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        layout = await personal_layout(interaction.user.id)

        @locale_context
        async def back_to_menu(back_interaction):
            current_layout = await personal_layout(back_interaction.user.id)
            view = command_view(
                pinned=False,
                show_settings=True,
                confirm_reading_switch=back_interaction.guild.id in music_mode_guilds,
                button_layout=current_layout,
                owner_id=back_interaction.user.id,
                owner_guild_id=back_interaction.guild.id,
            )
            view.timeout = 600
            view.message = back_interaction.message
            await ui_send(
                back_interaction.response.edit_message,
                content=None,
                embed=build_info_embed(ui('ui.8f99b5f7c588'), status_text(back_interaction)),
                view=view,
            )

        view = MenuCustomizationView(
            user_data_db, interaction.guild.id, interaction.user.id, layout, back_to_menu,
        )
        view.message = await ui_send(
            interaction.edit_original_response, embed=view.embed(), view=view,
        )

    @locale_context
    async def personal_menu(interaction):
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        layout = await personal_layout(interaction.user.id)
        view = command_view(
            pinned=False,
            show_settings=interaction.guild is not None,
            confirm_reading_switch=bool(interaction.guild and interaction.guild.id in music_mode_guilds),
            button_layout=layout,
            owner_id=interaction.user.id,
            owner_guild_id=interaction.guild.id if interaction.guild else None,
        )
        view.timeout = 600
        view.message = await ui_send(
            interaction.edit_original_response,
            embed=build_info_embed(ui('ui.8f99b5f7c588'), status_text(interaction)),
            view=view,
        )


    def command_view(*, pinned, show_settings, confirm_reading_switch, button_layout=None, owner_id=None, owner_guild_id=None):
        return voice_views.create_command_menu_view(
            join=join_command,
            leave=leave_command,
            normalize_read_text=normalize_read_text,
            ignore_check=checker.ignore_check,
            schedule_play_text=schedule_play_text,
            music_menu=public_music_menu if pinned else music_command,
            ambient_menu=ambient_menu,
            music_mix_join=music_mix_join_command,
            status=status_menu,
            vote=None if tsukemono_mode() else vote_command,
            timer=timer_command,
            radio_start=radio_menu if radio_manager is not None else None,
            radio_listen=radio_listen_menu if radio_manager is not None else None,
            radio_manage=radio_manage_menu if radio_manager is not None else None,
            personal_settings=personal_settings_command,
            settings=setting_command,
            settings_action=setting_shortcut,
            menu_customization=menu_customization,
            personal_menu=personal_menu if not pinned else None,
            ducking_settings=ducking_settings if tsukemono_mode() else None,
            help_callback=help_command,
            feedback=None if pinned else feedback_cog.open_feedback_modal,
            letter_menu=letter_service.open_menu if letter_service is not None else None,
            show_feedback=not pinned,
            show_personal_settings=not pinned,
            show_say=not pinned,
            show_settings=show_settings,
            confirm_reading_switch=confirm_reading_switch,
            menu_custom_id=(
                "yomiage_pinned_command_menu_v1" if pinned
                else "yomiage_command_menu_v1"
            ),
            show_web_settings=not pinned,
            button_layout=button_layout,
            owner_id=owner_id,
            owner_guild_id=owner_guild_id,
        )

    @locale_context
    async def publish_menu(interaction, embed, view, *, private=False):
        # DBやUIの処理に入る前に非公開で応答する。
        # 共通メニューは通常のBotメッセージとして送り、defer後の応答種別によって
        # 個人用レイアウトが公開・非公開の逆側へ送られるのを防ぐ。
        if private or interaction.channel is None:
            if view.timeout is None:
                view.timeout = 600
            view.message = await ui_send(interaction.edit_original_response, embed=embed, view=view)
            return
        try:
            view.message = await ui_send(interaction.channel.send, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
        except discord.Forbidden:
            # コマンドは使えても通常メッセージを送れないチャンネルがある。
            # その場合も非公開の応答内でメニューを利用できるようにする。
            view.timeout = 600
            view.message = await ui_send(interaction.edit_original_response, embed=embed, view=view)
            return
        try:
            await interaction.delete_original_response()
        except discord.HTTPException:
            # メニューの送信は成功済みなので、仮応答の削除失敗を別エラーにせず、
            # 重複メニューも送らない。
            logger.warning("Could not remove temporary menu acknowledgement")

    @locale_context
    async def menu_command(interaction: discord.Interaction):
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        if not public_menu_rate.allow(interaction.user.id, interaction.channel_id):
            trace = getattr(interaction, "id", "unknown")
            logger.info("menu_rate_limit code=USR-429 trace=%s user=%s", trace, interaction.user.id)
            await ui_send(interaction.edit_original_response, content=ui('ui.1cfd975ff425') + f"\nエラーコード: USR-429 / 追跡コード: {trace}")
            return
        embed = build_info_embed(
            ui('ui.8f99b5f7c588'),
            (
                status_text(interaction)
                + (
                    "\n音楽・環境音・ラジオの操作はこちらから。外部読み上げBotの読み上げ中は、ダッキング設定に合わせて音量を下げます。"
                    if tsukemono_mode() else ui('ui.65f75135f166')
                )
                + (
                    ui('ui.5e3a2949d429')
                    if interaction.guild is not None
                    and interaction.user.guild_permissions.administrator
                    else ""
                )
            ),
        )
        view = command_view(
            pinned=False,
            confirm_reading_switch=bool(
                interaction.guild is not None
                and interaction.guild.id in music_mode_guilds
            ),
            show_settings=interaction.guild is not None,
        )
        await publish_menu(interaction, embed, view)

    @locale_context
    async def pinned_menu_command(interaction: discord.Interaction):
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        mode = _menu_mode(
            interaction, music_mode_guilds, mixed_mode_guilds, pinned=True
        )
        embed = build_info_embed(ui('ui.2784ff54af34'), ui('ui.6c87cac66017', v0=mode) + "\n" + status_text(interaction))

        view = command_view(
            pinned=True,
            show_settings=False,
            confirm_reading_switch=bool(
                interaction.guild is not None
                and interaction.guild.id in music_mode_guilds
            ),
        )
        await publish_menu(interaction, embed, view)

    def register_persistent_operation_views():
        main_view = command_view(
            pinned=False,
            show_settings=True,
            confirm_reading_switch=None,
        )
        pinned_view = command_view(
            pinned=True,
            show_settings=False,
            confirm_reading_switch=None,
        )
        music_view = music_views.create_music_view(
            music_join_command,
            music_mix_join_command,
            music_mix_settings_command,
            user_data_db.get_guild_mix_settings,
            music_play_command,
            music_queue_command,
            music_pause_command,
            music_resume_command,
            music_skip_command,
            music_stop_command,
            music_leave_command,
            show_mix_settings=True,
            loop=music_loop_command,
            set_search_count=music_search_count_command,
            get_search_count=getattr(user_data_db, "get_guild_music_search_count", None),
            seamless=music_seamless_command,
            quality=music_quality_command,
            menu_custom_id="yomiage_music_menu_v1",
        )
        for persistent_view in (main_view, pinned_view, music_view):
            client.add_view(persistent_view)
        return (main_view, pinned_view, music_view)

    if letter_service is not None:
        @locale_context
        async def back_to_menu(interaction):
            button_layout = await personal_layout(interaction.user.id)
            view = command_view(
                button_layout=button_layout,
                owner_id=interaction.user.id if button_layout is not None else None,
                owner_guild_id=interaction.guild.id if interaction.guild else None,
                pinned=False,
                show_settings=interaction.guild is not None,
                confirm_reading_switch=bool(interaction.guild and interaction.guild.id in music_mode_guilds),
            )
            await ui_send(interaction.response.edit_message, content=None, embed=build_info_embed(ui('ui.8f99b5f7c588'), ui('ui.4f7f87dcd7e7')), view=view)
            view.message = await interaction.original_response()
        letter_service.back_to_menu = back_to_menu

    return menu_command, pinned_menu_command, register_persistent_operation_views
