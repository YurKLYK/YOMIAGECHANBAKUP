"""Unit tests for Tsukemono core. Run: python3 -m unittest discover -s tests -v
(from the tsukemono work directory). No discord / TTS dependency."""
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from tsukemono import (  # noqa: E402
    CorrectionStats, DuckingSettings, GuildDuckingController,
    estimate_duration, parse_rtp_ssrc, parse_speaking_payload,
)
from tsukemono.store import TsukemonoStore  # noqa: E402


def make_controller(**kw):
    events = []
    settings = DuckingSettings(target_bot_ids=(999,), **kw)
    ctl = GuildDuckingController(
        settings, lambda m, a, act: events.append((m, a, act)))
    return ctl, events


class TestEstimator(unittest.TestCase):
    def test_longer_text_longer_duration(self):
        a = estimate_duration("こんにちは", 7.0)
        b = estimate_duration("こんにちは" * 10, 7.0)
        self.assertGreater(b.duration_seconds, a.duration_seconds)

    def test_speed(self):
        slow = estimate_duration("あいうえおかきくけこ" * 7, 7.0)
        fast = estimate_duration("あいうえおかきくけこ" * 7, 14.0)
        self.assertAlmostEqual(slow.duration_seconds, 10.0, places=5)
        self.assertAlmostEqual(fast.duration_seconds, 5.0, places=5)

    def test_punctuation_and_newline_pauses(self):
        plain = estimate_duration("あいうえおかきくけこ", 7.0)
        punct = estimate_duration("あいうえお。かきくけこ、\nさしすせそ", 7.0)
        self.assertGreater(punct.pause_seconds, 0.5)
        self.assertGreater(punct.duration_seconds, plain.duration_seconds)

    def test_url_not_counted_raw(self):
        url = "https://example.com/" + "a" * 200
        est = estimate_duration(url, 7.0)
        self.assertLess(est.effective_chars, 20)

    def test_emoji_and_mentions(self):
        est = estimate_duration("<@123456789> <:wave:987654321> 😀😀", 7.0)
        self.assertLess(est.effective_chars, 20)
        self.assertGreater(est.duration_seconds, 0)

    def test_code_block_capped(self):
        est = estimate_duration("```\n" + "x" * 5000 + "\n```", 7.0)
        self.assertLessEqual(est.effective_chars, 20)

    def test_empty(self):
        self.assertEqual(estimate_duration("", 7.0).duration_seconds, 0.0)
        self.assertEqual(estimate_duration("   ", 7.0).duration_seconds, 0.0)

    def test_repeat_capped(self):
        est = estimate_duration("あ" * 100, 7.0)
        self.assertLessEqual(est.effective_chars, 10)


class TestControllerEstimation(unittest.TestCase):
    def test_duck_window_with_delay(self):
        ctl, events = make_controller(start_delay_seconds=1.0)
        ctl.handle_message("あいうえおかきくけこ" * 7, now=0.0)  # est 1.0..11.0
        self.assertFalse(ctl.active)  # not yet (attack lead 0.15)
        ctl.tick(now=0.9)
        self.assertTrue(ctl.active)
        ctl.tick(now=11.0 + 0.6 + 0.01)  # end + margin
        self.assertFalse(ctl.active)
        self.assertEqual([e[2] for e in events], [True, False])
        self.assertEqual(events[0][0], ctl.settings.music_duck_ratio)

    def test_virtual_queue_consecutive(self):
        ctl, events = make_controller(start_delay_seconds=0.5)
        ctl.handle_message("あいうえおかきくけこ" * 3 + "あいうえお", now=0.0)   # 0.5..5.5
        ctl.handle_message("あいうえおかきくけこ" * 3 + "あいうえお", now=1.0)   # queued 5.5..10.5
        ctl.tick(now=5.4)
        self.assertTrue(ctl.active)
        ctl.tick(now=6.0)
        self.assertTrue(ctl.active)  # no pumping between messages
        ctl.tick(now=10.5 + 0.61)
        self.assertFalse(ctl.active)
        self.assertEqual([e[2] for e in events], [True, False])

    def test_queue_cap(self):
        ctl, _ = make_controller(max_queue_size=3)
        results = [ctl.handle_message("あいうえおかきくけこ" * 7, now=float(i)) for i in range(6)]
        self.assertEqual(results.count(True), 3)
        self.assertEqual(ctl.dropped_messages, 3)

    def test_unconfigured_no_duck(self):
        events = []
        ctl = GuildDuckingController(
            DuckingSettings(), lambda m, a, act: events.append(act))
        self.assertFalse(ctl.handle_message("あいうえおかきくけこ" * 7, now=0.0))
        self.assertFalse(ctl.active)

    def test_failsafe_max_duck(self):
        ctl, _ = make_controller(max_duck_seconds=10.0, start_delay_seconds=0.0)
        ctl.handle_message("あいうえおかきくけこ" * 70, now=0.0)  # capped estimate 100s
        ctl.tick(now=1.0)
        self.assertTrue(ctl.active)
        ctl.tick(now=11.5)
        self.assertFalse(ctl.active)


