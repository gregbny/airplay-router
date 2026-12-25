"""For films.sh: the speakers with a part play something else than the stereo, in step with it. python3 guess_heard.py <folder>"""

import sys

import numpy as np

sys.path[:0] = [sys.argv[2] if len(sys.argv) > 2 else "/app"]
from surround import RATE, correlate, sharpen  # noqa: E402

plain, front, back = (np.fromfile(f"{sys.argv[1]}/guess-{room}.raw", "<i2").reshape(-1, 2) / 32768 for room in ("plain", "front", "back"))
AROUND = 2000
for name, sound in (("front", front), ("back", back)):
    for at in range(RATE, 5 * RATE, RATE):
        part, whole = sound[at : at + RATE].sum(1), plain[at - AROUND : at + RATE + AROUND].sum(1)
        found = correlate(sharpen(part), sharpen(whole))
        lag = AROUND - int(np.argmax(found))
        level = float(np.sqrt(np.mean(part**2) / np.mean(plain[at : at + RATE].sum(1) ** 2)))
        print(f"{name}: second {at // RATE}: {lag:+d} frames, x{level:.2f}", flush=True)
        assert 0.02 < level < 1.5, f"{name}: not what was expected"
        assert name == "back" or abs(lag) <= 4, f"{name}: not in step"
