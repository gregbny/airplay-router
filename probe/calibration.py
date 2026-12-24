"""The calibration's sounds: each speaker plays its own sweep, in turn, several times.

A microphone then tells which speaker is heard when, and how loud: see calibration.mjs. In turn and
not together: a loud speaker would hide a faint one. Nothing reconnects between two sweeps.
"""

import math
from array import array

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
TONE_LOW, TONE_HIGH = 50, 18000
TONE_SECONDS = 3
TONE_TAIL = 0.8
TONE_ROUNDS = 2
THIRDS = [round(1000 * 2 ** (n / 3), 1) for n in range(-12, 13)]  # 62.5 Hz to 16 kHz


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


def tones(speakers):
    """When each speaker's long sweeps start, and when nobody plays, for the noise."""
    first, slot = times(speakers)[-1][-1] + SLOT, TONE_SECONDS + TONE_TAIL
    starts = [[first + (r * speakers + k) * slot for r in range(TONE_ROUNDS)] for k in range(speakers)]
    return starts, first + TONE_ROUNDS * speakers * slot


def tone():
    """One slow sweep through all that is heard, as long in each octave."""
    count, octaves = round(TONE_SECONDS * RATE), math.log(TONE_HIGH / TONE_LOW)
    scale = 2 * math.pi * TONE_LOW * TONE_SECONDS / octaves
    return [math.sin(scale * (math.exp(octaves * i / count) - 1)) * min(1, i / RATE / FADE, (count - i) / RATE / FADE)
            for i in range(count)]


def seconds(speakers, tone=False):
    return tones(speakers)[1] + TONE_SECONDS + TONE_TAIL if tone else times(speakers)[-1][-1] + SLOT


def track(k, speakers, with_tone=False):
    """What the speaker number k of so many plays: 16 bits, stereo, both sides alike."""
    audio = array("h", bytes(round(seconds(speakers, with_tone) * RATE) * 4))

    def put(samples, starts):
        one = array("h", (round(s * AMPLITUDE * 32767) for s in samples for _ in range(2)))
        for start in starts:
            at = round(start * RATE) * 2
            audio[at : at + len(one)] = one

    put(sweep(LEGS[k]), times(speakers)[k])
    if with_tone:
        put(tone(), tones(speakers)[0][k])
    return audio.tobytes()


def plan(speakers, with_tone=False):
    """What calibration.mjs needs."""
    plan = {"low": LOW, "high": HIGH, "seconds": SECONDS, "fade": FADE,
            "sweeps": [{"legs": LEGS[k], "times": times(speakers)[k]} for k in range(speakers)]}
    if with_tone:
        starts, quiet = tones(speakers)
        # what 1 dB of each band of the equalizer does at each frequency, in dB
        shapes = [[round(sound.response([sound.biquad(kind, frequency, 4)], f) / 4, 4) for f in THIRDS] for kind, frequency in sound.BANDS]
        plan["tone"] = {"low": TONE_LOW, "high": TONE_HIGH, "seconds": TONE_SECONDS, "tail": TONE_TAIL, "times": starts, "quiet": quiet,
                        "thirds": THIRDS, "bands": [frequency for _, frequency in sound.BANDS], "shapes": shapes}
    return plan