class TestControllerPackets(unittest.TestCase):
    def test_packet_duck_and_silence_release(self):
        ctl, events = make_controller(silence_threshold_seconds=0.45,
                                      end_margin_seconds=0.0)
        ctl.handle_packet(now=0.0)
        self.assertTrue(ctl.active)
        ctl.handle_packet(now=0.2)
        ctl.tick(now=0.5)  # 0.3s silence < threshold: stay ducked
        self.assertTrue(ctl.active)
        ctl.tick(now=0.7)  # 0.5s silence >= threshold: release
        self.assertFalse(ctl.active)

    def test_short_silence_does_not_pump(self):
        ctl, events = make_controller()
        ctl.handle_packet(now=0.0)
        ctl.tick(now=0.3)
        ctl.handle_packet(now=0.35)  # punctuation pause
        ctl.tick(now=0.6)
        self.assertTrue(ctl.active)
        self.assertEqual([e[2] for e in events], [True])

    def test_external_bot_left_releases(self):
        ctl, _ = make_controller()
        ctl.handle_message("あいうえおかきくけこ" * 7, now=0.0)
        ctl.tick(now=2.0)
        self.assertTrue(ctl.active)
        ctl.handle_external_bot_left(now=2.1)
        self.assertFalse(ctl.active)
        self.assertEqual(ctl.queued, 0)

    def test_close_releases_and_blocks(self):
        ctl, _ = make_controller()
        ctl.handle_packet(now=0.0)
        ctl.close(now=0.1)
        self.assertFalse(ctl.active)
        ctl.handle_packet(now=0.2)
        self.assertFalse(ctl.active)
        self.assertIsNone(ctl.next_deadline(now=0.2))

    def test_callback_failure_recovers(self):
        def boom(m, a, act):
            raise RuntimeError("mixer gone")
        ctl = GuildDuckingController(
            DuckingSettings(target_bot_ids=(1,)), boom)
        ctl.handle_packet(now=0.0)
        self.assertFalse(ctl.active)  # forced release, no wedge
        self.assertIsNotNone(ctl.last_callback_error)

    def test_multi_guild_independence(self):
        a, _ = make_controller()
        b, _ = make_controller()
        a.handle_packet(now=0.0)
        self.assertTrue(a.active)
        self.assertFalse(b.active)
        b.handle_message("あいうえおかきくけこ" * 7, now=0.0)
        b.tick(now=2.0)
        self.assertTrue(b.active)
        a.handle_external_bot_left(now=2.0)
        self.assertFalse(a.active)
        self.assertTrue(b.active)


