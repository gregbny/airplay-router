"""Other ways in than AirPlay, for music: Spotify Connect and Caldera, a player for Plex.

`Router` lets one source at a time reach the sender's container: the last one that started. While only
AirPlay is used, everything goes through as if it wasn't there.
`Music` is a source without play times: it gives them, by our clock, and the source follows this pace.
Standard library only.
"""

import array
import base64
import fcntl
import functools
import json
import os
import select
import socket
import struct
import subprocess
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ElementTree
from collections import deque

import relay

AIRPLAY = "airplay"
LEAD_NS = 1_300_000_000  # as app.RELAY_LEAD
START_LEAD_NS = 2_500_000_000  # speakers that were released need this to connect: nobody waits for lips here
NS = 1_000_000_000
LIGHT_PICTURE = 300_000  # bytes
MAX_PICTURE = 600_000  # bytes, in one record of the relay once in base64
CALDERA_PORT = 8093  # where the caldera container sends its audio
CONTROLS = ("play", "pause", "play_pause", "next", "previous")


def loud(audio):
    return audio.count(0) != len(audio)


def duration(audio):
    return len(audio) // relay.FRAME * NS // relay.RATE


class Router:
    QUIET_NS = 5 * NS  # a source silent for this long starts again when it is heard, and takes over
    AWAKE_NS = 590 * NS  # the sender keeps the speakers this long in a pause, see relay.Receiver.PAUSE_SECONDS
    RELEASE_NS = 7 * NS  # and this long after a stop

    def __init__(self, forwarder, log, run_dir):
        self.forwarder = forwarder
        self.log = log
        self.airplay_source = AirPlay(run_dir, log)
        self.lock = threading.RLock()
        self.active = None
        self.sources = {}  # name: Music
        self.sounds = {}  # name: when it last gave a sound
        self.fresh = set()  # sources that said they start
        self.heard = -self.QUIET_NS
        self.awake_until = 0
        self.airplay_volume = None  # dB
        self.volume_timer = None
        forwarder.router = self

    def sounding(self):
        return time.monotonic_ns() - self.heard < self.QUIET_NS

    def airplay_active(self):
        return self.active in (None, AIRPLAY)

    def airplay(self, order, value=None):
        """An order of the AirPlay sender. Those of a sender that isn't heard are kept for later."""
        with self.lock:
            if order == "volume":
                self.airplay_volume = value
            starts = order in ("connected", "session") or order == "paused" and not value
            if not self.airplay_active():
                if starts:
                    self.fresh.add(AIRPLAY)
                if self.sounding() or not starts:
                    return
                self.take(AIRPLAY)
            self.active = AIRPLAY
            method = getattr(self.forwarder, {"volume": "set_volume"}.get(order, order))
            method(*(() if value is None else (value,)))
            if order == "volume":
                self.share_volume()

    def offer(self, name, audio):
        """Whether this audio may go on. A source takes over with the first sound after its start, not
        with whatever it was already playing: it would come back by itself after each pause."""
        with self.lock:
            now, sound = time.monotonic_ns(), loud(audio)
            if name != self.active and (sound or not self.active):
                starts = name in self.fresh or now - self.sounds.get(name, -self.QUIET_NS) >= self.QUIET_NS
                if starts or not self.active:
                    self.take(name)
            if sound:
                self.sounds[name] = now
            if name != self.active:
                return False
            if sound:
                self.heard = now
                self.fresh.discard(name)
            self.awake_until = now + self.AWAKE_NS
            return True

    def take(self, name):
        with self.lock:
            previous, sounding = self.active, self.sounding()
            if name == previous:
                return
            self.active = name
            self.fresh.discard(name)
            self.heard = time.monotonic_ns()
            self.forwarder.quiet_until = 0
            if previous:
                self.log("inputs", f"{name} takes over from {previous}")
                if sounding:
                    self.forwarder.cut()
                self.source(previous).order("pause")
            if name == AIRPLAY:
                if self.airplay_volume is not None:
                    self.forwarder.set_volume(self.airplay_volume)
            elif self.sources[name].volume is not None:
                self.forwarder.set_percent(self.sources[name].volume)
            self.forwarder.connected(begin=name != AIRPLAY)

    def source(self, name=None):
        return self.sources.get(name or self.active, self.airplay_source)

    def now(self):
        """What plays, or None."""
        source, active = self.source(), self.active or AIRPLAY
        if source is self.airplay_source:  # an app may not say that it pauses: listen
            source.set_playing(time.monotonic_ns() - self.heard < 2 * NS)
        now = source.now()
        return now and {"source": active, **now}

    def control(self, action):
        if action not in CONTROLS:
            raise ValueError("action")
        source = self.source()
        if source is self.airplay_source:
            # The app stops the sound seconds later, or not at all if it doesn't listen: don't wait
            just_paused = time.monotonic_ns() < self.forwarder.quiet_until
            sounding = time.monotonic_ns() - self.heard < NS
            if action == "pause" or action == "play_pause" and sounding and not just_paused:
                self.forwarder.paused(True)
            elif action in ("play", "play_pause"):
                self.forwarder.paused(False)
        source.order(action)

    def announce(self):
        """Tells the sender's container, and so the speakers, what plays."""
        told = began = None
        while True:
            time.sleep(0.5)
            now = self.now()
            if not now or now["state"] != "playing":
                continue
            source = self.source()
            key = (now["source"], self.forwarder.connections, tuple(source.track.items()))
            start = time.monotonic_ns() // 1_000_000 - now["position_ms"]
            if key == told and abs(start - began) < 2000:
                continue
            told, began = key, start
            picture = artwork(source.track.get("artwork"))
            if not picture or len(picture) > MAX_PICTURE or picture[:2] != b"\xff\xd8":
                picture = no_artwork()  # without any, the speakers would keep the one of the track before
            self.forwarder.send(relay.control_record(now={
                **{k: now.get(k) for k in ("title", "artist", "album", "duration_ms", "position_ms")},
                "artwork": picture and base64.b64encode(picture).decode()}))

    def lead(self):
        return LEAD_NS if time.monotonic_ns() < self.awake_until else START_LEAD_NS

    def send(self, name, play_time, audio):
        if self.offer(name, audio):
            self.forwarder.send(relay.audio_record(play_time, audio))

    def cut(self, name):
        with self.lock:
            if name == self.active:
                self.heard = -self.QUIET_NS
                self.forwarder.cut()

    def stop(self, name):
        with self.lock:
            if name == self.active:
                self.heard = -self.QUIET_NS
                self.awake_until = time.monotonic_ns() + self.RELEASE_NS
                self.forwarder.send(relay.control_record(stop=True))

    def volume(self, name, percent):
        with self.lock:
            if name == self.active:
                self.forwarder.set_percent(percent)

    def share_volume(self):
        """A source that starts later starts at the volume of now, once it has settled."""
        if self.volume_timer:
            self.volume_timer.cancel()

        def share():
            for name, source in self.sources.items():
                if name != self.active and self.forwarder.volume is not None:
                    source.set_volume(self.forwarder.volume)

        self.volume_timer = threading.Timer(1, share)
        self.volume_timer.daemon = True
        self.volume_timer.start()


