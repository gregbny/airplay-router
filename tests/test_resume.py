import sys
import threading
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import resume

RATE, NS = 44100, 1_000_000_000
CHUNK = RATE // 10


def music(seconds, seed=1):
    """Notes with some noise, a new one every 150 ms."""
    random, parts = np.random.default_rng(seed), []
    for _ in range(int(seconds / 0.15) + 1):
        t = np.arange(int(0.15 * RATE)) / RATE
        tones = sum(np.sin(2 * np.pi * f * t) for f in random.uniform(60, 3000, 4))
        parts.append((tones + random.normal(0, 0.3, len(t))) * np.exp(-6 * t) * 4000)
    mono = np.concatenate(parts)[: int(seconds * RATE)]
    return np.stack([mono, mono * 0.7], axis=1)


def faded(sound, start=0.0, end=0.0):
    sound = sound.copy()
    if start:
        sound[: int(start * RATE)] *= np.linspace(0, 1, int(start * RATE))[:, None]
    if end:
        sound[-int(end * RATE):] *= np.linspace(1, 0, int(end * RATE))[:, None]
    return sound


class ResumeTest(unittest.TestCase):
    def play(self, resumed_at, pause=5.0, fades=(0, 0), silence=False, hole=0):
        """The log, once a source that stopped at 6 s goes on from `resumed_at`."""
        lines, told = [], threading.Event()
        listener = resume.Resume(lambda source, line: (lines.append(line), told.set()))
        sound, now = music(12), 100 * NS

        def send(part):
            nonlocal now
            data = part.astype("<i2")
            for i in range(0, len(data) - CHUNK + 1, CHUNK):
                listener.hear(now, data[i : i + CHUNK].tobytes())
                now += NS // 10

        send(faded(sound[: 6 * RATE], end=fades[0]))
        if silence:
            send(np.zeros((int(pause * RATE), 2)))
        else:
            now += int(pause * NS)
        first = int(resumed_at * RATE)
        after = faded(sound[first : first + 3 * RATE], start=fades[1])
        send(np.concatenate((after[: 2 * CHUNK], after[2 * CHUNK + int(hole * RATE) :])))
        told.wait(1)
        return lines

    def test_a_source_that_goes_on(self):
        for options in ({}, {"fades": (0.5, 0.3)}, {"silence": True}, {"pause": 1.0}):
            with self.subTest(options):
                line, = self.play(6, **options)
                self.assertIn("sends nothing again", line)

    def test_a_source_that_sends_again(self):
        for again, options in ((2, {}), (1.3, {"fades": (0.5, 0.3)}), (0.5, {}), (2, {"silence": True}), (3.5, {})):
            with self.subTest(again, **options):
                line, = self.play(6 - again, **options)
                self.assertAlmostEqual(int(line.split(" ms")[0].split()[-1]), again * 1000, delta=2)

    def test_a_sound_like_no_other_from_any_sample(self):
        noise = np.repeat(np.random.default_rng(3).integers(-2000, 2000, 6 * RATE).astype("<i2")[:, None], 2, 1)
        for again in (60000, 59999, 59998, 59997):
            found = resume.sent_again(noise[: 4 * RATE].tobytes(), noise[4 * RATE - again : 5 * RATE - again].tobytes())
            self.assertEqual({round(seconds * RATE) for seconds, _ in found}, {again})
            self.assertEqual(len(found), 6)
        self.assertEqual(resume.sent_again(noise[: 4 * RATE].tobytes(), noise[4 * RATE : 5 * RATE].tobytes()), [])

    def test_where_to_go_on(self):
        """The noise the least like itself, whose samples may fall half-way between the first ones: 48 kHz made 44.1 again."""
        noise = np.random.default_rng(4).standard_normal(3 * RATE // 2) * 170

        def raw(sound):
            return np.repeat(np.round(sound).astype("<i2")[:, None], 2, 1).tobytes()

        for at, off in ((20000, 0), (5001, 0.5), (60000, 0.5), (30000, -0.4)):
            moved = np.fft.irfft(np.fft.rfft(noise) * np.exp(-2j * np.pi * np.fft.rfftfreq(len(noise)) * off), len(noise))
            found = resume.after(raw(noise[at - 4410 : at]), raw(moved))
            self.assertAlmostEqual((found or 0) / 4, at, delta=1)
        self.assertIsNone(resume.after(raw(noise[:4410]), raw(noise[5000:])))

    def test_a_hole_in_what_it_sends_again(self):
        line, = self.play(4, hole=0.25)
        self.assertRegex(line, r"its last (1999|2000|2001) ms then 1(749|750|751) ms")

    def test_nothing_is_told_without_a_pause(self):
        self.assertEqual(self.play(6, pause=0.2), [])


if __name__ == "__main__":
    unittest.main()
