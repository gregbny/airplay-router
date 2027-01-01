"""What the speakers play during a film whose 5.1 was found: a stereo sound for each one that has a part in it, made of the
voices, the front left and right, the surrounds and the bass of all the channels, each at its level. See sound.MIXES.

The surrounds come slightly later, so that the ear stays with the picture, and so do the voices and the front where another
speaker plays them louder. The bass is in step with the front. The loud parts are held back when they go above the voices,
but not the front of a speaker that has the voices too.
"""

import numpy as np

from sound import MIXES, SLOTS, in_step

RATE = 44100
CROSSOVER = 100  # Hz
TAPS = 4096  # the filters are over long before that
LATE = RATE // 100  # the ear gives the place of what comes first
CENTRE = 0.707  # in each of two speakers
LFE = 10 ** (10 / 20) / 2  # films have it 10 dB lower than it must be heard, and two speakers play it
APPEAR = 1.5 * RATE  # from the stereo to the film
BLOCK = RATE // 1000
EVENING_BASS = -6  # dB
# dB above the voices where it begins, ratio, dB at most
DAY, EVENING = (3, 2, 6), (0, 4, 12)


def butterworth(frequency, high):
    """b, a of the second order."""
    w = 2 * np.pi * frequency / RATE
    cos, alpha = np.cos(w), np.sin(w) / np.sqrt(2)
    k = (1 + cos if high else 1 - cos) / 2
    return np.array([k, -2 * k if high else 2 * k, k]) / (1 + alpha), np.array([-2 * cos, 1 - alpha]) / (1 + alpha)


def crossover(high):
    """The first moments of a Linkwitz-Riley filter of the fourth order: the two sides add up to all of the sound."""
    b, a = butterworth(CROSSOVER, high)
    x = np.zeros(TAPS)
    x[0] = 1
    for _ in range(2):
        y = np.zeros(TAPS)
        for i in range(TAPS):
            y[i] = b[0] * x[i] + b[1] * x[i - 1] * (i > 0) + b[2] * x[i - 2] * (i > 1) - a[0] * y[i - 1] * (i > 0) - a[1] * y[i - 2] * (i > 1)
        x = y
    return x


LOW_PASS, HIGH_PASS = crossover(False), crossover(True)


class Filters:
    """One filter for each channel, chunk after chunk, without any delay."""

    def __init__(self, *taps):
        self.taps = np.stack(taps, 1)
        self.past = np.zeros((TAPS - 1, len(taps)))
        self.size, self.spectrum = 0, None

    def push(self, x):
        x = np.concatenate((self.past, x))
        self.past = x[-(TAPS - 1) :]
        size = 1 << (len(x) - 1).bit_length()
        if size != self.size:
            self.size, self.spectrum = size, np.fft.rfft(self.taps, size, axis=0)
        return np.fft.irfft(np.fft.rfft(x, size, axis=0) * self.spectrum, size, axis=0)[TAPS - 1 : len(x)]


class Voices:
    """How loud the voices are, whatever the volume of the player. Neither a silence nor a shout moves it much."""

    USUAL = -31  # dB, in films, before the player's volume

    def __init__(self):
        self.level, self.seconds = self.USUAL, 0  # in the film

    def push(self, centre, gain):
        volume = 20 * np.log10(max(gain, 1e-3))
        db = 10 * np.log10(np.mean(centre**2) + 1e-12) - volume
        if db < self.USUAL - 30 or db < self.level - 20:
            return self.level + volume
        step = len(centre) / RATE
        self.seconds = min(20, self.seconds + step)
        self.level += (min(db, self.level + 6) - self.level) * (0.2 if db < self.level - 10 else 1) * min(1, step / max(1, self.seconds))
        return self.level + volume


class Press:
    """Holds back what is much louder than the voices."""

    DOWN, UP = 0.005, 0.3  # seconds

    def __init__(self):
        self.loud, self.gain = 0.0, 0.0  # of the last block

    def push(self, x, voices, over, ratio, most):
        """How much, for each frame, in dB."""
        n = len(x)
        starts = np.arange(0, n, BLOCK)
        lengths = np.diff(np.append(starts, n))
        energy = np.add.reduceat(x**2, starts).max(1) / lengths
        gains = np.empty(len(starts) + 1)
        gains[0] = self.gain
        for i, (e, length) in enumerate(zip(energy, lengths)):
            step = length / RATE
            self.loud += (e - self.loud) * min(1, step / 0.01)
            above = 10 * np.log10(self.loud + 1e-12) - voices - over
            wanted = -min(most, max(0.0, above) * (1 - 1 / ratio))
            self.gain += (wanted - self.gain) * min(1, step / (self.DOWN if wanted < self.gain else self.UP))
            gains[i + 1] = self.gain
        return np.interp(np.arange(n), np.append(starts, n - 1), gains)


def ceiling(x):
    """What is too loud for the 16 bits, 3 blocks around each peak. In dB for each frame."""
    starts = np.arange(0, len(x), BLOCK)
    peaks = -20 * np.log10(np.maximum(1, np.maximum.reduceat(np.abs(x).max(1), starts) / 0.98))
    peaks = np.minimum.reduce([peaks, np.append(peaks[1:], 0), np.append(0, peaks[:-1])])
    return np.minimum(0, np.interp(np.arange(len(x)), starts + BLOCK / 2, peaks))