class Playing:
    """What a source plays."""

    def __init__(self):
        self.playing = False
        self.track = {}
        self.position = (0, 0)  # ms, and when
        self.head = 0  # play time of what is read now

    def set_track(self, track, position_ms):
        self.track = track
        self.set_position(position_ms)

    def set_position(self, position_ms):
        self.position = (position_ms, time.monotonic_ns())

    def set_playing(self, playing):
        if playing != self.playing:
            self.set_position(self.position_ms())
            self.playing = playing

    def position_ms(self):
        at, when = self.position
        return at + (time.monotonic_ns() - when) // 1_000_000 if self.playing else at

    def now(self):
        late = max(0, self.head - time.monotonic_ns()) // 1_000_000 if self.playing else 0  # read now, heard later
        return {**self.track, "state": "playing" if self.playing else "paused",
                "position_ms": max(0, self.position_ms() - late), "controls": list(CONTROLS)} if self.track else None


class AirPlay(Playing):
    """Told by the sender's now playing messages, which come in pieces."""

    KEYS = {"Title": "title", "Artist": "artist", "Album": "album"}
    COMMANDS = {"play": "play", "pause": "paus", "play_pause": "plps", "next": "nitm", "previous": "pitm"}

    def __init__(self, run_dir, log):
        super().__init__()
        self.run_dir = run_dir
        self.log = log
        self.picture = None

    def event(self, kind, values=None):
        if kind == "session":
            self.track, self.picture = {}, None
        elif kind == "artwork":  # comes before the title it goes with
            self.picture = (self.run_dir / "artwork").as_uri() + f"#{time.time_ns()}"
            if self.track:
                self.track = {**self.track, "artwork": self.picture}
        elif kind == "now":
            values = {k.replace("kMRMediaRemoteNowPlayingInfo", ""): v for k, v in values.items()}
            track = {**self.track, **{name: values[key] or None for key, name in self.KEYS.items() if key in values}}
            if track.get("title") != self.track.get("title"):
                track["artwork"] = self.picture
                track["duration_ms"] = None
            self.picture = None
            if "Duration" in values:
                track["duration_ms"] = round(values["Duration"] * 1000)
            position = round(values["ElapsedTime"] * 1000) if "ElapsedTime" in values else self.position_ms()
            self.set_track(track if track.get("title") else {}, position)

    def ends_soon(self, seconds):
        """Whether the track is over in less than this."""
        length = self.track.get("duration_ms")
        return bool(length) and length - self.position_ms() < seconds * 1000

    def control(self, action):
        """As a HomePod asks the phone that plays on it."""
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as remote:
            remote.settimeout(1)
            try:
                remote.sendto(self.COMMANDS[action].encode(), str(self.run_dir / "remote.sock"))
            except OSError as error:
                self.log("inputs", f"{action} can't be sent to the AirPlay sender: {error}")

    def order(self, action):
        self.control(action)


