"""Makes a 5.1 from a stereo sound, for what has none: not the sound of the film, a guess.

For each frequency, 86 times per second: what is the same on both sides goes to the centre (voices nearly always are), what
is on both sides without being alike goes behind (reverberation, crowds, rain), and the rest stays where it was. The parts
always add up to the stereo that came in, so what is guessed wrong is only out of place. No bass channel: stage.py takes the bass out of them all.
"""

import numpy as np

from surround import DOWNMIX

RATE = 44100
SIZE = 2048  # frames: 46 ms, how much later the answer comes
HOP = SIZE // 4
SMOOTH = HOP / RATE / 0.08  # over 80 ms: gains that move fast sound like water
NEAR = np.array([1, 2, 3, 2, 1]) / 9  # and over neighbouring frequencies
BEHIND = 0.8  # some of the ambience stays in front
CENTRE = DOWNMIX[2, 0]  # in each side


def even(x):
    """Smoothed over the frequencies."""
    return np.convolve(np.pad(x, 2, "edge"), NEAR, "valid")


class Upmix:
    """push(stereo) -> as many frames of 5.1, those of SIZE frames earlier. Silence at first."""

    def __init__(self):
        self.window = np.hanning(SIZE + 1)[:-1]
        self.sound = np.zeros((SIZE, 2))  # what the next spectrum is made from
        self.waiting = np.zeros((0, 2))
        self.sum = np.zeros((SIZE, 6))
        self.ready = np.zeros((HOP, 6))
        self.kept = np.zeros((SIZE, 9))
        self.nothing = SIZE  # frames still to come out that never came in
        self.left = self.right = self.both = None

    def push(self, stereo):
        waiting = np.concatenate((self.waiting, stereo))
        done = [self.ready]
        while len(waiting) >= HOP:
            self.sound = np.concatenate((self.sound[HOP:], waiting[:HOP]))
            waiting = waiting[HOP:]
            self.sum += self.parts()
            done.append(self.sum[:HOP])
            self.sum = np.concatenate((self.sum[HOP:], np.zeros((HOP, 6))))
        self.waiting, done = waiting, np.concatenate(done)
        self.ready = done[len(stereo) :]
        return done[: len(stereo)]

    def late(self, stereo, six, share):
        """The same moments of these: a film that was found takes the place of the guess, by its share."""
        new = np.concatenate((stereo, share[:, None] * (np.zeros((len(stereo), 6)) if six is None else six), share[:, None]), 1)
        kept = np.concatenate((self.kept, new))
        self.kept = kept[len(new) :]
        return np.split(kept[: len(new)], (2, 8), 1)

    def parts(self):
        left, right = np.fft.rfft(self.sound * self.window[:, None], axis=0).T
        now = [np.abs(left) ** 2, np.abs(right) ** 2, left * np.conj(right)]
        if self.left is None:
            self.left, self.right, self.both = now
        for old, new in zip((self.left, self.right, self.both), now):
            old += (new - old) * SMOOTH
        total = self.left + self.right + 1e-9
        same = np.clip(even(2 * self.both.real / total), -1, 1)  # 1: alike, 0: nothing in common, -1: opposite
        balance = 2 * np.sqrt(self.left * self.right) / total  # 0: on one side only, that is a place, not ambience
        apart = np.clip(even(balance - 2 * np.abs(self.both) / total), 0, 1)
        centre = np.maximum(same, 0) * (left + right) / 2
        behind = BEHIND * np.maximum(apart, -same)
        left, right = left - centre, right - centre
        spectra = np.stack((left * (1 - behind), right * (1 - behind), centre / CENTRE, 0 * left, left * behind, right * behind), 1)
        # the window twice, four times over: it adds up to 1.5
        return np.fft.irfft(spectra, SIZE, axis=0) * self.window[:, None] / 1.5
