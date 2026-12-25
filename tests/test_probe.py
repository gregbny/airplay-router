import http.client
import json
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import app


class ProbeTest(unittest.TestCase):
    def setUp(self):
        # a short path: Unix socket paths are limited to about 100 characters
        self.folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(self.folder.cleanup)
        self.path = Path(self.folder.name)
        self.probe = app.Probe(self.path, self.path)
        self.now = 0.0
        self.probe.clock = self.tick

    def tick(self):  # one packet every 8 ms
        self.now += 0.008
        return self.now

    def stream(self, leads, connection=1, kind=96):
        self.probe.event({"ev": "session", "conn": connection, "type": kind, "announced": 0})
        for lead in leads:
            self.probe.event({"ev": "packet", "conn": connection, "type": kind, "lead": lead})
        return (self.probe.state()["sessions"] or [None])[-1]

    def test_verdicts(self):
        self.assertEqual(self.stream([1900.0] * 1000)["verdict"], "good")
        self.assertEqual(self.stream([400.0] * 1000)["verdict"], "tight")
        self.assertEqual(self.stream([120.0] * 1000)["verdict"], "bad")
        self.assertEqual(self.stream([1900.0] * 10)["verdict"], "wait")

    def test_start_is_measured_apart(self):
        session = self.stream([-344.0, 100.0, 300.0] + [5000.0] * 300, kind=103)
        self.assertEqual((session["starts"], session["ready"]), ([-344], [24]))
        self.assertEqual((session["usable"], session["minimum"]), (5000, 5000))
        self.assertEqual(session["verdict"], "good")

    def test_start_that_never_gets_ready(self):
        self.assertEqual(self.stream([120.0] * 1000)["ready"], [None])

    def test_each_play_is_a_start(self):
        self.stream([600.0, 700.0])
        self.probe.event({"ev": "play", "conn": 1})
        self.probe.event({"ev": "packet", "conn": 1, "type": 96, "lead": 800.0})
        self.assertEqual(self.probe.state()["sessions"][-1]["starts"], [600, 800])

    def test_audio_dated_too_far_ahead_is_shown(self):
        self.stream([])
        self.assertEqual(self.probe.state()["sessions"], [])
        self.probe.event({"ev": "play", "conn": 1})
        self.probe.event({"ev": "early", "conn": 1, "lead": 19365.9, "rtp": 7})
        session = self.probe.state()["sessions"][-1]
        self.assertEqual((session["verdict"], session["early"]), ("stuck", [19366]))
        self.stream([600.0])  # still listed once the next stream has begun
        self.assertEqual(len(self.probe.state()["sessions"]), 2)
        self.assertIn("early=[19366]", self.probe.report())

    def test_holes_jumps_and_cuts(self):
        self.stream([])
        self.probe.event({"ev": "play", "conn": 1})
        packet = {"ev": "packet", "conn": 1, "type": 103, "rtp": 9}
        for lead in [5000.0] * 3:
            self.probe.event(packet | {"lead": lead})
        self.now += 11
        self.probe.event(packet | {"lead": -5800.0})
        self.probe.event(packet | {"lead": 4000.0})
        self.probe.event({"ev": "end", "conn": 1})
        session = self.probe.state()["sessions"][-1]
        self.assertEqual((session["gaps"], session["cut"]), ([11.0], True))
        log = "\n".join(self.probe.log)
        self.assertIn("lead 5000 -> -5800 ms after 11.01 s", log)
        self.assertIn("lead -5800 -> 4000 ms after 0.01 s", log)

    def test_stream_without_the_order_to_play(self):
        session = self.stream([], kind=103)
        self.assertEqual(session["verdict"], "noplay")
        self.probe.event({"ev": "play", "conn": 1})
        self.assertEqual(self.probe.state()["sessions"][-1]["verdict"], "wait")

    def test_lead_after_a_pause_is_not_early(self):
        self.stream([], kind=103)
        self.probe.event({"ev": "early", "conn": 1, "lead": 5706.2})
        self.assertEqual(self.probe.state()["sessions"][-1]["early"], [])

    def test_wire(self):
        import struct
        wire = app.Wire(7000)

        def frame(ours, flags, seq, ack, size, port=7000):
            ends = (port, 50000) if ours else (50000, port)
            tcp = struct.pack("!HHLLBBHHH", *ends, seq, ack, 5 << 4, flags, 99, 0, 0) + b"secret"[:size]
            hosts = [bytes([10, 0, 0, 2]), bytes([10, 0, 0, 1])]
            ip = struct.pack("!BBHHHBBH", 0x45, 0, 40 + size, 0, 0, 64, 6, 0) + b"".join(hosts if ours else hosts[::-1])
            wire.frame(bytes(12) + b"\x08\x00" + ip + tcp, 0.5)

        first = 2**32 - 3  # the numbers wrap around
        frame(False, 2, first, 0, 0)
        frame(True, 18, 700, first + 1 - 2**32 + 2**32, 0)
        frame(False, 24, first + 1, 701, 2)
        frame(False, 24, first + 1, 701, 2)
        frame(True, 16, 701, 0, 0)
        frame(False, 16, 5, 5, 0, port=8091)
        for junk in (b"", bytes(60), bytes(12) + b"\x08\x00" + bytes(9) + b"\x06" + bytes(12)):
            wire.frame(junk, 0)
        lines = list(wire.lines)
        self.assertEqual(len(lines), 5)
        self.assertIn("10.0.0.1:50000 -> S seq=0 len=0", lines[0])
        self.assertIn("-> - seq=1 len=2 ack=1 win=99", lines[2])
        self.assertTrue(lines[3].endswith("AGAIN") and not lines[2].endswith("AGAIN"))
        self.assertIn("<- - seq=1 len=0 ack=3", lines[4])
        self.assertNotIn("secret", "".join(lines))
        for i in range(2000):  # a picture: only its beginning is told
            frame(False, 24, 3 + 1400 * i, 701, 1400)
            frame(True, 16, 701, 3 + 1400 * i, 0)
        frame(False, 24, 3 + 1400 * 2000, 701, 5)
        frame(False, 4, 3 + 1400 * 2000 + 5, 701, 0)
        self.assertEqual(len(wire.lines), 5 + 6 + 2)
        self.assertIn(" R ", wire.lines[-1])
        frame(False, 2, 1, 0, 0, port=41000)  # the sender's audio connection
        for _ in range(3):
            frame(False, 24, 2, 0, 6, port=41000)
        self.assertIn("10.0.0.1 -> S our port 41000", wire.lines[-1])
        self.assertEqual([line.split()[1:] for line in wire.audio_lines()], [["10.0.0.1", "0.0"]])
        self.assertAlmostEqual(wire.audio[0][2], 0.018)

    def test_a_pause_is_not_a_hole_nor_a_cut(self):
        self.stream([])
        for kind in ("play", "packet", "pause"):
            self.probe.event({"ev": kind, "conn": 1, "lead": 5000.0})
        self.now += 60
        for kind in ("play", "packet", "teardown", "end"):
            self.probe.event({"ev": kind, "conn": 1, "lead": 900.0})
        session = self.probe.state()["sessions"][-1]
        self.assertEqual((session["gaps"], session["cut"], session["starts"]), ([], False, [5000, 900]))

    def test_unsettled_clock_and_other_connections_are_ignored(self):
        self.stream([500.0, 9e9, -9e9])
        self.probe.event({"ev": "packet", "conn": 2, "type": 96, "lead": 1.0})
        session = self.probe.state()["sessions"][-1]
        self.assertEqual((session["packets"], session["ignored"], session["minimum"]), (1, 2, 500))

    def test_lost_packets_make_one_line_in_the_log(self):
        self.stream([2000.0])
        for event in ({"ev": "resend", "conn": 1, "count": 3}, {"ev": "hole", "conn": 1}, {"ev": "hole", "conn": 2}):
            self.probe.event(event)
        said = lambda: [line for line in self.probe.log if "lost by the network" in line]
        self.probe.event({"ev": "packet", "conn": 1, "type": 96, "lead": 2000.0})
        self.assertEqual(said(), [])
        self.now += 5
        self.probe.event({"ev": "packet", "conn": 1, "type": 96, "lead": 2000.0})
        self.probe.event({"ev": "packet", "conn": 1, "type": 96, "lead": 2000.0})
        session = self.probe.state()["sessions"][-1]
        self.assertEqual((session["asked"], session["holes"]), (3, 1))
        self.assertEqual(len(said()), 1)
        self.assertIn("asked again 3, missing in the sound 1 (8 ms)", said()[0])

    def test_playback_state_of_a_realtime_stream(self):
        class Forwarder:
            calls = []
            airplay_source = type("Source", (), {"event": lambda *_: None})()
            sources = {}
            now = staticmethod(lambda: None)

            def airplay(self, order, value=None):
                if order in ("paused", "cut"):
                    self.calls.append(order if value is None else value)

        self.probe.router = Forwarder()
        self.stream([2000.0])
        for kind, connection, state in (("command", 1, 2), ("command", 1, 1), ("command", 1, -1), ("command", 2, 2)):
            self.probe.event({"ev": kind, "conn": connection, "type": "", "state": state})
        self.stream([2000.0], kind=103)  # it has its own order to pause
        self.probe.event({"ev": "command", "conn": 1, "type": "", "state": 2})
        self.assertEqual(Forwarder.calls, [True, False])
        for event in ({"ev": "pause"}, {"ev": "play"}, {"ev": "flush", "now": False}, {"ev": "flush", "now": True}):
            self.probe.event({**event, "conn": 1})
            self.probe.event({**event, "conn": 2})
        self.assertEqual(Forwarder.calls[2:], [True, False, "cut"])

    def router(self, ends_soon=False):
        class Router:
            calls = []
            airplay_source = type("Source", (), {"event": lambda *_: None, "ends_soon": lambda *_: ends_soon})()
            sources = {}
            now = staticmethod(lambda: None)

            def airplay(self, order, value=None):
                if order == "paused":
                    self.calls.append(value)

        self.probe.router = Router()
        return Router.calls

    def test_the_pause_told_by_the_mediaremote_session(self):
        calls = self.router()
        self.stream([2000.0])
        for player, state in ((7, 2), (7, 1), (8, 2), (7, -1), (7, 2), (7, 2), (7, 1), (7, 1), (7, 3), (7, 1)):
            self.probe.event({"ev": "mrp", "conn": 1, "type": 4, "state": state, "player": player})
        self.probe.event({"ev": "mrp", "conn": 1, "type": 38, "state": -1, "player": 0})
        self.probe.event({"ev": "mrp", "conn": 2, "type": 4, "state": 2, "player": 7})
        self.assertEqual(calls, [True, False])
        source = self.probe.router.airplay_source
        self.assertTrue(source.says_playing)  # this one also says when it pauses
        self.probe.event({"ev": "teardown", "conn": 1})
        self.assertFalse(source.says_playing)
        self.stream([2000.0], kind=103)  # it has its own orders
        for state in (1, 2):
            self.probe.event({"ev": "mrp", "conn": 1, "type": 4, "state": state, "player": 7})
        self.assertEqual(calls, [True, False])
        self.probe.event({"ev": "end", "conn": 2})  # another one
        orders = []
        self.probe.router.airplay = lambda *order: orders.append(order)
        self.probe.event({"ev": "end", "conn": 1})
        self.assertEqual(orders, [("stop",)])

    def test_the_pause_heard_as_a_silence(self):
        def sound(*peaks):
            for peak, packets in peaks:
                for _ in range(packets):
                    self.probe.event({"ev": "packet", "conn": 1, "type": 96, "lead": 2000.0, "peak": peak})
        stop, fade = ((9000, 60), (0, 100)), ((9000, 60), (500, 40), (50, 7), (0, 100))
        iphone = ((9000, 60), *((peak, 7) for peak in (1741, 498, 271, 216, 42, 18)), (0, 100))  # as measured
        for on, ends_soon, peaks, expected in ((False, False, stop, []), (True, False, stop, [True]), (True, False, fade, []), (True, False, iphone, [True]),
                                               (True, True, stop, []), (True, False, ((9000, 60), (0, 20), (9000, 60)), []),
                                               (True, False, stop + stop, [True, True])):
            calls = self.router(ends_soon)
            self.probe.silence = on
            self.stream([2000.0])
            sound(*peaks)
            self.assertEqual(calls, expected, (on, ends_soon, peaks))
        self.assertIn("taken for a pause", self.probe.report())

    def test_sender_details_and_latency(self):
        self.probe.event({"ev": "sender", "conn": 1, "values": {"model": "Mac"}})
        self.stream([500.0])
        self.probe.event({"ev": "sender_latency", "conn": 1, "frames": 77175, "rate": 44100})
        session = self.probe.state()["sessions"][-1]
        self.assertEqual((session["sender"]["model"], session["sender_latency"]), ("Mac", 1750))
        self.assertIn("sender_latency=1750", self.probe.report())

    def test_saved_and_loaded(self):
        self.stream([500.0] * 3)
        self.probe.settings({"announced": 500, "label": " Mac "})
        self.stream([600.0])
        again = app.Probe(self.path, self.path)
        self.assertEqual((again.announced, again.label, len(again.past)), (500, "Mac", 1))
        self.assertEqual((self.path / "latency_ms").read_text(), "500\n")

    def test_label_names_the_next_stream(self):
        self.stream([500.0])
        self.probe.settings({"label": "A"})  # the first one had no name yet
        self.probe.settings({"label": "B"})
        self.stream([500.0])
        self.assertEqual([s["label"] for s in self.probe.state()["sessions"]], ["A", "B"])

    def test_broken_file(self):
        (self.path / "sessions.json").write_text("{")
        self.assertEqual(app.Probe(self.path, self.path).past, [])

    def test_socket_and_web(self):
        receiver = app.listen(self.probe, self.path)
        self.addCleanup(receiver.close)
        sender = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        self.addCleanup(sender.close)
        for text in (b"rubbish", b'{"ev":"session","conn":1,"type":96,"announced":0}',
                     b'{"ev":"packet","conn":1,"type":96,"lead":512.3}'):
            sender.sendto(text, str(self.path / "events.sock"))
        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(self.probe))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def ask(method, path, body=None, kind="application/json"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
            connection.request(method, path, body, {"Content-Type": kind})
            response = connection.getresponse()
            result = response.status, response.read()
            connection.close()
            return result

        deadline = time.time() + 5
        while time.time() < deadline:
            sessions = json.loads(ask("GET", "/api/state")[1])["sessions"]
            if sessions:
                break
            time.sleep(0.02)
        self.assertEqual(sessions[0]["last"], 512)
        self.assertEqual(ask("GET", "/")[0], 200)
        self.assertEqual(ask("GET", "/report.txt")[0], 200)
        self.assertEqual(ask("POST", "/api/settings", '{"announced": 300}')[0], 200)
        self.assertEqual(self.probe.announced, 300)
        for bad in ('{"announced": -1}', '{"announced": true}', '{"announced": "5"}', "[", "[1]"):
            self.assertEqual(ask("POST", "/api/settings", bad)[0], 400, bad)
        self.assertEqual(ask("POST", "/api/clear", "{}", "text/plain")[0], 415)
        self.assertEqual(ask("POST", "/api/clear", "{}")[0], 200)
        self.assertEqual(self.probe.state()["sessions"], [])

    def test_name_and_icon(self):
        written = []
        self.addCleanup(setattr, app, "write_receiver_config", app.write_receiver_config)
        app.write_receiver_config = lambda *values: written.append(values)
        self.probe.post("/api/settings", {"name": "  La  Maison ", "model": "homepod"})
        self.probe.post("/api/settings", {"name": "La Maison"})  # nothing new: the sound isn't cut for it
        self.assertEqual(written, [("La Maison", "homepod")])
        for bad in ({"model": "toaster"}, {"name": 3}, {"model": ["homepod"]}):
            self.assertRaises((ValueError, TypeError), self.probe.post, "/api/settings", bad)
        again = app.Probe(self.path, self.path)
        self.assertEqual((again.name, again.model), ("La Maison", "homepod"))
        again.post("/api/settings", {"name": " "})  # back to the container's
        self.assertEqual(app.Probe(self.path, self.path).name, app.NAME)

    def test_the_senders_page_through_ours(self):
        asked = []

        class Sender:
            FILES = {}
            state = staticmethod(lambda: {"version": "x"})
            report = staticmethod(lambda: "report")

            def post(self, path, values):
                asked.append((path, values))
                if "bad" in values:
                    raise ValueError("bad")
                return True

        server = ThreadingHTTPServer(("127.0.0.1", 0), app.make_handler(Sender()))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(setattr, app, "SENDER", app.SENDER)
        app.SENDER = f"127.0.0.1:{server.server_port}"
        self.assertEqual(self.probe.pass_on("/api/state"), (200, b'{"version": "x"}', "application/json"))
        self.assertEqual(self.probe.pass_on("/report.txt"), (200, b"report", "text/plain"))
        self.assertEqual(self.probe.pass_on("/api/speaker", {"id": "1"})[0], 200)
        self.assertEqual(self.probe.pass_on("/api/speaker", {"bad": 1})[0], 400)
        for path, values in (("/calibration", None), ("/api/calibration", {}), ("/api/speaker", None), ("//x/api/state", None)):
            self.assertEqual(self.probe.pass_on(path, values)[0], 404, path)
        self.assertEqual(asked, [("/api/speaker", {"id": "1"}), ("/api/speaker", {"bad": 1})])
        server.shutdown()
        server.server_close()
        self.assertEqual(self.probe.pass_on("/api/state")[0], 502)

    def test_helpers(self):
        header = "Iface Destination Gateway Flags RefCnt Use Metric Mask MTU Window IRTT\n"
        routes = (header + "docker0 000011AC 00000000 0001 0 0 0 0000FFFF 0 0 0\n"
                  "wlan0 00000000 0101A8C0 0003 0 0 600 00000000 0 0 0\n"
                  "br0 00000000 0101A8C0 0003 0 0 100 00000000 0 0 0\n")
        self.assertEqual(app.default_route_interface(routes), "br0")
        shim = "shim-br0 00000000 0101A8C0 0003 0 0 0 00000000 0 0 0\n"
        self.assertEqual(app.default_route_interface(routes + shim), "br0")
        self.assertEqual(app.default_route_interface(header + shim), "shim-br0")
        self.assertIsNone(app.default_route_interface(header))
        self.assertEqual(app.quote('a"b\\c\n'), 'a\\"b\\\\c')


if __name__ == "__main__":
    unittest.main()
