"""airplay-router: a virtual AirPlay speaker that measures the sender's lead time and relays its audio.

Runs the AirPlay 2 receiver (dbus, avahi, nqptp, a patched shairport-sync), collects the timing
events it sends, and serves the results on a small web page. With SENDER set, the audio also goes to
the sender's container (see relay.py and sender.py). Standard library only.
"""

import http.client
import json
import os
import re
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import zlib
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import ear
import inputs
import keep
import relay

VERSION = os.environ.get("VERSION", "dev")
PORT = int(os.environ.get("PORT") or 8091)
AIRPLAY_PORT = int(os.environ.get("AIRPLAY_PORT") or 7000)
NAME = (os.environ.get("NAME") or "Maison").removesuffix(" (test)")  # its default was once "Maison (test)"
DATA_DIR = Path(os.environ.get("DATA_DIR", "/data"))
RUN_DIR = Path(os.environ.get("RUN_DIR", "/run/probe"))
HERE = Path(__file__).parent
SENDER = os.environ.get("SENDER", "").strip()  # address of the sender's container
# What we say we are: iPhones and Macs choose the icon by it. The first one is what shairport-sync says by default.
MODELS = {"speaker": "ShairportSync", "homepod": "AudioAccessory6,1", "homepod_mini": "AudioAccessory5,1", "airport": "AirPort10,115"}
# The sender's pages and orders, for our page: one address is enough to set everything
SENDER_GET, SENDER_POST = ("/api/state", "/report.txt"), ("/api/speaker", "/api/sound", "/api/profile")
# Seconds: how long before its play time the audio goes to the sender. A Mac or an iPhone sends it 2 s before: what is left
# is the time to ask again for what the network lost, twice. The rest is for the sound of a film, see listener.py
RELAY_LEAD = 1.5

BUCKET_MS = 5  # width of the lead time histogram's buckets
CRAZY_MS = 20_000  # beyond this the clocks are not in step yet: not a measurement
MAX_SESSIONS = 100
MAX_ANNOUNCED_MS = 5000
# Lead the relay needs: about 250 ms for a wired sender, plus room for Wi-Fi speakers.
GOOD_MS = 500
TIGHT_MS = 300
START_SECONDS = 2  # a start that has not built up its lead by then never will
GAP_SECONDS = 1  # longer than this without a packet while playing is a hole in the stream
EARLY_MS = 7000  # after a pause, a lead of just under 6 seconds is normal
# A pause as heard in a realtime stream: this long without any sound, right after a loud one. A song
# that ends fades first, and its end is known.
SILENCE_SECONDS = 0.2
SILENCE_AFTER = 600  # peak, of 32767, in the 0.3 s before: an iPhone fades out in that time
TRACK_END_SECONDS = 6
JUMP_MS = 500  # a lead that changes by more than this from one packet to the next is odd

# Avahi claims the reverse name of its address for itself alone, so two of them (the host's and
# ours) can't share one IP address: ours would change its name for ever and never announce.
CONFLICT_HELP = (
    "another mDNS service owns this IP address, so the speaker can't be announced: "
    "give the container its own IP address (Unraid: network type Custom: br0)"
)


def volsync_address(text):
    text = str(text).strip()
    if text and not re.fullmatch(r"[A-Za-z0-9.-]{1,80}(:[0-9]{1,5})?", text):
        raise ValueError("volsync")
    return text


def percentile(histogram, fraction):
    """The lead time (ms) below which `fraction` of the packets are."""
    total = sum(histogram.values())
    if not total:
        return None
    wanted, seen = fraction * total, 0
    for bucket in sorted(histogram):
        seen += histogram[bucket]
        if seen >= wanted:
            return bucket * BUCKET_MS
    return None


def default_route_interface(routes):
    """The interface of the IPv4 default route with the lowest metric (/proc/net/route).

    Unraid's shim-* interfaces only link the host to its containers: they come last.
    """
    best = None
    for line in routes.splitlines()[1:]:
        fields = line.split()
        if len(fields) > 7 and fields[1] == "00000000" and fields[7] == "00000000":
            metric = (fields[0].startswith("shim-"), int(fields[6]))
            if best is None or metric < best[0]:
                best = (metric, fields[0])
    return best[1] if best else None


