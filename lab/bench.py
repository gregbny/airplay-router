"""Many cases, each one a line. `python3 bench.py <folder> <group>`"""

import sys
from pathlib import Path

import numpy as np

sys.path[:0] = [str(Path(__file__).parent)]
trial = __import__("try")
from surround import RATE, Film  # noqa: E402

path = Path(sys.argv[1]) / "film.mkv"
films = [Film(path, 0), Film(path, 1)]
rng = np.random.default_rng(3)
SECONDS = 40


def show(name, start, sound, hint=None, track=0, truth=None):
    """truth: seconds in the film for each chunk. By default the sound goes on from `start`."""
    for f in films:
        f.close()
    f, shares, positions, slowest = trial.run(films, sound, hint)
    truth = truth or [start + i / 10 for i in range(len(shares))]
    at = [None if p is None else p + i / 10 for i, p in enumerate(positions)]
    offs = [(p - t) * 1000 for p, t, s in zip(at, truth, shares) if p is not None and s > 0]
    wrong = sum(abs(o) > 2 for o in offs)
    first = next((i / 10 for i, s in enumerate(shares) if s > 0), None)
    found = [e for e in f.log if e[1] != "lost"]
    print(f"{name:24} {start:7.1f} from={first!s:5} 5.1={shares.mean():4.0%} wrong={wrong / 10:3.1f}s "
          f"off={min(offs, default=0):+7.2f}..{max(offs, default=0):+7.2f}ms tracks={[e[2] for e in found]} "
          f"lost={sum(e[1] == 'lost' for e in f.log)} slips={f.slips} gain={f.mix.gain:.2f} cpu={slowest * 1000:.0f}ms", flush=True)
    return first, wrong


group = sys.argv[2]
if group.startswith("random"):  # anywhere, no hint
    rng = np.random.default_rng(int(group[6:]))
    for start in rng.uniform(0, 1740, 14):
        start = round(float(start), 3)
        show("random", start, trial.received(path, 0, start, SECONDS), hint=start + rng.uniform(-12, 12) if rng.random() < 0.5 else None)
elif group == "players":
    start = 271.3  # talk and music
    pan = "pan=stereo|FL=FL+0.5*FC+0.5*LFE+0.5*SL|FR=FR+0.5*FC+0.5*LFE+0.5*SR"
    for name, codec, filters in [
        ("AAC 256", "aac", "volume=0.7"),
        ("8 times louder, limiter", "alac", "volume=8,alimiter=limit=0.9"),
        ("very low", "alac", "volume=0.03"),
        ("night mode", "aac", "acompressor=threshold=0.02:ratio=6:attack=5:release=100:makeup=4"),
        ("bass and treble", "alac", "bass=g=6,treble=g=-6"),
        ("polarity", "alac", "volume=-0.7"),
    ]:
        show(name, start, trial.received(path, 0, start, SECONDS, codec, filters))
elif group == "joins":  # the passage from one to the other, as each speaker plays it
    front = np.array([1, 0, 0.707, 0.5, 0, 0]), np.array([0, 1, 0.707, 0.5, 0, 0])
    back = np.array([0, 0, 0, 0, 1, 0]), np.array([0, 0, 0, 0, 0, 1])
    level = lambda x: 10 * np.log10(np.mean(x**2) + 1e-12)
    for start in (271.3, 50.5, 5.0, 640.0):
        x = trial.received(path, 0, start, 12)
        follower = trial.Follower(films)
        front_out, back_out = [], []
        for at in range(0, len(x) - trial.CHUNK + 1, trial.CHUNK):
            stereo = x[at : at + trial.CHUNK]
            if at == 80 * trial.CHUNK:  # and back to the stereo
                follower.check, follower.slipped = (lambda *_: False), (lambda *_: False)
            new, share = follower.push(stereo)
            six = new if new is not None else np.zeros((len(stereo), 6))
            for out, rows in ((front_out, front), (back_out, back)):
                out.append(stereo * (1 - share)[:, None] + (six @ np.array(rows).T) * share[:, None])
        for name, out in (("front", np.concatenate(front_out)), ("back", np.concatenate(back_out))):
            step = np.abs(np.diff(out, 2, axis=0)).max(1)  # a click is a sudden change of slope
            i = int(np.argmax([np.any(b != s) for b, s in zip(np.split(out, 120), np.split(x[: len(out)], 120))])) * trial.CHUNK
            # against the two sounds themselves, at the same moments
            own = np.abs(np.diff(x, 2, axis=0)).max(1)
            joins = " ".join(f"{step[k - 5 : k + 2210].max():.4f}/{own[k - 5 : k + 2210].max():.4f}" for k in (i, 80 * 4410))
            print(f"{name:6} {start:6.1f} from={i / RATE:.1f}s sharpest at the joins, mix/stereo: {joins} "
                  f"level {level(out[i - RATE : i]):.1f} -> {level(out[i + 2205 : i + RATE]):.1f} dB (stereo alone {level(x[i + 2205 : i + RATE]):.1f})", flush=True)
