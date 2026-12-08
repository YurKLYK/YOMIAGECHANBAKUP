import asyncio

import discord
from discord import app_commands

from src.custom_emojis import render as ui_emoji
from src.discord_markdown import escape_markdown
from src.i18n import ui, ui_icon, ui_join, ui_send, locale_context
from src.music_player import MusicPlayer
from src.voice_connection import (
    VoicePermissionError,
    connect_voice_channel,
    disconnect_voice_channel,
    invalidate_voice_requests,
    move_voice_channel,
    notify_voice_permission_error,
)
from src.rate_limiter import SlidingWindowLimiter


LOOP_MODE_LABELS = {
    "off": ui('ui.17b500293e98'),
    "track": ui('ui.32f3d22f1c2a'),
    "queue": ui('ui.ea557c7fba00'),
    "seamless": "BGMore 自動ループ",
}

_now_playing_messages = {}


@locale_context
async def _require_rate(interaction, limiter, message):
    guild = getattr(interaction, "guild", None)
    guild_id = guild.id if guild is not None else 0
    user_id = getattr(getattr(interaction, "user", None), "id", 0)
    if limiter.allow(user_id, guild_id):
        return True
    await ui_send(interaction.response.send_message, message, ephemeral=True)
    return False


@locale_context
async def _safe_edit_original(interaction, **kwargs):
    try:
        await ui_send(interaction.edit_original_response, **kwargs)
        return True
    except (discord.NotFound, discord.Forbidden, discord.HTTPException) as error:
        print(ui('ui.e4b38ca15d17', v0=error))
        return False


def _can_control_music(interaction):
    if interaction.guild is None or interaction.guild.voice_client is None:
        return False
    if interaction.user.guild_permissions.administrator:
        return True
    return (
        interaction.user.voice is not None
        and interaction.user.voice.channel.id == interaction.guild.voice_client.channel.id
    )


def _track_preview(tracks):
    """複数曲追加後の先頭5曲を、既存の表示形式で要約する。"""
    lines = []
    for index, track in enumerate(tracks[:5], 1):
        lines.append(ui('ui.6cf3c6caca82', v0=index, v1=track.title))
    return ui_join("\n", lines)


