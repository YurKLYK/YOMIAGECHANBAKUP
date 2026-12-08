import json
import tempfile
import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock
import pytest
from pathlib import Path

from src.restart_state import save_voice_connections
from src import restart_state


@pytest.mark.parametrize("members,expected", [([], 0), ([True], 0), ([True, False], 1)])
@pytest.mark.parametrize("attempt", [0, 1])
def test_restore_requires_human_members(monkeypatch, tmp_path, members, expected, attempt):
    class Channel:
        pass

    channel = Channel()
    channel.id = 10
    channel.name = "test"
    channel.members = [SimpleNamespace(bot=value) for value in members]
    guild = SimpleNamespace(id=1, name="test", voice_client=None, get_channel=lambda _: channel)
    client = SimpleNamespace(get_guild=lambda _: guild)
    monkeypatch.setattr(restart_state.discord, "VoiceChannel", Channel)
    monkeypatch.setattr(restart_state.asyncio, "sleep", AsyncMock())
    connect = AsyncMock()
    monkeypatch.setattr(restart_state, "connect_voice_channel", connect)
    path = tmp_path / "voice.json"
    path.write_text(json.dumps([{"guild_id": 1, "channel_id": 10}]))
    asyncio.run(restart_state.restore_voice_connections(client, path, set(), set(), None, None, attempt))
    assert connect.await_count == expected
    assert not path.exists()
    if expected:
        validator = connect.call_args.kwargs["validator"]
        assert validator()
        channel.members = [SimpleNamespace(bot=True)]
        assert not validator()


def test_restore_validator_keeps_its_own_channel(monkeypatch, tmp_path):
    class Channel:
        def __init__(self, channel_id):
            self.id = channel_id
            self.name = str(channel_id)
            self.members = [SimpleNamespace(bot=False)]

    channels = {10: Channel(10), 20: Channel(20)}
    guilds = {
        guild_id: SimpleNamespace(
            id=guild_id,
            name=str(guild_id),
            voice_client=None,
            get_channel=lambda channel_id: channels.get(channel_id),
        )
        for guild_id in (1, 2)
    }
    monkeypatch.setattr(restart_state.discord, "VoiceChannel", Channel)
    connect = AsyncMock()
    monkeypatch.setattr(restart_state, "connect_voice_channel", connect)
    state_path = tmp_path / "voice.json"
    state_path.write_text(json.dumps([
        {"guild_id": 1, "channel_id": 10},
        {"guild_id": 2, "channel_id": 20},
    ]))

    asyncio.run(restart_state.restore_voice_connections(
        SimpleNamespace(get_guild=lambda guild_id: guilds.get(guild_id)),
        state_path, set(), set(), None, None, attempt=1,
    ))
    first_validator = connect.await_args_list[0].kwargs["validator"]
    second_validator = connect.await_args_list[1].kwargs["validator"]
    channels[10].members = [SimpleNamespace(bot=True)]
    assert not first_validator()
    assert second_validator()


def test_failed_music_resolution_keeps_restart_snapshot_for_retry(monkeypatch, tmp_path):
    class Channel:
        id = 10
        name = "music"
        members = [SimpleNamespace(bot=False)]

    voice = SimpleNamespace(is_connected=lambda: True)
    guild = SimpleNamespace(id=1, name="test", voice_client=voice, get_channel=lambda _: Channel())
    player = SimpleNamespace(
        bind=lambda *_args, **_kwargs: None,
        restore_restart_snapshot=AsyncMock(return_value=False),
        current=None,
        queue=[],
    )
    monkeypatch.setattr(restart_state.discord, "VoiceChannel", Channel)
    path = tmp_path / "voice.json"
    snapshot = [{
        "guild_id": 1, "channel_id": 10, "mode": "music",
        "music": {"current": {"source": "https://example.test/song", "position_seconds": 42}, "queue": []},
    }]
    path.write_text(json.dumps(snapshot))
    asyncio.run(restart_state.restore_voice_connections(
        SimpleNamespace(get_guild=lambda _: guild), path, set(), set(),
        lambda _: player, lambda _: {}, attempt=99,
    ))
    assert json.loads(path.read_text()) == snapshot
    player.restore_restart_snapshot.assert_awaited_once()


class RestartStateTest(unittest.TestCase):
    def test_persists_mix_mode_separately_from_music(self):
        class Guild:
            def __init__(self, guild_id):
                self.id = guild_id

        class Channel:
            def __init__(self, guild_id, channel_id):
                self.guild = Guild(guild_id)
                self.id = channel_id

        class VoiceClient:
            def __init__(self, guild_id, channel_id):
                self.channel = Channel(guild_id, channel_id)

        class Client:
            voice_clients = [VoiceClient(1, 10), VoiceClient(2, 20), VoiceClient(3, 30)]

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "voice.json"
            saved = save_voice_connections(Client(), path, {2, 3}, {3})
            self.assertEqual([item["mode"] for item in saved], ["voice", "music", "mix"])
            self.assertEqual(json.loads(path.read_text()), saved)

    def test_persists_current_track_and_queue_for_music_mode(self):
        class Guild:
            id = 1

        class Channel:
            guild = Guild()
            id = 10

        class VoiceClient:
            channel = Channel()

        class Client:
            voice_clients = [VoiceClient()]

        class Player:
            def restart_snapshot(self):
                return {"current": {"source": "https://example.test/a", "position_seconds": 12, "paused": True}, "queue": ["https://example.test/b"]}

        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "voice.json"
            saved = save_voice_connections(Client(), path, {1}, set(), {1: Player()})
        self.assertEqual(saved[0]["music"]["current"]["position_seconds"], 12)
        self.assertEqual(saved[0]["music"]["queue"], ["https://example.test/b"])


if __name__ == "__main__":
    unittest.main()
