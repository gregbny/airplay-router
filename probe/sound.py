"""What each speaker does with the sound: delay, channels, level, equalizer.

Gives the numbers our patched OwnTone applies (see sound_apply() in patches/). Standard library only.
"""

import cmath
import math

RATE = 44100
# left from left, left from right, right from left, right from right
CHANNELS = {
    "both": (1, 0, 0, 1),
    "left": (1, 0, 1, 0),
    "right": (0, 1, 0, 1),
    "swapped": (0, 1, 1, 0),
    "mono": (0.5, 0.5, 0.5, 0.5),  # what is in the middle, voices often are, comes out the strongest
    "ambience": (0.5, -0.5, -0.5, 0.5),  # without what is in the middle
}
# What it plays while a film is recognised, in dB, None for not at all, see stage.py. "stereo": as usual
PARTS = ("voices", "front", "surround", "bass")
MIXES = {name: {**dict(zip(PARTS, levels)), "swapped": name.endswith("swapped")} for name, levels in {
    "front": (0, 0, None, None), "back": (-10, -10, 0, 0), "back_swapped": (-10, -10, 0, 0)}.items()}
SLOTS = 4  # how many speakers can have a part of their own
MAX_PART, MIN_PART = 6, -24
IN_STEP = 3  # dB: below the loudest speaker by more than this, the voices or the front come later
BANDS = (("lowshelf", 80), ("peak", 250), ("peak", 1000), ("peak", 4000), ("highshelf", 10000))
MAX_GAIN = 12
MIN_LEVEL = -24
FLAT = [0.0] * len(BANDS)


def biquad(kind, frequency, gain):
    """RBJ's Audio EQ Cookbook: b0, b1, b2, a1, a2."""
    a, w = 10 ** (gain / 40), 2 * math.pi * frequency / RATE
    cos, sin = math.cos(w), math.sin(w)
    if kind == "peak":
        alpha = sin / 2 / 0.7  # about two octaves: the bands meet
        b, d = (1 + alpha * a, -2 * cos, 1 - alpha * a), (1 + alpha / a, -2 * cos, 1 - alpha / a)
    else:
        alpha, s = sin / math.sqrt(2), 1 if kind == "lowshelf" else -1
        root = 2 * math.sqrt(a) * alpha
        b = (a * (a + 1 - s * (a - 1) * cos + root), s * 2 * a * (a - 1 - s * (a + 1) * cos), a * (a + 1 - s * (a - 1) * cos - root))
        d = (a + 1 + s * (a - 1) * cos + root, -s * 2 * (a - 1 + s * (a + 1) * cos), a + 1 + s * (a - 1) * cos - root)
    return tuple(x / d[0] for x in (*b, d[1], d[2]))


def filters(*gains):
    """The filters of one or more equalizers, one after the other. Flat bands need none."""
    return [biquad(kind, frequency, gain) for eq in gains for (kind, frequency), gain in zip(BANDS, eq) if abs(gain) >= 0.05]


def response(coefficients, frequency):
    """What these filters do to this frequency, in dB."""
    z, gain = cmath.exp(-2j * math.pi * frequency / RATE), 1
    for b0, b1, b2, a1, a2 in coefficients:
        gain *= abs((b0 + b1 * z + b2 * z * z) / (1 + a1 * z + a2 * z * z))
    return 20 * math.log10(gain) if gain else -120


def peak(coefficients):
    """The most these filters amplify, in dB."""
    return max(response(coefficients, 20 * 1000 ** (i / 199)) for i in range(200))


def film(value):
    """A part in the films, from the page or from a file, checked. By name in older files."""
    if value == "stereo":
        return value
    value = MIXES.get(value) if isinstance(value, str) else value
    levels = {k: value[k] for k in PARTS}
    if not all(v is None or type(v) in (int, float) and MIN_PART <= v <= MAX_PART for v in levels.values()):
        raise ValueError("film")
    return {**levels, "swapped": value.get("swapped") is True}


def in_step(mixes):
    """With what comes later in each one: the ear gives the place of a sound to what comes first."""
    loudest = {k: max((m[k] for m in mixes if m and m[k] is not None), default=0) for k in ("voices", "front")}
    return [m and {**m, "late": [k for k in loudest if m[k] is not None and m[k] < loudest[k] - IN_STEP]} for m in mixes]


def soften(mixes, strength):
    """These mixes when each speaker keeps some of the stereo: at 1 as they are, near 0 all of them play everything."""
    def level(db):
        gain = 1 - strength + strength * (0 if db is None else 10 ** (db / 20))
        return 20 * math.log10(gain) if gain > 0.001 else None

    return in_step([m and {**m, **{k: level(m[k]) for k in PARTS}} for m in mixes])


def plan(speakers, eq=FLAT):
    """{id: {delay in ms, film (0 for the stereo, else its place in the ring), channel, level, eq}} -> {id: text of its file}. What would clip lowers all the speakers
    alike, so that they keep their balance."""
    chains = {i: filters(s["eq"], eq) for i, s in speakers.items()}
    over = max([0, *(peak(chains[i]) + s["level"] for i, s in speakers.items() if chains[i])])
    files = {}
    for i, s in speakers.items():
        scale = 10 ** ((s["level"] - over) / 20)
        rows = [[x * scale for x in CHANNELS[s["channel"]]], *chains[i]]
        files[i] = f"{round(s['delay'] * RATE / 1000)} {s['film']} " + "".join(" ".join(f"{x:.12g}" for x in row) + "\n" for row in rows)
    return files


def gains(values):
    """An equalizer from the page, checked."""
    if len(values) != len(BANDS) or not all(type(v) in (int, float) and abs(v) <= MAX_GAIN for v in values):
        raise ValueError("equalizer")
    return [round(float(v), 1) for v in values]