elif group == "cost":
    import time
    film = films[0]
    film.low = np.concatenate([film.low + 1e-3 * rng.standard_normal(len(film.low)).astype(np.float32) for _ in range(4)])
    from surround import candidates
    x = trial.received(path, 0, 271.3, 15)
    for seconds in (3, 15):
        begin = time.perf_counter()
        candidates(film.low, x[: seconds * RATE])
        print(f"search of {seconds} s in {len(film.low) / 2100 / 3600:.1f} h: {time.perf_counter() - begin:.1f} s")
    follower, spent = trial.Follower(films[:1]), []
    follower.hint = 271
    for at in range(0, len(x) - 4410, 4410):
        begin = time.perf_counter()
        follower.push(x[at : at + 4410])
        spent.append(time.perf_counter() - begin)
    print(f"once found, for 100 ms of sound: median {np.median(spent[40:]) * 1000:.1f} ms, most {max(spent[40:]) * 1000:.1f} ms")
elif group == "players2":
    start = 271.3
    x = trial.received(path, 0, start, SECONDS)
    show("mono", start, np.repeat(x.mean(1, keepdims=True), 2, 1))
    show("left and right swapped", start, x[:, ::-1])
    show("English", start, trial.received(path, 1, start, SECONDS), track=1)
    show("English, talk only", 3.3, trial.received(path, 1, 3.3, SECONDS), track=1)
    volume = np.where(np.arange(len(x)) < len(x) // 2, 1, 0.2)[:, None].astype(np.float32)
    show("volume changes", start, x * volume)
elif group == "events":
    a, b = trial.received(path, 0, 50.5, 20), trial.received(path, 0, 700.25, 20)
    show("seek, no warning", 50.5, np.concatenate((a, b)), truth=[50.5 + i / 10 for i in range(200)] + [700.25 + i / 10 for i in range(200)])
    c = trial.received(path, 0, 80.5, 20)
    show("30 s back, no warning", 50.5, np.concatenate((a, c)), truth=[50.5 + i / 10 for i in range(200)] + [80.5 + i / 10 for i in range(200)])
    gap = np.zeros((2 * RATE, 2), np.float32)
    show("2 s hole, then goes on", 50.5, np.concatenate((a, gap, trial.received(path, 0, 70.5, 18))),
         truth=[50.5 + i / 10 for i in range(200)] + [68.5 + i / 10 for i in range(200)])
    x = trial.received(path, 0, 50.5, SECONDS)
    show("137 samples dropped", 50.5, np.concatenate((x[: 20 * RATE + 70], x[20 * RATE + 207 :])))
elif group == "events2":
    x = trial.received(path, 0, 50.5, SECONDS)
    for ppm in (50, 1000):
        t = np.arange(int(len(x) / (1 + ppm / 1e6)) - 2) * (1 + ppm / 1e6)
        y = np.stack([np.interp(t, np.arange(len(x)), x[:, c]) for c in (0, 1)], 1).astype(np.float32)
        show(f"clock {ppm} ppm", 50.5, y, truth=[50.5 + i / 10 * (1 + ppm / 1e6) for i in range(400)])
    # sounds that are not in the film
    show("beep over the film", 50.5, x + (0.2 * np.sin(np.arange(len(x)) / 7) * (np.arange(len(x)) % (5 * RATE) < RATE // 3))[:, None].astype(np.float32))
    show("noise, not the film", 0, rng.standard_normal(x.shape).astype(np.float32) * 0.05)
