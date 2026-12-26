"""Other ways in than AirPlay, for music: Spotify and Caldera, a player for Plex, each in its own container.

`Router` lets one source at a time reach the sender's container: the last one that started. While only
AirPlay is used, everything goes through as if it wasn't there.
`Music` is a source without play times: it gives them, by our clock, and the source follows this pace.
Standard library only.
"""

import array
import base64
import fcntl
import functools
import http.client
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
import resume

AIRPLAY = "airplay"
LEAD_NS = 1_300_000_000  # less than app.RELAY_LEAD: a file has no picture to wait for
START_LEAD_NS = 2_500_000_000  # speakers that were released need this to connect: nobody waits for lips here
NS = 1_000_000_000
LIGHT_PICTURE = 300_000  # bytes
MAX_PICTURE = 600_000  # bytes, in one record of the relay once in base64
CALDERA_PORT, SPOTIFY_PORT = 8093, 8094  # where their containers send their audio
CONTROLS = ("play", "pause", "play_pause", "next", "previous")


def loud(audio):
    return audio.count(0) != len(audio)


def duration(audio):
    return len(audio) // relay.FRAME * NS // relay.RATE


class Router:
    QUIET_NS = 5 * NS  # a source silent for this long starts again when it is heard, and takes over
    AWAKE_NS = 1790 * NS  # the sender keeps the speakers this long in a pause, see relay.Receiver.PAUSE_SECONDS
    RELEASE_NS = 7 * NS  # and this long after a stop
    STARTING_NS = 6 * NS  # an iPhone's sound comes this long after a button at most
    LATE_NS = 2 * NS  # and it may still tell the pause that was before that button
    LET_GO_SECONDS = 2.5  # an iPhone that hands its music over to another player stops by itself in that time
    COVER_TRIES = 4
    JUMP, TOP = 25, 88  # points, %: from so far to the top at once, it's an app that believes the volume was at 100%.
    # Caldera's own is, and the Calderas of the house tell each other: one step down from there is 94
    REST_NS, GENTLE = 3600 * NS, 20  # %: after that long without a sound nothing starts louder, be it the film of last night
    WOKEN_NS = 2 * NS
    FORGET_NS = 4 * 3600 * NS  # a speaker's button, or the phone that shows what it played, doesn't start it again after that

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
        self.starting_until = 0  # play was asked, its sound isn't there yet
        self.airplay_volume = None  # dB
        self.volume_timer = None
        self.softened = None  # dB: AirPlay's volume that was too loud to start with. The phone tells it again after each pause
        self.given = -self.REST_NS  # when AirPlay last told a volume
        self.moved = -self.REST_NS  # when the active source's slider last moved
        self.last_sound = time.monotonic_ns()
        self.woken = -self.WOKEN_NS
        self.speakers = lambda: None  # the volume they have themselves, if it is known
        forwarder.router = self

    def sounding(self):
        return time.monotonic_ns() - self.heard < self.QUIET_NS

    def wake(self, sound=False):
        """Whether it has given the volume. Needs the lock, and comes before the sound, or before the speakers connect: they get this volume then. It may have
        been turned down on them meanwhile, and the last one here may be that of a film."""
        now, volume = time.monotonic_ns(), self.forwarder.volume
        asleep = now > self.awake_until and now - self.woken > self.WOKEN_NS
        rested = now - max(self.last_sound, self.moved) > self.REST_NS
        if volume is None or not (asleep or sound and rested and volume > self.GENTLE):
            return False
        wanted, self.woken = volume, now
        if asleep and not (self.active == AIRPLAY and self.given > self.last_sound):  # else the phone's slider has just told it
            theirs = self.speakers()
            wanted = volume if theirs is None else min(volume, theirs)
        if rested:
            wanted = min(wanted, self.GENTLE)
        self.forwarder.set_percent(wanted)  # even the same one: OwnTone may have kept an older one
        if wanted == volume:
            return True
        self.log("inputs", f"starts at the volume {wanted}, not {volume}: {'a long silence' if rested else 'the speakers were turned down'}")
        if self.active == AIRPLAY:
            self.softened = self.airplay_volume
        elif self.active:
            threading.Thread(target=self.sources[self.active].set_volume, args=(wanted,), daemon=True).start()
        self.share_volume()
        return True

    def airplay_active(self):
        return self.active in (None, AIRPLAY)

    def airplay(self, order, value=None):
        """An order of the AirPlay sender. Those of a sender that isn't heard are kept for later."""
        with self.lock:
            if order == "paused" and value and time.monotonic_ns() < self.starting_until - self.STARTING_NS + self.LATE_NS:
                return
            if order == "volume":
                self.airplay_volume, self.given = value, time.monotonic_ns()
                if value == self.softened:
                    return
                self.softened = None
            elif order == "connected":
                self.wake()
                self.airplay_volume = None
            starts = order in ("connected", "session") or order == "paused" and not value
            if not self.airplay_active():
                # An iPhone that commands Caldera opens a session here too, and sends silence: only a sound takes over
                if starts:
                    self.fresh.add(AIRPLAY)
                    if not self.sounding():
                        self.forwarder.connected()  # the speakers can get ready
                return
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
            self.wake(sound)
            if sound:
                self.heard = self.last_sound = now
                self.fresh.discard(name)
            self.awake_until = now + self.AWAKE_NS
            return True

    def take(self, name):
        with self.lock:
            previous, sounding = self.active, self.sounding()
            if name == previous:
                return
            self.active, self.moved = name, -self.REST_NS
            self.fresh.discard(name)
            self.heard = time.monotonic_ns()
            self.forwarder.quiet_until = 0
            if previous:
                self.log("inputs", f"{name} takes over from {previous}")
                if sounding or self.forwarder.held():
                    self.forwarder.cut()
                self.let_go(previous)
            volume = self.airplay_volume if name == AIRPLAY else self.sources[name].volume
            if name == AIRPLAY and volume is not None:
                volume = relay.percent(volume)
            if volume is not None:
                if previous and self.forwarder.volume is not None:  # another player never makes it louder by itself
                    volume = min(volume, self.forwarder.volume)
                self.forwarder.volume = volume
                if not self.wake(sound=True):
                    self.forwarder.set_percent(volume)
                self.share_volume()
            self.forwarder.connected(begin=name != AIRPLAY)
            if name == AIRPLAY and previous:
                self.forwarder.session()

    def let_go(self, name):
        """Pauses the source that isn't heard any more. An iPhone may have handed its music over to the new one, which it
        commands now: told to pause, it would pause that one. So only if it still plays after a while."""
        if name != AIRPLAY:
            return self.source(name).order("pause")

        def check():
            if self.active != name and time.monotonic_ns() - self.sounds.get(name, -self.QUIET_NS) < NS:
                self.source(name).order("pause")

        timer = threading.Timer(self.LET_GO_SECONDS, check)
        timer.daemon = True
        timer.start()

    def source(self, name=None):
        return self.sources.get(name or self.active, self.airplay_source)

    def now(self):
        """What plays, or None."""
        source, active = self.source(), self.active or AIRPLAY
        now, moment = None, time.monotonic_ns()
        if source is self.airplay_source:  # an app may not say that it pauses: listen
            quiet = moment < self.forwarder.quiet_until or self.forwarder.held()  # paused, though the app may still send its sound
            source.set_playing(not quiet and (moment - self.heard < 2 * NS or source.says_playing))
            now = source.now()
            if now and not quiet and moment < self.starting_until:
                now["state"] = "playing"
        else:
            now = source.now()
        return now and {"source": active, **now}

    def button(self, action):
        """A button of a speaker."""
        if action != "pause" and time.monotonic_ns() - self.last_sound > self.FORGET_NS:
            self.log("inputs", f"a speaker's {action} is ignored: nothing has played for hours")
            return
        self.control(action)

    def control(self, action):
        if action not in CONTROLS:
            raise ValueError("action")
        source = self.source()
        if source is self.airplay_source:
            # The app stops the sound seconds later, or not at all if it doesn't listen: don't wait
            just_paused = time.monotonic_ns() < self.forwarder.quiet_until or self.forwarder.held()
            if action in ("next", "previous") and self.forwarder.held():
                self.forwarder.keep.drop(action)
            sounding = time.monotonic_ns() - self.heard < NS
            if action == "pause" or action == "play_pause" and sounding and not just_paused:
                self.starting_until = 0
                self.forwarder.paused(True, asked=True)
            elif action in ("play", "play_pause"):
                self.starting_until = time.monotonic_ns() + self.STARTING_NS
                self.forwarder.paused(False)
        source.order(action)

    def announce(self):
        """Tells the sender's container, and so the speakers, what plays."""
        self.told = self.began = None
        self.missing = 0  # covers that didn't come, for this track
        while True:
            time.sleep(0.5)
            with relay.going_on(self.log, "inputs"):
                if self.forwarder.ear:
                    self.forwarder.ear.plays(self.music())
                self.announce_new()

    def music(self):
        """Rather than a video: what comes from a music player, or has an album. A video over AirPlay has a title at most."""
        return not self.airplay_active() or bool(self.airplay_source.track.get("album"))

    def announce_new(self):
        now = self.now()
        source = self.source()
        if not now or not source.playing:
            return
        key = (now["source"], self.forwarder.connections, tuple(source.track.items()))
        start = time.monotonic_ns() // 1_000_000 - now["position_ms"]
        again = key == self.told and 0 < self.missing < self.COVER_TRIES
        if key == self.told and abs(start - self.began) < 2000 and not again:
            return
        if again and time.monotonic() < self.next_try:
            return
        url = source.track.get("artwork")
        picture = artwork(url)
        self.missing = 0 if picture or not url else self.missing + 1 if again else 1
        self.next_try = time.monotonic() + 3
        if self.missing:
            self.log("inputs", f"the cover doesn't come ({self.missing}/{self.COVER_TRIES})")
            if again:
                return
        self.told, self.began = key, start
        if not picture or len(picture) > MAX_PICTURE or picture[:2] != b"\xff\xd8":
            picture = no_artwork()  # without any, the speakers would keep the one of the track before
        self.forwarder.send(relay.control_record(now={
            **{k: now.get(k) for k in ("title", "artist", "album", "duration_ms", "position_ms")},
            "artwork": picture and base64.b64encode(picture).decode()}))

    def lead(self):
        return LEAD_NS if time.monotonic_ns() < self.awake_until else START_LEAD_NS

    def send(self, name, play_time, audio):
        if self.offer(name, audio):
            self.forwarder.play(play_time, audio)
            if self.forwarder.ear and self.forwarder.ear.guesses():
                self.forwarder.ear.hear(play_time, audio)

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
        """The volume that a source has now."""
        with self.lock:
            now = self.forwarder.volume
            if name != self.active or percent == now:
                return
            if percent >= self.TOP and now is not None and percent - now > self.JUMP:
                self.log("inputs", f"the volume of {name} jumps from {now} to {percent}: ignored")
                self.sources[name].set_volume(now)
                return
            self.log("inputs", f"volume {percent}, by {name}")
            self.moved = time.monotonic_ns()
            self.forwarder.set_percent(percent)
            self.share_volume()

    def adopt(self, percent):
        """The volume that was set on the speakers themselves."""
        with self.lock:
            self.log("inputs", f"volume {percent}, by the speakers")
            self.forwarder.adopt(percent)
            source = self.sources.get(self.active)
            self.share_volume()
        if source:
            source.set_volume(percent)

    def volume_for(self, name):
        """What the slider of a source shows: the volume of now. But a film is played much louder than music: for a source
        that waits meanwhile it only goes down."""
        now, own = self.forwarder.volume, self.sources[name].volume
        if now is None or name == self.active or self.music():
            return now
        return min(now, self.GENTLE if own is None else own)

    def share_volume(self):
        """A source that starts later starts at the volume of now, once it has settled."""
        if self.volume_timer:
            self.volume_timer.cancel()

        def share():
            for name, source in self.sources.items():
                if name != self.active and self.forwarder.volume is not None:
                    source.set_volume(self.volume_for(name))

        self.volume_timer = threading.Timer(1, share)
        self.volume_timer.daemon = True
        self.volume_timer.start()


