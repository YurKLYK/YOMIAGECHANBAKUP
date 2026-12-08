import asyncio
from array import array
import json
from pathlib import Path
import random
from types import SimpleNamespace

import numpy as np
import pytest

from src.ambient_audio import AmbientClipCache, AmbientEngine, AmbientRegistry, PRESETS
from src.audio_mixer import MusicSpeechMixer, PCM_FRAME_BYTES, mix_pcm_frames
from src import user_data_db


def test_pcm_mix_keeps_sample_rounding_and_clipping():
    rng = random.Random(20261208)
    for source_count in range(1, 7):
        for _ in range(12):
            frames = [
                bytes(rng.randrange(256) for _ in range(rng.randrange(0, PCM_FRAME_BYTES + 1)))
                for _ in range(source_count)
            ]
            gains = [rng.uniform(0, 2) for _ in frames]
            normalized = [frame[:PCM_FRAME_BYTES].ljust(PCM_FRAME_BYTES, b"\0") for frame in frames]
            expected = bytearray()
            for offset in range(0, PCM_FRAME_BYTES, 2):
                sample = sum(
                    int(int.from_bytes(frame[offset:offset + 2], "little", signed=True) * gain)
                    for frame, gain in zip(normalized, gains, strict=True)
                )
                expected.extend(max(-32768, min(32767, sample)).to_bytes(2, "little", signed=True))
            assert mix_pcm_frames(frames, gains) == expected


def test_pcm_mix_empty_and_gain_count():
    assert mix_pcm_frames([]) == b"\0" * PCM_FRAME_BYTES
    with pytest.raises(ValueError):
        mix_pcm_frames([b"\0" * PCM_FRAME_BYTES], [])


def test_local_assets_are_attributed_and_decodable():
    cache = AmbientClipCache()
    assert len(cache.catalog) == 15
    for item in cache.catalog.values():
        assert item['source'].startswith('https://commons.wikimedia.org/wiki/File:')
        assert item['creator'] and item['license']
        assert (cache.directory / item['file']).stat().st_size > 1000
    async def scenario():
        for asset_id in cache.catalog:
            clip, overlap = await cache.get(asset_id)
            assert clip.shape[1] == 2 and len(clip) > 48000
            assert overlap > 0
        assert cache.bytes_used <= cache.limit_bytes
    asyncio.run(scenario())


