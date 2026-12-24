import json
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from test_inputs import load_run

run = load_run()


def item(uri, length=200000):
    cover = [{"size": "small", "url": "https://x/small"}, {"size": "large", "url": "https://x/large"}]
    entity = lambda name: {"entity": {"uri": name, "decorations": {"identity": {"name": name}}}}
    return {"uri": uri, "entity_type": "track", "decorations": {
        "identity": {"name": "Title " + uri}, "visual_identity": {"cover": cover}, "parent": entity("Album"),
        "creators": [entity("A"), entity("B")], "playback": {"duration_ms": length}}}


def place(ms, speed=1.0):
    return {"position_ms": ms, "timestamp_ms": time.time() * 1000, "speed": speed}


class PlayerTest(unittest.TestCase):
    def setUp(self):
        self.player = run.Player()
        self.say("auth_state", logged_in=False, is_active=False, device_name="Maison")
        self.assertEqual(self.player.snapshot()["state"], "stopped")
        self.say("playback_state", is_active=True, status="playing", volume=40, item=item("one"), position=place(80000))
        self.serial = self.player.serial

    def say(self, kind, **values):
        self.player.event({"type": kind, **values})

    def skips(self):
        return self.player.serial - self.serial

    def test_the_track(self):
        now = self.player.snapshot()
        self.assertEqual(now["track"], {"title": "Title one", "artist": "A, B", "album": "Album", "duration_ms": 200000, "artwork": "https://x/large"})
        self.assertEqual((now["state"], now["volume"], now["logged_in"], round(now["position_ms"], -2)), ("playing", 40, True, 80000))
        json.dumps(now)
        self.assertEqual(run.describe({"uri": "x"})["title"], None)  # nothing is known of it

    def test_what_is_a_skip(self):
        self.say("track_changed", item=item("two"))
        self.assertEqual(self.skips(), 1)
        self.say("position_sync", position=place(0))
        self.say("playback_state", is_active=True, status="playing", item=item("two"), position=place(100))
        self.assertEqual(self.skips(), 1)
        self.say("position_sync", position=place(60000))  # a seek
        self.assertEqual(self.skips(), 2)
        self.say("playback_changed", status="paused")
        self.say("position_sync", position=place(60010, 0.0))
        self.assertEqual((self.skips(), self.player.snapshot()["state"]), (2, "paused"))

    def test_the_next_track_by_itself_cuts_nothing(self):
        for order in (("track", "place"), ("place", "track")):
            self.player.position, self.player.uri = 199500, "one"
            self.player.track = {"duration_ms": 200000}
            self.player.moved = -10
            for what in order:
                self.say(*(("track_changed",) if what == "track" else ("position_sync",)), **({"item": item("next")} if what == "track" else {"position": place(0)}))
            self.assertEqual(self.skips(), 0, order)
            self.assertLess(self.player.snapshot()["position_ms"], 1000)

    def test_a_chosen_track_whose_place_comes_first_is_one_skip(self):
        self.say("position_sync", position=place(0))
        self.say("track_changed", item=item("two"))
        self.assertEqual(self.skips(), 1)

    def test_another_device_takes_over(self):
        self.say("device_changed", is_active=False, device_name="Phone")
        self.assertEqual((self.player.snapshot()["state"], self.player.snapshot()["track"]), ("stopped", {}))

    def test_orders(self):
        sent = []
        self.player.socket = type("Socket", (), {"send": lambda _, text: sent.append(json.loads(text))})()
        for order in ({"command": "next"}, {"command": "play_pause"}, {"command": "set_volume", "volume": 130}, {"command": "deactivate"}):
            self.player.order(order)
        self.say("playback_changed", status="paused")
        self.player.order({"command": "play_pause"})
        self.assertEqual([(s["type"], s["command"], s.get("volume")) for s in sent],
                         [("command", "skip_next", None), ("command", "pause", None), ("command", "set_volume", 100), ("command", "play", None)])


class SoloistTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name)
        run.DATA, run.SOLOIST, run.KEY_SAVED, run.SESSION = self.data, self.data / "app/soloist", self.data / "key-saved", self.data / "soloist"
        self.log, run.log = run.log, run.Log()
        self.soloist = run.Soloist(run.Player())

    def program(self, days, code=0):
        run.SOLOIST.parent.mkdir(exist_ok=True)
        run.SOLOIST.write_text(f'#!/bin/sh\n[ "$1" = --version ] && echo "soloist 2.1.1.10 build {int(time.time() - days * 86400)} (20261224) (gf8) (linux/x86_64)" && exit\n'
                               f'cat > "$3/got"; exit {code}\n')
        run.SOLOIST.chmod(0o755)

    def test_an_old_build_is_replaced(self):
        done = []
        install, run.install = run.install, lambda: done.append(1) or True
        self.addCleanup(setattr, run, "install", install)
        self.assertTrue(self.soloist.renew())  # none yet
        self.program(5)
        self.assertFalse(self.soloist.renew())
        self.program(31)
        self.assertTrue(self.soloist.renew())
        self.assertEqual(len(done), 2)

    def test_the_key(self):
        with self.assertRaisesRegex(ValueError, "early"):
            self.soloist.save("abc")
        self.program(1)
        for bad in ("", "a b", "é", "a\nb"):
            with self.assertRaisesRegex(ValueError, "key"):
                self.soloist.save(bad)
        self.assertEqual(run.step(self.soloist.player), "key")
        self.soloist.save("abc-123")
        self.assertEqual(((run.SESSION / "got").read_text(), run.step(self.soloist.player)), ("abc-123\n", "login"))
        run.log("soloist: \x1b[31mwith abc-123\x1b[0m")
        self.assertTrue(run.log.lines[-1].endswith("with (key)"), run.log.lines[-1])


if __name__ == "__main__":
    unittest.main()