class Volsync:
    """wiim-volsync (github.com/gregbny/wiim-volsync) moves the volume of a HomePod by itself, and its WiiM follows. Here
    its page is read, never written to: once that volume has settled, it is the one of the router and its sources."""

    PORT = 8089
    EVERY, STILL, QUIET = 1, 1.5, 4  # s: between two looks, for that volume to settle, and after a change here
    FOLLOWS = 15  # s: how often it is asked whether that speaker takes our volume, for the next start

    def __init__(self, router, log, follows):
        self.router, self.log = router, log
        self.follows = follows  # whether that speaker takes the router's volume
        self.address = ""
        self.ours = self.theirs = None  # (volume, since when)
        self.failed = False
        self.seen = -self.QUIET  # when it last answered
        self.followed, self.checked = False, -self.FOLLOWS

    def start(self):
        self.router.speakers = self.settled
        threading.Thread(target=self.watch, daemon=True).start()

    def settled(self):
        """The volume of that speaker, which may have been changed while nothing played here. Doesn't wait."""
        now, theirs = time.monotonic(), self.theirs
        if theirs and self.followed and now - self.seen < self.QUIET and now - theirs[1] >= self.STILL:
            return theirs[0]
        return None

    def watch(self):
        while True:
            time.sleep(self.EVERY)
            if not self.address:
                continue
            try:
                host = self.address if ":" in self.address else f"{self.address}:{self.PORT}"
                state = json.loads(ask(f"http://{host}/api/state"))["state"]
                self.look(state, time.monotonic())
                self.seen = time.monotonic()
                if self.seen - self.checked > self.FOLLOWS:
                    self.followed, self.checked = self.follows(state.get("homepod_name")), self.seen
                self.failed = False
            except Exception as error:  # whatever it answered
                if not self.failed:
                    self.log("inputs", f"wiim-volsync doesn't tell the volume: {error!r}")
                self.failed = True

    def look(self, state, now):
        ours, theirs = self.router.forwarder.volume, state.get("homepod_volume")
        if theirs is None or not state.get("homepod_connected"):
            self.theirs = None
            return
        theirs = round(theirs)
        if not self.ours or self.ours[0] != ours:
            self.ours = ours, now
        if not self.theirs or self.theirs[0] != theirs:
            self.theirs = theirs, now
        if (ours is None or abs(theirs - ours) < 2 or now - self.ours[1] < self.QUIET or now - self.theirs[1] < self.STILL
                or not self.router.sounding() or not self.follows(state.get("homepod_name"))):
            return
        self.router.adopt(theirs)
        self.ours = theirs, now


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
        self.says_playing = False  # by an app that also says when it pauses: a silence is then in the music

    def event(self, kind, values=None):
        if kind == "session":
            self.track, self.picture, self.says_playing = {}, None, False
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
        while extra and (data := os.read(fd, extra)):
            extra -= len(data)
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
            with urllib.request.urlopen(url, timeout=12) as response:
                picture = light(response.read(1 << 24))
        except (OSError, ValueError, http.client.HTTPException):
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