class Music(Playing):
    """A source without play times. `feed` blocks: that is what gives the source its pace."""

    name = ""
    CHUNK = relay.CHUNK_FRAMES * relay.FRAME
    END_SECONDS = 2
    MIN_LEAD_NS = 500_000_000  # later than this the speakers would miss it: a new start

    def __init__(self, router):
        super().__init__()
        self.router = router
        self.changed = threading.Condition()
        self.queue = deque()  # to be sent
        self.sent = deque()  # (play time, audio) not heard yet
        self.paused = False
        self.empty = False  # the reader waits for a pipe that holds nothing
        self.stale = False  # what the pipe holds must be thrown away
        self.generation = 0
        self.volume = None
        router.sources[self.name] = self

    def feed(self, audio, generation=None):
        with self.changed:
            if generation is None:
                generation = self.generation
            if generation != self.generation:  # skipped since it was read
                return
            if audio:
                self.queue.append(audio)
            while self.queue and generation == self.generation:
                now = time.monotonic_ns()
                if self.paused:
                    if not self.full():
                        break
                    self.changed.wait()
                    continue
                if self.head < now + self.MIN_LEAD_NS:
                    self.head = now + self.router.lead()
                early = self.head - now - LEAD_NS
                if early > 0:
                    self.changed.wait(early / NS)
                    continue
                chunk = self.queue.popleft()
                self.router.send(self.name, self.head, chunk)
                self.sent.append((self.head, chunk))
                self.head += duration(chunk)
                while self.sent and self.sent[0][0] < now:
                    self.sent.popleft()

    def full(self):
        """In a pause, whether the source must wait too: always, here."""
        return True

    def hold(self):
        """A pause: what isn't heard yet will be, after it."""
        with self.changed:
            if self.paused:
                return
            self.paused = True
            now = time.monotonic_ns()
            self.queue.extendleft(reversed([chunk for start, chunk in self.sent if start >= now]))
            self.sent.clear()
            self.head = 0
            self.changed.notify_all()
        self.router.cut(self.name)

    def go(self):
        with self.changed:
            if self.paused:
                self.router.fresh.add(self.name)
            self.paused = False
            self.changed.notify_all()

    def skip(self):
        """Another track, or another place in this one: what isn't heard yet never will be."""
        with self.changed:
            self.generation += 1
            self.queue.clear()
            self.sent.clear()
            self.head = 0
            self.stale = not self.empty
            self.changed.notify_all()
        self.router.cut(self.name)

    def end(self):
        """The speakers are released, once they have what is still in the pipe."""
        self.set_playing(False)
        generation = self.generation

        def stop():
            if not self.playing and generation == self.generation:
                self.router.stop(self.name)

        timer = threading.Timer(self.END_SECONDS, stop)
        timer.daemon = True
        timer.start()

    def read(self, fd):
        """All the audio of a pipe or a connection, until its end."""
        rest, generation = b"", self.generation
        os.set_blocking(fd, True)
        while True:
            if self.stale:
                self.stale = False
                rest, generation = self.discard(fd, rest), self.generation
            # the last moment of a track is shorter than a chunk: don't keep it until the next one
            if rest and len(rest) >= relay.FRAME and not select.select([fd], [], [], 0.2)[0]:
                data = b""
            else:
                with self.changed:
                    self.empty = not self.stale and not select.select([fd], [], [], 0)[0]
                if self.empty:
                    select.select([fd], [], [])
                    with self.changed:
                        self.empty = False
                data = os.read(fd, self.CHUNK - len(rest))
                if not data:
                    return
                if self.stale:  # a skip since then: this goes with what waits
                    rest += data
                    continue
                if generation != self.generation and not self.stale:  # a skip while nothing was waiting
                    rest, data, generation = b"", data[-len(rest) % relay.FRAME :], self.generation
            rest += data
            if len(rest) == self.CHUNK or not data:
                whole = len(rest) // relay.FRAME * relay.FRAME
                audio, rest = rest[:whole], rest[whole:]
                self.feed(audio, generation)

    def discard(self, fd, rest):
        """What is in the pipe. Keeps the reading aligned on a frame."""
        waiting = array.array("i", [0])
        fcntl.ioctl(fd, termios.FIONREAD, waiting)
        dropped = len(rest)
        if waiting[0]:
            dropped += len(os.read(fd, waiting[0]))
        extra = -dropped % relay.FRAME
        while extra:
            extra -= len(os.read(fd, extra))
        return b""

    def order(self, action):
        """Sends it to the source, without waiting for the answer."""
        threading.Thread(target=self.control, args=(action,), daemon=True).start()

    def control(self, action):
        raise NotImplementedError

    def set_volume(self, percent):
        pass


