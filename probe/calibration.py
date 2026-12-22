"""The calibration's sounds: each speaker plays its own sweep, in turn, several times.

A microphone then tells which speaker is heard when, and how loud: see calibration.mjs. In turn and
not together: a loud speaker would hide a faint one. Nothing reconnects between two sweeps.
"""

import math
from array import array

from relay import RATE

# The frequency goes up and down between LOW and HIGH in so many straight lines, starting from HIGH if
# negative. Such sweeps don't look like each other, and all have the same energy at each frequency.
LEGS = (1, -1, 2, 3)
LOW, HIGH = 500, 6000  # Hz: what small and large speakers and a Mac's microphone all have
SECONDS = 0.3
FADE = 0.01
AMPLITUDE = 0.2  # of full scale: 14 dB below the loudest music
SLOT = 0.7  # from one speaker's sweep to the next one's
ROUNDS = 5
SHIFT = 0.1  # each round is longer than the one before: a delay of a whole round can't look right


def sweep(legs, rate=RATE):
    """Samples between -1 and 1. calibration.mjs makes the same ones, at the microphone's rate."""
    count, phase, samples = round(SECONDS * rate), 0.0, []
    for i in range(count):
        place = (i + 0.5) / count * abs(legs)
        place = 1 - abs(place % 2 - 1)  # 0 to 1 and back
        if legs < 0:
            place = 1 - place
        samples.append(math.sin(phase) * min(1, i / rate / FADE, (count - i) / rate / FADE))
        phase += 2 * math.pi * (LOW + (HIGH - LOW) * place) / rate
    return samples


def times(speakers):
    """When each speaker's sweeps start, in seconds: one list for each speaker."""
    return [[0.1 + r * speakers * SLOT + r * (r - 1) / 2 * SHIFT + k * SLOT for r in range(ROUNDS)]
            for k in range(speakers)]


def seconds(speakers):
    return times(speakers)[-1][-1] + SLOT


def track(k, speakers):
    """What the speaker number k of so many plays: 16 bits, stereo, both sides alike."""
    audio = array("h", bytes(round(seconds(speakers) * RATE) * 4))
    one = array("h", (round(s * AMPLITUDE * 32767) for s in sweep(LEGS[k]) for _ in range(2)))
    for start in times(speakers)[k]:
        at = round(start * RATE) * 2
        audio[at : at + len(one)] = one
    return audio.tobytes()


def plan(speakers):
    """What calibration.mjs needs."""
    return {"low": LOW, "high": HIGH, "seconds": SECONDS, "fade": FADE,
            "sweeps": [{"legs": LEGS[k], "times": times(speakers)[k]} for k in range(speakers)]}