class Remote(Music):
    """A player in its own container, which sends its sound here. It goes on with silence in its pauses."""

    PORT = 0
    JOIN_BYTES = 2 * relay.RATE * relay.FRAME
    KEPT_BYTES = 5 * relay.RATE * relay.FRAME  # in a pause: 1.3 s that were not heard, and the start of what follows
    TAIL_BYTES = relay.RATE // 10 * relay.FRAME  # enough to know it again
    AGAIN_BYTES = 3 * relay.RATE // 2 * relay.FRAME  # where to look for it
    SILENCE = bytes(64 * relay.FRAME)  # music has no such run of zeros, unless it is silent too

    def __init__(self, router, port=None):
        super().__init__(router)
        self.port = self.PORT if port is None else port
        self.address = None
        self.joining = 0  # bytes in which the silence of a pause is still to be found
        self.silent = False  # and it has begun
        self.tail = b""  # the last sound it sent
        self.again = None  # after a pause in which it went back a little: what it sends, until that sound is found

    def went_back(self):
        """In a pause: some of what it has already sent comes again after it."""
        import numpy  # noqa: F401 now rather than when each moment counts
        with self.changed:
            if self.paused:
                self.again = b""

    def skip(self):
        with self.changed:
            self.tail, self.again = b"", None
        super().skip()

    def hold(self):
        """The pause may be known late: its silence would be heard after it, between what was kept and the rest."""
        if self.paused:
            return
        super().hold()
        with self.changed:
            self.silent, self.again = False, None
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
        with self.changed:
            if self.again is not None and audio.strip(b"\0"):
                audio = self.find(audio)
        if kept := len(audio.rstrip(b"\0")):
            self.tail = (self.tail + audio[: kept + -kept % relay.FRAME])[-self.TAIL_BYTES :]
        with self.changed:
            while len(audio) > self.CHUNK and (generation is None or generation == self.generation):
                self.queue.append(audio[: self.CHUNK])
                audio = audio[self.CHUNK :]
        super().feed(audio, generation)
        with self.changed:
            if self.paused:
                self.changed.wait(length / NS)

    def full(self):
        return sum(map(len, self.queue)) >= self.KEPT_BYTES

    def find(self, audio):
        """What comes after the sound that was the last one before the pause: nothing is lost, nothing comes twice."""
        self.again += audio
        found = resume.after(self.tail, self.again)
        if found is None and len(self.again) < self.AGAIN_BYTES:
            return b""
        audio, self.again = self.again[found or 0 :], None
        if found is None:
            self.router.log(self.name, "the end of the sound before the pause doesn't come again")
        return audio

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
        self.port = server.getsockname()[1]
        threading.Thread(target=self.accept, args=(server,), daemon=True).start()

    def accept(self, server):
        while True:
            connection, (address, _) = server.accept()
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            with relay.going_on(self.router.log, self.name):
                self.serve(connection, address)

    def serve(self, connection, address):
        raise NotImplementedError