pictures = {}  # the last one: url -> bytes


def jpeg(*source, data=None, scale=""):
    """A JPEG from ffmpeg, or None."""
    try:
        return subprocess.run(["ffmpeg", "-v", "error", *source, "-frames:v", "1", "-vf", f"{scale}format=yuvj420p", "-q:v", "3",
                               "-f", "mjpeg", "pipe:1"], input=data, capture_output=True, timeout=10).stdout or None
    except (OSError, subprocess.SubprocessError):
        return None


@functools.lru_cache
def no_artwork():
    return jpeg("-f", "lavfi", "-i", "color=0x2a2a2c:size=300x300")


def light(picture):
    """What the speakers take: JPEG, and not the 2 MB of a cover of 4000 pixels."""
    if len(picture) <= LIGHT_PICTURE and picture[:2] == b"\xff\xd8":
        return picture
    side = "force_original_aspect_ratio=decrease"
    return jpeg("-i", "pipe:0", data=picture, scale=f"scale='min(800,iw)':'min(800,ih)':{side},") or picture


def artwork(url):
    """The picture, or None. Kept, as several pages and the speakers ask for the same one."""
    if not url or not url.startswith(("http://", "https://", "file://")):
        return None
    if url not in pictures:
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                picture = light(response.read(1 << 24))
        except (OSError, ValueError):
            return None
        pictures.clear()
        pictures[url] = picture
    return pictures.get(url)