class Wire:
    """The TCP headers of the control connections, to tell a lost request from an unanswered one.

    Headers only: the content is neither read nor kept.
    """

    FULL = 1000  # bytes: a packet of something long

    def __init__(self, port):
        self.port = port
        self.full = 0  # how many of them in a row
        self.lines = deque(maxlen=1500)
        self.flows = {}  # (address, port) of the sender -> [its first seq, ours, its next, ours]
        self.audio = deque(maxlen=900)  # [second, sender, kB]: a buffered stream's audio is on TCP

    def frame(self, data, now):
        """Takes an Ethernet frame; keeps a line if it is of a control connection."""
        if len(data) < 34 or data[12:14] != b"\x08\x00" or data[23] != 6:
            return  # not TCP over IPv4
        ip = (data[14] & 15) * 4
        if len(data) < 14 + ip + 20:
            return
        length = struct.unpack("!H", data[16:18])[0]
        tcp = data[14 + ip :]
        source, target, seq, ack, offset, flags, window = struct.unpack("!HHLLBBH", tcp[:16])
        if self.port not in (source, target):
            return self.other(data[26:30], data[30:34], source, target, flags, length - ip - (offset >> 4) * 4, now)
        ours = source == self.port  # sent by us
        address = data[30:34] if ours else data[26:30]
        key = address, target if ours else source
        size = length - ip - (offset >> 4) * 4
        if key not in self.flows and len(self.flows) >= 200:
            self.flows.pop(next(iter(self.flows)))
        flow = self.flows.setdefault(key, [None, None, 0, 0])
        if flags & 2:  # SYN: a new connection
            flow[ours], flow[2 + ours] = seq, 0
        for side, value in ((ours, seq), (not ours, ack)):  # numbers from the start of the flow
            if flow[side] is None:
                flow[side] = value
        start = (seq - flow[ours]) % 2**32
        again = size > 0 and start < flow[2 + ours]
        if size > 0 and start < 2**31:
            flow[2 + ours] = max(flow[2 + ours], start + size)
        names = "".join(name for bit, name in ((2, "S"), (1, "F"), (4, "R")) if flags & bit)
        if size >= self.FULL and not flags & 7:  # a picture is 1.5 MB: its thousand lines would push out all the rest
            self.full += 1
            if self.full > 3:
                return
        elif size:
            self.full = 0
        elif self.full > 3 and not flags & 7:
            return  # an acknowledgement in the middle of it
        clock = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"
        self.lines.append(
            f"{clock} {socket.inet_ntoa(address)}:{key[1]} {'<-' if ours else '->'}"
            f" {names or '-'} seq={start} len={size} ack={(ack - flow[not ours]) % 2**32}"
            f" win={window}{' AGAIN' if again else ''}"
        )

    def other(self, source_address, target_address, source, target, flags, size, now):
        """The sender's other connections (events, audio): when they open and close, and how much
        audio comes each second. A sender that goes quiet may still be sending audio, or not."""
        if {source, target} & {PORT, relay.RELAY_PORT}:
            return
        senders = {address for address, _ in self.flows}
        ours = target_address in senders
        if not ours and source_address not in senders:
            return
        address, port = (target_address, source) if ours else (source_address, target)
        if flags & 7:  # SYN, FIN or RST
            names = "".join(name for bit, name in ((2, "S"), (1, "F"), (4, "R")) if flags & bit)
            clock = time.strftime("%H:%M:%S", time.localtime(now)) + f".{int(now * 1000) % 1000:03d}"
            self.lines.append(f"{clock} {socket.inet_ntoa(address)} {'<-' if ours else '->'} {names} our port {port}")
        if size > 0 and not ours:
            if not self.audio or self.audio[-1][:2] != [int(now), address]:
                self.audio.append([int(now), address, 0])
            self.audio[-1][2] += size / 1000

    def audio_lines(self):
        return [f"{time.strftime('%H:%M:%S', time.localtime(second))} {socket.inet_ntoa(address)} {size:.1f}"
                for second, address, size in list(self.audio)]

    def listen(self, add_log):
        try:
            tap = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(3))
        except (AttributeError, OSError) as error:
            return add_log("probe", f"the control connections can't be watched: {error!r}")

        def loop():
            while True:
                try:
                    self.frame(tap.recv(128), time.time())
                except (OSError, struct.error) as error:
                    add_log("probe", f"frame ignored: {error!r}")
                    time.sleep(0.1)

        threading.Thread(target=loop, daemon=True).start()


class Silence:
    """Finds where the sound of a realtime stream stops at once, as it arrives: 2 s before it is heard."""

    def __init__(self):
        self.peaks = deque(maxlen=60)  # (time, peak) of the last sounds
        self.since = None
        self.told = False

    def packet(self, peak, now):
        """The peaks before the silence, by 50 ms, when there has just been enough of it, or None."""
        if peak:
            self.peaks.append((now, peak))
            self.since, self.told = None, False
            return None
        if self.since is None:
            self.since = now
        if self.told or now - self.since < SILENCE_SECONDS or not self.peaks:
            return None
        self.told = True
        end = self.peaks[-1][0]
        before = [max((p for at, p in self.peaks if i * 0.05 <= end - at < (i + 1) * 0.05), default=0) for i in range(6)]
        self.peaks.clear()
        return before[::-1]


