"""Local simulation benchmark (NOT a real-Discord measurement).

Measures, on this machine:
 1. estimator throughput
 2. controller event handling for N guilds (messages + 50 pkt/s packets)
 3. PCM mixing cost of the existing mix approach (numpy, 20ms frames)
 4. memory: RSS before/after creating N guild controllers + queues
Run: python3 bench/bench.py
"""
import resource
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tsukemono import DuckingSettings, GuildDuckingController, estimate_duration  # noqa: E402

TEXT = "今日はいい天気ですね。音楽を聞きながら、ゆっくり話しましょう！https://example.com 😀"


def rss_mb():
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def main():
    print(f"python {sys.version.split()[0]}")
    # 1. estimator
    n = 20000
    t0 = time.process_time()
    for _ in range(n):
        estimate_duration(TEXT, 7.0)
    dt = time.process_time() - t0
    print(f"estimator: {n} msgs in {dt:.3f}s CPU = {n/dt:,.0f} msg/s, "
          f"{dt/n*1e6:.1f} us/msg")

    # 2. controllers: simulate 60s, each guild 1 msg/5s + packets 50/s while speaking
    for guilds in (1, 10, 32, 100):
        ctls = [GuildDuckingController(
            DuckingSettings(target_bot_ids=(1,)), lambda *a: None)
            for _ in range(guilds)]
        tracemalloc.start()
        t0 = time.process_time()
        events = 0
        for step in range(60 * 50):  # 20ms steps, 60 seconds
            now = step * 0.02
            for c in ctls:
                if step % 250 == 0:
                    c.handle_message(TEXT, now=now); events += 1
                c.handle_packet(now=now); events += 1
                if step % 50 == 0:
                    c.tick(now=now)
        dt = time.process_time() - t0
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        print(f"controllers x{guilds}: 60s sim, {events:,} events, "
              f"{dt:.3f}s CPU ({dt/60*100:.2f}% of 1 core), "
              f"traced peak {peak/1024:.0f} KiB")

    # 3. PCM mixing (numpy, like MusicSpeechMixer.mix_pcm_frames)
    try:
        import numpy as np
        frames = [np.random.randint(-20000, 20000, 1920, dtype=np.int16)
                  for _ in range(3)]
        gains = [0.35, 1.0, 0.32]
        n = 5000  # 100 seconds of audio per guild
        t0 = time.process_time()
        for _ in range(n):
            acc = np.zeros(1920, dtype=np.int32)
            for f, g in zip(frames, gains):
                acc += np.trunc(f.astype(np.float32) * g).astype(np.int32)
            np.clip(acc, -32768, 32767).astype(np.int16).tobytes()
        dt = time.process_time() - t0
        print(f"pcm mix 3 layers: {n} frames (100s audio) in {dt:.3f}s CPU "
              f"= {dt/100*100:.2f}% of 1 core per VC")
    except ImportError:
        print("pcm mix: numpy unavailable, skipped")

    print(f"process max RSS: {rss_mb():.1f} MiB (includes interpreter+numpy)")


if __name__ == "__main__":
    main()
