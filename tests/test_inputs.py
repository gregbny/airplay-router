import base64
import importlib.util
import json
import os
import random
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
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


def load_run():
    spec = importlib.util.spec_from_file_location("spotify_run", Path(__file__).parent.parent / "spotify/run.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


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

    def test_the_state_shown_does_not_flicker(self):
        source, state = self.router.airplay_source, lambda: self.router.now()["state"]
        source.control = lambda action: None
        self.router.airplay("session")
        source.event("now", {"kMRMediaRemoteNowPlayingInfoTitle": "A"})
        loud = b"\1" * relay.FRAME
        self.router.offer("airplay", loud)
        self.assertEqual(state(), "playing")
        self.forwarder.sound_until = time.monotonic_ns() + 10 ** 9
        self.router.control("pause")
        self.router.offer("airplay", loud)  # what the phone still sends
        self.assertEqual(state(), "paused")
        self.later(5)
        self.router.control("play")
        self.assertEqual((state(), source.playing), ("playing", False))  # its sound isn't there yet
        self.forwarder.sound_until = time.monotonic_ns() + 10 ** 9
        self.router.airplay("paused", True)  # the pause of before, told late
        self.assertEqual((self.forwarder.quiet_until, state()), (0, "playing"))
        self.router.starting_until = 0
        self.assertEqual(state(), "paused")  # it didn't listen
        source.says_playing = True  # a silence in the music
        self.assertEqual(state(), "playing")
        self.router.control("pause")
        self.assertEqual(state(), "paused")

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
        self.router.LET_GO_SECONDS = 0.1
        self.router.airplay("session")
        self.router.airplay("volume", -15)
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertFalse(self.router.offer("music", SILENCE))  # nothing to hear yet
        self.assertTrue(self.router.offer("music", SOUND))
        self.assertEqual((paused, self.router.active), ([], "music"))
        self.assertFalse(self.router.offer("airplay", SOUND))  # it goes on: it isn't the one that handed over
        until(lambda: paused == ["pause"])
        self.assertEqual(self.forwarder.controls()[-3:], [{"cut": True}, {"volume": 30}, {"connected": True, "begin": True}])
        for order in (("volume", -3), ("cut",), ("paused", True)):  # of a sender that isn't heard
            self.router.airplay(*order)
        self.assertEqual(len(self.forwarder.controls()), 6)
        self.assertFalse(self.router.offer("airplay", SOUND))  # it was already playing
        self.router.airplay("paused", False)  # play pressed on the phone
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertEqual((music.orders, self.router.active), (["pause"], "airplay"))
        self.assertIn({"volume": 30}, self.forwarder.controls()[-4:])  # not 90, as the phone has it: never louder by itself

    def test_a_paused_source_gives_way_to_a_new_airplay_session(self):
        music = Source(self.router)
        self.router.offer("music", SOUND)
        self.router.cut("music")
        self.router.airplay("session")
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertEqual((self.router.active, music.orders), ("airplay", ["pause"]))
        self.assertEqual(self.forwarder.controls()[-1], {"session": True})

    def test_a_phone_that_commands_caldera(self):
        """What an iPhone did on 25 December 2026: a session here, with silence only, at each order to Caldera."""
        music, told, paused = Source(self.router), [], []
        music.set_volume = told.append
        self.router.airplay_source.order = paused.append
        self.router.LET_GO_SECONDS = 0.1
        for order in (("connected",), ("session",), ("volume", -24)):
            self.router.airplay(*order)
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertTrue(self.router.offer("music", SOUND))  # it hands its music over
        self.assertEqual(self.forwarder.volume, 20)
        self.router.sounds["airplay"] -= 2 * inputs.NS  # that long ago
        time.sleep(0.2)
        music.set_playing(True)
        self.router.cut("music")  # another track: nothing for a moment
        self.router.airplay("session")
        self.assertFalse(self.router.offer("airplay", SILENCE))
        self.assertTrue(self.router.offer("music", SOUND))
        time.sleep(0.2)
        self.assertEqual((self.router.active, music.orders, paused), ("music", [], []))
        self.router.volume("music", 53)
        self.router.airplay("volume", 0.0)  # what its app does by itself
        self.assertEqual(self.forwarder.volume, 53)
        for wrong in (100, 94):
            told.clear()
            self.router.volume("music", wrong)
            self.assertEqual((self.forwarder.volume, told), (53, [53]))
        self.router.volume("music", 80)
        self.router.volume("music", 100)
        self.assertEqual(self.forwarder.volume, 100)
        self.router.volume("music", 40)
        self.router.airplay("volume", 0.0)
        self.router.airplay("paused", False)  # the phone plays here again, with its volume at the top
        self.assertTrue(self.router.offer("airplay", SOUND))
        self.assertEqual((self.router.active, self.forwarder.volume), ("airplay", 40))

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
        os.set_blocking(write, True)  # the pipe may be shorter than this
        os.write(write, new)
        until(lambda: len(self.forwarder.audio()) > count)
        self.assertEqual(self.forwarder.audio()[count][2], new)

    def test_the_end_of_a_track_isnt_kept_for_the_next_one(self):
        self.feed(Source(self.router), [SOUND, SOUND[:1000]])
        until(lambda: len(self.forwarder.audio()) == 2)
        self.assertEqual(len(self.forwarder.audio()[1][2]), 1000)

    def test_caldera_comes_back_when_its_container_vanished(self):
        """Its last connection was never closed: here it stays open. In a pause too, with all the sound it can keep."""
        for paused in (False, True):
            caldera = inputs.Caldera(self.router, 0)
            caldera.player = lambda *_, **__: self.fail("asked")
            caldera.watch = caldera.watch_volume = lambda: None
            caldera.start()
            gone = socket.create_connection(("127.0.0.1", caldera.port))
            gone.sendall(SOUND)
            until(lambda: caldera.sent)
            if paused:
                caldera.hold()
                feeding = threading.Thread(target=lambda: gone.sendall(SOUND * 100), daemon=True)
                feeding.start()
                until(caldera.full, 15)
            taken = []
            caldera.feed = lambda audio, generation=None: taken.append(audio)
            with gone, socket.create_connection(("127.0.0.1", caldera.port)) as back:
                back.sendall(b"\7" * len(SOUND))
                until(lambda: b"\7" * 1000 in b"".join(taken), 3)

    def test_spotify_says_what_it_plays(self):
        spotify = inputs.Spotify(self.router, 0)
        did = []
        spotify.hold, spotify.skip, spotify.end = (lambda n=n: did.append(n) for n in ("hold", "skip", "end"))
        now = {"state": "playing", "track": {"title": "A", "artist": "B, C"}, "position_ms": 0, "serial": 5, "volume": 25}
        self.router.active = "spotify"
        spotify.tell(now)
        spotify.tell({**now, "track": {"title": "D"}})  # the next track, by itself
        self.assertEqual((did, spotify.volume, self.forwarder.controls()[-1]), ([], 25, {"volume": 25}))
        spotify.tell({**now, "position_ms": 5000, "serial": 6})
        spotify.tell({**now, "state": "paused", "position_ms": 5000, "serial": 6, "volume": 50})
        self.assertEqual((did, self.forwarder.controls()[-1]), (["skip", "hold"], {"volume": 50}))
        self.assertEqual((spotify.now()["artist"], spotify.now()["position_ms"], spotify.now()["state"]), ("B, C", 5000, "paused"))
        spotify.tell({"state": "stopped", "track": {}, "serial": 6})
        self.assertEqual((did[-1], spotify.now(), spotify.status()), ("end", None, None))

    def test_spotify_from_its_container(self):
        """The real two connections of spotify/run.py: the sound, a pause, a skip, the orders, another start."""
        run = load_run()
        self.router.awake_until = time.monotonic_ns() + 10**12
        spotify = inputs.Spotify(self.router, 0)
        spotify.start()
        run.ROUTER, run.ROUTER_PORT, run.log = "127.0.0.1", str(spotify.port), lambda *_: None
        run.KEY_SAVED = self.folder / "key-saved"
        player, orders = run.Player(), []
        player.order = orders.append
        read, write = os.pipe()
        threading.Thread(target=run.keep, args=(run.forward, b"SOUND", read, player), daemon=True).start()
        threading.Thread(target=run.keep, args=(run.tell, b"STATE", player), daemon=True).start()
        until(lambda: spotify.link)
        self.assertEqual(spotify.status(), {"step": "key", "page": "http://127.0.0.1:8091/"})
        size = run.CHUNK

        def item(uri):
            return {"uri": uri, "decorations": {"identity": {"name": uri}, "playback": {"duration_ms": 200000}}}

        player.event({"type": "playback_state", "is_active": True, "status": "playing", "volume": 30, "item": item("one"),
                      "position": {"position_ms": 0, "speed": 1.0}})
        until(lambda: spotify.now())
        self.assertEqual((spotify.now()["title"], spotify.volume, spotify.status()["step"]), ("one", 30, "ready"))
        os.write(write, b"\1" * (30 * size))  # 240 ms
        until(lambda: len(self.forwarder.audio()) == 30)
        player.event({"type": "playback_changed", "status": "paused"})
        until(lambda: spotify.paused)
        os.write(write, b"\2" * (4 * size))  # was on its way: kept for after the pause
        player.event({"type": "playback_changed", "status": "playing"})
        until(lambda: self.forwarder.audio()[-1][2][:1] == b"\2")
        os.write(write, b"\3" * (3 * size))
        player.event({"type": "track_changed", "item": item("two")})  # chosen: what waits is dropped
        until(lambda: spotify.now()["title"] == "two")
        time.sleep(0.3)
        before = len(self.forwarder.audio())
        os.write(write, b"\4" * (3 * size))
        until(lambda: len(self.forwarder.audio()) == before + 3)
        self.assertEqual({body[0] for *_, body in self.forwarder.audio()[before:]}, {4})
        self.assertIn({"cut": True}, [{"cut": True} for r in self.forwarder.controls() if "cut" in r])
        spotify.control("next")
        spotify.set_volume(12)
        until(lambda: len(orders) == 2)
        self.assertEqual(orders, [{"command": "next"}, {"command": "set_volume", "volume": 12}])
        player.event({"type": "device_changed", "is_active": False})  # taken over by the phone
        until(lambda: spotify.now() is None)
        before = len(self.forwarder.audio())
        os.write(write, bytes(10 * size))
        time.sleep(0.3)
        self.assertEqual(len(self.forwarder.audio()), before)  # its silence doesn't hold the speakers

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

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "no numpy")
    def test_nothing_is_lost_nor_heard_twice_at_a_pause_of_caldera(self):
        """It forgets what it had ready, then goes back as it was told: up to the sample, the sound goes on."""
        size, frame = inputs.Caldera.CHUNK, inputs.relay.FRAME
        rng = random.Random(1)
        music = b"".join(struct.pack("<2h", *[rng.randrange(-9000, 9000)] * 2) for _ in range(5 * 44100))
        line = '<MediaContainer><Timeline type="music" state="%s" time="1900"/></MediaContainer>'
        stop = 90_001 * frame
        for back, late in ((20_000, 0), (9_000, 7), (50_000, 0), (-10_000, 0)):
            caldera, orders = inputs.Caldera(self.router, 0), []
            caldera.address, caldera.player = "10.0.0.3", lambda path, **values: orders.append((path, values))
            caldera.full = lambda: False  # nothing waits here
            heard = []
            self.router.send = lambda name, start, audio: heard.append(audio)
            stream = music[:stop] + bytes(size * (late + 3) + 5 * frame)
            pieces = [stream[i : i + size] for i in range(0, len(stream), size)]
            for i, piece in enumerate(pieces):
                if i == stop // size + 1 + late:
                    caldera.timeline(line % "paused")
                    caldera.timeline(line % "paused")  # asked twice a second
                with unittest.mock.patch.object(caldera.changed, "wait", lambda *_: None), unittest.mock.patch.object(inputs, "LEAD_NS", 10**12):
                    caldera.feed(piece)
            self.assertEqual(orders, [("playback/seekTo", {"offset": 1100})])
            caldera.go()
            rest = music[stop - back * frame :]
            rest = rest[: len(rest) // size * size]
            with unittest.mock.patch.object(inputs, "LEAD_NS", 10**12):
                for i in range(0, len(rest), size):
                    caldera.feed(rest[i : i + size])
            got = b"".join(heard)
            if back > 0:
                self.assertTrue(got.endswith(music[stop - 2000 * frame : stop - back * frame + len(rest)]))
            else:  # it isn't there: then nothing is left out
                self.assertTrue(got.endswith(music[stop - 2000 * frame : stop] + rest))
            self.assertIsNone(caldera.again)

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

    def test_a_cover_that_comes_late(self):
        self.router.airplay("session")
        self.router.airplay_source.track = {"title": "A", "artwork": (self.folder / "late").as_uri()}
        self.router.offer("airplay", SOUND)
        self.router.now()
        self.router.told = self.router.began = None
        self.router.missing = 0
        told = lambda: [c["now"]["artwork"] for c in self.forwarder.controls() if "now" in c]
        self.router.announce_new()
        self.router.announce_new()
        self.assertEqual(len(told()), 1)  # a plain one meanwhile
        (self.folder / "late").write_bytes(b"\xff\xd8 the cover")
        self.router.next_try = 0
        self.router.announce_new()
        self.router.announce_new()
        self.assertEqual(len(told()), 2)
        self.assertEqual(base64.b64decode(told()[1]), b"\xff\xd8 the cover")

    def test_music_or_a_video(self):
        source = self.router.airplay_source
        self.assertFalse(self.router.music())
        source.event("now", {"kMRMediaRemoteNowPlayingInfoTitle": "A video", "kMRMediaRemoteNowPlayingInfoArtist": "A channel"})
        self.assertFalse(self.router.music())
        source.event("now", {"kMRMediaRemoteNowPlayingInfoTitle": "A song", "kMRMediaRemoteNowPlayingInfoAlbum": "An album"})
        self.assertTrue(self.router.music())
        source.event("session")
        self.assertFalse(self.router.music())
        Source(self.router)
        self.router.offer("music", SOUND)
        self.assertTrue(self.router.music())

    def test_the_volume_set_with_wiim_volsync(self):
        music, told = Source(self.router), []
        music.set_volume = told.append
        self.router.offer("music", SOUND)
        self.forwarder.set_percent(30)
        follows = [True]
        volsync = inputs.Volsync(self.router, lambda *line: None, lambda name: name == "Cuisine" and follows[0])

        def look(volume, now, **more):
            volsync.look({"homepod_name": "Cuisine", "homepod_connected": True, "homepod_volume": volume, **more}, now)
            return self.forwarder.volume

        self.assertEqual([look(30.0, 0), look(33.0, 10), look(36.0, 11), look(36.0, 12), look(36.0, 12.6)], [30, 30, 30, 30, 36])
        self.assertEqual((self.forwarder.controls()[-1], told), ({"adopted": 36}, [36]))
        self.forwarder.set_percent(50)  # Caldera's slider: the HomePod is late
        self.assertEqual([look(36.0, 20), look(36.0, 22), look(50.0, 23), look(50.0, 40)], [50] * 4)
        self.assertEqual([look(51.0, 50), look(51.0, 60)], [50, 50])  # nothing but rounding
        follows[0] = False
        self.assertEqual([look(20.0, 70), look(20.0, 80), look(None, 90), look(20.0, 100, homepod_connected=False)], [50] * 4)
        follows[0] = True
        self.router.heard = -self.router.QUIET_NS  # it isn't our sound
        self.assertEqual([look(20.0, 110), look(20.0, 120)], [50, 50])

    def after(self, hours):
        """As if nothing had been heard for that long, and the speakers were released."""
        self.router.last_sound -= round(hours * 3600 * inputs.NS)
        self.router.heard = self.router.woken = -self.router.REST_NS
        self.router.moved -= round(hours * 3600 * inputs.NS)
        self.router.awake_until = 0
        self.router.sounds.clear()

    def test_music_starts_gently_after_a_long_silence(self):
        music, told = Source(self.router), []
        music.set_volume = told.append
        self.router.offer("music", SOUND)
        self.router.volume("music", 84)
        self.after(0.5)
        self.router.offer("music", SOUND)
        self.assertEqual(self.forwarder.volume, 84)
        self.after(1.1)
        before = len(self.forwarder.records)
        self.router.send("music", 1, SOUND)
        until(lambda: told)
        self.assertEqual((self.forwarder.records[before], self.forwarder.volume, told), ({"volume": 20}, 20, [20]))  # before the sound
        self.router.volume("music", 40)
        self.router.offer("music", SOUND)
        self.assertEqual(self.forwarder.volume, 40)
        self.after(3)
        self.router.volume("music", 35)  # its slider has just been moved: that one is wanted
        self.router.offer("music", SOUND)
        self.assertEqual(self.forwarder.volume, 35)

    def test_the_speakers_were_turned_down_while_nothing_played(self):
        music = Source(self.router)
        music.set_volume = lambda percent: None
        self.router.offer("music", SOUND)
        self.router.volume("music", 84)
        self.router.speakers = lambda: 6
        self.router.offer("music", SOUND)
        self.assertEqual(self.forwarder.volume, 84)  # still connected: see Volsync
        self.after(0.6)
        self.router.offer("music", SOUND)
        self.assertEqual((self.forwarder.volume, self.forwarder.controls()[-1]), (6, {"volume": 6}))
        self.router.speakers = lambda: 50  # never louder
        self.after(0.6)
        self.router.offer("music", SOUND)
        self.assertEqual(self.forwarder.volume, 6)

    def test_the_phone_starts_gently_too(self):
        self.router.speakers = lambda: 6
        for order in (("connected",), ("session",), ("volume", -6.0)):
            self.router.airplay(*order)
        self.router.offer("airplay", SOUND)
        loud = relay.percent(-6.0)
        self.assertEqual(self.forwarder.volume, loud)  # its slider says so
        self.after(1.1)
        for order in (("connected",), ("session",), ("volume", -6.0)):
            self.router.airplay(*order)
        self.router.offer("airplay", SOUND)
        self.assertEqual(self.forwarder.volume, 20)
        self.router.airplay("session")
        self.router.airplay("volume", -6.0)  # told again after a pause
        self.router.offer("airplay", SOUND)
        self.assertEqual(self.forwarder.volume, 20)
        self.router.airplay("volume", -9.0)
        self.assertEqual(self.forwarder.volume, relay.percent(-9.0))

    def test_the_volume_of_a_film_is_not_for_the_music(self):
        music = Source(self.router)
        self.router.offer("music", SOUND)
        self.router.volume("music", 12)
        music.volume = 12
        self.later(6)
        self.router.airplay("session")
        self.router.offer("airplay", SOUND)
        self.router.airplay("volume", -4.8)
        self.assertEqual((self.forwarder.volume, self.router.volume_for("music")), (84, 12))
        self.router.airplay("volume", -28.5)
        self.assertEqual(self.router.volume_for("music"), 5)
        self.router.airplay("volume", -4.8)
        self.router.airplay_source.event("now", {"kMRMediaRemoteNowPlayingInfoTitle": "A song", "kMRMediaRemoteNowPlayingInfoAlbum": "An album"})
        self.assertEqual(self.router.volume_for("music"), 84)  # music too: one volume
        self.router.airplay_source.event("session")
        self.later(6)
        self.router.offer("music", SOUND)
        self.assertEqual((self.router.active, self.forwarder.volume), ("music", 12))

    def test_a_speaker_does_not_wake_the_music_of_the_day_before(self):
        music = Source(self.router)
        self.router.offer("music", SOUND)
        for hours, action, heard in ((3.9, "play", True), (0.2, "play", False), (0, "play_pause", False), (0, "next", False), (0, "pause", True)):
            self.after(hours)
            music.orders.clear()
            self.router.button(action)
            self.assertEqual(music.orders, [action] if heard else [], (hours, action))
        self.router.control("play")  # from a page: it is wanted
        self.assertEqual(music.orders[-1], "play")

    def test_the_volume_of_the_speakers_is_known_before_a_start(self):
        volsync = inputs.Volsync(self.router, lambda *line: None, lambda name: True)
        volsync.theirs, volsync.seen, volsync.followed = (6, time.monotonic() - 10), time.monotonic(), True
        self.assertEqual(volsync.settled(), 6)
        for name, value in (("followed", False), ("seen", time.monotonic() - 60), ("theirs", (6, time.monotonic())), ("theirs", None)):
            before = getattr(volsync, name)
            setattr(volsync, name, value)
            self.assertIsNone(volsync.settled(), name)
            setattr(volsync, name, before)

    def test_buttons_reach_the_phone(self):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as remote:
            remote.bind(str(self.folder / "remote.sock"))
            self.router.control("next")
            self.assertEqual(remote.recv(16), b"nitm")
        self.router.control("pause")  # nobody there: no error
        self.assertRaises(ValueError, self.router.control, "explode")


if __name__ == "__main__":
    unittest.main()
