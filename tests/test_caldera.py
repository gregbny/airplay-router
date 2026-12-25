"""caldera/front.py between an app, a stand-in for Caldera, and the router's side of the volume."""
import http.client
import json
import re
import socket
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

here = Path(__file__).parent.parent
sys.path[:0] = [str(here / "caldera"), str(here / "probe")]
import front
import inputs
import run

OURS, OTHER = "b164a381-3ebf-42b3-a20d-7c1a46a59241", "d987fca6-a9ac-4c26-911e-7e4a37958ad6"


def until(check, seconds=5):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        if result := check():
            return result
        time.sleep(0.01)
    raise AssertionError("too long")


class Caldera(BaseHTTPRequestHandler):
    """What the real one answers, from the trials."""
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True

    def do_GET(self):
        s, path = self.server, self.path
        if "volume=" in path:
            s.orders.append(path)
        if found := re.search(r"volume=(\d+)", path):
            s.volume = int(found[1])
            s.serial += 1
        if path == "/chat":
            self.wfile.write(b"HTTP/1.1 101 Switching Protocols\r\n\r\n" + self.connection.recv(100).upper())
            self.close_connection = True
            return
        if path == "/:/eventsource/notifications":
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()  # without a length: until it closes
            self.close_connection = True
            told = None
            while s.up:
                if told != s.serial:
                    told = s.serial
                    state = json.dumps({"playerName": "Été", "state": "playing", "volume": s.volume})
                    self.wfile.write(f'event: state\ndata: {state}\n\nevent: signalPath\ndata: {{"version":1}}\n\n'.encode())
                time.sleep(0.01)
            return
        if path == front.EVENTS:
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            told = None
            while s.up:
                if told != s.serial:
                    told = s.serial
                    text = ("event: players\ndata: " + json.dumps([{"playerIdentifier": "caldera-1", "uuid": OURS, "title": "Été", "volume": s.volume},
                                                                   {"playerIdentifier": "caldera-2", "uuid": OTHER, "volume": 21}])
                            + "\n\nevent: routes\ndata: " + json.dumps([{"playerUuid": OURS, "volume": s.volume}, {"playerUuid": OTHER, "volume": 21}]) + "\n\n").encode()
                    self.wfile.write(b"%x\r\n%s\r\n" % (len(text), text))
                time.sleep(0.01)
            self.wfile.write(b"0\r\n\r\n")
            return
        body = (f'<Player machineIdentifier="caldera-1"/>' if path == "/resources" else
                f'<MediaContainer>\n  <Timeline type="music" state="playing" controllable="playPause,volume" volume="{s.volume}" time="5"/>\n</MediaContainer>').encode()
        if self.command == "POST":
            body = self.rfile.read(int(self.headers["Content-Length"]))
        self.send_response(200)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_POST = do_GET

    def log_message(self, *args):
        pass


