import base64
import hashlib
import json
import os
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "probe"))
import inputs
import relay

SOUND, SILENCE = b"\1\0" * 2 * relay.CHUNK_FRAMES, bytes(relay.CHUNK_FRAMES * relay.FRAME)


class Forwarder(relay.Forwarder):
    """Keeps what goes to the sender's container."""

    def __init__(self):
        super().__init__("nowhere", lambda *_: None)
        self.records = []

    def send(self, record):
        magic, length, play_time = relay.RECORD.unpack(record[: relay.RECORD.size])
        body = record[relay.RECORD.size :]
        self.records.append((time.monotonic_ns(), play_time, body) if magic == relay.AUDIO else json.loads(body))

    def audio(self):
        return [r for r in list(self.records) if type(r) is tuple]

    def controls(self):
        return [r for r in list(self.records) if type(r) is dict]


class Source(inputs.Music):
    name = "music"

    def __init__(self, router):
        super().__init__(router)
        self.orders = []
        self.volume = 30

    def order(self, action):
        self.orders.append(action)


def until(check, seconds=5):
    deadline = time.monotonic() + seconds
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("too long")
        time.sleep(0.01)


class InputsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.forwarder = Forwarder()
        self.router = inputs.Router(self.forwarder, lambda *_: None, self.folder)

    def test_a_button_stops_the_sound_without_waiting_for_the_app(self):
        orders = []
        self.router.airplay_source.control = orders.append
        self.router.airplay("session")
        loud = b"\1" * relay.FRAME
        self.assertTrue(self.router.offer("airplay", loud))
        self.forwarder.sound_until = time.monotonic_ns() + 10 ** 9
        self.router.control("play_pause")
        self.assertEqual(self.forwarder.controls()[-1], {"cut": True})
        self.assertGreater(self.forwarder.quiet_until, time.monotonic_ns())
        self.router.offer("airplay", loud)  # what the app still sends
        count = len(self.forwarder.controls())
        self.router.control("play_pause")  # at once: play again
        self.assertEqual((self.forwarder.quiet_until, len(self.forwarder.controls())), (0, count))
        self.later(5)
        self.router.control("play_pause")  # nothing is heard: this is play
        self.assertEqual((self.forwarder.quiet_until, len(self.forwarder.controls())), (0, count))
        self.assertEqual(orders, ["play_pause"] * 3)

    def later(self, seconds):
        """As if this time had passed for the router."""
        self.router.heard -= int(seconds * 1e9)
        self.router.sounds = {k: v - int(seconds * 1e9) for k, v in self.router.sounds.items()}

    def test_airplay_alone_goes_through_as_before(self):
        plain = Forwarder()
        for target in (lambda m, *a: self.router.airplay(m, *a), lambda m, *a: getattr(plain, {"volume": "set_volume"}.get(m, m))(*a)):
            for order in (("connected",), ("session",), ("volume", -15), ("cut",), ("paused", True), ("paused", False)):
                target(*order)
        self.assertEqual(self.forwarder.records, plain.records)
        self.assertTrue(self.router.offer("airplay", SILENCE) and self.router.offer("airplay", SOUND))

    def test_the_last_source_that_starts_is_heard(self):
        music, paused = Source(self.router), []
        self.router.airplay_source.order = paused.append
        self.router.airplay("session")
        self.router.airplay("volume", -15)
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertFalse(self.router.offer("music", SILENCE))  # nothing to hear yet
        self.assertTrue(self.router.offer("music", SOUND))
        self.assertEqual((paused, self.router.active), (["pause"], "music"))
        self.assertEqual(self.forwarder.controls()[-3:], [{"cut": True}, {"volume": 30}, {"connected": True, "begin": True}])
        for order in (("volume", -3), ("cut",), ("paused", True)):  # of a sender that isn't heard
            self.router.airplay(*order)
        self.assertEqual(len(self.forwarder.controls()), 5)
        self.assertFalse(self.router.offer("airplay", SOUND))  # it was already playing
        self.router.airplay("paused", False)  # play pressed on the phone
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertEqual((music.orders, self.router.active), (["pause"], "airplay"))
        self.assertIn({"volume": 90}, self.forwarder.controls()[-3:])

    def test_a_paused_source_gives_way_to_a_new_airplay_session(self):
        Source(self.router)
        self.router.offer("music", SOUND)
        self.router.cut("music")
        self.router.airplay("session")
        self.assertEqual(self.router.active, "airplay")
        self.assertEqual(self.forwarder.controls()[-1], {"session": True})

    def feed(self, music, chunks):
        pipe = os.pipe()
        threading.Thread(target=music.read, args=(pipe[0],), daemon=True).start()
        self.addCleanup(os.close, pipe[1])

        def write():
            for chunk in chunks:
                try:
                    os.write(pipe[1], chunk)
                except OSError:
                    return  # the test is over
        threading.Thread(target=write, daemon=True).start()
        return pipe[1]

    def test_music_gets_a_steady_pace(self):
        music = Source(self.router)
        self.feed(music, [SOUND] * 20)
        until(lambda: len(self.forwarder.audio()) >= 5)
        sent = self.forwarder.audio()
        self.assertEqual({b[1] - a[1] for a, b in zip(sent, sent[1:])}, {100_000_000})
        leads = [(play - at) / 1e9 for at, play, _ in sent]
        self.assertTrue(all(1.2 < lead < 1.301 for lead in leads), leads)  # not all at once: OwnTone's pipe is short
        self.assertEqual(b"".join(b for *_, b in sent), SOUND * len(sent))

    def test_a_pause_loses_nothing(self):
        self.router.awake_until = time.monotonic_ns() + 10**12
        music = Source(self.router)
        chunks = [array("h", [i + 1] * 2 * relay.CHUNK_FRAMES).tobytes() for i in range(24)]
        self.feed(music, chunks)
        until(lambda: len(self.forwarder.audio()) >= 16)
        music.hold()
        now, before = time.monotonic_ns(), self.forwarder.audio()
        self.assertIn({"cut": True}, self.forwarder.controls())
        time.sleep(0.25)
        self.assertEqual(len(self.forwarder.audio()), len(before))
        music.go()
        until(lambda: len(self.forwarder.audio()) >= len(before) + 5)
        heard = [body[0] for _, play, body in before if play < now]
        again = [body[0] for *_, body in self.forwarder.audio()[len(before):]]
        self.assertEqual((heard + again)[:20], list(range(1, 1 + len((heard + again)[:20]))))

    def test_a_skip_throws_away_what_waits(self):
        self.router.awake_until = time.monotonic_ns() + 10**12
        music, old, new = Source(self.router), b"\1\0" * 2 * relay.CHUNK_FRAMES, b"\2\0" * 2 * relay.CHUNK_FRAMES
        write = self.feed(music, [])
        os.set_blocking(write, False)
        while True:
            try:
                os.write(write, old)
            except BlockingIOError:
                break
        until(lambda: self.forwarder.audio())
        time.sleep(0.2)
        music.skip()
        until(lambda: not music.stale)
        time.sleep(0.05)
        count = len(self.forwarder.audio())
        os.write(write, new)
        until(lambda: len(self.forwarder.audio()) > count)
        self.assertEqual(self.forwarder.audio()[count][2], new)

    def test_the_end_of_a_track_isnt_kept_for_the_next_one(self):
        self.feed(Source(self.router), [SOUND, SOUND[:1000]])
        until(lambda: len(self.forwarder.audio()) == 2)
        self.assertEqual(len(self.forwarder.audio()[1][2]), 1000)

    def test_spotify_events(self):
        spotify = inputs.Spotify(self.router, self.folder)
        did = []
        spotify.hold, spotify.skip, spotify.end = (lambda n=n: did.append(n) for n in ("hold", "skip", "end"))
        spotify.event("metadata", {"name": "A", "artist_names": ["B", "C"], "album_name": "D", "duration": 9000, "position": 0})
        for kind in ("will_play", "playing"):
            spotify.event(kind, {})
        self.assertEqual(did, ["skip"])
        for kind in ("not_playing", "will_play", "playing"):  # the next track, by itself
            spotify.event(kind, {})
        self.assertEqual(did, ["skip"])
        spotify.event("paused", {})
        spotify.event("seek", {"position": 5000})
        self.assertEqual(did, ["skip", "hold", "skip"])
        self.assertEqual((spotify.now()["artist"], spotify.now()["position_ms"], spotify.now()["state"]), ("B, C", 5000, "paused"))
        self.router.active = "spotify"
        spotify.event("volume", {"value": 32, "max": 64})
        self.assertEqual(self.forwarder.controls()[-1], {"volume": 50})

    def test_websocket(self):
        server = socket.create_server(("127.0.0.1", 0))
        got = []

        def serve():
            connection, _ = server.accept()
            with connection:
                request = connection.recv(4096).decode()
                key = request.split("Sec-WebSocket-Key: ")[1].split("\r\n")[0]
                accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                connection.sendall(f"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: {accept}\r\n\r\n".encode())
                long = b"x" * 70000
                for frame in (b"\x81\x02hi", b"\x89\x01p", b"\x01\x01a", b"\x80\x01b", b"\x81\x7f" + struct.pack("!Q", len(long)) + long, b"\x88\x00"):
                    connection.sendall(frame)
                got.append(connection.recv(100))

        threading.Thread(target=serve, daemon=True).start()
        messages = list(inputs.websocket("127.0.0.1", server.getsockname()[1], "/events"))
        server.close()
        self.assertEqual([m and m[:3] for m in messages], [None, "hi", "ab", "xxx"])
        until(lambda: got)
        self.assertEqual((got[0][:2], got[0][6] ^ got[0][2]), (b"\x8a\x81", ord("p")))

    def test_caldera_timeline(self):
        caldera = inputs.Caldera(self.router, 0)
        caldera.address = "10.0.0.3"
        line = ('<MediaContainer><Timeline type="video" state="stopped"/><Timeline type="music" state="%s" time="%d" address="10.0.0.2"'
                ' port="32400" protocol="http"><Track ratingKey="7" title="A" grandparentTitle="B" parentTitle="C"'
                ' thumb="/library/metadata/7/thumb/1" duration="9000"/></Timeline></MediaContainer>')
        caldera.timeline(line % ("playing", 4000))
        now = caldera.now()
        self.assertEqual((now["title"], now["artist"], now["state"], now["position_ms"] // 100), ("A", "B", "playing", 40))
        self.assertEqual(now["artwork"], "http://10.0.0.3:32501/library/metadata/7/thumb/1")
        caldera.timeline(line % ("paused", 4500))
        self.assertEqual((caldera.paused, caldera.now()["state"]), (True, "paused"))
        caldera.timeline(line % ("stopped", 0))
        self.assertEqual((caldera.paused, caldera.now()), (False, None))

    def test_the_silence_of_a_pause_is_taken_out(self):
        size = inputs.Caldera.CHUNK
        for before, late in ((b"", 0), (b"\1\0\2\0" * 50, 0), (b"\1\0\2\0" * 50, 3)):  # late: the pause is known after so many chunks
            caldera = inputs.Caldera(self.router, 0)
            music = bytes(1 + i % 255 for i in range(3 * size))
            stream = before + bytes(size * (late + 4) + 20 * inputs.relay.FRAME) + music
            stream = music[:size] + stream[: len(stream) // size * size]
            chunks = [stream[i : i + size] for i in range(0, len(stream), size)]
            first = 1 + late + bool(before and late)
            caldera.queue.extend(chunks[:first])
            caldera.hold()
            heard = b"".join(caldera.queue) + b"".join(caldera.join(c) if caldera.joining > 0 else c for c in chunks[first:])
            expected = music[:size] + before + music
            self.assertEqual(heard[: len(expected) - size], expected[: len(expected) - size])

    def test_caldera_is_not_held_up_by_a_pause_and_stays_paused(self):
        self.router.awake_until = time.monotonic_ns() + 10**12
        caldera, size = inputs.Caldera(self.router, 0), inputs.Caldera.CHUNK
        caldera.address, answers = "10.0.0.3", []

        def player(path, **_):
            answers.append(path)
            raise TimeoutError("timed out")

        caldera.player = player
        music = [bytes([1 + i]) * size for i in range(40)]
        taken = []

        def play():
            for chunk in [*music[:16], *[bytes(size)] * 30, *music[16:]]:
                caldera.feed(chunk)
                taken.append(time.monotonic())
        threading.Thread(target=play, daemon=True).start()
        until(lambda: len(taken) >= 14)
        caldera.hold()
        heard = len(self.forwarder.audio())
        threading.Thread(target=caldera.watch, daemon=True).start()
        before = len(taken)
        time.sleep(2)
        self.assertTrue(15 <= len(taken) - before <= 24, len(taken) - before)  # the pace of the sound: neither stuck nor racing
        self.assertTrue(answers)  # it doesn't answer: that isn't a reason to play again
        self.assertTrue(caldera.paused)
        self.assertEqual(len(self.forwarder.audio()), heard)
        caldera.go()
        until(lambda: len(self.forwarder.audio()) >= heard + 15)
        sent = [body[0] for *_, body in self.forwarder.audio()]
        self.assertNotIn(0, sent)
        again = sent[heard:]
        self.assertEqual(again, list(range(again[0], again[0] + len(again))))  # nothing lost, no hole
        self.assertLessEqual(again[0], sent[heard - 1] + 1)

    def test_airplay_titles_come_in_pieces(self):
        airplay, key = self.router.airplay_source, "kMRMediaRemoteNowPlayingInfo"
        airplay.event("now", {key + "Title": "A", key + "Artist": "B", key + "Duration": 10.0, key + "ElapsedTime": 2.5})
        self.assertIsNone(airplay.track["artwork"])
        (self.folder / "artwork").write_bytes(b"\xff\xd8picture")
        airplay.event("artwork")
        airplay.event("now", {key + "ElapsedTime": 3.0})
        self.assertEqual(inputs.artwork(airplay.track["artwork"]), b"\xff\xd8picture")
        self.assertEqual((airplay.track["title"], airplay.track["duration_ms"], airplay.position_ms()), ("A", 10000, 3000))
        airplay.event("now", {key + "Title": "Z"})  # without the picture of the previous one
        self.assertEqual((airplay.track["title"], airplay.track["artwork"]), ("Z", None))
        self.assertEqual(self.router.now()["source"], "airplay")

    @unittest.skipUnless(shutil.which("ffmpeg"), "no ffmpeg")
    def test_a_heavy_cover_is_made_light_and_a_missing_one_replaces_the_last(self):
        noise = subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "nullsrc=size=3000x2000,geq=random(1)*255:128:128",
                                "-frames:v", "1", "-f", "image2pipe", "-c:v", "png", "pipe:1"], capture_output=True).stdout
        (self.folder / "cover").write_bytes(noise)
        self.assertGreater(len(noise), inputs.MAX_PICTURE)
        picture = inputs.artwork((self.folder / "cover").as_uri())
        self.assertEqual(picture[:2], b"\xff\xd8")
        self.assertLess(len(picture), inputs.MAX_PICTURE)
        self.router.airplay("session")
        self.router.airplay_source.track = {"title": "A", "artwork": None}
        self.router.offer("airplay", SOUND)
        threading.Thread(target=self.router.announce, daemon=True).start()
        for _ in range(40):
            time.sleep(0.1)
            if told := [c["now"] for c in self.forwarder.controls() if "now" in c]:
                break
        self.assertEqual(base64.b64decode(told[0]["artwork"])[:2], b"\xff\xd8")

    def test_buttons_reach_the_phone(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as remote:
            remote.bind(str(self.folder / "remote.sock"))
            self.router.control("next")
            self.assertEqual(remote.recv(16), b"nitm")
        self.router.control("pause")  # nobody there: no error
        self.assertRaises(ValueError, self.router.control, "explode")


if __name__ == "__main__":
    unittest.main()
