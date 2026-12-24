"""The calibration's sounds: each speaker plays its own sweep, in turn, several times.

A microphone then tells which speaker is heard when, and how loud: see calibration.mjs. In turn and
not together: a loud speaker would hide a faint one. Nothing reconnects between two sweeps.
"""

import math
from array import array
from collections import namedtuple

import sound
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

# To compare how the speakers sound, not only when: slow sweeps after the others, and thirds of an octave
TONE_ROUNDS = 2
Tone = namedtuple("Tone", "low high seconds tail frequencies")
TONES = {
    "timbre": Tone(50, 18000, 3, 0.8, [round(1000 * 2 ** (n / 3), 1) for n in range(-12, 13)]),  # 62.5 Hz to 16 kHz
    # Only the lowest sounds, to compare the settings of one speaker's subwoofer, see sub.html. A room answers longer there
    "bass": Tone(22, 260, 6, 1.2, [round(28 * 2 ** (n / 12), 1) for n in range(35)]),  # to 200 Hz
}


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


def tones(speakers, kind):
    """When each speaker's long sweeps start, and when nobody plays, for the noise."""
    first, slot = times(speakers)[-1][-1] + SLOT, TONES[kind].seconds + TONES[kind].tail
    starts = [[first + (r * speakers + k) * slot for r in range(TONE_ROUNDS)] for k in range(speakers)]
    return starts, first + TONE_ROUNDS * speakers * slot


def tone(kind):
    """One slow sweep, as long in each octave."""
    low, high, seconds = TONES[kind][:3]
    count, octaves = round(seconds * RATE), math.log(high / low)
    scale = 2 * math.pi * low * seconds / octaves
    return [math.sin(scale * (math.exp(octaves * i / count) - 1)) * min(1, i / RATE / FADE, (count - i) / RATE / FADE)
            for i in range(count)]


def seconds(speakers, kind=None):
    """`kind`: of the slow sweeps, if any."""
    return tones(speakers, kind)[1] + TONES[kind].seconds + TONES[kind].tail if kind else times(speakers)[-1][-1] + SLOT


def track(k, speakers, kind=None):
    """What the speaker number k of so many plays: 16 bits, stereo, both sides alike."""
    audio = array("h", bytes(round(seconds(speakers, kind) * RATE) * 4))

    def put(samples, starts):
        one = array("h", (round(s * AMPLITUDE * 32767) for s in samples for _ in range(2)))
        for start in starts:
            at = round(start * RATE) * 2
            audio[at : at + len(one)] = one

    put(sweep(LEGS[k]), times(speakers)[k])
    if kind:
        put(tone(kind), tones(speakers, kind)[0][k])
    return audio.tobytes()


def plan(speakers, kind=None):
    """What calibration.mjs needs."""
    plan = {"low": LOW, "high": HIGH, "seconds": SECONDS, "fade": FADE,
            "sweeps": [{"legs": LEGS[k], "times": times(speakers)[k]} for k in range(speakers)]}
    if kind:
        (starts, quiet), one = tones(speakers, kind), TONES[kind]
        # what 1 dB of each band of the equalizer does at each frequency, in dB
        shapes = [[round(sound.response([sound.biquad(shape, frequency, 4)], f) / 4, 4) for f in one.frequencies] for shape, frequency in sound.BANDS]
        plan["tone"] = {"low": one.low, "high": one.high, "seconds": one.seconds, "tail": one.tail, "times": starts, "quiet": quiet,
                        "thirds": one.frequencies, "bands": [frequency for _, frequency in sound.BANDS], "shapes": shapes}
    return plan
