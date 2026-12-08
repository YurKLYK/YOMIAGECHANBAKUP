"""BGMore's spectral-lag loop search ported from its MIT-licensed looper.js.

The browser's audio capture is replaced with ffmpeg decoding; the feature
extraction, sustained-run selection and sample refinement follow the upstream
algorithm at https://github.com/shipshapen/BGMore.
"""

from __future__ import annotations

import asyncio
import math
import subprocess

import numpy as np

SAMPLE_RATE = 16000
MAX_SCAN_SECONDS = 20 * 60


def find_repeated_loop(pcm: bytes, *, threshold: float = 0.80) -> tuple[float, float] | None:
    """Return the loop bounds from BGMore's spectral search, when found."""
    samples = np.frombuffer(pcm, dtype='<i2').astype(np.float32) / 32768.0
    frame = 2048
    hop = max(frame >> 2, (len(samples) - frame) // 3200)
    if hop <= 0:
        return None
    count = (len(samples) - frame) // hop + 1
    if count < 24:
        return None
    windows = np.lib.stride_tricks.sliding_window_view(samples, frame)[::hop][:count]
    window = np.hanning(frame).astype(np.float32)
    spectrum = np.abs(np.fft.rfft(windows * window, axis=1))
    bands = 48
    edges = np.empty(bands + 1, dtype=np.int32)
    for index in range(bands + 1):
        frequency = 55 * (min(SAMPLE_RATE / 2, 10000) / 55) ** (index / bands)
        edges[index] = max(1, min(frame // 2, round(frequency * frame / SAMPLE_RATE)))
        if index and edges[index] <= edges[index - 1]:
            edges[index] = edges[index - 1] + 1
    features = np.stack([
        np.log1p(spectrum[:, edges[index]:min(edges[index + 1], frame // 2)].sum(axis=1) * 100)
        for index in range(bands)
    ], axis=1)
    features -= features.mean(axis=1, keepdims=True)
    features /= np.maximum(np.linalg.norm(features, axis=1, keepdims=True), 1e-6)
    energies = (spectrum[:, 1:frame // 2] ** 2).sum(axis=1)
    silent = energies < energies.max() * 3e-6
    hop_seconds = hop / SAMPLE_RATE
    min_lag = max(4, round(10 / hop_seconds))
    min_run = max(3, round(3 / hop_seconds))
    max_silence_bridge = max(2, round(4 / hop_seconds))
    candidates = []
    for lag in range(min_lag, count - min_run + 1):
        similarity = np.einsum('ij,ij->i', features[:-lag], features[lag:])
        both_silent = silent[:-lag] & silent[lag:]
        one_silent = silent[:-lag] ^ silent[lag:]
        good = ~both_silent & ~one_silent & (similarity >= threshold)
        in_run = False
        start = musical = gap = neutral = 0
        sim_sum = 0.0
        best_run = None

        def close_run():
            nonlocal in_run, musical, sim_sum, gap, neutral, best_run
            if in_run and musical >= min_run:
                candidate = (musical, sim_sum / musical, start, lag)  # noqa: B023 - closure reads current run state
                if best_run is None or musical > best_run[0]:
                    best_run = candidate
            in_run = False
            musical = 0
            sim_sum = 0.0
            gap = neutral = 0

        for index in range(len(similarity)):
            if both_silent[index]:
                if in_run:
                    neutral += 1
                    if neutral > max_silence_bridge:
                        close_run()
                continue
            if one_silent[index]:
                if in_run:
                    gap += 1
                    if gap > 3:
                        close_run()
                continue
            if good[index]:
                if not in_run:
                    in_run = True
                    start = index
                musical += 1
                sim_sum += float(similarity[index])
                gap = neutral = 0
            elif in_run:
                gap += 1
                if gap > 3:
                    close_run()
        close_run()
        if best_run is not None:
            candidates.append(best_run)
    if not candidates:
        return None
    candidates.sort(key=lambda item: item[0], reverse=True)
    best = candidates[0]
    for candidate in candidates[1:40]:
        if candidate[0] >= 0.92 * best[0] and candidate[1] > best[1] + 0.04:
            best = candidate
    _, _, start_frame, lag = best
    start_sample = min((start_frame + 1) * hop, len(samples) - 1)
    coarse_end = start_sample + lag * hop
    radius = hop + 512
    win = min(round(0.35 * SAMPLE_RATE), len(samples) - (coarse_end + radius) - 1,
              len(samples) - start_sample - 1)
    if win < 256:
        end_sample = min(coarse_end, len(samples) - 1)
    else:
        reference = samples[start_sample:start_sample + win]
        ref_energy = float(reference @ reference)
        if ref_energy < 1e-9:
            end_sample = min(coarse_end, len(samples) - 1)
        else:
            def ncc(delta):
                at = coarse_end + delta
                if at < 0 or at + win > len(samples):
                    return -math.inf
                candidate = samples[at:at + win]
                energy = float(candidate @ candidate)
                return float(reference @ candidate) / math.sqrt(ref_energy * energy) if energy >= 1e-9 else 0.0

            best_delta = max(range(-radius, radius + 1, 4), key=ncc)
            best_delta = max(range(max(-radius, best_delta - 4), min(radius, best_delta + 4) + 1), key=ncc)
            end_sample = min(coarse_end + best_delta, len(samples) - 1)
    return (start_sample / SAMPLE_RATE, end_sample / SAMPLE_RATE)


def _decode(ffmpeg_path: str, url: str, headers: dict[str, str] | None) -> bytes:
    arguments = [ffmpeg_path, '-nostdin', '-loglevel', 'error']
    if headers:
        arguments += ['-headers', ''.join(f'{key}: {value}\r\n' for key, value in headers.items())]
    arguments += ['-i', url, '-t', str(MAX_SCAN_SECONDS), '-vn', '-ac', '1',
                  '-ar', str(SAMPLE_RATE), '-f', 's16le', '-']
    try:
        completed = subprocess.run(arguments, capture_output=True, timeout=MAX_SCAN_SECONDS + 120,
                                   check=False)
    except subprocess.TimeoutExpired as error:
        raise RuntimeError('音声の解析が時間切れになりました。') from error
    if completed.returncode or not completed.stdout:
        raise RuntimeError('音声を解析できませんでした。')
    return completed.stdout


async def analyze_stream(ffmpeg_path: str, url: str, headers: dict[str, str] | None = None,
                         *, threshold: float = 0.80) -> tuple[float, float] | None:
    pcm = await asyncio.to_thread(_decode, ffmpeg_path, url, headers)
    return await asyncio.to_thread(find_repeated_loop, pcm, threshold=threshold)