class Spotify(Remote):
    """Spotify Soloist, in its own container (see spotify/). Two connections come from there: the sound, in pieces with
    a serial, and what it plays, one JSON object per line, on which the orders go back."""

    name = "spotify"
    PORT = SPOTIFY_PORT
    AUDIO = struct.Struct("!QI")  # serial, length

    def __init__(self, router, port=None):
        super().__init__(router, port)
        self.serial = 0  # the sound of a lower one must not be heard any more
        self.link = None
        self.sending = threading.Lock()
        self.told = {}

    def status(self):
        """For the page: what remains to be done, and where."""
        return self.link and {"step": self.told.get("step"), "page": f"http://{self.address}:{self.told.get('port')}/"}

    def serve(self, connection, address):
        threading.Thread(target=self.talk, args=(connection, address), daemon=True).start()

    def talk(self, connection, address):
        try:
            with connection, connection.makefile("rb") as stream:
                kind = stream.readline(16)
                if kind == b"SOUND\n":
                    self.listen(stream)
                elif kind == b"STATE\n":
                    self.follow(connection, stream, address)
        except (OSError, ValueError, KeyError, TypeError) as error:
            self.router.log("spotify", f"connection lost: {error!r}")

    def listen(self, stream):
        while len(head := stream.read(self.AUDIO.size)) == self.AUDIO.size:
            serial, size = self.AUDIO.unpack(head)
            if size > 1 << 16 or size % relay.FRAME:
                raise ValueError("not sound")
            audio = stream.read(size)
            self.jump(serial)
            if serial == self.serial and len(audio) == size:
                self.feed(audio)

    def feed(self, audio, generation=None):
        if not self.track and not loud(audio):  # stopped: its silence must not keep the speakers
            time.sleep(duration(audio) / NS)
        else:
            super().feed(audio, generation)

    def jump(self, serial):
        with self.changed:
            if serial > self.serial:
                first, self.serial = not self.serial, serial
                if not first:
                    self.skip()

    def follow(self, connection, stream, address):
        self.address, self.link = address, connection
        self.router.log("spotify", f"connected from {address}")
        try:
            for line in stream:
                if self.link is connection:
                    self.tell(json.loads(line))
        finally:
            if self.link is connection:  # not already another one
                self.link = None
                self.tell({"state": "stopped"})
                self.router.log("spotify", "disconnected")

    def tell(self, now):
        self.told = now
        self.jump(now.get("serial") or 0)
        if now.get("volume") is not None and now["volume"] != self.volume:
            self.volume = now["volume"]
            self.router.volume(self.name, self.volume)
        state = now["state"]
        if state == "stopped":
            if self.track:
                self.track = {}
                self.go()
                self.end()
            return
        if now["track"] != self.track:
            self.set_track(now["track"], now["position_ms"])
        if state == "playing":
            if not self.playing:
                self.router.fresh.add(self.name)
            self.set_playing(True)
            self.go()
        else:
            self.set_playing(False)
            self.hold()
        self.set_position(now["position_ms"])

    def send(self, **order):
        with self.sending:
            try:
                if self.link:
                    self.link.sendall(json.dumps(order).encode() + b"\n")
            except OSError as error:
                self.router.log("spotify", f"{order} can't be sent: {error}")

    def control(self, action):
        self.send(command=action)

    def set_volume(self, percent):
        self.volume = percent
        self.send(command="set_volume", volume=percent)


