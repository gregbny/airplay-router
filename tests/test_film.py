"""What the speakers play during a film: python3 tests/test_film.py (needs numpy)."""

import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import relay  # noqa: E402
import ring  # noqa: E402
import sound  # noqa: E402
from stage import CROSSOVER, LATE, RATE, Stage, samples  # noqa: E402

CHUNK = 4576


def play(stage, six, stereo=None, share=None):
    n = len(six) // CHUNK * CHUNK
    stereo = np.zeros((n, 2)) if stereo is None else stereo
    share = np.ones(n, np.float32) if share is None else share
    parts = [stage.push(stereo[i : i + CHUNK], six[i : i + CHUNK].astype(np.float32), share[i : i + CHUNK]) for i in range(0, n, CHUNK)]
    return np.concatenate([np.zeros((CHUNK, 8)) if p is None else p for p in parts])


def tone(channel, frequency, seconds=4, level=0.05):
    six = np.zeros((int(seconds * RATE), 6))
    six[:, channel] = level * np.sin(2 * np.pi * frequency * np.arange(len(six)) / RATE)
    return six


def loud(sound, level=0.05):
    """dB of each output, once the film is there."""
    return 20 * np.log10(np.sqrt(2 * np.mean(sound[2 * RATE :] ** 2, 0)) / level + 1e-9)


