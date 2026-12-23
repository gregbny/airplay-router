"""A small film for the tests, for want of a real one: 5.1 noise that swells, the centre differs with the language.
python3 make_film.py <folder>: film.mkv (90 s), stereo.wav (what a player makes of the English track, from 20 s on)"""

import subprocess
import sys

import numpy as np

folder, rate, n = sys.argv[1], 48000, 90 * 48000
rng = np.random.default_rng(5)
swell = np.stack([np.interp(np.arange(n), np.arange(181) * 24000, rng.uniform(0.01, 0.12, 181)) for _ in range(7)], 1)
sound = np.cumsum(rng.standard_normal((n, 7)), 0)
sound = (sound[400:] - sound[:-400]) / 20 * swell[400:]
inputs, codecs = [], []
for i, (centre, codec) in enumerate(((2, "eac3"), (6, "ac3"))):
    sound[:, [0, 1, centre, 3, 4, 5]].clip(-1, 1).astype(np.float32).tofile(f"{folder}/{i}.raw")
    inputs += ["-f", "f32le", "-ar", str(rate), "-ch_layout", "5.1(side)", "-i", f"{folder}/{i}.raw"]
    codecs += ["-map", str(i), f"-c:a:{i}", codec, f"-b:a:{i}", "448k"]
subprocess.run(["ffmpeg", "-v", "error", "-y", *inputs, *codecs, f"{folder}/film.mkv"], check=True)
subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", "20", "-i", f"{folder}/film.mkv", "-map", "0:a:1", "-ac", "2", "-ar", "44100",
                "-c:a", "pcm_s16le", f"{folder}/stereo.wav"], check=True)
