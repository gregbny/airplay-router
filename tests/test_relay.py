import io
import json
import threading
import os
import socket
import struct
import sys
import tempfile
import time
import unittest
import unittest.mock
import zlib
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import relay
import sender
import sound


def block(flags, play_time=0, audio=b""):
    head = relay.BLOCK.pack(b"SSBA", 1, 40, len(audio), 7, 0, flags, 0, 0, 0, play_time)
    return head[:16] + struct.pack("=I", zlib.crc32(head)) + head[20:] + audio


FRAMES = b"\1\2\3\4" * 352


class RelayTest(unittest.TestCase):
    def test_blocks_survive_any_split_and_a_cut_block(self):
        stream = block(1, 5, FRAMES) + block(1, 6, FRAMES)[:500] + block(2) + block(1, 7, b"SSBA" * 88)
        for size in (1, 39, 4096):
            parser, found = relay.BlockParser(), []
            for i in range(0, len(stream), size):
                found += parser.feed(stream[i : i + size])
            self.assertEqual(found[0], (1, 5, FRAMES))
            self.assertEqual(found[-1][:2], (1, 7))

    def test_chunks_have_the_time_of_their_first_frame(self):
        chunker, chunks = relay.Chunker(), []
        for i in range(30):
            chunks += chunker.add(1_000_000_000 + i * 352 * 1_000_000_000 // 44100, FRAMES)
        self.assertEqual([len(audio) // 4 for _, audio in chunks], [13 * 352] * 2)
        self.assertEqual(chunks[1][0], 1_000_000_000 + 13 * 352 * 1_000_000_000 // 44100)

    def test_a_jump_starts_a_new_chunk(self):
        chunker = relay.Chunker()
        self.assertEqual(chunker.add(1_000_000_000, FRAMES), [])
        self.assertEqual(chunker.add(3_000_000_000, FRAMES), [(1_000_000_000, FRAMES)])
        self.assertEqual(chunker.take(), (3_000_000_000, FRAMES))

    def test_volume(self):
        self.assertEqual([relay.percent(db) for db in (-144, -30, -15, 0)], [0, 0, 50, 100])

    def test_receiver_writes_timed_records_and_drops_late_ones(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            pipe, controls = folder + "/router.timed", []
            os.mkfifo(pipe)
            reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)
            self.addCleanup(os.close, reader)
            receiver = relay.Receiver(pipe, 1000, controls.append, lambda *_: None)
            due = time.monotonic_ns() + 1_300_000_000
            receiver.serve(io.BytesIO(
                relay.control_record(volume=40) + relay.audio_record(due - 1_200_000_000, FRAMES)
                + relay.audio_record(due, FRAMES) + relay.control_record(stop=True)))
            data = os.read(reader, 65536)
            self.assertEqual(relay.RECORD.unpack(data[:16]), (b"ARTR", len(FRAMES), due - 1_000_000_000))
            self.assertEqual((data[16:], receiver.late, receiver.written), (FRAMES, 1, 1))
            self.assertEqual(controls[0], {"volume": 40})
            self.assertLess(receiver.idle_at, time.monotonic() + receiver.STOP_SECONDS + 1)
            receiver.close()

    def test_a_paused_phone_that_connects_again_keeps_the_speakers(self):
        receiver = relay.Receiver("/nonexistent", 1000, lambda _: None, lambda *_: None)
        now, stop, connected = 1000, {"stop": True}, {"connected": True}

        def left(*events, audio=0):
            """Seconds the speakers are kept after (when, what)... The last sound was at `audio`."""
            receiver.audio_at, receiver.idle_at = now + audio, now + audio + receiver.PAUSE_SECONDS
            receiver.connected_at = receiver.stopped_at = -receiver.PAUSE_SECONDS
            for when, values in events:
                with unittest.mock.patch("time.monotonic", return_value=now + when):
                    receiver.come_and_go(values)
            return receiver.idle_at - now - events[-1][0]

        self.assertEqual(left((480, stop)), receiver.STOP_SECONDS)  # it has left
        self.assertEqual(left((480, stop), (481, connected)), receiver.PAUSE_SECONDS - 481)
        self.assertEqual(left((480, connected), (480.2, stop)), receiver.PAUSE_SECONDS - 480.2)
        self.assertEqual(left((480, stop), (500, connected)), 8 - 20)  # too late, they are free
        self.assertEqual(left((0, connected), (60, stop), audio=59), receiver.STOP_SECONDS)
        self.assertEqual(left((0, connected), (2, stop), audio=1), receiver.STOP_SECONDS)  # it played, then left

    def test_pauses_and_jumps_are_filled_with_silence(self):
        with tempfile.TemporaryDirectory() as folder:
            pipe, second = f"{folder}/router.timed", 1_000_000_000
            os.mkfifo(pipe)
            read = []
            reader = threading.Thread(target=lambda: read.append(Path(pipe).read_bytes()))
            reader.start()
            time.sleep(0.2)
            receiver = relay.Receiver(pipe, 1000, print, lambda *_: None)
            loud, start = b"\1\0\1\0" * 882, time.monotonic_ns() + 5 * second  # 20 ms
            receiver.audio(start, loud)
            receiver.audio(start + second // 20, loud)  # 30 ms are missing
            receiver.audio(start + second * 55 // 1000, loud)  # 15 ms too many
            receiver.close()
            reader.join(2)
            data, frames, following = read[0], 0, b""
            while data:
                _, length, play_time = relay.RECORD.unpack(data[: relay.RECORD.size])
                self.assertAlmostEqual(play_time + second - start, frames * second / relay.RATE, delta=50_000)
                following += data[relay.RECORD.size : relay.RECORD.size + length]
                data, frames = data[relay.RECORD.size + length :], len(following) // relay.FRAME
            self.assertAlmostEqual(following.count(b"\1"), 2 * (882 * 2 + 220), delta=4)
            self.assertAlmostEqual(frames, relay.RATE * 0.075, delta=3)

    def test_the_pace_is_constant_and_follows_the_source(self):
        receiver, written, second = relay.Receiver("/nowhere", 1000, print, lambda *_: None), [], 1_000_000_000

        def write(play_time, audio):
            written.append((play_time, len(audio) // relay.FRAME))
            receiver.head = play_time + written[-1][1] * second // relay.RATE

        receiver.write = write
        chunk, start = bytes(4410 * relay.FRAME), time.monotonic_ns() + 3600 * second
        for ppm in (200, -200):  # far more than real clocks
            for i in range(600):
                due = start + i * second // 10 * (1_000_000 + ppm) // 1_000_000
                receiver.audio(due, chunk)
            self.assertLess(abs(written[-1][0] - due), 1_000_000)
            start = due + second // 10
        for (play_time, frames), (following, _) in zip(written, written[1:]):
            self.assertAlmostEqual(following - play_time, frames * second / relay.RATE, delta=2)
        self.assertEqual({frames for _, frames in written}, {4409, 4410, 4411})

    def test_one_frame_more_or_less_where_the_sound_is_calm(self):
        audio = struct.pack("<12h", 0, 0, 900, 900, 910, 910, 911, 911, 2000, 2000, 5000, 5000)
        self.assertEqual(struct.unpack("<14h", relay.stretch(audio, True))[4:10], (910, 910, 911, 911, 911, 911))
        self.assertEqual(struct.unpack("<10h", relay.stretch(audio, False)), (0, 0, 900, 900, 910, 910, 2000, 2000, 5000, 5000))

    def test_a_cut_is_until_the_end_of_what_was_written(self):
        receiver = relay.Receiver("/nowhere", 1000, print, lambda *_: None)
        self.assertIsNone(receiver.cut())
        receiver.write = lambda play_time, audio: setattr(receiver, "head", play_time + 100_000_000)
        due = time.monotonic_ns() + 1_300_000_000
        receiver.audio(due, FRAMES)
        self.assertEqual(receiver.cut(), due + 100_000_000 - 1_000_000_000)
        self.assertIsNone(receiver.cut())  # nothing more to silence
        receiver.audio(due + 100_000_000, bytes(len(FRAMES)))
        self.assertIsNone(receiver.cut())  # only silence: the source has paused by itself

    def test_a_stuck_player_is_restarted_without_queueing_audio(self):
        with tempfile.TemporaryDirectory() as folder:
            pipe, stuck = f"{folder}/router.timed", threading.Event()
            os.mkfifo(pipe)
            reader = os.open(pipe, os.O_RDONLY | os.O_NONBLOCK)  # and never reads
            self.addCleanup(os.close, reader)
            receiver = relay.Receiver(pipe, 1000, print, lambda *_: None, stuck.set)
            due = time.monotonic_ns() + 60_000_000_000
            for _ in range(20):  # more than any pipe holds
                receiver.audio(due, bytes(17640))
                due += 100_000_000
            self.assertTrue(stuck.wait(1))
            began = time.monotonic()
            for _ in range(20):
                receiver.audio(due, bytes(17640))
            self.assertLess(time.monotonic() - began, 0.5)

    def test_a_pause_drops_what_was_sent_before_it(self):
        forwarder, sent = relay.Forwarder("nowhere", print), []
        forwarder.send = lambda record: sent.append(relay.RECORD.unpack(record[: relay.RECORD.size])[2])
        cuts = []
        forwarder.cut = lambda: cuts.append(1)
        chunk = b"\1" * (relay.CHUNK_FRAMES * relay.FRAME)
        reader, writer = os.pipe()
        self.addCleanup(os.close, writer)
        threading.Thread(target=forwarder.loop, args=(reader,), daemon=True).start()

        def play(seconds):
            before, due = forwarder.chunks, time.monotonic_ns() + int(seconds * 1e9)
            os.write(writer, block(relay.TIMED, due - relay.raw_to_monotonic(), chunk))
            while forwarder.chunks == before:
                time.sleep(0.01)
            time.sleep(0.01)
            return len(sent)

        self.assertEqual(play(1.3), 1)
        forwarder.paused(True)
        self.assertEqual((play(1.4), play(1.8)), (1, 1))
        self.assertEqual(play(2.2), 2)  # a wrong pause is short
        forwarder.paused(False)
        self.assertEqual(play(1.5), 3)
        forwarder.sound_until = time.monotonic_ns() - 1  # an iPhone tells its pause when it is heard
        forwarder.paused(True)
        self.assertEqual((forwarder.quiet_until, len(cuts)), (0, 1))
        forwarder.sound_until = time.monotonic_ns() + 10**9
        forwarder.source_until = time.monotonic_ns() + 1_800_000_000
        count = len(sent)
        forwarder.paused(True, asked=True)  # a button: the phone goes on for a moment, and tells its pause later
        for lead in (1.9, 2.1, 2.3, 2.5):
            self.assertEqual(play(lead), count, lead)
        forwarder.paused(True)
        self.assertEqual(play(2.7), count)
        self.assertEqual(play(3.2), count + 1)  # it was silent since: this is a new start
        self.assertEqual(play(3.3), count + 2)
        forwarder.router = type("Router", (), {"offer": lambda *_: True})()
        for router, expected in ((forwarder.router, 0), (None, 1)):  # with a router, only the end of the connection counts
            stops, forwarder.router = [], router
            forwarder.stop = lambda: stops.append(1)
            os.write(writer, block(relay.STOP, 0, b""))
            time.sleep(0.05)
            self.assertEqual(len(stops), expected)

    def test_garbage_is_refused(self):
        receiver = relay.Receiver("/nowhere", 1000, print, print)
        with self.assertRaises(ValueError):
            receiver.serve(io.BytesIO(b"GET / HTTP/1.1\r\n\r\n"))


class GoingOnTest(unittest.TestCase):
    def test_an_error_nobody_thought_of_costs_one_chunk(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as folder:
            logs, heard, done = [], [], threading.Event()
            forwarder = relay.Forwarder("127.0.0.1", lambda *line: logs.append(line))

            def forward(start, chunk):
                heard.append(start)
                if len(heard) == 1:
                    raise RuntimeError("never seen")
                done.set()

            forwarder.forward = forward
            forwarder.start(folder + "/pipe")
            with open(folder + "/pipe", "wb") as pipe:
                pipe.write(b"".join(block(1, 1_000_000_000 + i * 352 * 1_000_000_000 // 44100, FRAMES) for i in range(26)))
            self.assertTrue(done.wait(5))
            self.assertIn("never seen", logs[0][1])

    def test_a_new_name_reaches_a_sender_that_has_restarted(self):
        server = socket.create_server(("127.0.0.1", 0))
        self.addCleanup(server.close)
        server.settimeout(5)
        self.addCleanup(setattr, relay, "RELAY_PORT", relay.RELAY_PORT)
        relay.RELAY_PORT = server.getsockname()[1]
        forwarder = relay.Forwarder("127.0.0.1", lambda *line: None)
        self.addCleanup(forwarder.close)
        forwarder.name = "Maison"
        forwarder.set_percent(30)
        server.accept()[0].close()
        time.sleep(0.05)
        forwarder.rename("Chez nous")  # on the dead connection it would be lost without an error
        stream = server.accept()[0].makefile("rb")
        magic, length, _ = relay.RECORD.unpack(stream.read(relay.RECORD.size))
        self.assertEqual((magic, json.loads(stream.read(length))), (relay.CONTROL, {"name": "Chez nous"}))

    def test_the_sender_takes_the_next_connection(self):
        """After an error nobody thought of, and when the last one was never closed: its container has vanished."""
        receiver, served = relay.Receiver("/nowhere", 1000, None, lambda *line: None), []

        def serve(stream):
            served.append(stream.read(1))
            if served[-1] == b"1":
                raise RuntimeError
            stream.read(1)

        receiver.serve = serve
        with socket.create_server(("127.0.0.1", 0)) as server:
            threading.Thread(target=relay.Turns(receiver.accepted).accept, args=(server,), daemon=True).start()
            opened = []
            for name in (b"1", b"2", b"3"):
                opened.append(socket.create_connection(server.getsockname()))
                opened[-1].sendall(name)
                deadline = time.monotonic() + 3
                while served[-1:] != [name] and time.monotonic() < deadline:
                    time.sleep(0.01)
                self.assertEqual(served[-1:], [name])
            self.assertIsNotNone(receiver.connection)
            for one in opened:
                one.close()


class HeardTest(unittest.TestCase):
    def test_what_the_speakers_got(self):
        heard, now = relay.Heard(), time.monotonic_ns()
        second = lambda value: bytes([value]) * (relay.RATE * relay.FRAME // 10)
        for i in range(5):
            heard.add(now - 1_000_000_000 + i, second(1))
        for i in range(5):
            heard.add(now + 1_000_000_000 + i, second(2))
        heard.cut()  # it wasn't heard
        for i in range(50):
            heard.add(now + 2_000_000_000 + i, second(0))
        heard.add(now + 9_000_000_000, second(3))
        self.assertEqual(heard.sound(), second(1) * 5 + second(0) * 10 + second(3))
        for i in range(700):
            heard.add(now + 10_000_000_000 + i, second(4))
        self.assertEqual(heard.sound(), second(4) * 600)


class SenderTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name)
        sender.BUFFERED_DIR = self.path / "buffered"
        sender.SOUND_DIR = self.path / "sound"
        sender.CALIBRATION_DIR = self.path / "calibration"
        sender.FILM_FILE = self.path / "film"
        self.sender, self.puts = sender.Sender(self.path), []
        outputs = [{"id": i, "name": n, "type": t, "selected": True, "volume": 50, "offset_ms": 0}
                   for i, n, t in (("1", "Cuisine", "AirPlay 2"), ("2", "Salon", "AirPlay 2"),
                                   ("3", sender.app.NAME, "AirPlay 2"), ("4", "Computer", "ALSA"))]

        self.outputs = outputs

        def ask(path, method="GET", body=None):
            if method == "GET":
                return {"outputs": outputs}
            self.puts.append((path[-1], body))

        self.sender.ask = ask

    def test_a_player_that_stays_stuck_is_started_again(self):
        did = []
        self.sender.ask, self.sender.kill = lambda path, method: did.append(path), lambda: did.append("kill")
        for _ in range(5):
            self.sender.restart()
        self.assertEqual(did, ["/api/player/stop"] * 3 + ["kill", "/api/player/stop"])
        self.sender.stuck = [time.monotonic() - 30] * 3
        self.sender.restart()
        self.assertEqual(did[-1], "/api/player/stop")

    def test_never_offers_its_own_input(self):
        self.assertEqual([s["name"] for s in self.sender.speakers()], ["Cuisine", "Salon"])

    def test_the_chosen_speakers_stay_chosen(self):
        self.outputs.append({"id": "5", "name": "Neighbour", "type": "AirPlay 2", "selected": False, "volume": 50, "offset_ms": 0})
        cuisine, salon = self.outputs[:2]

        def look(times):
            self.puts.clear()
            for _ in range(times):
                self.sender.keep_chosen()
            return self.puts

        self.assertEqual(look(3), [])  # learned from OwnTone the first time
        self.assertEqual([s["chosen"] for s in self.sender.speakers()], [True, True, False])
        cuisine["selected"] = False  # refused, says OwnTone
        self.assertEqual(look(1), [])  # it may only be connecting again
        self.assertEqual(look(5), [("1", {"selected": True})])  # once
        self.sender.control({"connected": True})
        self.assertEqual(look(5), [("1", {"selected": True})])  # and with each source
        cuisine["selected"] = True
        look(1)

        # After a restart, and OwnTone's database lost. A speaker is found later than the others.
        self.sender = again = sender.Sender(self.path)
        again.ask = lambda path, method="GET", body=None: {"outputs": self.outputs} if method == "GET" else self.puts.append((path[-1], body))
        cuisine["selected"] = salon["selected"] = False
        self.outputs.remove(salon)
        self.assertEqual(look(4), [("1", {"selected": True})])
        cuisine["selected"] = True
        self.outputs.append(salon)
        self.assertEqual(look(4), [("2", {"selected": True})])
        salon["selected"] = True

        # The user's word, not what OwnTone does by itself
        again.post("/api/speaker", {"id": "2", "selected": False})
        self.outputs[-2]["selected"] = True  # the neighbour's: not ours to choose
        salon["selected"] = False
        self.assertEqual(look(4), [])
        self.assertEqual({s["name"] for s in again.speakers() if s["chosen"]}, {"Cuisine"})
        self.assertEqual(json.loads((self.path / "sender.json").read_text())["chosen"], ["1"])

    def test_unticked_while_learning(self):
        self.sender.speakers()
        self.sender.post("/api/speaker", {"id": "1", "selected": False})
        self.sender.speakers()  # OwnTone still says it is selected
        self.sender.control({"connected": True})
        self.assertEqual({s["name"] for s in self.sender.speakers() if s["chosen"]}, {"Salon"})

    def test_a_profile_chooses_the_speakers_and_is_the_current_one(self):
        self.outputs[0]["selected"] = False
        self.sender.post("/api/profile", {"action": "save", "name": "Film"})
        self.assertEqual(self.sender.state()["profile"], "Film")
        self.sender.post("/api/speaker", {"id": "1", "selected": True})
        self.assertIsNone(self.sender.state()["profile"])
        self.sender.post("/api/profile", {"action": "apply", "name": "Film"})
        self.assertEqual((self.sender.state()["profile"], self.sender.chosen), ("Film", {"2"}))

    def test_the_virtual_speaker_is_hidden_under_its_new_name(self):
        self.outputs[2]["name"] = "La Maison"
        self.assertEqual(len(self.sender.speakers()), 3)
        self.sender.control({"name": "La Maison"})
        self.assertEqual([s["name"] for s in self.sender.speakers()], ["Cuisine", "Salon"])

    def test_a_fixed_speaker_gets_only_the_first_volume(self):
        self.sender.change({"id": "2", "follow": False})
        for values in ({"session": True}, {"volume": 20}, {"volume": 30}):
            self.sender.control(values)
            self.sender.receiver.head = 1  # it plays
        self.assertEqual(self.puts, [("1", {"volume": 20}), ("2", {"volume": 20}), ("1", {"volume": 30})])
        saved = json.loads((self.path / "sender.json").read_text())
        self.assertEqual((saved["fixed"], saved["buffered"], saved["channels"]), (["2"], [], {}))

    def test_a_volume_set_on_the_speakers(self):
        self.sender.control({"session": True})
        self.sender.control({"volume": 50})
        self.puts.clear()
        self.sender.control({"adopted": 36})  # they have it already
        self.assertEqual((self.puts, self.sender.volume), ([], 36))
        self.sender.add_log("owntone", "player: The AirPlay 2 device 'Cuisine' failed")  # it connects again with what OwnTone has
        deadline = time.monotonic() + 2
        while not self.puts and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertEqual(self.puts, [("1", {"volume": 36})])
        self.puts.clear()
        for output in self.outputs:
            output["volume"] = 50  # what OwnTone believes
        self.sender.control({"volume": 50})
        self.assertEqual(self.puts, [("1", {"volume": 50}), ("2", {"volume": 50})])

    def test_the_volume_set_on_released_speakers_is_the_one_they_connect_with(self):
        self.sender.control({"session": True})
        self.sender.control({"volume": 84})
        for output in self.outputs:
            output["volume"] = 84
        self.sender.receiver.head = 1
        self.sender.control({"adopted": 6})
        self.sender.receiver.head = None  # a long pause
        self.puts.clear()
        self.sender.control({"volume": 6})  # the next start
        self.assertEqual(self.puts, [("1", {"volume": 6}), ("2", {"volume": 6})])

    def test_speakers_get_ready_as_soon_as_a_sender_connects(self):
        begun = []
        self.sender.receiver.begin = lambda: begun.append(len(self.puts))
        self.sender.control({"connected": True})  # no volume known yet: they could be too loud
        self.assertEqual((begun, self.puts), ([], []))
        self.sender.control({"session": True})
        self.sender.control({"volume": 20})
        self.sender.control({"connected": True})
        self.assertEqual(begun, [2, 4])  # after the volume of both speakers

    def test_a_speaker_that_dropped_out_is_back_with_the_source(self):
        failed = "[2026-12-24 13:00:00] [ WARN] [     player (28)]   player: The AirPlay 2 device 'Salon' failed"
        self.sender.receiver.begin = lambda: None
        self.sender.receiver.head = 1
        self.sender.control({"session": True})
        self.assertEqual(self.puts, [])
        self.sender.add_log("owntone", failed)
        self.assertEqual(self.puts, [])  # not by itself: something else may play on it
        self.sender.control({"session": True})
        self.assertEqual(self.puts, [("2", {"selected": True})])
        self.sender.control({"session": True})  # once
        self.sender.add_log("owntone", failed)
        self.outputs[1]["selected"] = False  # not chosen any more
        self.sender.control({"session": True})
        self.assertEqual(self.puts[1:], [])

    def test_a_speaker_that_refuses_to_connect_is_tried_again(self):
        """A HomePod did, once, two minutes after our container had restarted."""
        waits = []

        class Timer:
            def __init__(self, seconds, call):
                waits.append((seconds, call))

            def start(self):
                pass

        patch = unittest.mock.patch.object(sender.threading, "Timer", Timer)
        patch.start()
        self.addCleanup(patch.stop)
        refusal = "player: The AirPlay 2 device 'Salon' requires a valid PIN or password"
        self.outputs[1]["selected"] = False  # OwnTone does it
        self.sender.add_log("owntone", refusal)
        self.assertEqual((waits[0][0], self.puts), (3, []))
        waits[0][1]()
        self.assertEqual(self.puts, [("2", {"selected": True})])
        self.sender.add_log("owntone", "player: The AirPlay 2 device 'Salon' failed to activate")
        self.assertEqual(waits[1][0], 10)
        self.sender.add_log("owntone", "airplay: Clock of 'Salon' ready 30 ms after connecting")
        waits[1][1]()  # it is connected
        self.assertEqual(len(self.puts), 1)
        self.sender.add_log("owntone", refusal)
        self.sender.change({"id": "2", "selected": False})
        waits[2][1]()  # the user doesn't want it any more
        self.assertEqual(self.puts[1:], [("2", {"selected": False})])
        for _ in range(9):
            self.sender.add_log("owntone", refusal)
        self.assertEqual([w[0] for w in waits[3:7]], [3, 10, 30, 60])

    def test_a_buffered_speaker_reconnects_and_may_refuse(self):
        self.sender.change({"id": "2", "buffered": True})
        self.assertEqual(self.puts, [("2", {"selected": False}), ("2", {"selected": True})])
        self.assertEqual([(s["buffered"], s["refused"]) for s in self.sender.speakers()], [(False, False), (True, False)])
        (sender.BUFFERED_DIR / "2").unlink()  # OwnTone does it
        self.assertTrue(self.sender.speakers()[1]["refused"])
        self.assertEqual(sender.Sender(self.path).buffered, {"2"})  # tried again after a restart
        self.assertTrue((sender.BUFFERED_DIR / "2").exists())
        self.sender.change({"id": "2", "buffered": False})
        self.assertFalse((sender.BUFFERED_DIR / "2").exists())

    def test_a_small_change_of_the_offset_needs_no_new_connection(self):
        again = [("2", {"selected": False}), ("2", {"selected": True})]
        delay = lambda: int((sender.SOUND_DIR / "2").read_text().split()[0])
        self.sender.change({"id": "2", "offset_ms": 0})  # the same: nothing to interrupt
        self.assertEqual(self.puts, [])
        for offset, samples, puts in ((-120, -5292, again), (-120.55, -5316, []), (-96, -4234, []), (-90, -3969, again),
                                      (-70, -3087, [])):
            self.puts.clear()
            self.sender.change({"id": "2", "offset_ms": offset})
            self.assertEqual((delay(), self.puts), (samples, puts), offset)
        self.assertEqual(sender.Sender(self.path).offsets, {"2": -70})
        self.sender.change({"id": "2", "offset_ms": 0})
        self.assertFalse((sender.SOUND_DIR / "2").exists())
        self.assertRaises(ValueError, self.sender.change, {"id": "2", "offset_ms": 5000})

    def test_offsets_that_owntone_had_become_ours(self):
        self.outputs[1]["offset_ms"] = 4
        put = self.sender.ask
        def ask(path, method="GET", body=None):
            if body and "offset_ms" in body:
                self.outputs[1].update(body)
            return put(path, method, body)
        self.sender.ask = ask
        for _ in range(2):
            self.assertEqual([s["offset_ms"] for s in self.sender.speakers()], [0, 4])
        self.assertEqual((self.puts, (sender.SOUND_DIR / "2").read_text()), ([("2", {"offset_ms": 0})], "176 0 1 0 0 1\n"))

    def test_a_speaker_may_get_one_channel(self):
        self.sender.change({"id": "1", "channel": "both"})  # as before
        self.assertEqual(self.puts, [])
        self.sender.change({"id": "1", "channel": "left"})
        self.assertEqual(self.puts, [("1", {"selected": False}), ("1", {"selected": True})])
        self.assertEqual([s["channel"] for s in self.sender.speakers()], ["left", "both"])
        self.assertEqual((sender.SOUND_DIR / "1").read_text(), "0 0 1 0 1 0\n")
        (sender.SOUND_DIR / "1").unlink()  # a new container
        self.assertEqual(sender.Sender(self.path).channels, {"1": "left"})
        self.assertEqual((sender.SOUND_DIR / "1").read_text(), "0 0 1 0 1 0\n")
        self.puts.clear()
        self.sender.change({"id": "1", "channel": "swapped"})  # it has its own stream: nothing to interrupt
        self.assertEqual((self.puts, (sender.SOUND_DIR / "1").read_text()), ([], "0 0 0 1 1 0\n"))
        self.sender.change({"id": "1", "channel": "both"})
        self.assertFalse((sender.SOUND_DIR / "1").exists())
        self.sender.change({"id": "1", "channel": "../x"})
        self.assertEqual(self.sender.channels, {})

    def test_a_speaker_may_have_a_part_in_films(self):
        again, front = [("1", {"selected": False}), ("1", {"selected": True})], {"voices": 0, "front": 0, "surround": None, "bass": None, "swapped": False}
        self.sender.change({"id": "1", "film": "front"})
        self.assertEqual((self.puts, (sender.SOUND_DIR / "1").read_text()), (again, "0 1 1 0 0 1\n"))
        self.puts.clear()
        own = {**front, "bass": 3.0, "swapped": True}
        self.sender.change({"id": "1", "film": own})  # at once, and what goes there changes
        self.assertEqual((self.puts, (sender.SOUND_DIR / "1").read_text(), self.sender.mixes[0]), ([], "0 1 1 0 0 1\n", {**own, "late": []}))
        self.assertEqual(([s["film"] for s in self.sender.speakers()], sender.Sender(self.path).films), ([own, "stereo"], {"1": own}))
        for wrong in ("../x", {}, {**front, "bass": 20}, {**front, "bass": "3"}, None):
            self.assertRaises((ValueError, KeyError, TypeError), self.sender.change, {"id": "1", "film": wrong, "level": 0})
        self.sender.change({"id": "1", "film": "stereo"})
        self.assertFalse((sender.SOUND_DIR / "1").exists())
        self.assertEqual(self.sender.mixes, [None] * 4)

    def test_the_parts_of_a_film_are_told_to_the_receiver(self):
        told = []
        self.sender.receiver.connection, self.sender.receiver.answer = object(), lambda record: told.append(json.loads(record[relay.RECORD.size:])["mixes"])
        self.sender.films = {str(i): sound.film("front") for i in range(1, 6)}
        self.sender.films["6"], self.sender.chosen = sound.film("back"), {"5", "6"}
        self.sender.write_sound()
        self.assertEqual(sorted(self.sender.slots), ["1", "2", "5", "6"])  # the chosen ones first
        places = {i: told[-1][slot - 1] for i, slot in self.sender.slots.items()}
        self.assertEqual((places["1"], places["5"]["late"], places["6"]["late"]), (None, [], ["voices", "front"]))
        slot = self.sender.slots["6"]
        self.sender.choose("5", False)  # nobody else plays the front any more: no reason to be late
        self.assertEqual((self.sender.slots["6"], told[-1][slot - 1]["late"]), (slot, []))
        count = len(told)
        self.sender.write_sound()
        self.assertEqual(len(told), count)  # nothing new
        self.sender.receiver.on_receiver()  # a receiver that has just come
        self.assertEqual(told[-1], told[-2])

    def test_older_settings_of_films(self):
        (self.path / "sender.json").write_text(json.dumps({"fixed": [], "films": {"1": "back_swapped", "2": "stereo"}, "profiles": {
            "Film": {"sound": False, "eq": [0] * 5, "speakers": {"1": {"film": "front"}, "2": {"film": "stereo"}, "3": {}}}}}))
        again = sender.Sender(self.path)
        self.assertEqual(again.films, {"1": {"voices": -10, "front": -10, "surround": 0, "bass": 0, "swapped": True}})
        self.assertEqual([s.get("film") for s in again.profiles["Film"]["speakers"].values()], [sound.film("front"), "stereo", None])

    def test_levels_and_equalizer_wait_for_the_switch(self):
        files = lambda: sorted(p.name for p in sender.SOUND_DIR.iterdir())
        self.sender.change({"id": "1", "level": -6})
        self.assertEqual((files(), self.puts), ([], []))
        self.sender.post("/api/sound", {"on": True})
        self.assertEqual(files(), ["1", "2"])
        self.assertEqual([p[0] for p in self.puts], ["1", "1", "2", "2"])  # both connect again, only now
        self.assertEqual((sender.SOUND_DIR / "2").read_text(), "0 0 1 0 0 1\n")
        self.assertAlmostEqual(float((sender.SOUND_DIR / "1").read_text().split()[2]), 0.501, 3)
        self.puts.clear()
        self.sender.post("/api/sound", {"eq": [6, 0, 0, 0, 0]})
        rows = [(sender.SOUND_DIR / i).read_text().splitlines() for i in "12"]
        self.assertEqual(([len(r) for r in rows], self.puts), ([2, 2], []))
        left = [float(r[0].split()[2]) for r in rows]
        self.assertAlmostEqual(left[0] / left[1], 0.501, 3)  # what avoids clipping keeps the balance
        self.assertLess(left[1], 0.52)
        for bad in ({"eq": [99, 0, 0, 0, 0]}, {"eq": [1]}):
            self.assertRaises(ValueError, self.sender.post, "/api/sound", bad)
        self.assertRaises(ValueError, self.sender.change, {"id": "1", "level": 3})
        again = sender.Sender(self.path)
        self.assertEqual((again.sound, again.eq[0], again.levels), (True, 6, {"1": -6}))
        self.sender.post("/api/sound", {"on": False})
        self.assertEqual((files(), self.puts), ([], []))

    def test_a_profile_changes_only_what_differs(self):
        self.sender.post("/api/profile", {"action": "save", "name": " Salon "})
        self.sender.change({"id": "1", "channel": "mono", "level": -3})
        self.puts.clear()
        self.sender.post("/api/profile", {"action": "apply", "name": "Salon"})
        self.assertEqual((self.puts, self.sender.channels, self.sender.levels), ([], {}, {}))
        self.assertEqual(sender.Sender(self.path).profiles.keys(), {"Salon"})
        for speaker in self.sender.profiles["Salon"]["speakers"].values():
            speaker["selected"] = False
        self.sender.post("/api/profile", {"action": "apply", "name": "Salon"})
        self.assertEqual(self.puts, [], "a profile without any speaker must not untick them all")
        self.sender.post("/api/profile", {"action": "delete", "name": "Salon"})
        self.assertRaises(ValueError, self.sender.post, "/api/profile", {"action": "apply", "name": "Salon"})

    def test_titles_as_shairport_sync_writes_them(self):
        text = sender.metadata({"title": "Où", "artist": None, "album": "B", "duration_ms": 2000, "position_ms": 1000,
                                "artwork": "/9g="}).decode()
        self.assertIn("<code>6d696e6d</code><length>3</length>", text)
        self.assertEqual(text.count("<item>"), 5)
        self.assertIn(sender.base64.b64encode(b"44100/88200/132300").decode(), text)

    def test_the_sound_is_cut_only_if_there_is_some(self):
        asked = []
        self.sender.ask = lambda path, *_: asked.append(path)
        self.sender.receiver.cut = lambda: 5
        self.sender.control({"cut": True})
        self.sender.receiver.cut = lambda: None
        self.sender.control({"cut": True})
        self.assertEqual(asked, ["/api/player/cut?until_ns=5"])

    def test_calibration(self):
        def begin():
            self.sender.receiver.head = 1
        folder, self.sender.receiver.begin = sender.CALIBRATION_DIR, begin
        self.sender.volume = 45
        self.assertFalse(self.sender.post("/api/calibration", {"volume": 100}))
        self.assertTrue(self.sender.post("/api/calibration", {"volume": 30}))
        self.assertEqual(self.puts, [("1", {"volume": 30}), ("2", {"volume": 30})])
        state = self.sender.state()["calibration"]
        self.assertAlmostEqual(state["at_ns"] - time.monotonic_ns(), sender.CALIBRATION_LEAD * 1e9, delta=2e9)
        for speaker, one in zip(state["speakers"], state["plan"]["sweeps"]):
            data = (folder / speaker).read_bytes()
            self.assertEqual(struct.unpack("=q", data[:8])[0], state["at_ns"])
            samples = struct.unpack(f"={(len(data) - 8) // 2}h", data[8:])[::2]
            self.assertAlmostEqual(len(samples) / relay.RATE, state["seconds"], places=3)
            self.assertLessEqual(max(samples), 32767 * 0.2)
            loud = [i / relay.RATE for i, sample in enumerate(samples) if abs(sample) > 3000]
            starts = [b for a, b in zip([-1, *loud], loud) if b - a > 0.2]
            for start, due in zip(starts, one["times"]):
                self.assertAlmostEqual(start, due, delta=0.01)
            self.assertEqual(len(starts), 5)
        self.sender.end_calibration(at=1)  # an older one
        self.assertEqual(len(list(folder.iterdir())), 2)
        self.puts.clear()
        self.sender.change({"id": "2", "follow": False})
        self.sender.calibrate(40)  # louder, while the speakers are still connected: all of them
        self.assertEqual(self.puts[-2:], [("1", {"volume": 40}), ("2", {"volume": 40})])
        self.puts.clear()
        self.sender.control({"connected": True})  # music comes
        self.assertEqual((list(folder.iterdir()), self.sender.calibration), ([], None))
        self.assertEqual(self.puts, [("1", {"volume": 45})])
        self.sender.calibrate(30)  # it is paused: the volume of the second one belongs to something else
        self.assertEqual(self.puts[1:], [("1", {"volume": 30})])
        self.puts.clear()
        self.sender.post("/api/calibration", {"volume": 30, "before": "reconnect"})
        self.assertEqual([p for p in self.puts if "selected" in p[1]], [(i, {"selected": on}) for i in "12" for on in (False, True)])
        self.assertEqual([p for p in self.puts if "volume" in p[1]][-2:], [("1", {"volume": 30}), ("2", {"volume": 30})])
        cuts = []
        ask, self.sender.ask = self.sender.ask, lambda path, *rest: cuts.append(path) if "cut" in path else ask(path, *rest)
        self.puts.clear()
        self.sender.post("/api/calibration", {"volume": 30, "before": "pause", "more": True})
        self.assertTrue(cuts[0].startswith("/api/player/cut?until_ns="))
        self.assertFalse([p for p in self.puts if p[1] != {"volume": 30}])  # it stays between two measures
        self.sender.post("/api/calibration", {"volume": 30, "tone": "timbre"})  # slow sweeps too, to compare how they sound
        state = self.sender.state()["calibration"]
        size = {len((folder / i).read_bytes()) for i in state["speakers"]}
        self.assertEqual(size, {8 + round(state["seconds"] * relay.RATE) * relay.FRAME})
        self.assertEqual([len(state["plan"]["tone"][k]) for k in ("times", "shapes", "bands")], [2, 5, 5])
        self.assertNotIn("tone", sender.calibration.plan(2))
        self.sender.post("/api/calibration", {"volume": 30, "tone": "bass", "only": "2"})  # one speaker, for its subwoofer
        state = self.sender.state()["calibration"]
        self.assertEqual((state["speakers"], [p.name for p in folder.iterdir()], len(state["plan"]["sweeps"])), (["2"], ["2"], 1))
        self.assertLess(state["seconds"], 26)
        with self.assertRaisesRegex(ValueError, "choose this"):
            self.sender.post("/api/calibration", {"volume": 30, "tone": "bass", "only": "9"})
        self.assertTrue(self.sender.post("/api/calibration", {"measured": "Salon 3\n ms"}))
        self.assertIn("calibration: Salon 3 ms", self.sender.log[-1])

    def test_no_calibration_over_music_or_of_one_speaker(self):
        self.sender.receiver.sound_until = time.monotonic_ns() + 1_000_000_000
        with self.assertRaisesRegex(ValueError, "music"):
            self.sender.calibrate(30)
        self.sender.speakers = lambda: [{"id": "1", "selected": True}, {"id": "2", "selected": False}]
        with self.assertRaisesRegex(ValueError, "2 to 4"):
            self.sender.calibrate(30)
        self.assertEqual(self.puts, [])

    def test_unknown_speaker(self):
        with self.assertRaises(ValueError):
            self.sender.change({"id": "3", "selected": True})


if __name__ == "__main__":
    unittest.main()