class StageTest(unittest.TestCase):
    def test_who_plays_what(self):
        for channel, frequency, wanted in (
            (0, 1000, (0, -200, -10, -200)),  # front left
            (2, 1000, (-3, -3, -13, -13)),  # voices
            (4, 1000, (-200, -200, 0, -200)),  # surround left
            (5, 1000, (-200, -200, -200, 0)),
            (3, 40, (-200, -200, 4, 4)),  # the bass channel
            (0, 30, (-40, -200, 0, -200)),  # the bass of a front channel goes to the back
        ):
            out = loud(play(Stage(), tone(channel, frequency, level=0.01)), 0.01)
            for got, want in zip(out, wanted):
                self.assertTrue(got < -35 if want < -35 else abs(got - want) < 0.7, (channel, frequency, out))

    def test_each_speaker_has_its_own_levels(self):
        """The towers play all but the voices, the others the voices alone; the third one is swapped, the last has no part."""
        def mix(voices, front, surround, bass, swapped=False):
            return {"voices": voices, "front": front, "surround": surround, "bass": bass, "swapped": swapped}
        mixes = sound.in_step([mix(None, 0, -3, 0), mix(3, None, None, None), mix(None, -6, 0, None, True), None])
        for channel, frequency, wanted in (
            (0, 1000, (0, -200, -200, -200, -200, -6)),
            (2, 1000, (-200, -200, 0, 0, -200, -200)),
            (4, 1000, (-3, -200, -200, -200, -200, 0)),
            (3, 40, (4, 4, -200, -200, -200, -200)),
        ):
            stage = Stage()
            stage.mixes = mixes
            six = tone(channel, frequency, level=0.01)
            stereo = np.full((len(six), 2), 0.25)
            out = play(stage, six, stereo)
            for got, want in zip(loud(out, 0.01), wanted):
                self.assertTrue(got < -35 if want < -35 else abs(got - want) < 0.7, (channel, frequency, loud(out, 0.01)))
            self.assertTrue(np.all(out[:, 6:] == 0.25))  # the stereo, whatever happens

    def test_the_meter_tells_what_each_speaker_plays(self):
        def power(x):
            return 10 * np.log10(np.mean(x[-CHUNK:] ** 2, 0))
        for channel, part, swapped in ((0, 1, False), (0, 1, True), (2, 0, False), (4, 2, False), (3, 3, False)):
            stage, six = Stage(), tone(channel, 40 if channel == 3 else 1000, 3, 0.05)
            stage.mixes = sound.in_step([sound.film("front"), {**sound.film("back"), "swapped": swapped}, None, None])
            self.assertIsNone(stage.meter)
            out = play(stage, six)
            self.assertAlmostEqual(stage.meter["channels"][channel], power(six[: len(out)])[channel], delta=0.6)
            self.assertEqual(stage.meter["slots"][2:], [None, None])
            for slot in range(2):
                told, real = stage.meter["slots"][slot], power(out[:, 2 * slot : 2 * slot + 2] + 1e-5)
                for side in range(2):
                    self.assertAlmostEqual(max(told[part][side], -90), max(real[side], -90), delta=11 if real[side] < -85 else 1, msg=(channel, slot, told, real))
                    self.assertTrue(all(told[p][side] < -45 for p in range(4) if p != part), (channel, slot, told))
        stage.push(np.zeros((CHUNK, 2)), None, np.zeros(CHUNK))
        self.assertIsNone(stage.meter)

    def test_who_comes_later(self):
        six = np.zeros((4 * RATE, 6))
        six[3 * RATE, 0] = 0.5
        for other, late in ((0, LATE), (-9, 0), (None, 0)):  # a speaker is late on one that is louder
            stage = Stage()
            front = {"voices": None, "front": -8, "surround": None, "bass": None}
            stage.mixes = sound.in_step([front, {**front, "front": other}, None, None])
            self.assertEqual(int(np.argmax(np.abs(play(stage, six)[:, 0]))), 3 * RATE + late)

    def test_a_level_that_changes_does_not_click(self):
        stage, six = Stage(), tone(0, 200, 4, 0.2)
        out = [stage.push(six[i : i + CHUNK, :2], six[i : i + CHUNK], np.ones(CHUNK)) for i in range(0, 20 * CHUNK, CHUNK)]
        stage.mixes = [{**stage.mixes[0], "front": None}, *stage.mixes[1:]]
        out += [stage.push(six[i : i + CHUNK, :2], six[i : i + CHUNK], np.ones(CHUNK)) for i in range(20 * CHUNK, 24 * CHUNK, CHUNK)]
        out = np.concatenate(out)[:, 0]
        self.assertLess(np.abs(np.diff(out)).max(), 0.2 * 2 * np.pi * 200 / RATE * 1.1)
        self.assertLess(np.abs(out[22 * CHUNK :]).max(), 1e-6)

    def test_the_bass_is_in_step_and_the_ambience_comes_later(self):
        # in front and at the back, the two halves of a sound add up: nothing is lost around the crossover
        out = play(Stage(), tone(0, CROSSOVER))
        self.assertAlmostEqual(loud(np.stack([out[:, 0] + out[:, 2]] * 4, 1))[0], 20 * np.log10(1 + 10 ** (-10 / 20) / 2), delta=0.3)
        six = np.zeros((4 * RATE, 6))
        six[3 * RATE, 4] = six[3 * RATE, 0] = 0.5
        out = play(Stage(), six)
        self.assertEqual(int(np.argmax(np.abs(out[:, 0]))), 3 * RATE)
        self.assertEqual(int(np.argmax(np.abs(out[:, 2]))), 3 * RATE + LATE)

    def test_the_stereo_is_left_slowly_and_found_again_at_once(self):
        n = 40 * CHUNK
        stereo, six = np.full((n, 2), 0.1), np.zeros((n, 6))
        share = np.ones(n, np.float32)
        share[30 * CHUNK :] = 0
        share[30 * CHUNK : 30 * CHUNK + 2205] = np.linspace(1, 0, 2205)
        out = play(Stage(), six, stereo, share)
        self.assertLess(np.abs(np.diff(out[: 31 * CHUNK, 0])).max(), 0.001)
        self.assertAlmostEqual(out[RATE // 100, 2], 0.1, places=2)
        self.assertEqual(np.abs(out[2 * RATE : 30 * CHUNK, :4]).max(), 0)
        self.assertEqual(out[30 * CHUNK + 2300, 0], 0.1)
        self.assertEqual(np.abs(out[31 * CHUNK :]).max(), 0)  # play() for "nothing": the stereo is all there is

    def test_chunks_of_any_size_give_the_same(self):
        rng = np.random.default_rng(1)
        six = (rng.standard_normal((2 * CHUNK * 10, 6)) * 0.01).astype(np.float32)
        one, two = Stage(), Stage()
        whole = np.concatenate([one.push(six[i : i + CHUNK, :2], six[i : i + CHUNK], np.ones(CHUNK)) for i in range(0, len(six), CHUNK)])
        at, parts = 0, []
        while at < len(six):
            n = int(rng.integers(300, 9000))
            piece = six[at : at + n]
            parts.append(two.push(piece[:, :2], piece, np.ones(len(piece))))
            at += n
        np.testing.assert_allclose(np.concatenate(parts), whole, atol=2e-3)

    def test_an_explosion_is_held_back_the_voices_are_not(self):
        def film(blast):
            six = tone(2, 1000, 12, 0.05)  # voices
            six[6 * RATE :, 3:4] = tone(3, 50, 6, blast)[:, 3:4]
            return six

        def back(stage, blast):
            out = play(stage, film(blast))
            return 20 * np.log10(np.sqrt(np.mean(out[8 * RATE : 11 * RATE, 2] ** 2)))

        day = back(Stage(), 0.3)
        evening = Stage()
        evening.evening = True
        night = back(evening, 0.3)
        self.assertAlmostEqual(day, 20 * np.log10(0.3 * 1.58 * 0.707) - 6, delta=0.5)
        self.assertTrue(-12.5 < night - day < -9.5, night - day)

    def test_nothing_clips(self):
        out = play(Stage(), tone(3, 50, 5, 0.95))
        self.assertLess(np.abs(out).max(), 1.0)
        self.assertEqual(len(samples(out)), len(out) * ring.FRAME)


class RingTest(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.ring = ring.Ring(Path(self.folder.name) / "film")

    def test_what_is_there(self):
        def sound(k, n):
            return struct.pack("<8h", *[k] * 8) * n

        self.assertIsNone(self.ring.read(0, 1))
        self.ring.write(1000, sound(1, 100))
        self.ring.write(1101, sound(2, 100))  # one frame of rounding
        self.assertEqual(self.ring.spans[0], (1000, 1200))
        self.assertEqual(self.ring.read(1099, 2), sound(1, 1) + sound(2, 1))
        self.ring.write(5000, sound(3, 100))  # a jump: what was there still is
        self.assertEqual(self.ring.read(1199, 1), sound(2, 1))
        self.assertIsNone(self.ring.read(1199, 2))
        self.ring.write(5050, sound(4, 10))  # another one, over it
        self.assertEqual(self.ring.spans, [(5050, 5060), (5000, 5050)])
        for i in range(70):
            self.ring.write(5060 + i * 4410, sound(5 + i, 4410))
        self.assertEqual(self.ring.spans[0], (5060 + 70 * 4410 - ring.SIZE, 5060 + 70 * 4410))
        self.assertEqual(self.ring.read(5060 + 60 * 4410, 1), sound(65, 1))

    def test_an_index_half_written_is_never_the_one_in_use(self):
        """OwnTone took the film for missing for a packet when it read while we were held up in the middle."""
        def index():  # as film_end() reads it
            version = struct.unpack("=I", self.ring.memory[:4])[0]
            return ring.SPANS.unpack_from(self.ring.memory, ring.INDEX + version % 2 * ring.SPANS.size)
        self.ring.write(1000, bytes(ring.FRAME * 200))
        memory, seen = self.ring.memory, []

        class Slow:  # reads after each step of the writer
            def __setitem__(_, where, data):
                memory[where] = data
                self.ring.memory = memory
                seen.append(index())
                self.ring.memory = slow
        slow = self.ring.memory = Slow()
        self.ring.write(1200, bytes(ring.FRAME * 100))
        self.ring.memory = memory
        self.assertEqual(set(seen), {(1000, 1200, 0, 0), (1000, 1300, 0, 0)})
        self.assertEqual(seen, sorted(seen))


class PlaceTest(unittest.TestCase):
    """The film must be where the stereo of the same moment went, to the sample."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.receiver = relay.Receiver(folder.name + "/pipe", 1000, lambda values: None, lambda *line: None)
        self.receiver.ring = ring.Ring(folder.name + "/film")
        self.written = {}
        self.receiver.write = self.write
        self.begin = time.monotonic_ns() + 1_300_000_000
        self.count = 0

    def write(self, play_time, audio):
        place = ring.place(play_time - self.receiver.buffer_ns)
        for i in range(0, len(audio), relay.FRAME):
            self.written[place + i // relay.FRAME] = audio[i : i + 2]
        self.receiver.head = play_time + len(audio) // relay.FRAME * 1_000_000_000 // relay.RATE

    def send(self, off=0, film_off=0, frames=4410):
        """A chunk whose samples are all different, then its film: four times the same samples."""
        start = self.begin + self.count * 1_000_000_000 // relay.RATE + off
        values = [(self.count + i) % 30000 + 1 for i in range(frames)]
        self.count += frames
        self.receiver.audio(start, b"".join(struct.pack("<2h", v, v) for v in values))
        self.receiver.film(start + film_off, b"".join(struct.pack("<8h", *[v] * 8) for v in values[: frames - abs(film_off and 1)]))
        return ring.place(start - self.receiver.buffer_ns), frames

    def same(self, place, frames):
        checked = 0
        for at in range(place + 5, place + frames - 5):
            film = self.receiver.ring.read(at, 1)
            if film is not None:
                self.assertEqual(film[:2], self.written[at])
                checked += 1
        return checked

    def test_in_step(self):
        for _ in range(3):
            self.assertGreater(self.same(*self.send()), 4390)
        self.assertEqual(self.receiver.film_late, 0)

    def test_a_source_that_drifts(self):
        for i in range(30):
            place = self.send(off=i * 300_000)
        self.assertGreater(self.same(*place), 4000)
        lengths = {change for *_, change, _ in self.receiver.pieces if change}
        self.assertTrue(lengths)

    def test_a_jump_back(self):
        self.send()
        self.begin -= 50_000_000
        place, frames = self.send()
        self.assertGreater(self.same(place, frames), 2100)

    def test_too_late(self):
        self.begin -= 400_000_000
        self.send()
        self.assertEqual(self.receiver.film_frames, 0)
        self.assertGreater(self.receiver.film_late, 0)
        said = []
        self.receiver.log = lambda *line: said.append(line)
        self.receiver.tell_missed()
        self.assertEqual(said, [])  # not yet: there may be more
        self.receiver.film_missed = (self.receiver.film_missed[0] - 10, *self.receiver.film_missed[1:])
        for _ in range(2):
            self.receiver.tell_missed()
        self.assertEqual(len(said), 1)
        self.assertRegex(said[0][1], r"from \d\d:\d\d:\d\d, 100 ms of its sound came too late.*: -1\d\d ms before.*the stereo 8\d\d ms")


if __name__ == "__main__":
    unittest.main()
