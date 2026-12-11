"""Human-speech ducking tests (おひたしEdition).

Controller/settings are pure; adapter tests use fakes (no live Discord).
"""
import asyncio
import struct
from types import SimpleNamespace as NS

from tsukemono.controller import GuildDuckingController
from tsukemono.discord_adapter import (
    TsukemonoDuckingManager,
    ducking_settings_embed,
    make_ducking_settings_view,
    select_target_bot_ids,
)
from tsukemono.settings import DuckingSettings


def make(mode="both", **kw):
    events = []
    kw.setdefault("target_bot_ids", (999,))
    kw.setdefault("human_onset_delay_seconds", 0.0)
    settings = DuckingSettings(mode=mode, **kw)
    ctl = GuildDuckingController(
        settings, lambda m, a, act: events.append((m, a, act)))
    return ctl, events


# -- settings / migration ---------------------------------------------------

def test_existing_settings_migrate_to_bot_mode_human_off():
    old = {"enabled": True, "target_bot_ids": [999],
           "music_duck_ratio": 0.35, "ambient_duck_ratio": 0.32}
    s = DuckingSettings.from_dict(old)
    assert s.mode == "bot"
    assert s.bot_ducking and not s.human_ducking
    assert s.configured
    assert (s.human_duck_ratio, s.human_attack_seconds,
            s.human_hold_seconds, s.human_release_seconds,
            s.human_onset_delay_seconds) == \
        (0.30, 0.1, 0.6, 0.8, 3.0)
    assert DuckingSettings.from_dict(s.to_dict()) == s


def test_mode_configured_rules():
    assert DuckingSettings(mode="human").configured  # no target bot needed
    assert not DuckingSettings(mode="off", target_bot_ids=(1,)).configured
    assert not DuckingSettings(mode="bot").configured
    assert DuckingSettings(mode="both", target_bot_ids=(1,)).configured
    assert DuckingSettings(mode="bogus").mode == "bot"


# -- controller -------------------------------------------------------------

def test_single_human_ducks_and_hold_releases():
    ctl, events = make(mode="human", target_bot_ids=())
    ctl.handle_human_packet(42, now=0.0)
    assert ctl.active and ctl.reason == "human"
    assert events[-1] == (0.30, 0.30, True)
    ctl.tick(now=0.5)  # within hold 0.6
    assert ctl.active
    ctl.tick(now=0.61)
    assert not ctl.active
    assert events[-1][2] is False


def test_multiple_humans_aggregate():
    ctl, _ = make(mode="human", target_bot_ids=())
    ctl.handle_human_packet(1, now=0.0)
    ctl.handle_human_packet(2, now=0.4)
    ctl.tick(now=0.7)  # user1 expired, user2 still in hold
    assert ctl.active
    ctl.tick(now=1.05)
    assert not ctl.active


def test_human_left_and_mute_clear_immediately():
    ctl, _ = make(mode="human", target_bot_ids=())
    ctl.handle_human_packet(1, now=0.0)
    ctl.handle_human_left(1, now=0.1)
    assert not ctl.active


def test_bot_and_human_no_double_duck_restore_after_all():
    ctl, events = make(mode="both")  # bot 0.35/0.32, human 0.30/0.30
    ctl.handle_packet(now=0.0)
    assert events[-1] == (0.35, 0.32, True)
    ctl.handle_human_packet(7, now=0.1)
    # Lower ratio wins, never 0.35*0.30.
    assert events[-1] == (0.30, 0.30, True)
    assert ctl.reason == "both"
    ctl.tick(now=1.0)  # bot silence passed, human hold passed too
    assert not ctl.active
    # Human stops but bot estimation still active -> stays ducked.
    ctl2, _ = make(mode="both", start_delay_seconds=0.0)
    ctl2.handle_message("あいうえおかきくけこ" * 7, now=0.0)
    ctl2.handle_human_packet(7, now=0.0)
    ctl2.handle_human_left(7, now=0.2)
    assert ctl2.active and ctl2.reason == "bot"


