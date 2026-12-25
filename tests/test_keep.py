import json
import math
import struct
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

    def test_the_sender_leaves_during_the_pause(self):
        """Or the next one would play on speakers that are still stopped."""
        self.start()
        self.forwarder.stop()
        self.assertEqual(self.sent, [{"hold": True}, {"cut": True}, {"stop": True}])
        self.assertFalse(self.forwarder.held())

    def joined(self, fade, back=8000, pause=5):
        """The end of the sound is known to a packet: up to 16 ms may be missing there.
        A source at a constant loudness of 8000 that ends with `fade` [after each 50 ms], then plays again.
        Returns the loudness that the speakers play by 10 ms, and how long the pause was made."""
        self.sent.clear()
        records = []

        def send(record):
            magic, _, at = relay.RECORD.unpack(record[:relay.RECORD.size])
            body = record[relay.RECORD.size:]
            if magic == relay.AUDIO:
                records.append((at, body))
            else:
                self.sent.append(json.loads(body))

        self.router.active = inputs.AIRPLAY
        self.forwarder.send = send
        self.keep.session(96)
        step, chunk = relay.RATE // 20, relay.CHUNK_FRAMES
        sound = [8000] * step * 40
        for level in fade:
            sound += [round(sound[-1] + (level - sound[-1]) * i / step) for i in range(step)]
        source = {0: sound, len(sound) + pause * relay.RATE: [back] * step * 40}  # by position
        begin = self.clock.now + 2 * SECOND
        packets = {(first + i) // 352: loud for first, part in source.items() for i, loud in enumerate(part) if loud}
        last = max(source) + step * 40
        position = 0
        while position < last:
            due = begin + position * SECOND // relay.RATE
            self.clock.now = due - 2 * SECOND
            self.keep.event({"ev": "packet", "conn": 1, "type": 96, "lead": 2000.0, "peak": packets.get(position // 352, 0)})
            if position // 352 == (len(sound) + relay.RATE // 5) // 352:
                self.pause()
            out = position - 7 * relay.RATE // 10  # the sound itself goes on 0.7 s after it came
            if out >= 0 and out // chunk != (out - 352) // chunk:
                at = out // chunk * chunk
                samples = [0] * chunk
                for first, part in source.items():
                    for i in range(max(at, first), min(at + chunk, first + len(part))):
                        samples[i - at] = part[i - first]
                self.forwarder.forward(begin + at * SECOND // relay.RATE, b"".join(struct.pack("<hh", v, v) for v in samples))
            position += 352
        self.assertEqual([next(iter(s)) for s in self.sent], ["hold", "resume"], self.log)
        shift = self.sent[1]["resume"]
        # as OwnTone does: what has a sound until the pause, then `shift` later what comes from there
        kept = [(at, body) for at, body in records if at < begin + len(sound) * SECOND // relay.RATE and body.strip(b"\0")]
        end = max(at + keep.ns(body.rstrip(b"\0")) for at, body in kept)
        heard = {}
        for late, wanted in ((shift, lambda m: m < end), (0, lambda m: m >= end + shift)):
            for at, body in records:
                for i, (left, _) in enumerate(struct.iter_unpack("<hh", body)):
                    moment = at + i * SECOND // relay.RATE
                    if wanted(moment):
                        slot = (moment + late) // 10 ** 7
                        heard[slot] = min(heard.get(slot, 99999), abs(left))
        slots = sorted(heard)
        self.assertEqual(slots, list(range(slots[0], slots[-1] + 1)))
        return [heard[s] for s in slots[5:-20]], shift / SECOND

    def test_a_fade_is_not_heard(self):
        heard, shift = self.joined([4000, 2700, 1000, 280, 190, 45])
        self.assertLessEqual(sum(loud < 5000 for loud in heard), 3, heard[190:230])
        self.assertLessEqual(sum(loud < 6500 for loud in heard), 6, heard[190:230])
        self.assertAlmostEqual(shift, 5.02, delta=0.02)
        self.assertIn("loudness by 50 ms", self.log[-1])
        sound = self.keep.sounds()
        self.assertEqual(len(sound), 44 + 2 * relay.RATE * relay.FRAME)
        self.assertEqual(keep.levels(sound[44:], keep.Keep.WINDOW)[14:21], [8000, 4002, 2701, 1001, 280, 190, 8000])

    def test_a_fade_is_undone_and_the_music_left_alone(self):
        """A quiet moment right after the pause stays quiet, wherever the fade falls in the chunks."""
        def pack(values):
            return b"".join(struct.pack("<hh", round(v), round(v)) for v in values)

        def loud(sound):
            return [keep.loudness(sound[i : i + 1764]) for i in range(0, len(sound) - 1763, 1764)]

        def faded(values, lost):
            return pack(v * 10 ** (-lost(i * 1000 / relay.RATE) / 20) for i, v in enumerate(values))

        # as in a real one: quiet, then a beat 220 ms later
        music = [(700 if i < 9700 else 9000) * math.sin(i / 9) for i in range(relay.RATE // 2)]
        wanted = loud(pack(music))
        for silence in (0, 1323, 4000):
            sound = bytes(4 * silence) + faded(music, keep.lost_in)
            self.keep.rising, got = (70, 0), b""
            for i in range(0, len(sound), relay.CHUNK_FRAMES * 4):
                chunk = sound[i : i + relay.CHUNK_FRAMES * 4]
                got += self.keep.rise(chunk) if self.keep.rising and chunk.strip(b"\0") else chunk
            self.assertIsNone(self.keep.rising)
            for i, (a, b) in enumerate(zip(loud(got[4 * silence :])[1:], wanted[1:])):
                self.assertAlmostEqual(a, b, delta=0.5, msg=(silence, i))
        before = [(9000 if i < 6000 else 1500) * math.sin(i / 9) for i in range(relay.RATE * 3 // 10)]
        end = len(before) * 1000 / relay.RATE
        got = keep.unfade(faded(before, lambda ms: keep.lost_out(end - ms)), 72, lambda at: keep.lost_out(end - at * 1000 / relay.RATE))
        for i, (a, b) in enumerate(list(zip(loud(got), loud(pack(before))))[:24]):
            self.assertAlmostEqual(a, b, delta=1, msg=i)

    def test_a_sound_that_stops_at_once_is_only_joined(self):
        heard, shift = self.joined([])
        self.assertLessEqual(sum(loud < 7000 for loud in heard), 2)
        self.assertAlmostEqual(shift, 5, delta=0.02)

    def test_a_note_that_ends_is_not_made_louder(self):
        heard, shift = self.joined([4000, 1500, 700])
        self.assertEqual(max(heard), 8000)
        self.assertLessEqual(min(heard[190:225]), 1500, heard[190:225])
        self.assertAlmostEqual(shift, 5, delta=0.02)

    def test_a_fade_that_is_not_the_end_goes_on(self):
        self.start()
        sent = []
        self.forwarder.send = sent.append
        now = self.clock.now + SECOND
        loud = [9000, 9000, 9000, 2000, 300, 100]
        chunks = [struct.pack("<hh", v, v) * 4410 for v in loud] + [bytes(17640)] + [struct.pack("<hh", 9000, 9000) * 4410] * 5
        for i, chunk in enumerate(chunks):
            self.keep.forward(now + i * SECOND // 10, chunk)
        got = [relay.RECORD.unpack(r[:relay.RECORD.size])[2] for r in sent if r[relay.RECORD.size:].strip(b"\0")]
        self.assertEqual(got, sorted(got))
        self.assertGreaterEqual(sum(len(r) - relay.RECORD.size for r in sent if r[relay.RECORD.size:].strip(b"\0")), 17640 * 8)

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
