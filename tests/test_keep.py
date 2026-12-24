import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import inputs
import keep
import relay

SECOND = 10 ** 9


class Clock:
    def __init__(self):
        self.now = 10 ** 12

    def monotonic_ns(self):
        return self.now


class KeepTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.clock = Clock()
        for module in (keep, relay, inputs):
            patch = mock.patch.object(module.time, "monotonic_ns", self.clock.monotonic_ns)
            patch.start()
            self.addCleanup(patch.stop)
        self.log, self.sent = [], []
        self.forwarder = relay.Forwarder("nowhere", lambda *_: None)
        self.forwarder.send = lambda record: self.sent.append(json.loads(record[relay.RECORD.size:]))
        self.router = inputs.Router(self.forwarder, lambda *_: None, Path(folder.name))
        self.source = self.router.airplay_source
        self.source.track = {"title": "A"}
        self.file = Path(folder.name) / "keep"
        self.keep = keep.Keep(self.forwarder, self.source, lambda _, line: self.log.append(line), self.file)
        self.keep.switch(True)

    def realtime(self, seconds, peak=9000):
        for _ in range(round(seconds * relay.RATE / 352)):
            self.keep.event({"ev": "packet", "conn": 1, "type": 96, "lead": 2000.0, "peak": peak})
            if peak:
                self.forwarder.sound_until = self.clock.now + 13 * SECOND // 10
            self.clock.now += keep.Keep.PACKET_NS

    def pause(self, asked=False):
        self.forwarder.paused(True, asked)

    def app(self, state, player=7):
        self.keep.event({"ev": "mrp", "conn": 1, "type": 4, "state": state, "player": player})

    def resumed(self):
        self.assertEqual([list(s) for s in self.sent], [["hold"], ["resume"]], self.log)
        return self.sent[1]["resume"] / SECOND

    def start(self, asked=False):
        self.keep.session(96)
        self.realtime(3)
        if not asked:
            self.realtime(0.3, 0)
        self.pause(asked)
        self.assertEqual(self.sent, [{"hold": True}])

    def test_a_realtime_pause(self):
        self.start()
        self.realtime(4.7, 0)
        self.pause()  # told late by the source
        self.realtime(0.1)
        self.assertAlmostEqual(self.resumed(), 5, delta=0.02)
        self.assertFalse(self.forwarder.held())
        self.realtime(1)
        self.assertEqual(len(self.sent), 2)

    def test_a_button(self):
        self.start(asked=True)
        self.realtime(1)  # the phone goes on for a second
        self.realtime(6, 0)
        self.realtime(0.1)
        self.assertAlmostEqual(self.resumed(), 6, delta=0.02)

    def test_a_button_twice_at_once(self):
        self.start(asked=True)
        self.realtime(0.2)
        self.forwarder.paused(False)
        self.assertEqual(self.resumed(), 0)

    def test_a_source_that_does_not_obey_is_heard(self):
        self.start(asked=True)
        self.realtime(6)
        self.assertEqual(self.sent, [{"hold": True}, {"cut": True}])
        self.assertEqual(self.forwarder.quiet_until, 0)

    def test_a_new_stream_of_the_same_app(self):
        for told in ("before", "after"):
            with self.subTest(told):
                self.sent.clear()
                self.start()
                self.app(2)
                self.realtime(3, 0)
                self.keep.session(96)
                self.app(2, 55)  # another app of the phone, that says nothing new
                self.clock.now += 5 * SECOND
                if told == "before":
                    self.app(1)
                self.realtime(0.2)
                self.app(1)
                self.assertAlmostEqual(self.resumed(), 8.3, delta=0.02)

    def test_what_is_not_the_same_sound_is_not_mixed(self):
        def other_app():
            self.keep.session(96)
            self.app(1, 8)

        def nothing_told():
            self.keep.session(96)
            self.realtime(1.2)

        def long():
            self.clock.now += 400 * SECOND
            self.realtime(0.1)

        title = "kMRMediaRemoteNowPlayingInfoTitle"
        place = "kMRMediaRemoteNowPlayingInfoElapsedTime"
        for name, what in {"other app": other_app, "nothing told": nothing_told, "long": long,
                           "title": lambda: self.keep.told({title: "B"}),
                           "place": lambda: [self.keep.told({place: p}) for p in (30, 31, 90)],
                           "buffered": lambda: self.keep.session(103),
                           "next": lambda: self.router.control("next"),
                           "switch": lambda: self.keep.switch(False)}.items():
            with self.subTest(name):
                self.sent.clear()
                self.keep.switch(True)
                self.start()
                self.app(2)
                self.realtime(1, 0)
                what()
                self.assertEqual(self.sent, [{"hold": True}, {"cut": True}])
                self.assertFalse(self.forwarder.held())
        self.assertFalse(self.file.exists())

    def test_a_buffered_pause(self):
        """The source goes back a little: what matters is where it says it is."""
        self.keep.session(103)
        rate, first = 48000, (1 << 32) - 48000  # the positions wrap
        for i in range(100):
            self.keep.event({"ev": "packet", "conn": 1, "type": 103, "lead": 1700.0, "rtp": (first + i * 1024) % (1 << 32), "rate": rate})
            self.clock.now += 1024 * SECOND // rate
        self.forwarder.sound_until = self.clock.now + SECOND
        heard = first + 100 * 1024 - round(1.7 * rate)
        self.keep.event({"ev": "pause", "conn": 1})
        self.pause()
        self.clock.now += 7 * SECOND
        self.keep.event({"ev": "anchor", "conn": 1, "rtp": (heard - rate // 2) % (1 << 32), "rate": rate, "ahead": -6.0})
        self.keep.event({"ev": "play", "conn": 1})
        self.assertAlmostEqual(self.resumed(), 7.494, delta=0.002)

    def test_off(self):
        self.keep.switch(False)
        self.keep.session(96)
        self.realtime(3)
        self.pause()
        self.assertEqual(self.sent, [{"cut": True}])
        self.assertGreater(self.forwarder.quiet_until, self.clock.now)

    def test_the_sender_drops_what_it_cannot_keep(self):
        receiver = relay.Receiver("/nowhere", 1000, print, print)
        self.assertFalse(receiver.hold())
        receiver.head, receiver.sound_until = self.clock.now + SECOND, self.clock.now + SECOND
        self.assertTrue(receiver.hold())
        self.clock.now += 5 * SECOND
        receiver.head += 5 * SECOND
        self.assertIsNotNone(receiver.cut())  # though nothing is heard now
        self.assertIsNone(receiver.cut())
        self.assertFalse(receiver.go_on())


if __name__ == "__main__":
    unittest.main()