def test_short_speech_bursts_do_not_pump():
    ctl, events = make(mode="human", target_bot_ids=())
    for t in (0.0, 0.3, 0.55, 0.9):
        ctl.handle_human_packet(1, now=t)
        ctl.tick(now=t + 0.1)
    assert [e[2] for e in events] == [True]  # never released between
    ctl.tick(now=1.6)
    assert events[-1][2] is False


def test_reattack_during_release_uses_human_attack():
    ctl, _ = make(mode="human", target_bot_ids=())
    ctl.handle_human_packet(1, now=0.0)
    ctl.tick(now=1.0)
    assert not ctl.active
    assert ctl.current_release_seconds == 0.8
    ctl.handle_human_packet(1, now=1.1)  # during mixer release ramp
    assert ctl.active
    assert ctl.current_attack_seconds == 0.1


def test_mode_gates_inputs():
    ctl, _ = make(mode="bot")
    ctl.handle_human_packet(1, now=0.0)
    assert not ctl.active
    ctl2, _ = make(mode="human", target_bot_ids=())
    assert ctl2.handle_message("あいうえおかきくけこ" * 7, now=0.0) is False
    ctl2.handle_packet(now=0.0)
    assert not ctl2.active
    ctl3, _ = make(mode="off")
    ctl3.handle_packet(now=0.0)
    ctl3.handle_human_packet(1, now=0.0)
    assert not ctl3.active


def test_per_source_apply_flags():
    ctl, events = make(mode="human", target_bot_ids=(),
                       human_apply_music=False)
    ctl.handle_human_packet(1, now=0.0)
    assert events[-1] == (1.0, 0.30, True)


def test_close_releases_human_ducking():
    ctl, events = make(mode="both")
    ctl.handle_human_packet(1, now=0.0)
    ctl.close(now=0.1)
    assert not ctl.active
    assert events[-1][2] is False


def test_next_deadline_covers_human_hold():
    ctl, _ = make(mode="human", target_bot_ids=())
    ctl.handle_human_packet(1, now=10.0)
    assert ctl.next_deadline(now=10.0) == 10.6


# -- adapter classification ---------------------------------------------------

def _rtp(ssrc):
    return struct.pack("!BBHII", 0x80, 0x78, 1, 0, ssrc) + b"\x00" * 10


def _manager(settings):
    mixers = []
    mgr = TsukemonoDuckingManager(
        get_settings=lambda gid: settings,
        get_mixer=lambda gid: mixers,
        own_user_id=555)
    return mgr, mixers


def _fake_vc(members):
    channel = NS(id=777, members=members)
    guild = NS(id=1, me=NS(id=555, voice=NS(self_deaf=False)),
               get_member=lambda uid: next(
                   (m for m in members if m.id == uid), None))
    listeners = []
    connection = NS(
        hook=None,
        add_socket_listener=listeners.append,
        remove_socket_listener=lambda cb: listeners.remove(cb),
        dave_protocol_version=1, dave_session=NS(ready=True),
        can_encrypt=True, mode="aead_xchacha20_poly1305_rtpsize")
    vc = NS(channel=channel, guild=guild, _connection=connection,
            ws=NS(_hook=None))
    return vc, listeners


def test_adapter_learns_human_ssrc_and_routes_packets():
    settings = DuckingSettings(mode="both", target_bot_ids=(999,),
                               human_onset_delay_seconds=0.0)
    mgr, _ = _manager(settings)
    members = [NS(id=555, bot=True), NS(id=999, bot=True),
               NS(id=42, bot=False), NS(id=888, bot=True)]
    vc, listeners = _fake_vc(members)
    assert mgr.attach_voice_client(1, vc)
    state = mgr._guilds[1]
    # OP5 for human, target bot, other bot, self
    for uid, ssrc in ((42, 1001), (999, 1002), (888, 1003), (555, 1004)):
        mgr._handle_voice_gateway_message(
            1, {"op": 5, "d": {"user_id": str(uid), "ssrc": ssrc}})
    assert state.human_ssrc_by_user == {42: 1001}
    assert state.ssrc_by_user == {999: 1002}
    listener = listeners[0]
    listener(_rtp(1003))  # other bot: ignored
    listener(_rtp(1004))  # self: ignored
    assert not mgr.controller_for(1).active
    listener(_rtp(1001))  # human speaks
    ctl = mgr.controller_for(1)
    assert ctl.active and ctl.reason == "human"
    mgr.close_guild(1)


