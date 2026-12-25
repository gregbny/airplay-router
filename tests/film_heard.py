"""For films.sh: what the three speakers played against what the film's mix must be. python3 film_heard.py <folder>
The one that gets the stereo says which moment of the film it was."""

import json
import subprocess
import sys

import numpy as np

sys.path[:0] = [sys.argv[2] if len(sys.argv) > 2 else "/app"]
import sound as settings  # noqa: E402
from stage import RATE, Stage  # noqa: E402
from surround import DOWNMIX, correlate, sharpen  # noqa: E402

folder, CHUNK = sys.argv[1], 4576


def heard(name):
    return np.fromfile(f"{folder}/{name}.raw", "<i2").reshape(-1, 2) / 32768


def compare(name, sound, wanted, around=300):
    """For each second, as the clocks differ a little: (frames later than wanted, share of the energy that differs, how loud)"""
    found = []
    for at in range(RATE, min(len(sound), len(wanted)) - 2 * RATE, RATE):
        part = sound[at : at + RATE]
        lag = around - int(np.argmax(correlate(sharpen(part.sum(1)), sharpen(wanted[at - around : at + RATE + around].sum(1)))))
        same = wanted[at - lag : at - lag + RATE]
        gain = np.sum(part * same) / np.sum(same**2)
        rest = np.sum((part - gain * same) ** 2, 1).reshape(-1, 441).sum(1)
        if rest.sum() > 0.05 * np.sum(part**2):
            share = np.sum(part**2, 1).reshape(-1, 441).sum(1)
            print(f"{name}: % that differs in each 10 ms of second {at // RATE}:", " ".join(f"{100 * r / max(s, 1e-9):.0f}" for r, s in zip(rest, share)))
        found.append((lag, float(np.sum((part - gain * same) ** 2) / np.sum(part**2)), float(gain)))
    print(f"{name}:", ", ".join(f"{lag:+d} frames, {100 * differs:.2f} % differs, x{gain:.3f}" for lag, differs, gain in found), flush=True)
    return found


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
stage.mixes = settings.in_step([settings.film(json.loads(m) if m.startswith("{") else m) for m in sys.argv[3:5]] + [None] * 2)
for i in range(at - before, at + len(plain), CHUNK):
    six = film[i : i + CHUNK] * gain
    parts.append(stage.push(six[:, :2], six, np.ones(len(six)), gain))
wanted = np.concatenate(parts)[before:]
# the mix appears slowly in here, not there: compare after that
results = {"plain": compare("plain", plain, gain * stereo[at : at + len(plain)]), "front": compare("front", front[RATE:], wanted[RATE:, :2]),
           "back": compare("back", back[RATE:], wanted[RATE:, 2:4])}
for name in ("front", "back"):
    for (lag, _, _), (reference, _, _) in zip(results[name], results["plain"][1:]):
        assert abs(lag - reference) <= 4, f"{name}: not in step with the stereo"
for name, found in results.items():
    assert all(differs < 0.05 and abs(gain - 1) < 0.07 for _, differs, gain in found), f"{name}: not the sound expected"
# a speaker that follows the clock by one frame within a second makes up to 0.24 % of difference
plain, front, back = (heard(f"stereo-{room}") for room in ("plain", "front", "back"))
for name, sound in (("front", front), ("back", back)):
    for lag, differs, gain in compare(f"{name}, back to the stereo", sound, plain):
        assert abs(lag) <= 4 and differs < 0.005 and abs(gain - 1) < 0.01, f"{name}: not the stereo again"
print("ok")