class CalderaTest(unittest.TestCase):
    def setUp(self):
        self.inside = ThreadingHTTPServer(("127.0.0.1", 0), Caldera)
        self.inside.daemon_threads = True
        self.inside.orders, self.inside.volume, self.inside.serial, self.inside.up = [], 100, 0, True
        threading.Thread(target=self.inside.serve_forever, daemon=True).start()
        self.log = []
        self.level = str(Path(tempfile.mkdtemp()) / "level")
        Path(self.level).write_text("")
        self.volume = front.start(self.log.append, 0, self.inside.server_port, self.level)
        self.port = self.volume.server.server_port
        until(lambda: self.volume.uuid)
        handler = type("Artwork", (run.Artwork,), {"volume": self.volume})
        self.side = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.side.daemon_threads = True
        threading.Thread(target=self.side.serve_forever, daemon=True).start()

    def tearDown(self):
        self.inside.up = False
        for server in (self.inside, self.side, self.volume.server):
            server.shutdown()
            server.server_close()

    def ask(self, path, method="GET", body=None):
        call = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        call.request(method, path, body, {"X-Plex-Client-Identifier": "phone"})
        answer = call.getresponse()
        return answer, answer.read().decode()

    def shown(self):
        return int(re.search(r' volume="(\d+)"', self.ask("/player/timeline/poll?wait=0")[1])[1])

    def router(self, volume):
        """The router's side. Returns it, what it told the speakers, and its Caldera."""
        told = []
        forwarder = SimpleNamespace(volume=volume, set_percent=lambda percent: (told.append(percent), setattr(forwarder, "volume", percent)))
        router = inputs.Router(forwarder, lambda *line: self.log.append(line), Path(tempfile.mkdtemp()))
        router.share_volume = lambda: None  # a second later
        caldera = inputs.Caldera(router, 0)
        router.sources["caldera"] = caldera
        router.active = "caldera"
        caldera.address, caldera.ARTWORK_PORT = "127.0.0.1", self.side.server_port
        threading.Thread(target=caldera.watch_volume, daemon=True).start()
        self.addCleanup(setattr, caldera, "address", None)
        return router, told, caldera

    def test_everything_goes_through_without_a_router(self):
        self.ask(f"/player/playback/setSinkVolume?sink={OURS}&volume=40")
        self.assertEqual((self.inside.orders, self.shown()), ([f"/player/playback/setSinkVolume?sink={OURS}&volume=40"], 40))
        answer, body = self.ask("/post", "POST", b"abc")
        self.assertEqual((answer.status, body, answer.getheader("Access-Control-Allow-Origin"), answer.getheader("Content-Length")), (200, "abc", "*", "3"))
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as chat:
            chat.sendall(b"GET /chat HTTP/1.1\r\nHost: x\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\nhello")
            heard = b""
            while more := chat.recv(100):
                heard += more
        self.assertTrue(heard.startswith(b"HTTP/1.1 101") and heard.endswith(b"HELLO"), heard)

    def test_the_other_calderas_are_told(self):
        """Through port.c, each time Caldera is given its volume: once the right one is in the file."""
        router, told, caldera = self.router(31)
        until(lambda: Path(self.level).read_text() == " 31")
        for level, change in ((8, lambda: caldera.set_volume(8)), (100, lambda: self.ask(f"/player/playback/setSinkVolume?sink={OURS}&volume=100"))):
            router.forwarder.volume = 90
            time.sleep(0.4)
            self.inside.orders.clear()
            change()
            until(lambda: Path(self.level).read_text() == f"{level:3d}")
            until(lambda: f"/player/playback/setSinkVolume?sink={OURS}&volume=100" in self.inside.orders)
        self.inside.orders.clear()
        self.volume.AGAIN = (0.1,)
        time.sleep(0.6)
        self.volume.again, self.volume.others = [], set()  # as if the other one came now
        self.inside.serial += 1
        until(lambda: f"/player/playback/setSinkVolume?sink={OURS}&volume=100" in self.inside.orders)
        with self.volume.changed:  # no router any more
            self.volume.asked = -1000
            self.volume.write()
        self.assertEqual(Path(self.level).read_text(), "")

    def test_one_volume(self):
        router, told, caldera = self.router(31)
        until(lambda: caldera.volume == 31)
        self.assertEqual((self.shown(), self.inside.volume, told), (31, 100, []))

        app = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        app.request("GET", front.EVENTS)
        events = app.getresponse()

        def seen():
            while line := events.readline().decode():
                if line.startswith("data:") and "playerUuid" in line:
                    return [entry["volume"] for entry in json.loads(line[5:])]

        self.assertEqual(seen(), [31, 21])
        self.ask(f"/player/playback/setSinkVolume?sink={OURS}&volume=45")  # what an iPhone sends
        self.assertEqual(seen(), [45, 21])
        until(lambda: told == [45])
        self.ask("/player/playback/setParameters?volume=20&shuffle=1")
        until(lambda: told == [45, 20])
        self.assertEqual((self.shown(), self.inside.volume), (20, 100))
        self.assertIn("/player/playback/setParameters?volume=100&shuffle=1", self.inside.orders[-3:])  # ours may come after it
        self.assertEqual(seen(), [20, 21])
        router.active = None  # another source moves the speakers
        caldera.set_volume(60)
        self.assertEqual((seen(), self.shown()), ([60, 21], 60))
        time.sleep(0.1)
        self.assertEqual(told, [45, 20])
        self.ask(f"/player/playback/setSinkVolume?sink={OTHER}&volume=7")  # another player of the house
        self.assertIn(f"/player/playback/setSinkVolume?sink={OTHER}&volume=7", self.inside.orders[-3:])  # ours may come after it
        until(lambda: self.inside.volume == 100)  # as if through another player: it plays at 100% again, and it counts
        until(lambda: self.shown() == 7)
        self.ask("/player/playback/setParameters?volume=loud")
        self.assertEqual(self.shown(), 7)

    def test_the_other_stream_of_events(self):
        """On which another Caldera, or an app, follows this one: it got no answer at all."""
        router, told, caldera = self.router(31)
        until(lambda: caldera.volume == 31)
        app = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        app.request("GET", "/:/eventsource/notifications")
        events = app.getresponse()
        self.assertEqual(events.getheader("Content-Type"), "text/event-stream")

        def seen(name="state"):
            while line := events.readline().decode():
                if line == f"event: {name}\n":
                    return json.loads(events.readline().decode()[5:])

        self.assertEqual(seen(), {"playerName": "Été", "state": "playing", "volume": 31})
        self.assertEqual(seen("signalPath"), {"version": 1})
        self.ask(f"/player/playback/setSinkVolume?sink={OURS}&volume=45")
        while (state := seen())["volume"] != 45:  # Caldera tells its state again too
            self.assertEqual(state["volume"], 31)
        self.inside.up = False
        self.assertIsNotNone(events.read())

    def test_it_never_starts_loud(self):
        """The speakers' volume isn't known either."""
        router, told, caldera = self.router(None)
        until(lambda: told)
        self.assertEqual((told, self.shown()), ([25], 25))

    def test_caldera_stops(self):
        app = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        app.request("GET", front.EVENTS)
        events = app.getresponse()
        self.inside.up = False
        self.assertIn("playerUuid", events.read().decode())  # to its end: the app connects again later


if __name__ == "__main__":
    unittest.main()