class Caldera(Remote):
    """Caldera Music, in its own container (see caldera/): it sends its audio, and is asked what it plays."""

    name = "caldera"
    PLAYER_PORT = 32500
    PORT = CALDERA_PORT
    ARTWORK_PORT = 32501  # of run.py, in that container
    BACK_MS = 800  # it forgets the 250 ms it had ready at each pause, and starts up to 200 ms after the place it is given
    HEADERS = {"X-Plex-Client-Identifier": "airplay-router", "X-Plex-Device-Name": "airplay-router"}

    def __init__(self, router, port=None):
        super().__init__(router, port)
        self.command = 0
        self.ordered = None  # who moved its slider last, for the log
        self.asked = threading.Event()  # an order was given: see at once what it changed

    def start(self):
        super().start()
        threading.Thread(target=self.watch, daemon=True).start()
        threading.Thread(target=self.watch_volume, daemon=True).start()

    def accept(self, server):
        relay.Turns(self.serve, self.skip).accept(server)

    def serve(self, connection, address):
        self.router.log("caldera", f"connected from {address}")
        self.address = address
        self.stale = False  # that was for the last connection
        try:
            with connection:
                self.read(connection.fileno())
        except Exception as error:
            self.router.log("caldera", f"connection lost: {error!r}")
        self.address = None
        self.go()
        self.end()
        self.track = {}
        self.router.log("caldera", "disconnected")

    def player(self, path, **values):
        self.command += 1
        query = urllib.parse.urlencode({"commandID": self.command, "type": "music", **values})
        return ask(f"http://{self.address}:{self.PLAYER_PORT}/player/{path}?{query}", headers=self.HEADERS, timeout=2)

    def ask_volume(self, **values):
        """See caldera/front.py: Caldera's slider is the speakers' volume."""
        answer = json.loads(ask(f"http://{self.address}:{self.ARTWORK_PORT}/volume?{urllib.parse.urlencode(values)}", timeout=15))
        self.ordered = answer.get("by")
        return answer["volume"]

    def watch_volume(self):
        known = None
        while True:
            if not self.address:
                known = None
                time.sleep(0.5)
                continue
            try:
                if known is None and self.router.forwarder.volume is not None:  # it has just come: the speakers' one is right
                    self.ask_volume(set=self.router.volume_for(self.name))
                before = known
                known = self.volume = self.ask_volume(**({} if known is None else {"known": known}))
                if known != before and self.ordered:
                    self.router.log("caldera", f"its volume is {known} ({self.ordered})")
                self.router.volume(self.name, known)
            except Exception:  # an older container, or none any more
                known = None
                time.sleep(5)

    def set_volume(self, percent):
        self.volume = percent
        try:
            if self.address:
                self.ask_volume(set=percent)
        except Exception as error:
            self.router.log("caldera", f"it can't be told the volume: {error!r}")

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
            except Exception as error:  # whatever it answered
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
        elif state == "paused" and not self.paused:
            self.hold()
            if self.tail and line.get("time"):
                try:
                    self.player("playback/seekTo", offset=max(0, int(line.get("time")) - self.BACK_MS))
                    self.went_back()
                except OSError as error:
                    self.router.log("caldera", f"it can't go back, a moment of the music will be missing: {error}")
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