def energy(x):
    """Of the left and the right."""
    return np.broadcast_to(np.mean(x**2, 0), 2)


def decibels(x):
    return [round(float(v)) for v in 10 * np.log10(np.maximum(x, 1e-10))]


class Mix:
    """What one speaker plays of it."""

    def __init__(self):
        self.press = Press()
        self.back = 1.0  # what is left of the energy that is held back
        self.gains = None  # of the last chunk

    @staticmethod
    def levels(mix):
        """voices and front in step, then late, surrounds, bass; and how much of them is held back."""
        v, f, s, b = (0 if mix[k] is None else 10 ** (mix[k] / 20) for k in ("voices", "front", "surround", "bass"))
        late = mix.get("late", ())
        voices, front = "voices" in late, "front" in late
        held = 0 if v and not voices else 1  # the front goes with the voices
        return np.array([v * (not voices), f * (not front) * (1 - held), f * (not front) * held, v * voices, f * front, s, b])

    def push(self, mix, parts, voices, limits):
        """`parts`: stereo sounds: voices, front, late voices, late front, surrounds, bass."""
        gains = self.levels(mix)
        ramp = np.linspace(gains if self.gains is None else self.gains, gains, len(parts[0]))[:, :, None]
        self.gains = gains
        centre, front, late_centre, late_front, sides, bass = parts
        free = ramp[:, 0] * centre + ramp[:, 1] * front
        held = ramp[:, 2] * front + ramp[:, 3] * late_centre + ramp[:, 4] * late_front + ramp[:, 5] * sides + ramp[:, 6] * bass
        press = 10 ** (self.press.push(held, voices, *limits)[:, None] / 20)
        self.back = float(np.mean(press**2))
        out = free + held * press
        out = out * 10 ** (ceiling(out)[:, None] / 20)
        return out[:, ::-1] if mix.get("swapped") else out

    def meter(self, mix, energies):
        """[left and right, in dB] of the voices, the front, the surrounds and the bass, as this speaker plays them."""
        (v, free, held, late_v, late_f, s, b), (centre, front, late_centre, late_front, sides, bass) = self.gains**2, energies
        parts = (v * centre + self.back * late_v * late_centre, free * front + self.back * (held * front + late_f * late_front),
                 self.back * s * sides, self.back * b * bass)
        return [decibels(p[::-1] if mix.get("swapped") else p) for p in parts]


class Stage:
    """push(stereo, six, share, gain) -> left and right of each of the SLOTS mixes, or None when the stereo is all there is.
    A place without a mix has the stereo: a speaker that comes there plays it until its mix is there."""

    def __init__(self):
        self.mixes = in_step([MIXES["front"], MIXES["back"]] + [None] * (SLOTS - 2))
        self.evening, self.bass = False, 0.0  # dB
        self.meter = None  # of the last chunk, for the page
        self.reset()

    def reset(self):
        self.filters = Filters(*[HIGH_PASS] * 5, LOW_PASS, LOW_PASS)
        self.late = np.zeros((LATE, 5))
        self.voices, self.speakers = Voices(), [Mix() for _ in range(SLOTS)]
        self.there = 0.0  # how much of the film is heard
        self.boost = None
        self.running = False

    def push(self, stereo, six, share, gain=1.0):
        if six is None or not self.running and share.max() == 0:
            self.running, self.meter = False, None
            return None
        if not self.running:
            voices = self.voices  # the same film, after a pause or a jump
            self.reset()
            self.voices, self.running = voices, True
        n = len(six)
        six = six.astype(np.float64)
        centre, sides = CENTRE * six[:, 2:3], six[:, 4:]
        parts = self.filters.push(np.concatenate((centre, six[:, :2], sides, six[:, :2] + centre + sides), 1))
        late = np.concatenate((self.late, parts[:, :5]))
        self.late, late = late[-LATE:], late[:n]
        boost = 10 ** ((self.bass + (EVENING_BASS if self.evening else 0)) / 20)
        boosts = np.linspace(boost if self.boost is None else self.boost, boost, n)[:, None]
        self.boost = boost
        bass = boosts * (parts[:, 5:] + LFE * six[:, 3:4])
        parts = parts[:, :1], parts[:, 1:3], late[:, :1], late[:, 1:3], late[:, 3:], bass
        voices, limits = self.voices.push(six[:, 2], gain), EVENING if self.evening else DAY

        there = np.minimum(1, self.there + np.arange(1, n + 1) / APPEAR)
        if share.min() < 1:  # something else is heard, or it begins
            there = np.minimum(there, share)
        self.there = float(there[-1])
        if share[-1] == 0:
            self.running = False
        there = there[:, None]
        out = np.concatenate([blend(stereo, speaker.push(mix, parts, voices, limits), there) if mix else stereo
                              for mix, speaker in zip(self.mixes, self.speakers)], 1)
        energies = [energy(p) for p in parts]
        self.meter = {"channels": decibels(np.mean(six**2, 0)),
                      "slots": [speaker.meter(mix, energies) if mix else None for mix, speaker in zip(self.mixes, self.speakers)]}
        return out


def blend(stereo, film, there):
    return stereo * (1 - there) + film * there


def samples(sound):
    return np.clip(np.round(sound * 32768), -32768, 32767).astype("<i2").tobytes()