class Session:
    """One stream from one sender, from its SETUP to the next one."""

    def __init__(self, number, label, announced, stream_type, sender):
        self.number = number
        self.label = label
        self.announced = announced
        self.type = stream_type
        self.sender = sender
        self.stream = {}
        self.started = time.time()
        self.last_packet = None
        self.sender_latency = None  # ms, as stated by a realtime sender
        self.histogram = {}
        self.starts = []  # lead of the first packet after each start of play
        self.ready = []  # ms from there to the first packet with a good lead, None if never
        self.waiting_start = True
        self.start_time = None  # set while a start builds up its lead
        self.minimum = None
        self.last = None
        self.packets = 0
        self.ignored = 0
        self.early = []  # leads too long to be measured: the player holds the audio back
        self.gaps = []  # seconds without a packet while playing
        self.asked = self.holes = 0  # packets lost on the way: asked again, never come (the sound jumps over 8 ms each time)
        self.burst = None  # of these, not in the log yet: [since, asked, holes]
        self.cut = False  # the connection ended while playing
        self.play_time = None  # start of play, on the probe's clock; None when paused
        self.packet_time = None  # last packet since then
        self.played = False
        self.silence = Silence()
        self.players = {}  # what the source's MediaRemote messages say: app -> its playback state
        self.paused = False  # as these messages say, for a realtime stream
        self.silent = stream_type == 103  # a buffered stream that never got the order to play

    def play(self, now):
        self.waiting_start = True
        self.played, self.silent = True, False
        self.play_time, self.packet_time = now, None

    def pause(self):
        self.play_time = self.packet_time = None

    def end(self):
        self.cut = self.play_time is not None
        self.pause()

    def oddity(self, lead, now, rtp):
        """What to log about this packet: a hole in the stream or a jump of the lead."""
        previous, self.packet_time = self.packet_time, now
        if previous is None or self.last is None:
            return None
        gap = now - previous
        if gap > GAP_SECONDS:
            if self.play_time is not None:  # a realtime stream doesn't say when it is paused
                self.gaps.append(round(gap, 1))
        elif abs(lead - self.last) <= JUMP_MS or self.start_time is not None:
            return None
        return f"lead {self.last:.0f} -> {lead:.0f} ms after {gap:.2f} s without a packet, rtp {rtp}"

    def packet(self, lead, now):
        if abs(lead) > CRAZY_MS:
            self.ignored += 1
            return
        self.packets += 1
        self.last_packet = time.time()
        self.last = lead
        if self.waiting_start:
            self.waiting_start = False
            self.start_time = now
            self.starts.append(round(lead))
        if self.start_time is not None:
            # A buffered stream starts at once and builds up its lead while it plays: that is
            # measured on its own, not mixed with the lead it has later.
            elapsed = now - self.start_time
            if lead >= GOOD_MS:
                self.ready.append(round(elapsed * 1000))
            elif elapsed >= START_SECONDS:
                self.ready.append(None)
            else:
                return
            self.start_time = None
        self.minimum = lead if self.minimum is None else min(self.minimum, lead)
        bucket = int(lead // BUCKET_MS)
        self.histogram[bucket] = self.histogram.get(bucket, 0) + 1

    def lost(self, asked, holes, now):
        self.asked, self.holes = self.asked + asked, self.holes + holes
        since, before, more = self.burst or (now, 0, 0)
        self.burst = since, before + asked, more + holes

    def losses(self, now):
        """What to log about them: one line for those of 5 seconds."""
        if not self.burst or now - self.burst[0] < 5:
            return None
        (_, asked, holes), self.burst = self.burst, None
        return f"packets lost by the network in the last 5 s: asked again {asked}, missing in the sound {holes} ({holes * 8} ms)"

    def usable(self):
        """The lead the relay can count on once started: all but the latest 1 % of packets."""
        return percentile(self.histogram, 0.01)

    def verdict(self):
        if self.silent and not self.packets:
            return "noplay"
        if self.played and not self.packets and (self.early or self.play_time is None):
            return "stuck"
        usable = self.usable()
        if usable is None or sum(self.histogram.values()) < 200:
            return "wait"
        return "good" if usable >= GOOD_MS else "tight" if usable >= TIGHT_MS else "bad"

    def as_dict(self):
        return {
            "number": self.number,
            "label": self.label,
            "announced": self.announced,
            "type": {96: "realtime", 103: "buffered"}.get(self.type, str(self.type)),
            "sender": self.sender,
            "stream": self.stream,
            "started": self.started,
            "last_packet": self.last_packet,
            "sender_latency": self.sender_latency,
            "median": percentile(self.histogram, 0.5),
            "minimum": None if self.minimum is None else round(self.minimum),
            "last": None if self.last is None else round(self.last),
            "starts": self.starts[-20:],
            "ready": self.ready[-20:],
            "usable": self.usable(),
            "verdict": self.verdict(),
            "packets": self.packets,
            "ignored": self.ignored,
            "asked": self.asked,
            "holes": self.holes,
            "early": self.early[-20:],
            "gaps": self.gaps[-20:],
            "cut": self.cut,
        }


PAGE_FILES = {"/speakers.mjs": ("speakers.mjs", "text/javascript"), "/meters.mjs": ("meters.mjs", "text/javascript"), "/style.css": ("style.css", "text/css"),
              "/icon.png": ("icon.png", "image/png")}


class Probe:
    """All the measurements, and the settings of the test."""

    FILES = PAGE_FILES

    def __init__(self, data_dir, run_dir):
        self.lock = threading.Lock()
        self.clock = time.monotonic
        self.file = data_dir / "sessions.json"
        self.latency_file = run_dir / "latency_ms"
        self.announced = 0
        self.label = ""
        self.past = []  # finished sessions, as dictionaries
        self.current = None
        self.senders = {}  # connection number -> what the sender says about itself
        self.tellers = set()  # connections that say when they pause
        self.log = deque(maxlen=1000)
        self.wire = Wire(AIRPLAY_PORT)
        self.forwarder = relay.Forwarder(SENDER, self.add_log) if SENDER else None
        self.router = inputs.Router(self.forwarder, self.add_log, run_dir) if SENDER else None
        self.volsync = inputs.Volsync(self.router, self.add_log, self.follows) if SENDER else None
        self.keep = keep.Keep(self.forwarder, self.router.airplay_source, self.add_log, run_dir / "keep") if SENDER else None
        self.inputs_file = data_dir / "inputs.json"
        self.ear = ear.Ear(os.environ.get("PLEX_URL", "").strip(), os.environ.get("PLEX_TOKEN", "").strip(), self.add_log)
        self.films = False  # recognise the films
        self.replace = self.evening = self.upmix = self.upmix_music = False  # and play their 5.1, with the loud parts held back
        self.bass = 0.0  # dB, in the films
        self.strength = 60  # %, of a 5.1 made out of the stereo: how far it goes from the stereo
        self.silence = False  # a realtime stream that goes silent at once is paused
        self.services = None
        self.name, self.model = NAME, "speaker"
        self.load()
        self.write_latency()
        if self.forwarder:
            self.forwarder.name = self.name

    def load(self):
        try:
            saved = json.loads(self.inputs_file.read_text())
            self.films, self.silence, self.replace, self.evening, self.upmix, self.upmix_music = (
                saved.get(k) is True for k in ("films", "silence", "replace", "evening", "upmix", "upmix_music"))
            if self.volsync:
                self.volsync.address = volsync_address(saved.get("volsync", ""))
            if type(saved.get("bass")) in (int, float):
                self.bass = max(-12.0, min(6.0, float(saved["bass"])))
            if type(saved.get("strength")) is int:
                self.strength = max(10, min(100, saved["strength"]))
            if saved.get("model") in MODELS:
                self.model = saved["model"]
            if type(saved.get("name")) is str and saved["name"].strip():
                self.name = saved["name"].strip()[:40]
            if self.keep:
                self.keep.switch(saved.get("keep") is True)
        except (OSError, ValueError, AttributeError):
            pass
        try:
            saved = json.loads(self.file.read_text())
            self.announced = int(saved["announced"])
            self.label = str(saved["label"])
            self.past = list(saved["sessions"])
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as error:
            self.add_log("probe", f"{self.file} can't be read, starting afresh: {error!r}")

    def save(self):
        sessions = self.all_sessions()
        self.inputs_file.write_text(json.dumps({"films": self.films, "silence": self.silence, "keep": self.keeps(),
                                               "replace": self.replace, "evening": self.evening, "upmix": self.upmix, "upmix_music": self.upmix_music,
                                               "volsync": self.volsync.address if self.volsync else "", "strength": self.strength, "bass": self.bass, "model": self.model,
                                               **({"name": self.name} if self.name != NAME else {})}))
        temporary = self.file.with_suffix(".tmp")
        temporary.write_text(
            json.dumps({"announced": self.announced, "label": self.label, "sessions": sessions})
        )
        temporary.replace(self.file)

    def write_latency(self):
        temporary = self.latency_file.with_suffix(".tmp")
        temporary.write_text(f"{self.announced}\n")
        temporary.replace(self.latency_file)

    def add_log(self, source, line):
        self.log.append(f"{time.strftime('%H:%M:%S')} {source}: {line}")
        print(f"{source}: {line}", flush=True)

    def keeps(self):
        return bool(self.keep and self.keep.on)

    def all_sessions(self):
        c = self.current
        current = [c.as_dict()] if c and (c.packets or c.played or c.silent) else []
        return (self.past + current)[-MAX_SESSIONS:]

    def event(self, event):
        if self.router and event["ev"] == "sender":
            self.router.airplay("connected")
        elif self.router and event["ev"] == "session":
            if self.keep:
                self.keep.session(event["type"])
            self.router.airplay("session")
            self.router.airplay_source.event("session")
        elif self.router and event["ev"] == "volume":
            self.router.airplay("volume", event["db"])
        elif event["ev"] in ("now", "artwork"):  # not in the log: it is nobody's business
            if self.router:
                self.router.airplay_source.event(event["ev"], event.get("values"))
                if event["ev"] == "now" and self.keep:
                    self.keep.told(event["values"])
            elif os.environ.get("PROBE_LOG_TITLES"):  # for the tests
                self.add_log("event", json.dumps(event, ensure_ascii=False))
            return
        kind, connection = event["ev"], event["conn"]
        if self.router and self.current and self.current.connection == connection:
            if self.keep:
                self.keep.event(event)
            if kind in ("pause", "play"):  # orders of a buffered stream
                self.router.airplay_source.says_playing = kind == "play"
                self.router.airplay("paused", kind == "pause")
            elif kind == "teardown" and self.current.type == 96 and self.keep and self.keep.since:
                pass  # an iPhone closes its stream at each pause
            elif kind == "teardown" or kind == "flush" and event["now"]:
                self.router.airplay("cut")
            elif kind == "end":
                self.router.airplay("stop")
            if kind in ("teardown", "end"):
                self.router.airplay_source.says_playing = False
        with self.lock:
            if kind == "command" and event["state"] in (1, 2, 3):
                self.playback_state(connection, event["state"])
            if (kind == "mrp" and event["type"] == 4 and event["state"] > 0  # some only tell the title
                    and self.current and self.current.connection == connection):
                self.player_state(event["player"], event["state"])
            if kind in ("resend", "hole"):
                if self.current and self.current.connection == connection:
                    self.current.lost(event.get("count", 0), int(kind == "hole"), self.clock())
                return
            if kind == "packet":
                if self.current and self.current.connection == connection:
                    now = self.clock()
                    if losses := self.current.losses(now):
                        self.add_log("probe", f"#{self.current.number}: {losses}")
                    if abs(event["lead"]) <= CRAZY_MS:
                        oddity = self.current.oddity(event["lead"], now, event.get("rtp"))
                        if oddity:
                            self.add_log("probe", f"#{self.current.number}: {oddity}")
                    self.current.packet(event["lead"], now)
                    if self.current.type == 96 and event.get("peak", -1) >= 0:
                        self.heard(event["peak"], now)
                return
            if kind == "sender":
                self.senders = {connection: event["values"]}
            elif kind == "session" and event["type"] in (96, 103):
                self.past = self.all_sessions()
                number = self.past[-1]["number"] + 1 if self.past else 1
                self.current = Session(
                    number,
                    self.label,
                    event["announced"],
                    event["type"],
                    self.senders.get(connection, {}),
                )
                self.current.connection = connection
                self.save()
            elif self.current and self.current.connection == connection:
                if kind == "stream":
                    self.current.stream = event["values"]
                elif kind == "sender_latency" and event["rate"]:
                    self.current.sender_latency = round(event["frames"] * 1000 / event["rate"])
                elif kind == "play":
                    self.current.play(self.clock())
                elif kind == "early":
                    if event["lead"] > EARLY_MS:
                        self.current.early.append(round(event["lead"]))
                elif kind in ("pause", "teardown"):
                    self.current.pause()
                    self.save()
                elif kind == "end":
                    self.current.end()
                    self.save()
            self.add_log("event", json.dumps(event, ensure_ascii=False))

    def playback_state(self, connection, state):
        """1 playing, 2 paused, 3 stopped. A buffered stream has its own order to pause."""
        c = self.current
        if self.router and c and c.connection == connection and c.type == 96:
            self.router.airplay("paused", state != 1)

    def player_state(self, player, state):
        """The same from the MediaRemote session. It tells the state of each app of the source, and
        may repeat it: only the pause of one that was playing counts."""
        c = self.current
        before, c.players[player] = c.players.get(player), state
        if not self.router or c.type != 96 or state == before:
            return
        if state == 1:
            self.router.airplay_source.says_playing = c.connection in self.tellers
        if state == 2 and before == 1:
            c.paused = True
            self.tellers.add(c.connection)
            self.router.airplay_source.says_playing = False
            self.add_log("probe", "the source says that it pauses")
            self.router.airplay("paused", True)
        elif state == 1 and c.paused:
            c.paused = False
            self.router.airplay("paused", False)

    def heard(self, peak, now):
        c = self.current
        before = c.silence.packet(peak, now)
        if not before or c.paused:
            return
        # The source's own message comes later, when the pause is heard: see Forwarder.paused()
        pause = (self.silence and self.router and max(before) >= SILENCE_AFTER
                 and not self.router.airplay_source.ends_soon(TRACK_END_SECONDS))
        self.add_log("probe", f"#{c.number}: silence after {before}{', taken for a pause' if pause else ''}")
        if pause:
            self.router.airplay("paused", True)

    def identity(self, values):
        """Another name or icon in the AirPlay menus: shairport-sync tells them when it starts."""
        name, model = values.get("name", self.name), values.get("model", self.model)
        if type(name) is not str or model not in MODELS:
            raise ValueError("name or model")
        name = " ".join(name.split())[:40] or NAME
        if (name, model) == (self.name, self.model):
            return
        with self.lock:
            self.name, self.model = name, model
            self.save()
        write_receiver_config(name, model)
        self.add_log("probe", f"now called {name}, with the icon of a {model}")
        if self.forwarder:
            self.forwarder.rename(name)
        if self.services and "shairport" in self.services.processes:
            self.services.processes["shairport"].terminate()  # it is started again

    def follows(self, name):
        """Whether that speaker is chosen, and takes the volume of the router."""
        status, body, _ = self.pass_on("/api/state")
        return status == 200 and any(s["name"] == name and s["chosen"] and s["follow"] for s in json.loads(body)["speakers"] or [])

    def pass_on(self, path, values=None):
        """An answer of the sender's container, for our page: its status, body and type."""
        if not SENDER or path not in (SENDER_GET if values is None else SENDER_POST):
            return 404, b'{"error": "not found"}', "application/json"
        address = SENDER if ":" in SENDER else f"{SENDER}:{PORT}"
        data = None if values is None else json.dumps(values).encode()
        request = urllib.request.Request(f"http://{address}{path}", data, {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=5 if values is None else 20) as response:
                return response.status, response.read(), response.headers.get_content_type()
        except urllib.error.HTTPError as error:
            return error.code, error.read(), "application/json"
        except (OSError, http.client.HTTPException) as error:
            return 502, json.dumps({"error": f"the sender doesn't answer: {error}"}).encode(), "application/json"

    def settings(self, values):
        if "volsync" in values and self.volsync:
            self.volsync.address = volsync_address(values["volsync"])
        self.identity(values)
        with self.lock:
            if "announced" in values:
                announced = values["announced"]
                if type(announced) is not int or not 0 <= announced <= MAX_ANNOUNCED_MS:
                    raise ValueError("announced")
                self.announced = announced
                self.write_latency()
            if "label" in values:
                if not isinstance(values["label"], str):
                    raise ValueError("label")
                self.label = values["label"].strip()[:80]
                if self.current and not self.current.label:  # named late
                    self.current.label = self.label
            self.save()

    def post(self, path, values):
        if path == "/api/settings":
            self.settings(values)
        elif path == "/api/clear":
            self.clear()
        elif path == "/api/control" and self.router:
            self.router.control(values.get("action"))
        elif path == "/api/inputs" and self.router and any(
                type(values.get(k)) is bool for k in ("films", "silence", "keep", "replace", "evening", "upmix", "upmix_music")) | ("bass" in values or "strength" in values):
            with self.lock:
                if "bass" in values:
                    if type(values["bass"]) not in (int, float) or not -12 <= values["bass"] <= 6:
                        raise ValueError("bass")
                    self.bass = float(values["bass"])
                if "strength" in values:
                    if type(values["strength"]) is not int or not 10 <= values["strength"] <= 100:
                        raise ValueError("strength")
                    self.strength = values["strength"]
                for k in ("films", "silence", "replace", "evening", "upmix", "upmix_music"):
                    if type(values.get(k)) is bool:
                        setattr(self, k, values[k])
                if type(values.get("keep")) is bool and self.keep:
                    self.keep.switch(values["keep"])
                self.save()
            self.tell_ear()
        else:
            return False
        return True

    def tell_ear(self):
        self.ear.set(replace=self.replace, evening=self.evening, bass=self.bass, strength=self.strength)
        self.ear.upmix_music = self.upmix_music
        if (self.films, self.upmix) != (self.ear.on, self.ear.upmix):
            self.ear.switch(self.films, self.upmix)
        self.ear.plays(self.ear.music)

    def now(self):
        """What plays, for other apps too, such as wiim-volsync."""
        now = self.router and self.router.now()
        if not now:
            return {"state": "idle"}
        url = now.pop("artwork", None)
        return {**now, "artwork": f"/api/artwork?k={zlib.crc32(url.encode()):x}" if url else None}

    def artwork(self):
        return inputs.artwork(self.router and self.router.source().track.get("artwork"))

    def clear(self):
        with self.lock:
            self.past, self.current = [], None
            self.save()

    def state(self):
        with self.lock:
            return {
                "name": self.name,
                "model": self.model,
                "volsync": self.volsync.address if self.volsync else "",
                "version": VERSION,
                "announced": self.announced,
                "label": self.label,
                "relay": bool(self.router),
                "sender": SENDER,
                "spotify": self.router and "spotify" in self.router.sources and self.router.sources["spotify"].status(),
                "caldera": bool(self.router and "caldera" in self.router.sources and self.router.sources["caldera"].address),
                "films": self.ear.state(),
                "silence": self.silence,
                "keep": self.keeps(),
                "playing": self.now(),
                "now": time.time(),
                "sessions": self.all_sessions(),
                "log": list(self.log)[-60:],
            }

    def report(self):
        with self.lock:
            lines = [f"airplay-router {VERSION}, {time.strftime('%Y-%m-%d %H:%M:%S')}", ""]
            for s in self.all_sessions():
                lines.append(
                    f"#{s['number']} [{s['label'] or '-'}] {s['type']} announced={s['announced']}"
                    f" -> {s['verdict']}: usable={s['usable']} median={s['median']}"
                    f" min={s['minimum']} starts={s['starts']} ready={s.get('ready')} sender_latency={s['sender_latency']}"
                    f" early={s.get('early')} gaps={s.get('gaps')} cut={s.get('cut')}"
                    f" packets={s['packets']} ignored={s['ignored']} asked={s.get('asked')} holes={s.get('holes')}"
                )
                lines.append(f"   sender={json.dumps(s['sender'], ensure_ascii=False)}")
                lines.append(f"   stream={json.dumps(s['stream'], ensure_ascii=False)}")
            if self.forwarder:
                lines += ["", "--- what the source sends after a pause ---", *self.forwarder.resume.told]
            return "\n".join([*lines, *self.ear.lines(), "", "--- log ---", *self.log,
                              "", "--- control connections (-> from the sender) ---", *list(self.wire.lines),
                              "", "--- other data from the sender, in kB per second ---", *self.wire.audio_lines(), ""])


def listen(probe, run_dir):
    path = run_dir / "events.sock"
    path.unlink(missing_ok=True)
    receiver = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    receiver.bind(str(path))

    def loop():
        while True:
            data = receiver.recv(16384)
            try:
                probe.event(json.loads(data))
            except Exception as error:  # one bad event must not stop the measurements
                probe.add_log("probe", f"event dropped ({error!r}): {data[:300]!r}")

    threading.Thread(target=loop, daemon=True).start()
    return receiver


def make_handler(probe, page=HERE / "index.html"):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, content_type="application/json"):
            if not isinstance(body, bytes):
                body = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", content_type + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.reply(200, page.read_bytes(), "text/html")
            elif self.path == "/api/state":
                self.reply(200, probe.state())
            elif self.path == "/api/levels" and hasattr(probe, "ear"):
                self.reply(200, probe.ear.meters())
            elif self.path == "/api/now" and hasattr(probe, "router"):
                self.reply(200, probe.now())
            elif self.path.split("?")[0] == "/api/artwork" and hasattr(probe, "router"):
                picture = probe.artwork()
                kind = "image/png" if picture and picture[:4] == b"\x89PNG" else "image/jpeg"
                self.reply(200, picture, kind) if picture else self.reply(404, {"error": "no artwork"})
            elif self.path == "/report.txt":
                self.reply(200, probe.report(), "text/plain")
            elif self.path == "/heard.wav" and getattr(probe, "forwarder", None):
                self.reply(200, keep.wav(probe.forwarder.heard.sound()), "audio/wav")
            elif self.path == "/pauses.wav" and getattr(probe, "keep", None):
                self.reply(200, probe.keep.sounds(), "audio/wav")
            elif self.path.startswith("/sender/") and hasattr(probe, "pass_on"):
                self.reply(*probe.pass_on(self.path[len("/sender"):]))
            elif self.path in probe.FILES:
                name, content_type = probe.FILES[self.path]
                self.reply(200, (HERE / name).read_bytes(), content_type)
            else:
                self.reply(404, {"error": "not found"})

        def do_POST(self):
            # JSON only, so that another web site can't post here from a browser at home
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "JSON expected"})
            try:
                values = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                if not isinstance(values, dict):
                    raise ValueError("an object is expected")
                if self.path.startswith("/sender/") and hasattr(probe, "pass_on"):
                    return self.reply(*probe.pass_on(self.path[len("/sender"):], values))
                if not probe.post(self.path, values):
                    return self.reply(404, {"error": "not found"})
            except (ValueError, TypeError, KeyError) as error:
                return self.reply(400, {"error": str(error)})
            self.reply(200, probe.state())

        def log_message(self, *args):
            pass

    return Handler