def ask(url, body=None, headers=None, timeout=4):
    """POST when there is a body, even an empty one."""
    data = None if body is None else json.dumps(body).encode()
    request = urllib.request.Request(url, data, {"Content-Type": "application/json", **(headers or {})})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return response.read()


def websocket(host, port, path):
    """The text messages of a WebSocket (RFC 6455), until the other side closes it."""
    with socket.create_connection((host, port), timeout=5) as connection:
        key = base64.b64encode(os.urandom(16)).decode()
        connection.sendall(f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        stream = connection.makefile("rb")
        if b" 101 " not in stream.readline():
            raise OSError("not a WebSocket")
        while stream.readline() not in (b"\r\n", b""):
            pass
        connection.settimeout(None)
        yield None  # connected
        message = b""
        while len(head := stream.read(2)) == 2:
            final, code, size = head[0] & 128, head[0] & 15, head[1] & 127
            if size > 125:
                size = struct.unpack("!H" if size == 126 else "!Q", stream.read(2 if size == 126 else 8))[0]
            if size > 1 << 22:
                raise OSError("message too long")
            body = stream.read(size)
            if code == 8:
                return
            if code == 9 and size < 126:  # ping: the same back, masked as a client must
                mask = os.urandom(4)
                connection.sendall(bytes([0x8A, 0x80 | size]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body)))
            elif code in (0, 1, 2):
                message += body
                if final:
                    yield message.decode("utf-8", "replace")
                    message = b""


