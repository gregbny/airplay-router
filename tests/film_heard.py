"""For films.sh: what the three speakers played against what the film's mix must be. python3 film_heard.py <folder>
The one that gets the stereo says which moment of the film it was."""

import subprocess
import sys

import numpy as np

sys.path[:0] = [sys.argv[2] if len(sys.argv) > 2 else "/app"]
from stage import RATE, Stage  # noqa: E402
from surround import DOWNMIX, correlate, sharpen  # noqa: E402

folder, CHUNK = sys.argv[1], 4576


def heard(name):
    return np.fromfile(f"{folder}/{name}.raw", "<i2").reshape(-1, 2) / 32768


def compare(name, sound, wanted, around=300):
    """(frames later than wanted, share of the energy that differs, how loud)"""
    part = sound[RATE : RATE + 6 * RATE] if len(sound) > 8 * RATE else sound[RATE : 3 * RATE]
    hay = wanted[RATE - around : RATE + len(part) + around]
    lag = around - int(np.argmax(correlate(sharpen(part.sum(1)), sharpen(hay.sum(1)))))
    same = wanted[RATE - lag : RATE - lag + len(part)]
    gain = np.sum(part * same) / np.sum(same**2)
    differs = np.sum((part - gain * same) ** 2) / np.sum(part**2)
    print(f"{name}: {lag} frames later than wanted, {100 * differs:.2f} % differs, gain {gain:.3f}, peak {np.abs(sound).max():.2f}", flush=True)
    return abs(lag), differs, gain


plain, front, back = (heard(f"film-{room}") for room in ("plain", "front", "back"))
film = subprocess.run(["ffmpeg", "-v", "error", "-i", f"{folder}/film.mkv", "-map", "0:a:1", "-ac", "6", "-ar", str(RATE), "-f", "f32le", "-"],
                      check=True, stdout=subprocess.PIPE).stdout
film = np.frombuffer(film, np.float32).reshape(-1, 6)
stereo = film @ DOWNMIX
part = plain[RATE : 4 * RATE]
at = int(np.argmax(correlate(sharpen(part.sum(1)), sharpen(stereo.sum(1))))) - RATE
gain = np.sum(plain * stereo[at : at + len(plain)]) / np.sum(stereo[at : at + len(plain)] ** 2)
print(f"at {at / RATE:.3f} s of the film, volume {gain:.3f}", flush=True)
before = min(at, 5 * CHUNK)
stage, parts = Stage(), []
stage.there = 1.0
for i in range(at - before, at + len(plain), CHUNK):
    six = film[i : i + CHUNK] * gain
    parts.append(stage.push(six[:, :2], six, np.ones(len(six)), gain))
wanted = np.concatenate(parts)[before:]
# the mix appears slowly in here, not there: compare after that
results = {"plain": compare("plain", plain, gain * stereo[at : at + len(plain)]), "front": compare("front", front[RATE:], wanted[RATE:, :2]),
           "back": compare("back", back[RATE:], wanted[RATE:, 2:])}
assert all(lag <= 3 for lag, _, _ in results.values()), "not in step"
assert all(differs < 0.03 and abs(gain - 1) < 0.05 for _, differs, gain in results.values()), "not the sound expected"
plain, front, back = (heard(f"stereo-{room}") for room in ("plain", "front", "back"))
for name, sound in (("front", front), ("back", back)):
    lag, differs, gain = compare(f"{name}, back to the stereo", sound, plain)
    assert lag <= 3 and differs < 0.001 and abs(gain - 1) < 0.01, "not the stereo again"
print("ok")