class TestCorrection(unittest.TestCase):
    def test_ema_learns_speed_and_delay(self):
        ctl, _ = make_controller(start_delay_seconds=0.8)
        # 70 chars, actually spoken 0.5..7.5 (7s => 10 cps, delay 0.5)
        ctl.handle_message("あいうえおかきくけこ" * 7, now=0.0)
        t = 0.5
        while t <= 7.5:
            ctl.handle_packet(now=t)
            t += 0.5
        ctl.tick(now=7.5 + 0.46)
        self.assertEqual(ctl.stats.samples, 1)
        self.assertAlmostEqual(ctl.stats.chars_per_second, 10.0, places=4)
        self.assertAlmostEqual(ctl.stats.start_delay_seconds, 0.5, places=4)

    def test_ambiguous_observation_excluded(self):
        ctl, _ = make_controller()
        ctl.handle_message("あいうえおかきくけこ" * 3 + "あいうえお", now=0.0)
        ctl.handle_message("あいうえおかきくけこ" * 3 + "あいうえお", now=0.1)
        ctl.handle_packet(now=1.0)  # matches both jobs -> ambiguous
        ctl.handle_packet(now=3.0)
        ctl.tick(now=3.5)
        self.assertEqual(ctl.stats.samples, 0)

    def test_implausible_rejected(self):
        stats = CorrectionStats()
        self.assertFalse(stats.observe_utterance(
            effective_chars=70, estimated_duration=10, observed_duration=0.5))
        self.assertFalse(stats.observe_utterance(
            effective_chars=70, estimated_duration=10, observed_duration=100))
        self.assertEqual(stats.samples, 0)

    def test_reset(self):
        stats = CorrectionStats()
        stats.observe_utterance(effective_chars=70, estimated_duration=10,
                                observed_duration=10)
        stats.reset()
        self.assertEqual(stats.samples, 0)
        self.assertIsNone(stats.chars_per_second)


class TestPacketParsing(unittest.TestCase):
    def test_rtp_ssrc(self):
        pkt = struct.pack(">BBHII", 0x80, 120, 1, 0, 0xDEADBEEF) + b"\x00" * 20
        self.assertEqual(parse_rtp_ssrc(pkt), 0xDEADBEEF)

    def test_rejects_garbage(self):
        self.assertIsNone(parse_rtp_ssrc(b""))
        self.assertIsNone(parse_rtp_ssrc(b"\x00" * 20))
        rtcp = struct.pack(">BBHII", 0x80, 200, 1, 0, 123) + b"\x00" * 8
        self.assertIsNone(parse_rtp_ssrc(rtcp))

    def test_speaking_payload(self):
        self.assertEqual(
            parse_speaking_payload({"op": 5, "d": {"user_id": "42", "ssrc": 7}}),
            (42, 7))
        self.assertIsNone(parse_speaking_payload({"d": {}}))
        self.assertIsNone(parse_speaking_payload({}))


class TestSettingsStore(unittest.TestCase):
    def test_clamping_and_roundtrip(self):
        s = DuckingSettings(music_duck_ratio=5.0, attack_seconds=0.0,
                            target_bot_ids=[1, 2])
        self.assertEqual(s.music_duck_ratio, 1.0)
        self.assertGreaterEqual(s.attack_seconds, 0.01)
        self.assertEqual(DuckingSettings.from_dict(s.to_dict()), s)

    def test_store_roundtrip(self):
        with tempfile.TemporaryDirectory() as td:
            store = TsukemonoStore(str(Path(td) / "beta.db"))
            s = DuckingSettings(target_bot_ids=(42,), music_duck_ratio=0.2)
            store.save_settings(100, s)
            self.assertEqual(store.load_settings(100), s)
            self.assertEqual(store.load_settings(999), DuckingSettings())
            stats = CorrectionStats(samples=3, chars_per_second=9.0)
            store.save_stats(100, 42, stats)
            self.assertEqual(store.load_stats(100, 42).samples, 3)
            store.reset_stats(100)
            self.assertEqual(store.load_stats(100, 42).samples, 0)
            store.close()


