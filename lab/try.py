"""For bench.py. Plays the part of the receiver: stereo made from the pretend film, then what the follower does with it."""

import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
from surround import CHANNELS, RATE, Film, Follower, low_rate  # noqa: E402

CHUNK = RATE // 10


def received(path, track, start, seconds, codec="alac", filters="volume=0.7"):
    """What a player sends: its own stereo, resampled, compressed, 16 bits."""
    work = Path(path).parent / f"sent-{track}-{start}-{codec}-{abs(hash(filters))}.{'m4a' if codec != 'pcm_s16le' else 'wav'}"
    rate = [] if codec in ("alac", "pcm_s16le") else ["-b:a", "256k"]
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(start), "-i", path, "-map", f"0:a:{track}", "-t", str(seconds),
                    "-af", f"aresample=44100,aformat=channel_layouts=stereo,{filters}", "-c:a", codec, *rate, "-sample_fmt",
                    {"alac": "s16p", "pcm_s16le": "s16"}.get(codec, "fltp"), work], check=True)
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", work, "-f", "s16le", "-"], check=True, capture_output=True).stdout
    work.unlink()
    return np.frombuffer(raw, np.int16).reshape(-1, 2).astype(np.float32) / 32768


def films_of(path):
    films = [Film(path, 0), Film(path, 1)]
    for film, low in zip(films, low_rate(str(path), (0, 1), 0, 36000)):
        film.low = low
    return films


def run(films, sound):
    """Feeds the sound. Says when it was found, how exact, how long it stayed."""
    follower = Follower(films)
    shares, slowest, positions = [], 0, []
    for at in range(0, len(sound) - CHUNK + 1, CHUNK):
        begin = time.perf_counter()
        six, share = follower.push(sound[at : at + CHUNK])
        slowest = max(slowest, time.perf_counter() - begin)
        shares.append(share.mean())
        positions.append(None if six is None or follower.next is None else (follower.next - CHUNK - at) / RATE)
    return follower, np.array(shares), positions, slowest