def format_music_duration(seconds):
    if not isinstance(seconds, (int, float)) or seconds < 0:
        return ui('ui.2607ab6ba599')
    seconds = int(seconds)
    hours, remainder = divmod(seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return ui('ui.1e4b98533f5a', v0=hours, v1=format(minutes, ui('ui.4bd9353c458f')), v2=format(seconds, ui('ui.4bd9353c458f'))) if hours else ui('ui.74cc5214f1b5', v0=minutes, v1=format(seconds, ui('ui.4bd9353c458f')))


def music_track_embed(track, title, description=""):
    embed = discord.Embed(title=title, description=description or None, color=0x38D878)
    embed.add_field(name=ui('ui.caeac8b0e507'), value=ui('ui.f545d4305101', v0=track.title, v1=track.webpage_url), inline=False)
    embed.add_field(name=ui('ui.3634e0c07441'), value=format_music_duration(track.duration), inline=True)
    if track.uploader:
        embed.add_field(name=ui('ui.bda1496d0082'), value=track.uploader, inline=True)
    if track.thumbnail_url:
        embed.set_thumbnail(url=track.thumbnail_url)
    return embed


def _music_queue_track_text(track):
    title = escape_markdown(str(track.title).replace("\n", " ")[:150])
    url = str(track.webpage_url)
    label = (
        ui('ui.f545d4305101', v0=title, v1=url)
        if len(url) <= 400 and url.startswith("https://")
        else title
    )
    return ui('ui.1a640ef78b1d', v0=label, v1=format_music_duration(track.duration))


def _build_music_queue_panel(music_players, guild_id, page=0):
    """指定ページのキュー表示とページ切替ボタンを作成する。"""
    player = music_players.get(guild_id) if guild_id is not None else None
    current_track = player.current if player else None
    queued_tracks = list(player.queue) if player else []
    page_count = max(1, (len(queued_tracks) + 4) // 5)
    page = min(max(0, page), page_count - 1)

    embed = discord.Embed(title=ui('ui.07b7487f6653'), color=0x38D878)
    embed.add_field(
        name=ui('ui.d35df576f339'),
        value=LOOP_MODE_LABELS.get(
            getattr(player, "loop_mode", "off"),
            ui('ui.17b500293e98'),
        ),
        inline=False,
    )
    if current_track:
        status = (
            ui_icon('ui.1fcc90f9db14', ui_emoji('▶ 再生中'))
            if current_track.stream_url
            else ui_icon('ui.04b53ada6797', ui_emoji('⏳ 曲を取得中'))
        )
        embed.add_field(
            name=status,
            value=_music_queue_track_text(current_track),
            inline=False,
        )
    first_track_number = page * 5 + 1
    last_track_index = first_track_number + 4
    for track_number, track in enumerate(
        queued_tracks[first_track_number - 1:last_track_index],
        first_track_number,
    ):
        embed.add_field(
            name=ui('ui.4b90da8fb03c', v0=track_number),
            value=_music_queue_track_text(track),
            inline=False,
        )
    if not current_track and not queued_tracks:
        embed.description = ui('ui.bf77d484fe41')
    embed.set_footer(
        text=ui('ui.54a4d3a8cc1e', v0=len(queued_tracks), v1=page + 1, v2=page_count)
    )

    view = discord.ui.View(timeout=300)
    page_buttons = (
        (-1, ui('ui.09eab5614e07')),
        (0, ui('ui.d9db02d07adb')),
        (1, ui('ui.e572295bb224')),
    )
    for offset, label in page_buttons:
        button = discord.ui.Button(
            label=label,
            disabled=(offset == -1 and page == 0)
            or (offset == 1 and page == page_count - 1),
        )

        async def refresh(clicked, target_page=page + offset):
            new_embed, new_view = _build_music_queue_panel(
                music_players,
                guild_id,
                target_page,
            )
            await ui_send(clicked.response.edit_message, embed=new_embed, view=new_view)

        button.callback = refresh
        view.add_item(button)

    return embed, view


async def announce_now_playing(guild, user_data_db, track):

    channel = None
    configured_channel_id = user_data_db.get_guild_read_channel(guild.id)
    if configured_channel_id not in (None, 0):
        channel = guild.get_channel(configured_channel_id)
    if channel is None and guild.voice_client is not None:
        channel = guild.voice_client.channel
    if channel is None or not callable(getattr(channel, "send", None)):
        return
    member = getattr(guild, "me", None)
    if member is not None and callable(getattr(channel, "permissions_for", None)):
        permissions = channel.permissions_for(member)
        if not permissions.send_messages or not permissions.embed_links:
            return
    embed = music_track_embed(track, ui_icon('ui.57934c2aa7b3', ui_emoji('🎵 再生中')), ui('ui.affee4b879b8'))
    previous = _now_playing_messages.get(guild.id)
    if previous is not None:
        try:
            await ui_send(previous.edit, embed=embed)
            return
        except (discord.NotFound, discord.Forbidden, discord.HTTPException):
            pass
    try:
        message = await ui_send(channel.send, embed=embed)
    except discord.Forbidden:
        return
    _now_playing_messages[guild.id] = message


def create_music_handlers(
    *,
    user_data_db,
    music_mode_guilds,
    mixed_mode_guilds,
    music_players,
    guild_tts_manager,
    get_music_player,
    music_views,
    reset_voice_session=None,
    ambient_registry=None,
    ambient_menu=None,
):
    """音楽操作を共有の再生状態とレート制限へ接続する。"""
    music_request_rate = SlidingWindowLimiter(
        window_seconds=30,
        limits={"user": 4, "guild": 16},
    )
    public_panel_rate = SlidingWindowLimiter(
        window_seconds=10,
        limits={"user": 3, "guild": 10},
    )

    @locale_context
    async def ensure_music_voice(interaction, requested_mode=None):
        if interaction.guild is None or interaction.user.voice is None:
            raise ValueError(ui('ui.aa75cecf17aa'))
        target = interaction.user.voice.channel
        voice = interaction.guild.voice_client
        was_music_mode = interaction.guild.id in music_mode_guilds
        def user_still_in_target():
            current = interaction.guild.get_member(interaction.user.id)
            return (
                current is not None
                and current.voice is not None
                and current.voice.channel is not None
                and current.voice.channel.id == target.id
            )

        if voice is None or not voice.is_connected():
            invalidate_voice_requests(
                interaction.guild.id,
                reason=ui('ui.6e03a2ad14a7', v0=interaction.user.id),
            )
            voice = await connect_voice_channel(
                target,
                validator=user_still_in_target,
                reason=ui('ui.00a55213e1eb', v0=interaction.user.id),
                requester=interaction.user,
            )
        elif voice.channel.id != target.id:
            permissions = interaction.user.guild_permissions
            if not (permissions.administrator or permissions.move_members):
                raise PermissionError(ui('ui.921dd9120f26'))
            voice = await move_voice_channel(
                interaction.guild,
                target,
                validator=user_still_in_target,
                reason=ui('ui.00a55213e1eb', v0=interaction.user.id),
            )
        if not was_music_mode and not (ambient_registry and ambient_registry.active(interaction.guild.id)):
            if reset_voice_session is not None:
                reset_voice_session(
                    interaction.guild.id,
                    reason=ui('ui.bf07fe693315', v0=interaction.user.id),
                )
            guild_tts_manager.clear(interaction.guild.id, voice)
            if voice.is_playing() or voice.is_paused():
                voice.stop()
        music_mode_guilds.add(interaction.guild.id)
        mixing_enabled = (
            interaction.guild.id in mixed_mode_guilds
            if requested_mode is None
            else requested_mode == "mix"
        )
        if mixing_enabled:
            mixed_mode_guilds.add(interaction.guild.id)
        else:
            mixed_mode_guilds.discard(interaction.guild.id)
        player = get_music_player(interaction.guild.id)
        player.bind(
            voice,
            mixing_enabled=mixing_enabled,
            mix_settings=user_data_db.get_guild_mix_settings(interaction.guild.id),
        )
        if ambient_registry and ambient_registry.active(interaction.guild.id):
            player.mixer.set_ambient(ambient_registry.get(interaction.guild.id))
        if mixing_enabled and requested_mode == "mix" and interaction.channel_id is not None:
            user_data_db.set_guild_read_channel(
                interaction.guild.id, interaction.channel_id
            )
        return player
    
    @locale_context
    async def music_join_command(interaction: discord.Interaction, query: str = ""):
        if query.strip():
            await music_play_command(interaction, query.strip(), requested_mode="music")
            return
        await ui_send(interaction.response.defer, ephemeral=True)
        try:
            await ensure_music_voice(interaction, "music")
        except (ValueError, PermissionError, RuntimeError) as error:
            await ui_send(interaction.edit_original_response, content=str(error))
            return
        await ui_send(interaction.edit_original_response, content=ui('ui.60cd5ba98496'))

    @locale_context
    async def music_mix_join_command(interaction: discord.Interaction, query: str = ""):
        if query.strip():
            await music_play_command(interaction, query.strip(), requested_mode="mix")
            return
        await ui_send(interaction.response.defer, ephemeral=True)
        try:
            await ensure_music_voice(interaction, "mix")
        except (ValueError, PermissionError, RuntimeError) as error:
            await ui_send(interaction.edit_original_response, content=str(error))
            return
        await ui_send(interaction.edit_original_response, content=ui('ui.c77291d3dbfd'))

    @locale_context
    async def music_mix_settings_command(
        interaction: discord.Interaction,
        music_volume: int,
        speech_volume: int,
        ducking_volume: int,
    ):
        if interaction.guild is None:
            await ui_send(interaction.response.send_message, ui('ui.e9a6704e2a69'), ephemeral=True)
            return
        if not interaction.user.guild_permissions.administrator:
            await ui_send(interaction.response.send_message, ui('ui.cfe0eb2a80f9'), ephemeral=True)
            return
        try:
            user_data_db.set_guild_mix_settings(
                interaction.guild.id,
                music_volume / 100,
                speech_volume / 100,
                ducking_volume / 100,
            )
        except ValueError as error:
            await ui_send(interaction.response.send_message, str(error), ephemeral=True)
            return
        settings = user_data_db.get_guild_mix_settings(interaction.guild.id)
        player = music_players.get(interaction.guild.id)
        if player is not None:
            player.configure_mix(settings)
        await ui_send(interaction.response.send_message, ui('ui.07bc019e2dfa', v0=music_volume, v1=speech_volume, v2=ducking_volume))

    @locale_context
    async def music_search_count_command(interaction: discord.Interaction, count: int):
        if interaction.guild is None or not interaction.user.guild_permissions.administrator:
            await ui_send(interaction.response.send_message, ui('ui.1112457a30e4'), ephemeral=True)
            return
        try:
            user_data_db.set_guild_music_search_count(interaction.guild.id, count)
        except ValueError as error:
            await ui_send(interaction.response.send_message, str(error), ephemeral=True)
            return
        await ui_send(interaction.response.send_message, ui('ui.8a7124788a24', v0=count), ephemeral=True)
    
    async def _queue_saved_playlist(interaction, player, query):
        playlist = user_data_db.get_music_playlist(
            interaction.guild.id, query.removeprefix("playlist:")
        )
        if playlist is None or not playlist["tracks"]:
            await ui_send(interaction.edit_original_response, content=ui('ui.1bcae0bf7272'))
            return
        await ui_send(interaction.edit_original_response, content=ui('ui.b04ee333d95a', v0=ui_emoji('🎵'), v1=playlist['name']))

        async def add_playlist():
            added_tracks = []
            for source in playlist["tracks"]:
                try:
                    added_tracks.extend(await player.add_query(source))
                except Exception as error:
                    print(ui('ui.861b555eb8c9', v0=error))
            try:
                summary = _track_preview(added_tracks)
                if len(added_tracks) > 5:
                    summary += ui('ui.f12ac979b4a1', v0=len(added_tracks) - 5)
                embed = discord.Embed(
                    title=ui('ui.6d58247c6cd7', v0=playlist['name']),
                    description=summary or ui('ui.6905d04961e9'),
                    color=0x38D878,
                )
                embed.set_footer(
                    text=ui('ui.8e1fd99364a3', v0=len(added_tracks), v1=len(playlist['tracks']))
                )
                await _safe_edit_original(interaction, content=None, embed=embed)
            except asyncio.CancelledError:
                raise

        player.create_background_task(
            add_playlist(),
            name=ui('ui.e78b3afce21d', v0=interaction.guild.id),
        )

    async def _queue_external_playlist(
        interaction, player, query, is_spotify_collection,
        is_apple_collection, apple_resource,
    ):
        source_label = (
            ui('ui.69949b991666') if is_apple_collection and apple_resource[1] == "album" else
            ui('ui.0691a22bf79f') if is_apple_collection else
            ui('ui.2183bac917a5') if is_spotify_collection else
            ui('ui.e3bc4deeb460') if player.is_youtube_mix_url(query) else
            ui('ui.ce421ad41cf2')
        )
        await ui_send(interaction.edit_original_response, content=ui('ui.fcffe843c246', v0=ui_emoji('🎵'), v1=source_label))

        async def add_external_playlist():
            try:
                added_tracks = await player.add_query(query)
                summary = _track_preview(added_tracks)
                if len(added_tracks) > 5:
                    summary += ui('ui.f12ac979b4a1', v0=len(added_tracks) - 5)
                embed = discord.Embed(
                    title=ui('ui.6ba2ea6c8d88', v0=source_label),
                    description=summary,
                    color=0x38D878,
                )
                embed.set_footer(text=ui('ui.94761a4c48fd', v0=len(added_tracks)))
                await _safe_edit_original(interaction, content=None, embed=embed)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await _safe_edit_original(
                    interaction,
                    content=ui('ui.6ab6f139df8a', v0=source_label, v1=error)
                )

        player.create_background_task(
            add_external_playlist(),
            name=ui('ui.a0a8968ec3f2', v0=interaction.guild.id),
        )

    async def _queue_search_results(interaction, player, query):
        await ui_send(interaction.edit_original_response, content=ui_icon('ui.179d16aae56c', ui_emoji('🎵 動画を検索しています…')))

        async def add_search_results():
            try:
                tracks = await player.add_search_results(
                    query, limit=user_data_db.get_guild_music_search_count(interaction.guild.id)
                )
                summary = ui_join("\n", (
                    ui('ui.6cf3c6caca82', v0=index, v1=escape_markdown(track.title))
                    for index, track in enumerate(tracks, 1)
                ))
                embed = discord.Embed(
                    title=ui('ui.e508d4744b8f'),
                    description=summary,
                    color=0x38D878,
                )
                embed.set_footer(text=ui('ui.9fa4500ab24a', v0=len(tracks)))
                await _safe_edit_original(interaction, content=None, embed=embed)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                await _safe_edit_original(interaction, content=ui('ui.dcab45c10503', v0=error))

        player.create_background_task(
            add_search_results(),
            name=ui('ui.5d79fd4ee77a', v0=interaction.guild.id),
        )

    @locale_context
    async def music_play_command(interaction: discord.Interaction, query: str, *, requested_mode=None):
        query = query.strip()
        if not query:
            await ui_send(interaction.response.send_message, ui('ui.cd18eb719ac4'), ephemeral=True)
            return
        if not await _require_rate(
            interaction,
            music_request_rate,
            ui('ui.c6be10f14493'),
        ):
            return
        if "://" in query and not (
            MusicPlayer.is_spotify_url(query)
            or MusicPlayer.is_apple_music_url(query)
            or MusicPlayer.is_supported_video_url(query)
        ):
            await ui_send(interaction.response.send_message, ui('ui.d32f00858312'), ephemeral=True)
            return
        await ui_send(interaction.response.defer)
        try:
            player = await ensure_music_voice(interaction, requested_mode)
        except (ValueError, PermissionError, RuntimeError) as error:
            if isinstance(error, VoicePermissionError):
                await notify_voice_permission_error(interaction.user, error)
            await ui_send(interaction.edit_original_response, content=str(error))
            return
        if query.startswith("playlist:"):
            await _queue_saved_playlist(interaction, player, query)
            return
        is_spotify_collection = (
            MusicPlayer.is_spotify_url(query)
            and MusicPlayer.spotify_resource_kind(query) in {None, "playlist", "album"}
        )
        try:
            apple_resource = MusicPlayer.apple_resource(query)
        except ValueError as error:
            await ui_send(interaction.edit_original_response, content=str(error))
            return
        is_apple_collection = apple_resource is not None and apple_resource[1] in {"album", "playlist"}
        if player.is_youtube_playlist_url(query) or is_spotify_collection or is_apple_collection:
            await _queue_external_playlist(
                interaction, player, query,
                is_spotify_collection, is_apple_collection, apple_resource,
            )
            return
        if "://" not in query:
            await _queue_search_results(interaction, player, query)
            return
        try:
            track = await player.add(query.strip())
        except Exception as error:
            await ui_send(interaction.edit_original_response, content=ui('ui.4de9ceae06c6', v0=error))
            return
        is_now_playing = player.current is track
        queue_position = len(player.queue) if not is_now_playing else 0
        description = ui_icon('ui.bdd8a1509313', ui_emoji('▶ いま再生しています')) if is_now_playing else ui('ui.0eb1c187dd10', v0=queue_position)
        await ui_send(interaction.edit_original_response, content=None, embed=music_track_embed(track, ui('ui.ef2f3d5cce06') if is_now_playing else ui('ui.29211cee3e44'), description))
    
    @locale_context
    async def music_play_autocomplete(interaction: discord.Interaction, current: str):
        if interaction.guild is None:
            return []
        current_lower = current.lower()
        return [
            app_commands.Choice(name=ui('ui.bb2c37546677', v0=item['name']), value=ui('ui.8112d72da279', v0=item['id']))
            for item in user_data_db.list_music_playlists(interaction.guild.id)
            if current_lower in item["name"].lower()
        ][:25]
    
    @locale_context
    async def music_queue_command(interaction: discord.Interaction):
        if not await _require_rate(
            interaction,
            public_panel_rate,
            ui('ui.f932230ca98d'),
        ):
            return
        guild_id = interaction.guild.id if interaction.guild else None
        embed, view = _build_music_queue_panel(music_players, guild_id)
        await ui_send(interaction.response.send_message, embed=embed, view=view)
    
    @locale_context
    async def music_pause_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        message = ui('ui.f2efe0a473b4') if player and player.pause() else ui('ui.55d33ac3758e')
        await ui_send(interaction.response.send_message, message, ephemeral=True)
    
    @locale_context
    async def music_resume_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        message = ui('ui.e8aee4130bac') if player and player.resume() else ui('ui.810d4687a6c1')
        await ui_send(interaction.response.send_message, message, ephemeral=True)
    
    @locale_context
    async def music_skip_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        message = ui('ui.cf6c9bfb3289') if player and player.skip() else ui('ui.b7edd34b0d8d')
        await ui_send(interaction.response.send_message, message, ephemeral=True)

    @locale_context
    async def music_loop_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        if player is None:
            await ui_send(interaction.response.send_message, ui('ui.52a042754b5e'), ephemeral=True)
            return
        if not await _require_rate(
            interaction,
            public_panel_rate,
            ui('ui.16059f648ea2'),
        ):
            return
        mode = player.cycle_loop_mode()
        await ui_send(interaction.response.send_message, ui('ui.a96c1b212093', v0=LOOP_MODE_LABELS[mode]))

    @locale_context
    async def music_seamless_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        if player is None or player.current is None:
            await ui_send(interaction.response.send_message, "再生中の曲がありません。", ephemeral=True)
            return
        if player.loop_mode == "seamless":
            player.set_loop_mode("off")
            await ui_send(interaction.response.send_message, "BGMore 自動ループを解除しました。", ephemeral=True)
            return
        await ui_send(interaction.response.defer, ephemeral=True, thinking=True)
        try:
            bounds = await player.enable_seamless_loop()
        except (ValueError, RuntimeError, TimeoutError, OSError) as error:
            await ui_send(interaction.edit_original_response, content=f"自動ループを設定できませんでした: {error}")
            return
        if bounds is None:
            message = "繰り返し区間を検出できませんでした。今の再生を続けます。"
        else:
            message = f"BGMore 自動ループを開始しました（{bounds[0]:.1f}秒〜{bounds[1]:.1f}秒）。"
        await ui_send(interaction.edit_original_response, content=message)
    
    @locale_context
    async def music_quality_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        if player is None:
            await ui_send(interaction.response.send_message, "音楽を再生してから音質を変更してください。", ephemeral=True)
            return
        if not await _require_rate(interaction, public_panel_rate, ui('ui.16059f648ea2')):
            return
        mode = player.cycle_quality_mode()
        label = {"high": "高音質", "radio": "ラジオ風", "retro": "レトロ"}[mode]
        await ui_send(interaction.response.send_message, f"音楽の音質を「{label}」にしました。", ephemeral=True)

    @locale_context
    async def music_stop_command(interaction: discord.Interaction):
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        player = music_players.get(interaction.guild.id) if interaction.guild else None
        if player:
            player.stop()
        await ui_send(interaction.response.send_message, ui('ui.30c6c53e4ca6'), ephemeral=True)
    
    @locale_context
    async def music_leave_command(interaction: discord.Interaction):
        if interaction.guild is None or interaction.guild.voice_client is None:
            await ui_send(interaction.response.send_message, ui('ui.9b10901c0cc7'), ephemeral=True)
            return
        if not _can_control_music(interaction):
            await ui_send(interaction.response.send_message, ui('ui.19ad26ec84e2'), ephemeral=True)
            return
        if ambient_registry and ambient_registry.active(interaction.guild.id):
            player = music_players.get(interaction.guild.id)
            if player:
                player.stop()
                player.set_mixing_enabled(True)
            music_mode_guilds.discard(interaction.guild.id)
            mixed_mode_guilds.discard(interaction.guild.id)
            await ui_send(interaction.response.send_message, "音楽を停止しました。環境音とVC接続は継続します。", ephemeral=True)
            return
        player = music_players.pop(interaction.guild.id, None)
        if player:
            player.close()
        music_mode_guilds.discard(interaction.guild.id)
        mixed_mode_guilds.discard(interaction.guild.id)
        await ui_send(interaction.response.defer, ephemeral=True)
        await disconnect_voice_channel(
            interaction.guild,
            reason=ui('ui.692206bf82e7', v0=interaction.user.id),
        )
        await ui_send(interaction.edit_original_response, content=ui('ui.6b728bdf0885'))
    
    @locale_context
    async def music_command(interaction: discord.Interaction, *, show_mix_settings=True):
        if not await _require_rate(
            interaction,
            public_panel_rate,
            ui('ui.3236a26f087e'),
        ):
            return
        guild = getattr(interaction, "guild", None)
        player = music_players.get(guild.id) if guild is not None else None
        track = getattr(player, "current", None)
        mode = (
            "音楽と読み上げを同時再生中" if guild is not None and guild.id in mixed_mode_guilds
            else "音楽のみで再生中" if guild is not None and guild.id in music_mode_guilds
            else "音楽は停止中"
        )
        current = f"\n再生中：{str(track.title)[:100]}" if track is not None else ""
        embed = discord.Embed(
            title=ui('ui.6376c974631e'),
            description=(
                ui('ui.c601288ec3fe') + f"\n現在：{mode}{current}"
            ),
            color=0x38D878,
        )
        view = music_views.create_music_view(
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
            show_mix_settings=show_mix_settings,
            loop=music_loop_command,
            seamless=music_seamless_command,
            quality=music_quality_command,
            ambient_menu=ambient_menu,
            set_search_count=music_search_count_command,
            get_search_count=user_data_db.get_guild_music_search_count,
        )
        await ui_send(interaction.response.send_message, embed=embed, view=view)
        original_response = getattr(interaction, "original_response", None)
        if callable(original_response):
            try:
                view.message = await original_response()
            except (discord.NotFound, discord.Forbidden, discord.HTTPException):
                pass
        source_message = getattr(interaction, "message", None)
        if source_message is not None:
            try:
                await source_message.delete()
            except (discord.Forbidden, discord.HTTPException):
                pass
    return (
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
        music_play_autocomplete,
        music_search_count_command,
        music_seamless_command,
        music_quality_command,
        music_command,
    )
