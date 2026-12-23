"""Plays the part of the receiver: stereo made from the pretend film, then what the follower does with it."""

import subprocess
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
from surround import CHANNELS, RATE, Film, Follower  # noqa: E402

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


def run(films, sound, hint=None, truth=None):
    """Feeds the sound. Says when it was found, how exact, how long it stayed."""
    follower = Follower(films)
    follower.hint = hint
    shares, slowest, positions = [], 0, []
    for at in range(0, len(sound) - CHUNK + 1, CHUNK):
        begin = time.perf_counter()
        six, share = follower.push(sound[at : at + CHUNK])
        slowest = max(slowest, time.perf_counter() - begin)
        shares.append(share.mean())
        positions.append(None if six is None or follower.next is None else (follower.next - CHUNK - at) / RATE)
    return follower, np.array(shares), positions, slowest


if __name__ == "__main__":
    path = Path(sys.argv[1]) / "film.mkv"
    begin = time.perf_counter()
    films = [Film(path, 0), Film(path, 1)]
    print(f"index: {time.perf_counter() - begin:.1f} s")
    for start in map(float, sys.argv[3:]):
        for hinted in (True, False):
            for f in films:
                f.close()
            sound = received(path, 0, start, float(sys.argv[2]))
            f, shares, positions, slowest = run(films, sound, start + 7 if hinted else None)
            offs = [p - start for p in positions if p is not None]
            first = next((i / 10 for i, s in enumerate(shares) if s > 0), None)
            print(f"{start:7.1f} hint={hinted!s:5} from={first} 5.1={shares.mean():.0%} "
                  f"off={min(offs, default=0) * 1000:+.2f}..{max(offs, default=0) * 1000:+.2f} ms slowest={slowest * 1000:.0f} ms "
                  f"log={[(round(t, 1), w, k, m.get('error') and round(m['error'], 4)) for t, w, k, _, m in f.log]}")
