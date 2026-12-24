"""What the speakers play during a film whose 5.1 was found: two stereo sounds, for the speakers in front and for those at
the back or at the sides.

In front: front left and right, and the voices, without the bass.
At the back: the surrounds and a little of the front, slightly later so that the ear stays with the picture, and the bass of
all the channels, in step with the front. These loud parts are held back when they go above the voices.
"""

import numpy as np

RATE = 44100
CROSSOVER = 100  # Hz
TAPS = 4096  # the filters are over long before that
LATE = RATE // 100  # the ear gives the place of what comes first
SPILL = 10 ** (-10 / 20)  # the front, at the back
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
    """Holds back what is much louder than the voices, and what is too loud for the 16 bits."""

    DOWN, UP = 0.005, 0.3  # seconds

    def __init__(self):
        self.loud, self.gain = 0.0, 0.0  # of the last block

    def push(self, x, voices, over, ratio, most):
        n = len(x)
        starts = np.arange(0, n, BLOCK)
        lengths = np.diff(np.append(starts, n))
        energy = np.add.reduceat(x**2, starts).max(1) / lengths
        ceiling = -20 * np.log10(np.maximum(1, np.maximum.reduceat(np.abs(x).max(1), starts) / 0.98))
        gains = np.empty(len(starts) + 1)
        gains[0] = self.gain
        for i, (e, length) in enumerate(zip(energy, lengths)):
            step = length / RATE
            self.loud += (e - self.loud) * min(1, step / 0.01)
            above = 10 * np.log10(self.loud + 1e-12) - voices - over
            wanted = -min(most, max(0.0, above) * (1 - 1 / ratio))
            self.gain += (wanted - self.gain) * min(1, step / (self.DOWN if wanted < self.gain else self.UP))
            gains[i + 1] = self.gain
        smooth = np.interp(np.arange(n), np.append(starts, n - 1), gains)
        # the peaks: 3 blocks around each one
        ceiling = np.minimum.reduce([ceiling, np.append(ceiling[1:], 0), np.append(0, ceiling[:-1])])
        return x * 10 ** ((smooth + np.minimum(0, np.interp(np.arange(n), starts + BLOCK / 2, ceiling)))[:, None] / 20)


class Stage:
    """push(stereo, six, share, gain) -> front left, front right, back left, back right, or None when the stereo is all there is."""

    def __init__(self):
        self.evening, self.bass = False, 0.0  # dB
        self.reset()

    def reset(self):
        self.filters = Filters(HIGH_PASS, HIGH_PASS, LOW_PASS, LOW_PASS, HIGH_PASS, HIGH_PASS)
        self.late = np.zeros((LATE, 2))
        self.voices, self.press = Voices(), Press()
        self.there = 0.0  # how much of the film is heard
        self.boost = None
        self.running = False

    def push(self, stereo, six, share, gain=1.0):
        if six is None or not self.running and share.max() == 0:
            self.running = False
            return None
        if not self.running:
            voices = self.voices  # the same film, after a pause or a jump
            self.reset()
            self.voices, self.running = voices, True
        n = len(six)
        six = six.astype(np.float64)
        front = six[:, :2] + CENTRE * six[:, 2:3]
        sides = six[:, 4:]
        parts = self.filters.push(np.concatenate((front, front + sides, sides + SPILL * front), 1))
        late = np.concatenate((self.late, parts[:, 4:]))
        self.late = late[-LATE:]
        boost = 10 ** ((self.bass + (EVENING_BASS if self.evening else 0)) / 20)
        boosts = np.linspace(boost if self.boost is None else self.boost, boost, n)[:, None]
        self.boost = boost
        back = late[:n] + boosts * (parts[:, 2:4] + LFE * six[:, 3:4])
        back = self.press.push(back, self.voices.push(six[:, 2], gain), *(EVENING if self.evening else DAY))

        there = np.minimum(1, self.there + np.arange(1, n + 1) / APPEAR)
        if share.min() < 1:  # something else is heard, or it begins
            there = np.minimum(there, share)
        self.there = float(there[-1])
        if share[-1] == 0:
            self.running = False
        there = there[:, None]
        return np.concatenate((blend(stereo, parts[:, :2], there), blend(stereo, back, there)), 1)


def blend(stereo, film, there):
    return stereo * (1 - there) + film * there


def samples(sound):
    return np.clip(np.round(sound * 32768), -32768, 32767).astype("<i2").tobytes()