def test_adapter_human_off_by_default_no_learning():
    settings = DuckingSettings(target_bot_ids=(999,))  # mode=bot
    mgr, _ = _manager(settings)
    members = [NS(id=555, bot=True), NS(id=42, bot=False)]
    vc, listeners = _fake_vc(members)
    assert mgr.attach_voice_client(1, vc)
    mgr._handle_voice_gateway_message(
        1, {"op": 5, "d": {"user_id": "42", "ssrc": 1001}})
    assert mgr._guilds[1].human_ssrc_by_user == {}
    listeners[0](_rtp(1001))
    assert not mgr.controller_for(1).active
    mgr.close_guild(1)


def test_adapter_voice_state_leave_and_mute_clear():
    settings = DuckingSettings(mode="human")
    mgr, _ = _manager(settings)
    members = [NS(id=555, bot=True), NS(id=42, bot=False)]
    vc, _ = _fake_vc(members)
    assert mgr.attach_voice_client(1, vc)
    ctl = mgr.controller_for(1)
    member = NS(id=42, bot=False, guild=NS(id=1, me=NS(id=555)))
    chan = NS(id=777)
    ctl.handle_human_packet(42)
    asyncio.run(mgr.on_voice_state_update(
        member, NS(channel=chan), NS(channel=None, self_mute=False,
                                     mute=False, self_deaf=False,
                                     deaf=False)))
    assert not ctl.active
    ctl.handle_human_packet(42)
    asyncio.run(mgr.on_voice_state_update(
        member, NS(channel=chan),
        NS(channel=chan, self_mute=True, mute=False,
           self_deaf=False, deaf=False)))
    assert not ctl.active
    mgr.close_guild(1)


# -- UI construction ----------------------------------------------------------

def test_settings_ui_constructs_with_mode_and_privacy_notice():
    settings = DuckingSettings(mode="both", target_bot_ids=(999,))
    embed = ducking_settings_embed(settings)
    text = " ".join(
        [embed.title or "", embed.description or ""]
        + [f"{f.name} {f.value}" for f in embed.fields])
    assert "おひたしEdition" in text
    assert "両方" in text
    assert "録音・文字起こし" in text
    assert "3 秒続いたら" in text
    assert "ui." not in text  # no raw translation keys
    view = make_ducking_settings_view(
        guild_id=1, settings=settings, save_settings=lambda g, s: None)
    labels = [getattr(item, "label", None) or getattr(item, "placeholder", "")
              for item in view.children]
    assert any("ダッキング対象" in (label or "") for label in labels)
    assert any(label == "人間発話の詳細" for label in labels)


# -- onset delay (speech must continue 3s before ducking) -------------------

def _speak(ctl, user, start, end, step=0.4):
    t = start
    while t <= end:
        ctl.handle_human_packet(user, now=t)
        t += step


def test_short_utterance_does_not_duck():
    ctl, events = make(mode="human", target_bot_ids=(),
                       human_onset_delay_seconds=3.0)
    _speak(ctl, 1, 0.0, 2.0)  # 2s of speech, then stops
    assert not ctl.active
    assert ctl.human_waiting(now=2.0)
    ctl.tick(now=2.7)  # hold expired
    assert not ctl.active
    assert not ctl.human_waiting(now=2.7)
    assert all(not e[2] for e in events)


def test_sustained_speech_ducks_after_onset():
    ctl, events = make(mode="human", target_bot_ids=(),
                       human_onset_delay_seconds=3.0)
    _speak(ctl, 1, 0.0, 2.8)
    assert not ctl.active
    assert ctl.next_deadline(now=2.8) == 3.0  # onset deadline
    ctl.handle_human_packet(1, now=3.0)
    assert ctl.active and ctl.reason == "human"
    assert events[-1] == (0.30, 0.30, True)
    # Once engaged, hold/release behave as before.
    ctl.tick(now=3.5)
    assert ctl.active
    ctl.tick(now=3.61)
    assert not ctl.active
    # Onset must be earned again for the next conversation.
    _speak(ctl, 1, 10.0, 11.0)
    assert not ctl.active


