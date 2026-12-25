"""The follower on a small film kept in memory: python3 tests/test_surround.py (needs numpy)."""

import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
from surround import CHANNELS, DOWNMIX, LOW, RATE, Follower, fewer  # noqa: E402

CHUNK = RATE // 10


class Memory:
    """Like Film, without a file."""

    def __init__(self, sound):
        self.sound = sound.astype(np.float32)
        self.low, self.low_first = fewer(self.sound.mean(1), RATE // LOW), 0

    def read(self, start, count):
        part = self.sound[max(0, start) : max(0, start + count)]
        before = min(count, max(0, -start))
        return np.pad(part, ((before, count - before - len(part)), (0, 0)))


def film(seconds, seed):
    """Noise that swells, different on each channel."""
    rng = np.random.default_rng(seed)
    n = seconds * RATE
    swell = np.interp(np.arange(n), np.arange(0, n + RATE, RATE // 2), rng.uniform(0.02, 0.2, 2 * seconds + 2)[: len(np.arange(0, n + RATE, RATE // 2))])
    x = np.apply_along_axis(lambda c: np.convolve(c, np.ones(8) / 8, "same"), 0, rng.standard_normal((n, CHANNELS)))
    return x * swell[:, None]


FRENCH = film(60, 1)
ENGLISH = FRENCH.copy()
ENGLISH[:, 2] = film(60, 2)[:, 2]


def play(follower, sound):
    results = [(*follower.push(sound[at : at + CHUNK].astype(np.float32)), at) for at in range(0, len(sound) - CHUNK + 1, CHUNK)]
    return [(at, six, share) for six, share, at in results]


class Follow(unittest.TestCase):
    def setUp(self):
        self.follower = Follower([Memory(FRENCH), Memory(ENGLISH)])

    def part(self, start, seconds, source=FRENCH, volume=0.5):
        return source[int(start * RATE) : int((start + seconds) * RATE)] @ DOWNMIX * volume

    def test_exact_and_same_volume(self):
        for at, six, share in play(self.follower, self.part(20.123, 8)):
            if at < 2.8 * RATE:
                self.assertEqual(share.max(), 0)
            elif at > 3.2 * RATE:
                self.assertEqual(share.min(), 1)
                start = int(20.123 * RATE) + at
                np.testing.assert_allclose(six, FRENCH[start : start + CHUNK] * 0.5, atol=0.01)

    def test_language(self):
        play(self.follower, self.part(10, 5, ENGLISH))
        self.assertIs(self.follower.film, self.follower.films[1])

    def test_the_right_language_is_found_again(self):
        """Before the first voices the languages are the same: the wrong one may be followed."""
        quiet = [f.copy() for f in (FRENCH, ENGLISH)]
        for f in quiet:
            f[: 20 * RATE, 2] = 0
            f[:, 2] *= 0.5
        for wanted in (0, 1):
            follower = Follower([Memory(f) for f in quiet])
            results = []
            for part in (self.part(10, 8, quiet[wanted]), self.part(18, 12, quiet[wanted])):
                results += play(follower, part)
                if follower.film is not follower.films[1 - wanted] and len(results) == 80:
                    follower.film = follower.films[1 - wanted]  # as it may happen
            if follower.comparing:
                follower.comparing.join()
            self.assertIs(follower.film, follower.films[wanted])
            at, six, share = results[-1]
            self.assertEqual(share.min(), 1)
            start = 18 * RATE + at
            np.testing.assert_allclose(six, quiet[wanted][start : start + CHUNK] * 0.5, atol=0.01)

    def test_something_else_is_never_replaced(self):
        for _, _, share in play(self.follower, film(20, 9)[:, :2]):
            self.assertEqual(share.max(), 0)

    def test_jump_goes_back_to_stereo_at_once_then_finds_again(self):
        results = play(self.follower, np.concatenate((self.part(5, 6), self.part(40, 8))))
        after = [share for at, _, share in results if at >= 6 * RATE]
        self.assertEqual(after[0][-1], 0)  # within the very first chunk
        self.assertEqual(after[1].max(), 0)
        self.assertEqual(after[-1].min(), 1)
        self.assertAlmostEqual(self.follower.next / RATE, 48, places=3)

    def test_after_a_pause_one_second_is_enough(self):
        play(self.follower, self.part(5, 6))
        self.follower.restart()
        shares = [share.min() for _, _, share in play(self.follower, self.part(11, 3))]
        self.assertEqual(shares[-15:], [1] * 15)

    def test_volume(self):
        results = play(self.follower, np.concatenate((self.part(5, 6), self.part(11, 4, volume=0.1))))
        self.assertTrue(all(share.min() == 1 for at, _, share in results if at > 3.2 * RATE))
        self.assertAlmostEqual(self.follower.mix.gain, 0.1, places=2)

    def test_dropped_samples(self):
        play(self.follower, np.concatenate((self.part(5, 6), self.part(11.003, 4))))
        self.assertAlmostEqual(self.follower.next / RATE, 15.003, places=4)
        self.assertEqual(sum(e[1] == "lost" for e in self.follower.log), 0)


if __name__ == "__main__":
    unittest.main()