class Spotify(Music):
    """Spotify Connect, by go-librespot: it writes its audio to a pipe and tells what it does."""

    name = "spotify"
    API = ("127.0.0.1", 3678)
    PIPE_BYTES = 16384  # 93 ms: what is left of the previous track after a skip
    BLOCK_BYTES = 8192  # go-librespot was waiting to write it

    def __init__(self, router, run_dir):
        super().__init__(router)
        self.pipe = run_dir / "spotify"
        self.skipping = self.ended = False

    def config(self, name):
        """config.yml: JSON is YAML too."""
        return json.dumps({
            "device_name": name, "device_type": "speaker", "bitrate": 320, "log_level": "info",
            "log_disable_timestamp": True, "audio_backend": "pipe", "audio_output_pipe": str(self.pipe),
            "audio_output_pipe_format": "s16le", "external_volume": True, "volume_steps": 100, "initial_volume": 25,
            "zeroconf_enabled": True, "zeroconf_backend": "avahi",
            "credentials": {"type": "zeroconf", "zeroconf": {"persist_credentials": True}},
            "server": {"enabled": True, "address": self.API[0], "port": self.API[1]}}, indent=1)

    def start(self):
        if not self.pipe.exists():
            os.mkfifo(self.pipe, 0o600)
        fd = os.open(self.pipe, os.O_RDWR)  # read and write: never an end of file
        if hasattr(fcntl, "F_SETPIPE_SZ"):
            fcntl.fcntl(fd, fcntl.F_SETPIPE_SZ, self.PIPE_BYTES)
        threading.Thread(target=self.read, args=(fd,), daemon=True).start()
        threading.Thread(target=self.watch, daemon=True).start()

    def discard(self, fd, rest):
        super().discard(fd, rest)
        left = self.BLOCK_BYTES
        while left and select.select([fd], [], [], 0.05)[0]:
            left -= len(os.read(fd, left))
        return b""

    def watch(self):
        while True:
            try:
                for message in websocket(*self.API, "/events"):
                    if message is None:
                        self.volume = json.loads(ask(self.url("volume")))["value"]
                        continue
                    message = json.loads(message)
                    self.event(message["type"], message.get("data") or {})
            except (OSError, ValueError, KeyError) as error:
                if not isinstance(error, ConnectionRefusedError):  # not started, or not yet
                    self.router.log("spotify", f"events lost: {error!r}")
            if self.playing or self.paused:
                self.go()
                self.end()
            time.sleep(2)

    def event(self, kind, data):
        if kind == "volume":
            self.volume = round(data["value"] * 100 / (data["max"] or 100))
            self.router.volume(self.name, self.volume)
        elif kind == "metadata":
            self.set_track({"title": data.get("name"), "artist": ", ".join(data.get("artist_names") or []),
                            "album": data.get("album_name"), "duration_ms": data.get("duration"),
                            "artwork": data.get("album_cover_url")}, data.get("position") or 0)
        elif kind == "not_playing":
            self.ended = True  # the next track follows by itself: nothing to throw away
        elif kind == "will_play":
            self.skipping = not self.ended
        elif kind == "seek":
            self.set_position(data.get("position") or 0)
            self.skip()
        elif kind in ("playing", "paused"):
            if self.skipping:
                self.skip()
            if kind == "playing" and not self.ended:
                self.router.fresh.add(self.name)
            self.skipping = self.ended = False
            self.set_playing(kind == "playing")
            self.go() if kind == "playing" else self.hold()
        elif kind in ("stopped", "inactive"):
            self.go()  # go-librespot may wait to write
            self.end()
            if kind == "inactive":
                self.track = {}

    def url(self, path):
        return "http://{}:{}/player/{}".format(*self.API, path)

    def control(self, action):
        path = {"play": "resume", "play_pause": "playpause", "previous": "prev"}.get(action, action)
        try:
            ask(self.url(path), {})
        except OSError as error:
            self.router.log("spotify", f"{action} refused: {error}")

    def set_volume(self, percent):
        self.volume = percent
        try:
            ask(self.url("volume"), {"volume": percent})
        except OSError:
            pass  # not started