def quote(text):
    """For a libconfig string."""
    return "".join(c for c in text if c >= " ").replace("\\", "\\\\").replace('"', '\\"')


def chosen_interface():
    return os.environ.get("INTERFACE") or default_route_interface(Path("/proc/net/route").read_text())


def write_avahi_config(interface, host):
    # Avahi: one interface only. On Unraid it would otherwise also publish the addresses of the
    # Docker bridges, which phones can't reach. IPv4 only, to keep the test simple.
    allow = f"allow-interfaces={interface}\n" if interface else ""
    Path("/etc/avahi/avahi-daemon.conf").write_text(
        f"[server]\nhost-name={host}\nuse-ipv4=yes\nuse-ipv6=no\n"
        f"{allow}[publish]\npublish-hinfo=no\npublish-workstation=no\n"
    )


def write_receiver_config(name=NAME, model="speaker"):
    # blockaudio without a reader (no SENDER): the audio is thrown away, nothing is played.
    # The sender's volume goes to the speakers, so the audio itself is left at full scale.
    lead = RELAY_LEAD if SENDER else 0.1
    # At a pause of a buffered stream shairport-sync throws away what it has decoded, and an iPhone doesn't
    # send it again: that much is missing when it plays again. So no more than the relay needs. Without a
    # relay a long one lets the lead be measured, up to 5 seconds.
    decoded = lead + 0.3 if SENDER else float(os.environ.get("PROBE_DECODED") or 5)  # the other for the tests
    Path("/etc/shairport-sync.conf").write_text(
        f'general = {{\n  name = "{quote(name)[:50]}";\n  model = "{MODELS[model]}";\n  port = {AIRPLAY_PORT};\n'
        '  output_backend = "blockaudio";\n  mdns_backend = "avahi";\n'
        '  ignore_volume_control = "yes";\n'
        f"  audio_backend_buffer_desired_length_in_seconds = {lead};\n"
        f"  audio_decoded_buffer_desired_length_in_seconds = {decoded:.1f};\n}};\n"
        f'blockaudio = {{ name = "/run/probe/audio"; output_format = "S16_LE"; output_rate = {relay.RATE}; }};\n'
        + (f"diagnostics = {{ drop_this_fraction_of_audio_packets = {float(drop)}; }};\n" if (drop := os.environ.get("PROBE_DROP")) else "")  # for the tests
    )