def test_ambient_only_and_layer_mixing_preserve_music_and_speech():
    async def scenario():
        cache = AmbientClipCache()
        engine = AmbientEngine(cache, 1)
        first = await engine.add('light_rain', .1, fade_seconds=0)
        second = await engine.add('cafe', .1, fade_seconds=0)
        assert first != second
        mixer = MusicSpeechMixer(music_volume=1, speech_volume=1, guild_id=1)
        mixer.set_ambient(engine)
        ambient_only = mixer.read()
        assert len(ambient_only) == PCM_FRAME_BYTES
        assert any(ambient_only)
        class Frame:
            def __init__(self, value): self.value = value
            def is_opus(self): return False
            def read(self): return array('h', [self.value] * (PCM_FRAME_BYTES//2)).tobytes()
            def cleanup(self): pass
        mixer.set_background(Frame(2000))
        mixer.enqueue_foreground(Frame(3000))
        mixed = mixer.read()
        assert len(mixed) == PCM_FRAME_BYTES
        assert mixed != ambient_only
        mixer.clear_background()
        assert any(mixer.read())  # Music stops; ambience remains.
        engine.update(first, muted=True)
        engine.update(second, volume=.05)
        engine.remove(first, immediate=True)
        assert len(engine.status()['layers']) == 1
        mixer.cleanup()
    asyncio.run(scenario())


def test_preset_crossfade_random_and_isolation():
    async def scenario():
        cache = AmbientClipCache()
        registry = AmbientRegistry(cache)
        left, right = registry.get(1), registry.get(2)
        await left.preset(PRESETS['rainy_cafe'][1])
        await right.add('clock', .1, fade_seconds=0)
        await left.preset(PRESETS['night_camp'][1])
        assert {x['asset'] for x in left.status()['layers']} == {'campfire', 'night_insects'}
        assert right.status()['layers'][0]['asset'] == 'clock'
        await left.configure_random({
            'min_interval': 3, 'max_interval': 3, 'frequency': 1,
            'volume_min': .1, 'volume_max': .1, 'candidates': ['thunder','birds'],
            'max_simultaneous': 2, 'fade_seconds': .1,
        })
        for _ in range(180): left.read()
        assert left._last_random in {'thunder','birds'}
        assert len(left._events) <= 2
        registry.close(1)
        assert registry.active(2)
        assert not registry.active(1)
    asyncio.run(scenario())


def test_missing_asset_does_not_replace_current_preset(tmp_path):
    async def scenario():
        cache = AmbientClipCache()
        engine = AmbientEngine(cache, 1)
        await engine.add('clock')
        before = engine.status()
        with pytest.raises(Exception):
            await engine.preset([('missing', .1)])
        assert engine.status() == before
    asyncio.run(scenario())


def test_preset_db_versions_and_owner_isolation(monkeypatch, tmp_path):
    monkeypatch.setattr(user_data_db, '_DB_PATH', tmp_path / 'bot.db')
    user_data_db.init_db()
    config = {'layers': [{'asset':'clock','volume':.1}], 'ducking':True, 'random':None}
    assert user_data_db.save_ambient_preset(1, 10, '作業', config, 0) == 1
    assert user_data_db.list_ambient_presets(1, 10)[0]['config'] == config
    assert user_data_db.list_ambient_presets(1, 11) == []
    with pytest.raises(RuntimeError):
        user_data_db.save_ambient_preset(1, 10, '作業', {'layers':[]}, 0)
    assert user_data_db.list_ambient_presets(1, 10)[0]['config'] == config
    assert user_data_db.save_ambient_preset(1, 10, '作業', config, 1) == 2
    assert user_data_db.delete_ambient_preset(1, 10, '作業')


def test_menu_controls_are_reachable():
    from src.ambient_views import create_ambient_menu_handler
    cache = AmbientClipCache()
    registry = AmbientRegistry(cache)
    handler = create_ambient_menu_handler(registry, SimpleNamespace(list_ambient_presets=lambda *a: []),
                                          lambda _guild: None, None, set(), set())
    class Response:
        def __init__(self): self.sent = None
        async def send_message(self, **kwargs): self.sent = kwargs
    async def scenario():
        response = Response()
        interaction = SimpleNamespace(guild=SimpleNamespace(id=1), user=SimpleNamespace(id=10), response=response)
        await handler(interaction)
        view = response.sent['view']
        labels = {item.label for item in view.children if hasattr(item, 'label')}
        assert {'レイヤー調整','プリセット保存','ランダム設定','環境音のみ停止','素材・クレジット'} <= labels
        selects = [item for item in view.children if hasattr(item, 'options')]
        assert any(len(item.options) == 15 for item in selects)
        assert any(len(item.options) >= 7 for item in selects)
    asyncio.run(scenario())


def test_menu_can_start_ambient_without_music_or_existing_voice():
    from unittest.mock import AsyncMock
    from src.ambient_views import create_ambient_menu_handler
    from src.audio_mixer import MusicSpeechMixer
    cache = AmbientClipCache()
    registry = AmbientRegistry(cache)
    channel = SimpleNamespace(id=7)
    voice = SimpleNamespace(channel=channel, is_connected=lambda: True, is_playing=lambda: False,
                            is_paused=lambda: False, source=None)
    guild = SimpleNamespace(id=1, voice_client=voice)
    player = SimpleNamespace(mixer=None, voice_client=None)
    def bind(vc, **_kwargs):
        player.voice_client = vc
        player.mixer = MusicSpeechMixer(guild_id=1)
    player.bind = bind
    db = SimpleNamespace(list_ambient_presets=lambda *_args: [], get_guild_mix_settings=lambda _guild: {
        'music_volume': .7, 'speech_volume': 1, 'ducking_volume': .25,
    })
    handler = create_ambient_menu_handler(registry, db, lambda _guild: player, None, set(), set())
    async def scenario():
        response = SimpleNamespace(send_message=AsyncMock(), defer=AsyncMock())
        interaction = SimpleNamespace(
            guild=guild,
            user=SimpleNamespace(id=3, voice=SimpleNamespace(channel=channel),
                                 guild_permissions=SimpleNamespace(administrator=False)),
            response=response, edit_original_response=AsyncMock(),
            followup=SimpleNamespace(send=AsyncMock()),
        )
        await handler(interaction)
        view = response.send_message.call_args.kwargs['view']
        asset_select = next(x for x in view.children if hasattr(x, 'options') and len(x.options) == 15)
        asset_select._values = ['light_rain']
        await asset_select.callback(interaction)
        assert registry.active(1)
        assert player.mixer._ambient is registry.get(1)
        assert any(any(player.mixer.read()) for _ in range(30))
        player.mixer.cleanup()
    asyncio.run(scenario())


def test_ambient_metrics_reach_api_rollups(tmp_path):
    from api_server.store import Store
    from api_server import performance as perf
    stamp = 1796000400
    store = Store(tmp_path / 'metrics.db')
    payload = {
        'machine_id':'one','available':True,'collected_at':stamp,'boot_id':'boot',
        'bot':{'voice_connections':2,'ambient_voice_connections':1,'ambient_layers':3},
        'ambient':{'cache_bytes':1024,'process_cpu_seconds':5,'process_peak_rss_bytes':4096},
        'events':{'ambient_mix_ms':{'hist':{'14':2},'count':2,'sum':2.0},
                  'ambient_errors':{'hist':{'14':1},'count':1,'sum':1.0}},
    }
    with store.connect(write=True) as db:
        perf.ingest(db, payload, stamp)
    summary = perf.query(store, stamp-300, stamp+600, 'one')['summary']
    assert summary['bot.ambient_voice_connections']['mean'] == 1
    assert summary['bot.ambient_layers']['mean'] == 3
    assert summary['ambient.cache_bytes']['mean'] == 1024
    assert summary['ambient_errors']['sum'] == 1


def test_many_guilds_release_layers_and_reuse_cache():
    async def scenario():
        cache = AmbientClipCache()
        registry = AmbientRegistry(cache)
        for guild_id in range(1, 9):
            engine = registry.get(guild_id)
            await engine.add('clock', .05)
            await engine.add('light_rain', .05)
        initial_bytes = cache.bytes_used
        for _ in range(500):
            for engine in registry.engines.values():
                engine.read()
        assert cache.bytes_used == initial_bytes
        assert registry.metrics()['layers'] == 16
        for guild_id in range(1, 9):
            registry.close(guild_id)
        assert registry.metrics()['layers'] == 0
        assert cache.bytes_used <= cache.limit_bytes
    asyncio.run(scenario())