class TestNoTTSLoaded(unittest.TestCase):
    def test_import_does_not_load_tts(self):
        root = Path(__file__).resolve().parent.parent
        code = (
            "import tsukemono, tsukemono.store, tsukemono.guard as g;"
            "g.assert_no_tts_loaded(); print('OK', g.loaded_tts_modules())"
        )
        proc = subprocess.run([sys.executable, "-c", code], cwd=root,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("OK []", proc.stdout)


class TestDaveDiagnostics(unittest.TestCase):
    def _adapter(self):
        # Load working/tsukemono/discord_adapter.py directly: the
        # tsukemono_edition/ copy is the docs snapshot, not runtime.
        import importlib.util
        path = (Path(__file__).resolve().parent.parent.parent
                / "tsukemono" / "discord_adapter.py")
        spec = importlib.util.spec_from_file_location("discord_adapter", path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module

    def test_packet_detection_env_switch(self):
        import os
        from unittest import mock
        adapter = self._adapter()
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertTrue(adapter.packet_detection_enabled())
        for value in ("0", "false", "off", "no"):
            with mock.patch.dict(os.environ, {"TSUKEMONO_PACKET_DETECTION": value}):
                self.assertFalse(adapter.packet_detection_enabled())

    def test_dave_state_snapshot(self):
        adapter = self._adapter()

        class Session:
            ready = True

        class Connection:
            dave_protocol_version = 1
            dave_session = Session()
            can_encrypt = True
            mode = "aead_xchacha20_poly1305_rtpsize"

        self.assertEqual(
            adapter._dave_state(Connection()),
            (1, True, True, "aead_xchacha20_poly1305_rtpsize"),
        )
        self.assertEqual(adapter._dave_state(None), (None, None, None, None))

    def test_hook_passes_binary_and_original_untouched(self):
        import asyncio
        adapter = self._adapter()
        manager = adapter.TsukemonoDuckingManager(
            get_settings=lambda gid: None,
            get_mixer=lambda gid: None,
        )
        state = manager._state_for(123)
        seen = []

        async def original(ws, msg):
            seen.append(msg)

        class Connection:
            hook = staticmethod(original)

        class Ws:
            _hook = staticmethod(original)

        class VoiceClient:
            ws = Ws()

        connection = Connection()
        manager._install_speaking_hook(state, VoiceClient(), connection)
        binary = b"\x00\x01\x1d mls-bytes"
        asyncio.run(connection.hook(None, binary))
        asyncio.run(connection.hook(None, {"op": 25, "d": {}}))
        self.assertEqual(seen, [binary, {"op": 25, "d": {}}])

    def test_dave_binary_logging_passes_through(self):
        import asyncio
        adapter = self._adapter()
        manager = adapter.TsukemonoDuckingManager(
            get_settings=lambda gid: None,
            get_mixer=lambda gid: None,
        )
        state = manager._state_for(456)
        seen = []

        class Ws:
            async def received_binary_message(self, msg):
                seen.append(("recv", msg))

            async def send_binary(self, opcode, data):
                seen.append(("send", opcode, data))

        class VoiceClient:
            ws = Ws()

        vc = VoiceClient()
        manager._install_dave_binary_logging(state, vc)
        frame = b"\x00\x02\x19external-sender-bytes"
        asyncio.run(vc.ws.received_binary_message(frame))
        asyncio.run(vc.ws.send_binary(26, b"key-package"))
        self.assertEqual(
            seen, [("recv", frame), ("send", 26, b"key-package")]
        )
        # Detach restores originals.
        manager._detach_voice_client(state)
        self.assertNotIn(
            "_tsukemono_wrapped",
            vars(vc.ws).get("received_binary_message", object()).__dict__
            if hasattr(vars(vc.ws).get("received_binary_message"), "__dict__")
            else {},
        )


if __name__ == "__main__":
    unittest.main()