class Services:
    """Starts the daemons in order, copies their output to the log and restarts them."""

    BUS = [
        ("dbus", ["dbus-daemon", "--system", "--nofork", "--nopidfile"]),
        ("avahi", ["avahi-daemon", "--no-chroot", "--no-drop-root"]),
    ]
    COMMANDS = [
        *BUS,
        ("nqptp", ["nqptp"]),
        ("shairport", ["shairport-sync", "-v"]),
    ]

    def __init__(self, probe, commands=COMMANDS):
        self.probe = probe
        self.commands = commands
        self.processes = {}
        self.stopping = False
        self.conflict = False

    def start(self):
        for name, command in self.commands:
            threading.Thread(target=self.run, args=(name, command), daemon=True).start()
            time.sleep(1)

    def run(self, name, command):
        while not self.stopping:
            if name == "avahi":
                Path("/run/avahi-daemon/pid").unlink(missing_ok=True)
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace"
            )
            self.processes[name] = process
            for line in process.stdout:
                self.probe.add_log(name, line.rstrip())
                if name == "avahi" and "Host name conflict" in line and not self.conflict:
                    self.conflict = True
                    self.probe.add_log("probe", CONFLICT_HELP)
            code = process.wait()
            if not self.stopping:
                self.probe.add_log(name, f"stopped with code {code}, restarting in 3 s")
                time.sleep(3)

    def stop(self):
        self.stopping = True
        for process in reversed(list(self.processes.values())):
            process.terminate()