class Caldera(Music):
    """Caldera Music, in its own container (see caldera/): it sends its audio, and is asked what it plays."""

    name = "caldera"
    PLAYER_PORT = 32500
    ARTWORK_PORT = 32501  # of run.py, in that container
    JOIN_BYTES = 2 * relay.RATE * relay.FRAME
    KEPT_BYTES = 5 * relay.RATE * relay.FRAME  # in a pause: 1.3 s that were not heard, and the start of what follows
    SILENCE = bytes(64 * relay.FRAME)  # music has no such run of zeros, unless it is silent too
    HEADERS = {"X-Plex-Client-Identifier": "airplay-router", "X-Plex-Device-Name": "airplay-router"}

    def __init__(self, router, port=CALDERA_PORT):
        super().__init__(router)
        self.port = port
        self.address = None
        self.command = 0
        self.joining = 0  # bytes in which the silence of a pause is still to be found
        self.silent = False  # and it has begun
        self.asked = threading.Event()  # an order was given: see at once what it changed

    def hold(self):
        """Caldera plays silence in its pauses, and one from the phone is known half a second late: that silence
        would be heard after the pause, between what was kept and the rest."""
        if self.paused:
            return
        super().hold()
        with self.changed:
            self.silent = False
            while self.queue and self.queue[-1].endswith(self.SILENCE):
                last = self.queue.pop()
                kept = len(last.rstrip(b"\0"))
                self.silent = True
                if kept:
                    self.queue.append(last[: kept + -kept % relay.FRAME])
            self.joining = self.JOIN_BYTES

    def feed(self, audio, generation=None):
        """In a pause its sound is still taken, at the pace it plays: held up, Caldera soon answers nobody any more,
        neither us nor the phone."""
        length = duration(audio)
        if self.joining > 0:
            audio = self.join(audio)
        super().feed(audio, generation)
        with self.changed:
            if self.paused:
                self.changed.wait(length / NS)

    def full(self):
        return sum(map(len, self.queue)) >= self.KEPT_BYTES

    def join(self, audio):
        if not self.paused:
            self.joining -= len(audio)
        start = 0 if self.silent else audio.find(self.SILENCE)
        if start < 0:
            return audio
        start += -start % relay.FRAME
        end = len(audio) - len(audio[start:].lstrip(b"\0"))
        end -= end % relay.FRAME
        self.silent = end == len(audio)
        if not self.silent:
            self.joining = 0
        return audio[:start] + audio[end:]

    def start(self):
        server = socket.socket()
        server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        # Small, before listening: what waits in there is heard after a pause or a skip
        server.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 16384)
        server.bind(("", self.port))
        server.listen()
        threading.Thread(target=self.accept, args=(server,), daemon=True).start()
        threading.Thread(target=self.watch, daemon=True).start()

    def accept(self, server):
        while True:
            connection, (address, _) = server.accept()
            self.router.log("caldera", f"connected from {address}")
            self.address = address
            try:
                with connection:
                    connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                    self.read(connection.fileno())
            except OSError as error:
                self.router.log("caldera", f"connection lost: {error}")
            self.address = None
            self.go()
            self.end()
            self.track = {}
            self.router.log("caldera", "disconnected")

    def player(self, path, **values):
        self.command += 1
        query = urllib.parse.urlencode({"commandID": self.command, "type": "music", **values})
        return ask(f"http://{self.address}:{self.PLAYER_PORT}/player/{path}?{query}", headers=self.HEADERS, timeout=2)

    def watch(self):
        failed = False
        while True:
            self.asked.wait(0.5)
            self.asked.clear()
            if not self.address:
                continue
            try:
                self.timeline(self.player("timeline/poll", wait=0, includeMetadata=1))
                failed = False
            except (OSError, ValueError, ElementTree.ParseError) as error:
                if not failed:
                    self.router.log("caldera", f"what it plays is unknown: {error!r}")
                failed = True
                with self.changed:
                    waiting = self.full()
                if waiting:
                    self.go()  # it plays: never stay silent for want of an answer. In a real pause, stay so
                time.sleep(1)

    def timeline(self, answer):
        found = [t for t in ElementTree.fromstring(answer).iter("Timeline") if t.get("type") == "music"]
        if not found:
            return
        line, state = found[0], found[0].get("state")
        track = line.find(".//Track")
        if track is not None and (track.get("ratingKey") or track.get("key")) != self.track.get("key"):
            self.set_track({"key": track.get("ratingKey") or track.get("key"), "title": track.get("title"),
                            "artist": track.get("originalTitle") or track.get("grandparentTitle"),
                            "album": track.get("parentTitle"), "duration_ms": int(track.get("duration") or 0),
                            "artwork": self.artwork(track)}, 0)
        self.set_playing(state in ("playing", "buffering"))
        if line.get("time"):
            self.set_position(int(line.get("time")))
        if state == "playing":
            self.go()
        elif state == "paused":
            self.hold()
        elif state == "stopped" and self.track:
            self.go()
            self.end()
            self.track = {}

    def artwork(self, track):
        thumb = track.get("thumb") or track.get("parentThumb") or track.get("grandparentThumb")
        return f"http://{self.address}:{self.ARTWORK_PORT}{thumb}" if thumb else None

    def now(self):
        now = super().now()
        if now:
            now.pop("key", None)
        return now

    def control(self, action):
        path = {"play_pause": "playPause", "next": "skipNext", "previous": "skipPrevious"}.get(action, action)
        try:
            if self.address:
                self.player("playback/" + path)
                self.asked.set()
        except OSError as error:
            self.router.log("caldera", f"{action} refused: {error}")
