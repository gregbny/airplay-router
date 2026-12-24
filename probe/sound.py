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
# What it plays while a film is recognised, see stage.py
FILMS = ("stereo", "front", "back", "back_swapped")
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


def plan(speakers, eq=FLAT):
    """{id: {delay in ms, film, channel, level, eq}} -> {id: text of its file}. What would clip lowers all the speakers
    alike, so that they keep their balance."""
    chains = {i: filters(s["eq"], eq) for i, s in speakers.items()}
    over = max([0, *(peak(chains[i]) + s["level"] for i, s in speakers.items() if chains[i])])
    files = {}
    for i, s in speakers.items():
        scale = 10 ** ((s["level"] - over) / 20)
        rows = [[x * scale for x in CHANNELS[s["channel"]]], *chains[i]]
        files[i] = f"{round(s['delay'] * RATE / 1000)} {FILMS.index(s['film'])} " + "".join(" ".join(f"{x:.12g}" for x in row) + "\n" for row in rows)
    return files


def gains(values):
    """An equalizer from the page, checked."""
    if len(values) != len(BANDS) or not all(type(v) in (int, float) and abs(v) <= MAX_GAIN for v in values):
        raise ValueError("equalizer")
    return [round(float(v), 1) for v in values]