def test_stop_before_onset_resets_timer():
    ctl, _ = make(mode="human", target_bot_ids=(),
                  human_onset_delay_seconds=3.0)
    _speak(ctl, 1, 0.0, 2.0)
    ctl.tick(now=2.7)  # stopped before onset
    _speak(ctl, 1, 5.0, 7.5, step=0.5)  # new run: only 2.5s so far
    assert not ctl.active
    ctl.handle_human_packet(1, now=8.0)
    assert ctl.active


def test_aggregate_continuity_across_speakers():
    ctl, _ = make(mode="human", target_bot_ids=(),
                  human_onset_delay_seconds=3.0)
    _speak(ctl, 1, 0.0, 1.6)
    # User 1 stops, user 2 starts within hold: same conversation.
    _speak(ctl, 2, 2.0, 2.8)
    assert not ctl.active
    ctl.handle_human_packet(2, now=3.2)
    assert ctl.active


def test_gap_beyond_hold_breaks_continuity():
    ctl, _ = make(mode="human", target_bot_ids=(),
                  human_onset_delay_seconds=3.0)
    _speak(ctl, 1, 0.0, 2.0)
    # Next packet after >hold gap, without a tick in between.
    ctl.handle_human_packet(1, now=3.0)
    assert not ctl.active
    _speak(ctl, 1, 3.4, 5.8)
    assert not ctl.active
    ctl.handle_human_packet(1, now=6.0)
    assert ctl.active


def test_both_mode_bot_immediate_human_delayed():
    ctl, events = make(mode="both", human_onset_delay_seconds=3.0)
    ctl.handle_packet(now=0.0)  # bot ducks immediately
    assert ctl.active and ctl.reason == "bot"
    ctl.handle_human_packet(7, now=0.4)
    assert ctl.reason == "bot"  # human not yet engaged
    ctl2, _ = make(mode="both", human_onset_delay_seconds=3.0)
    _speak(ctl2, 7, 0.0, 2.0)
    assert not ctl2.active
    ctl2.handle_packet(now=2.0)
    assert ctl2.active and ctl2.reason == "bot"


def test_select_target_bot_ids_skips_humans():
    users = [NS(id=999, bot=True, name="tts"),
             NS(id=42, bot=False, name="human", display_name="ゆう"),
             NS(id=888, bot=True, name="other"),
             NS(id=999, bot=True, name="tts")]
    ids, skipped = select_target_bot_ids(users)
    assert ids == (999, 888)
    assert skipped == ("ゆう",)
    assert select_target_bot_ids([]) == ((), ())


def test_settings_view_has_bot_and_channel_selects():
    import discord
    settings = DuckingSettings(mode="both", target_bot_ids=(999,),
                               text_channel_ids=(123, 456))
    view = make_ducking_settings_view(
        guild_id=1, settings=settings, save_settings=lambda g, s: None)
    user_selects = [i for i in view.children
                    if isinstance(i, discord.ui.UserSelect)]
    channel_selects = [i for i in view.children
                       if isinstance(i, discord.ui.ChannelSelect)]
    assert len(user_selects) == 1 and len(channel_selects) == 1
    assert user_selects[0].min_values == 0  # clearable
    assert user_selects[0].max_values > 1
    assert channel_selects[0].min_values == 0  # empty = all channels
    assert channel_selects[0].channel_types == [discord.ChannelType.text]
    assert [d.id for d in user_selects[0].default_values] == [999]
    assert [d.id for d in channel_selects[0].default_values] == [123, 456]
    rows = {}
    for item in view.children:
        rows.setdefault(item.row, []).append(item)
    assert max(rows) <= 4
    assert all(len(items) <= 5 for items in rows.values())
    labels = [getattr(i, "label", None) for i in view.children]
    assert "IDで指定" in labels  # fallback kept
    embed = ducking_settings_embed(settings)
    text = " ".join(f"{f.name} {f.value}" for f in embed.fields)
    assert "<@999>" in text and "<#123>" in text