def main():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    probe = Probe(DATA_DIR, RUN_DIR)
    interface = chosen_interface()
    probe.add_log("probe", f"airplay-router {VERSION}, interface {interface or 'any'}")
    write_avahi_config(interface, "airplay-router")
    write_receiver_config(probe.name, probe.model)
    if probe.forwarder:
        probe.forwarder.ear = probe.ear
        probe.forwarder.on_mixes = lambda mixes: probe.ear.set(mixes=mixes)
        probe.ear.play = lambda start, sound: probe.forwarder.send(relay.film_record(start, sound))
        probe.ear.start()
        probe.tell_ear()
        probe.forwarder.start("/run/probe/audio")
        probe.add_log("probe", f"relaying to the sender {SENDER}")
        inputs.Spotify(probe.router).start()
        inputs.Caldera(probe.router).start()
        probe.volsync.start()
        probe.forwarder.on_command = probe.router.button
        threading.Thread(target=probe.router.announce, daemon=True).start()
    listen(probe, RUN_DIR)
    probe.wire.listen(probe.add_log)

    def save():
        with probe.lock:
            probe.save()

    probe.services = Services(probe)
    serve(probe, probe.services, HERE / "index.html", save)


def serve(probe, services, page, save=lambda: None):
    server = ThreadingHTTPServer(("", PORT), make_handler(probe, page))

    def stop(*_):
        services.stop()
        save()
        os._exit(0)

    # the handler runs in the main thread, which never holds a lock: it only serves
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    services.start()
    probe.add_log("page", f"on port {PORT}")
    server.serve_forever()


if __name__ == "__main__":
    if os.environ.get("ROLE") == "sender":
        import sender

        sys.exit(sender.main())
    sys.exit(main())
