"""A 5.1 made out of a stereo sound: python3 tests/test_upmix.py (needs numpy)."""

import sys
import time
import unittest
from pathlib import Path
from unittest import mock

import numpy as np

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import ear  # noqa: E402
import listener  # noqa: E402
import ring  # noqa: E402
import sound  # noqa: E402
from surround import DOWNMIX, LOW  # noqa: E402
from test_surround import ENGLISH, FRENCH, Memory  # noqa: E402
from upmix import RATE, SIZE, Upmix  # noqa: E402

FL, FR, C, LFE, SL, SR = range(6)
rng = np.random.default_rng(3)


def noise(seconds=3.0, sides=1):
    return rng.standard_normal((int(seconds * RATE), sides)) * 0.05


def guess(stereo, chunk=4576):
    one = Upmix()
    return np.concatenate([one.push(stereo[i : i + chunk]) for i in range(0, len(stereo), chunk)])[SIZE:]


def shares(six):
    """Of the energy, once the averages are there, in %."""
    energy = np.sum(six[RATE // 2 :] ** 2, 0)
    return 100 * energy / energy.sum()


class UpmixTest(unittest.TestCase):
    def test_the_parts_add_up_to_what_came_in(self):
        stereo = noise(sides=2) + noise()
        for chunk in (4576, 352, 5000):
            six = guess(stereo, chunk)
            both = six[:, :2] + DOWNMIX[C, 0] * six[:, 2:3] + six[:, 4:]
            np.testing.assert_allclose(both[SIZE:], stereo[SIZE : len(six)], atol=1e-6)

    def test_where_things_go(self):
        voice, ambience, left = noise() * [1, 1], noise(sides=2), noise() * [1, 0]
        self.assertGreater(shares(guess(voice))[C], 99)
        self.assertGreater(shares(guess(left))[FL], 95)
        behind = shares(guess(ambience))
        self.assertGreater(behind[SL] + behind[SR], 40)
        opposite = shares(guess(noise() * [1, -1]))  # how Dolby Surround hides what goes behind
        self.assertGreater(opposite[SL] + opposite[SR], 90)
        self.assertEqual(shares(guess(ambience))[LFE], 0)

    def test_a_voice_over_ambience(self):
        # not at the same frequencies, as in life
        t = np.arange(3 * RATE) / RATE
        voice = sum(0.05 * np.sin(2 * np.pi * f * t) for f in (220, 440, 660, 880, 1320))[:, None] * [1, 1]
        ambience = noise(sides=2) * 0.2
        six = guess(voice + ambience)
        n = len(six)
        got = float(np.sum(six[:, C] * voice[:n, 0]) / np.sum(voice[:n, 0] ** 2)) * DOWNMIX[C, 0]
        self.assertGreater(got, 0.9)  # the voice is in the centre
        self.assertLess(np.sum((six[RATE:, SL]) ** 2), 1.5 * np.sum(ambience[RATE:n, 0] ** 2))  # hardly any of it is behind

    def test_it_is_fast_enough(self):
        stereo = noise(10, 2)
        begin = time.monotonic()
        guess(stereo)
        self.assertLess((time.monotonic() - begin) / 10, 0.15)


class ListenerTest(unittest.TestCase):
    """Any sound, without Plex: what the speakers get has the time of the sound it is made of."""

    def test_without_a_film(self):
        said, played = [], []
        one = listener.Listener(None, lambda **values: said.append(values), lambda start, audio: played.append((start, audio)))
        n, stereo = 4410, (np.clip(noise(4) * [1, 1], -0.5, 0.5) * 32767).astype("<i2")
        begin = 10**12
        for i in range(0, len(stereo), n):
            if i == 5 * n:  # ticked while it plays
                one.set({"upmix": True, "find": False, "mixes": [sound.film({"voices": 0, "front": None, "surround": None, "bass": None}), None, None, None]})
            one.hear(begin + i * 10**9 // RATE, stereo[i : i + n].tobytes())
        self.assertAlmostEqual(played[0][0], begin + 5 * n * 10**9 / RATE, delta=30_000)  # nothing from before
        out = np.concatenate([np.frombuffer(audio, "<i2").reshape(-1, ring.FRAME // 2) for _, audio in played]) / 32768
        frames = sum(len(audio) // ring.FRAME for _, audio in played)
        self.assertAlmostEqual(played[-1][0] + len(played[-1][1]) // ring.FRAME * 10**9 / RATE, begin + (5 * n + frames) * 10**9 / RATE, delta=60_000)
        source = stereo[5 * n : 5 * n + len(out)] / 32768
        late = slice(2 * RATE, 3 * RATE)
        np.testing.assert_allclose(out[late, 2:4], source[late], atol=1e-3)  # a speaker without a part: the stereo, in step
        likeness = np.corrcoef(out[late, 0], source[late, 0])[0, 1]
        self.assertGreater(likeness, 0.97)
        one.set({"upmix": False, "find": False})
        count = len(played)
        one.hear(begin + len(stereo) * 10**9 // RATE, stereo[:n].tobytes())
        self.assertEqual(len(played), count)

    def watch(self, tracks, files, source, seconds=8):
        """Follows `source` from 20 s on, guessing what it doesn't find. Returns (the film's numbers, what was guessed or played, log)."""
        class Plex:
            def watching(self):
                return []

            def file(self, key):
                return "file", [{"codec": "x", "channels": c, "language": l} for c, l in tracks]

        def open_film(path, track):
            one = Memory(files[track])
            one.track, one.close = track, lambda: None
            opened.append(track)
            return one

        def low(path, wanted, start, stop):
            return [Memory(files[i]).low[int(start * LOW) : int(stop * LOW)] for i in wanted]

        opened, logs, played = [], [], []
        six = sound.film({"voices": None, "front": None, "surround": 0, "bass": None})  # what is behind, alone
        with mock.patch.object(listener, "Film", open_film), mock.patch.object(listener, "low_rate", low):
            one = listener.Listener(Plex(), lambda **v: logs.append(v.get("log")), lambda start, audio: played.append(np.frombuffer(audio, "<i2").reshape(-1, 8)))
            one.set({"upmix": True, "find": True, "replace": True, "mixes": [six, None, None, None]})
            one.sessions = [{"key": "1", "app": "test", "playing": False, "offset": 20.0, "at": 0}]
            audio = (source[20 * RATE : (20 + seconds) * RATE] * 32767).astype("<i2")
            for i in range(0, len(audio) - 4409, 4410):
                one.hear(i * 10**9 // RATE, audio[i : i + 4410].tobytes())
        return one.watched.numbers(), np.concatenate(played) / 32768, [line for line in logs if line], opened

    def test_the_surround_track_before_the_same_in_stereo(self):
        """Seen on 2027-01-01: the router went from one to the other, and played the stereo one for a sixth of the time."""
        self.assertEqual(listener.useful([{"channels": c, "language": l} for c, l in ((6, "fra"), (2, "fra"), (6, "eng"), (2, "jpn"))]), [0, 2, 3])
        self.assertEqual(listener.useful([{"channels": c, "language": l} for c, l in ((6, "?"), (2, "?"), (None, "fra"))]), [0, 1, 2])
        plain = np.zeros_like(FRENCH)
        plain[:, :2] = FRENCH @ DOWNMIX
        # the stereo track is first, and is exactly what is heard
        film, _, logs, opened = self.watch([(2, "fra"), (6, "fra"), (6, "eng")], [plain, FRENCH, ENGLISH], plain[:, :2] * 0.5)
        self.assertEqual((film["track"], film["lost"], opened), (1, 0, [1, 2]), logs)
        self.assertIn("track 1", logs[1])
        self.assertGreater(film["replaced"], 3)

    def test_a_film_in_stereo_is_guessed(self):
        plain = np.zeros_like(FRENCH)
        plain[:, :2] = FRENCH[:, :2] * 0.5
        film, played, logs, _ = self.watch([(2, "fra")], [plain], plain[:, :2])
        self.assertEqual((film["track"], film["lost"], film["replaced"]), (0, 0, 0), logs)
        self.assertGreater(film["matched"], 3)
        behind = np.sqrt(np.mean(played[6 * RATE : 7 * RATE, :2] ** 2))
        self.assertGreater(behind, 0.05 * np.sqrt(np.mean(plain[26 * RATE : 27 * RATE, :2] ** 2)))

    def test_the_strength(self):
        """The towers keep the voices as the guess weakens, later than the speakers in front, which get the rest back."""
        towers, front = sound.film({"voices": None, "front": 0, "surround": 0, "bass": 0}), sound.film({"voices": 0, "front": None, "surround": None, "bass": None})
        mixes = [towers, front, None, None]
        whole = sound.soften(mixes, 1)
        self.assertEqual((whole[0]["voices"], whole[1]["bass"], whole[2]), (None, None, None))
        half = sound.soften(mixes, 0.5)
        self.assertAlmostEqual(half[0]["voices"], -6, delta=0.1)
        self.assertEqual((half[0]["late"], half[1]["voices"], half[1]["late"]), (["voices"], 0, ["front"]))
        weak = sound.soften(mixes, 0.1)
        self.assertGreater(min(m[k] for m in weak[:2] for k in sound.PARTS), -1)
        self.assertEqual([m["late"] for m in weak[:2]], [[], []])

        def voices(strength):
            played = []
            one = listener.Listener(None, lambda **values: None, lambda start, audio: played.append(np.frombuffer(audio, "<i2").reshape(-1, 8)))
            one.set({"upmix": True, "mixes": mixes, "strength": strength})
            stereo = (np.random.default_rng(1).standard_normal((3 * RATE, 1)) * [1, 1] * 1600).astype("<i2")
            for i in range(0, len(stereo), 4410):
                one.hear(i * 10**9 // RATE, stereo[i : i + 4410].tobytes())
            loud = np.sqrt(np.mean(np.concatenate(played)[2 * RATE :].astype(float) ** 2, 0))
            return 20 * np.log10(loud[0] / loud[2])

        self.assertLess(voices(100), -10)  # only their bass is left in the towers
        self.assertAlmostEqual(voices(50), -6, delta=1.5)
        self.assertGreater(voices(10), -1.5)

    def test_the_page_still_has_the_films(self):
        one = ear.Ear("plex", "", lambda *line: None)
        one.switch(True, True)
        self.assertEqual({k: one.state()[k] for k in ("on", "upmix", "films")}, {"on": True, "upmix": True, "films": []})

    def test_the_meters(self):
        """What is told is what is played, at the same time; the stereo when it would be too late."""
        said, played = [], []
        one = listener.Listener(None, lambda **v: said.append(v["levels"]) if "levels" in v else None, lambda start, audio: played.append(start))
        one.set({"upmix": True, "mixes": [sound.film("front"), None, None, None]})
        audio = (noise(0.1, 2) * 32767).astype("<i2").tobytes()
        begin = time.monotonic_ns() + 60 * 10**9
        for i in range(30):
            one.hear(begin + i * 10**8, audio)
        self.assertEqual([x["start"] for x in said], played)
        self.assertEqual((said[0]["kind"], said[-1]["kind"], len(said[-1]["channels"]), len(said[-1]["slots"][0])), ("stereo", "guess", 6, 4))
        one.hear(time.monotonic_ns() + 5 * 10**8, audio)
        self.assertEqual((said[-1]["kind"], "slots" in said[-1]), ("stereo", False))
        ears = ear.Ear("", "", lambda *line: None)
        now = time.monotonic_ns()
        for seconds in (-2, 0, 1):
            ears.take({"levels": {"start": now + seconds * 10**9, "kind": "stereo", "stereo": [-20, -20]}}, 1)
        self.assertEqual([round(x["start"] / 1000) for x in ears.meters()], [0, 1])

    def test_music_stays_as_it_is(self):
        one = ear.Ear("", "", lambda *line: None)
        one.switch(False, True)
        self.assertTrue(one.settings["upmix"])
        one.plays(True)
        one.hear(0, b"sound")
        self.assertEqual((one.settings["upmix"], len(one.queue), one.state()["upmix"]), (False, 0, True))
        one.plays(False)
        one.hear(0, b"sound")
        self.assertEqual((one.settings["upmix"], len(one.queue)), (True, 1))
        one.upmix_music = True
        one.plays(True)
        self.assertTrue(one.settings["upmix"])

    def test_after_a_jump_nothing_covers_what_was_before(self):
        played = []
        one = listener.Listener(None, lambda **values: None, lambda start, audio: played.append(start))
        one.set({"upmix": True})
        audio = (noise(0.1, 2) * 32767).astype("<i2").tobytes()
        for start in (0, 100_000_000, 5 * 10**9, 5 * 10**9 + 100_000_000):
            one.hear(start, audio)
        self.assertTrue(all(start < 3 * 10**8 or start >= 5 * 10**9 - 30_000 for start in played), played)


if __name__ == "__main__":
    unittest.main()
