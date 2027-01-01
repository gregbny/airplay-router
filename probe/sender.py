"""The sender's container (ROLE=sender): OwnTone plays what the receiver sends on the chosen speakers.

Its web page chooses the speakers. Standard library only.
"""

import base64
import http.client
import json
import os
import re
import socket
import struct
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from pathlib import Path

import app
import calibration
import relay
import ring
import sound

OWNTONE = "http://127.0.0.1:3689"
PIPE_DIR = Path("/run/relay")
# A file named after the id of each speaker that gets buffered audio. OwnTone removes it if the speaker refuses.
BUFFERED_DIR = Path("/run/buffered")
# Likewise for each speaker whose sound is changed: channels, level, equalizer. See sound.py
SOUND_DIR = Path("/run/sound")
# The sound of a film, for the speakers that have a part in it. See ring.py
FILM_FILE = Path("/run/film")
# Where OwnTone sends the speakers' buttons
COMMANDS = "/run/relay-commands.sock"
# What each speaker plays instead of the relay's silence, see patches/ and calibration.py
CALIBRATION_DIR = Path("/run/calibration")
CALIBRATION_LEAD = 10  # seconds: the speakers connect and measure our clock
DROPPED = re.compile(r"The AirPlay \d device '(.+)' failed$")  # as OwnTone's player.c says it
# A speaker may refuse to connect once, for instance a HomePod just after our container has restarted. OwnTone
# then unticks it, or leaves it until the next time.
REFUSED = re.compile(r"The AirPlay \d device '(.+)' (?:requires a valid PIN|failed to activate)")
AGAIN_SECONDS = (3, 10, 30, 60)
CONNECTED = re.compile(r"Clock of '(.+)' (?:ready|unknown)")
SHORT_LEAD = 4  # when they are already connected
MORE_SECONDS = 25  # the page may be closed in the middle of several measures
# A speaker with its own stream follows a new delay while it plays, up to this far from the delay it
# connected with: half of what sound_tap() in patches/ can do, as it may have connected again since.
LIVE_MS = 25
# How long before its play time OwnTone takes a chunk in: more than Wi-Fi speakers need (about
# 250 ms), less than what the receiver sends ahead (app.RELAY_LEAD).
BUFFER_MS = 1000


class Sender:
    FILES = {**app.PAGE_FILES, "/calibration": ("calibration.html", "text/html"), "/calibration.mjs": ("calibration.mjs", "text/javascript"),
             "/sub": ("sub.html", "text/html"), "/microphone.py": ("microphone.py", "text/plain")}
    STUCK_TIMES, STUCK_SECONDS = 4, 20  # OwnTone reads nothing: how often, in how long

    def __init__(self, data_dir):
        self.lock = threading.RLock()
        self.file = data_dir / "sender.json"
        self.chosen = None  # the speakers the user wants: OwnTone unticks one that fails. None: learn them from it
        self.brought = {}  # id of one that OwnTone has unticked: how many times it was seen so, see keep_chosen()
        self.virtual = None  # the virtual speaker's name, as the receiver tells it
        self.fixed = set()  # speakers whose volume something else drives, e.g. wiim-volsync
        self.buffered = set()  # speakers that can be silenced at once, see patches/
        self.channels = {}  # id: one of sound.CHANNELS, for speakers that don't get stereo
        self.films = {}  # id: see sound.MIXES, for speakers that don't play the stereo during a film
        self.slots = {}  # id: its place in what the receiver makes of the film
        self.mixes = None  # the last ones told to the receiver
        self.sound = False  # the levels and equalizers are applied
        self.eq = sound.FLAT  # for all the speakers
        self.levels = {}  # id: dB
        self.offsets = {}  # id: ms, later if positive
        self.connected_offsets = {}  # id: the offset when we last made it connect
        self.eqs = {}  # id: for one speaker, on top of the common one
        self.unsure = False  # whether the speakers may have another volume than the one OwnTone gave them
        self.profiles = {}  # name: settings of all the speakers
        self.seen = set()  # every speaker found so far
        self.now = None  # what plays, as the receiver tells it
        self.told = None  # what OwnTone knows of it
        self.stuck = []  # when it was last found not to read its pipe
        self.log = deque(maxlen=600)
        self.dropped = set()  # names of the speakers that closed their connection
        self.refused = {}  # name of a speaker that didn't connect: how many times
        self.volume = None
        self.new_session = True
        self.calibration = None
        self.no_stream = True  # nothing but calibrations since the speakers were last released
        self.learning = False  # until the first restart: OwnTone finds the speakers one by one
        self.receiver = relay.Receiver(str(PIPE_DIR / "router.timed"), BUFFER_MS, self.control, self.add_log,
                                       self.restart)
        try:
            saved = json.loads(self.file.read_text())
            self.fixed = {str(i) for i in saved["fixed"]}
            if type(saved.get("chosen")) is list:
                self.chosen = {str(i) for i in saved["chosen"]}
            self.virtual = saved.get("virtual")
            self.buffered = {str(i) for i in saved.get("buffered", []) if str(i).isdigit()}
            self.channels = {i: c for i, c in dict(saved.get("channels", {})).items() if i.isdigit() and c in sound.CHANNELS}
            self.films = {i: sound.film(f) for i, f in dict(saved.get("films", {})).items() if i.isdigit() and f != "stereo"}
            self.sound = saved.get("sound") is True
            self.eq = sound.gains(saved.get("eq", sound.FLAT))
            self.levels = {i: self.level(v) for i, v in saved.get("levels", {}).items() if i.isdigit()}
            self.eqs = {i: sound.gains(v) for i, v in saved.get("eqs", {}).items() if i.isdigit()}
            self.offsets = {i: self.offset(v) for i, v in saved.get("offsets", {}).items() if i.isdigit()}
            self.profiles = dict(saved.get("profiles", {}))
            for profile in self.profiles.values():
                for settings in profile["speakers"].values():
                    if "film" in settings:
                        settings["film"] = sound.film(settings["film"])
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as error:
            self.add_log("sender", f"{self.file} can't be read: {error!r}")
        if self.chosen is None:
            self.chosen, self.learning = set(), True
        BUFFERED_DIR.mkdir(parents=True, exist_ok=True)
        for speaker in self.buffered:
            (BUFFERED_DIR / speaker).touch()
        self.receiver.on_receiver = self.tell_mixes
        try:
            self.receiver.ring = ring.Ring(FILM_FILE)
        except OSError as error:
            self.add_log("sender", f"no films, {FILM_FILE} can't be made: {error}")
        SOUND_DIR.mkdir(parents=True, exist_ok=True)
        self.write_sound()
        CALIBRATION_DIR.mkdir(parents=True, exist_ok=True)
        self.end_calibration()  # none may be left: its time could come again after a restart

    def add_log(self, source, line):
        self.log.append(f"{time.strftime('%H:%M:%S')} {source}: {line}")
        if source == "owntone" and (failed := DROPPED.search(line)):
            self.dropped.add(failed[1])
            if self.unsure:  # OwnTone connects Apple's speakers again by itself, with the last volume it gave them
                threading.Thread(target=self.recall, args=(failed[1],), daemon=True).start()
        if source == "owntone" and (refused := REFUSED.search(line)):
            self.try_again(refused[1])
        if source == "owntone" and (connected := CONNECTED.search(line)):
            self.refused.pop(connected[1], None)
        print(f"{source}: {line}", flush=True)

    def try_again(self, name):
        times = self.refused[name] = self.refused.get(name, 0) + 1
        if times > len(AGAIN_SECONDS):
            del self.refused[name]
            return

        def connect():
            if self.refused.get(name) != times:
                return  # unticked, or connected meanwhile
            for speaker in self.speakers() or []:
                if speaker["name"] == name:
                    self.add_log("sender", f"{name} didn't connect, trying again ({times})")
                    self.change({"id": speaker["id"], "selected": True})

        timer = threading.Timer(AGAIN_SECONDS[times - 1], connect)
        timer.daemon = True
        timer.start()

    def ask(self, path, method="GET", body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(OWNTONE + path, data, {"Content-Type": "application/json"}, method=method)
        try:
            with urllib.request.urlopen(request, timeout=5) as response:
                answer = response.read()
        except http.client.HTTPException as error:  # it stopped in the middle of its answer
            raise OSError(repr(error)) from error
        return json.loads(answer) if answer else None

    def restart(self):
        """OwnTone no longer reads its pipe: once stopped, it empties it and starts at the next audio. If that
        doesn't help, the program itself is started again."""
        now = time.monotonic()
        self.stuck = [at for at in self.stuck if at > now - self.STUCK_SECONDS] + [now]
        if len(self.stuck) >= self.STUCK_TIMES:
            self.stuck = []
            self.add_log("sender", "OwnTone still reads nothing: starting it again")
            return self.kill()
        try:
            self.ask("/api/player/stop", "PUT")
        except (OSError, ValueError) as error:
            self.add_log("sender", f"OwnTone can't be stopped: {error}")

    def speakers(self):
        """The AirPlay speakers, without the relay's own input: that would be a loop."""
        try:
            outputs = self.ask("/api/outputs")["outputs"]
        except (OSError, ValueError, KeyError):
            return None  # OwnTone is starting
        for o in outputs:
            if o["type"].startswith("AirPlay") and o["offset_ms"]:  # set before we had our own delays
                with self.lock:
                    self.offsets.setdefault(o["id"], o["offset_ms"])
                    self.write_sound()
                    self.save()
                self.put(o["id"], {"offset_ms": 0})
        speakers = [
            {"id": o["id"], "name": o["name"], "type": o["type"], "selected": o["selected"],
             "volume": o["volume"], "offset_ms": self.offsets.get(o["id"], 0), "follow": o["id"] not in self.fixed,
             "channel": self.channels.get(o["id"], "both"), "film": self.films.get(o["id"], "stereo"), "level": self.levels.get(o["id"], 0),
             "eq": self.eqs.get(o["id"], sound.FLAT), "buffered": o["id"] in self.buffered,
             "refused": o["id"] in self.buffered and not (BUFFERED_DIR / o["id"]).exists()}
            for o in outputs
            if o["type"].startswith("AirPlay") and o["name"] not in (app.NAME, self.virtual)
        ]
        with self.lock:
            if self.learning and (more := {s["id"] for s in speakers if s["selected"]} - self.chosen - self.brought.keys()):
                self.chosen |= more
                self.write_sound()
                self.save()
            for s in speakers:
                s["chosen"], s["place"] = s["id"] in self.chosen, self.slots.get(s["id"], 0)
        if new := {s["id"] for s in speakers} - self.seen:
            self.seen |= new
            self.write_sound()
        return speakers

    def choose(self, speaker, wanted):
        """The user's word."""
        with self.lock:
            (self.chosen.add if wanted else self.chosen.discard)(speaker)
            self.brought.pop(speaker, None)
            self.write_sound()  # who plays what in a film
            if not wanted:
                self.brought[speaker] = 0  # not learned again from OwnTone, which hasn't unticked it yet

    def keep_chosen(self):
        """OwnTone forgets a speaker that failed: chosen again once, when it is found (at our start too) and each
        time a source comes. Not more often: something else may be playing on it."""
        speakers = self.speakers()
        if speakers is None or self.calibration:
            return
        left_out = []
        with self.lock:
            found = {s["id"] for s in speakers}
            self.brought = {i: seen for i, seen in self.brought.items() if i in found}
            for s in speakers:
                seen = self.brought.get(s["id"], 0)
                if s["chosen"] and not s["selected"]:
                    self.brought[s["id"]] = seen + 1
                    if seen == 1:  # seen twice: not only while it connects again
                        left_out.append(s)
                elif seen == 1:
                    self.brought[s["id"]] = 0
        for s in left_out:
            with relay.going_on(self.add_log, "sender"):
                self.add_log("sender", f"{s['name']} is chosen but was left out, connecting it again")
                self.change({"id": s["id"], "selected": True})

    @staticmethod
    def level(value):
        if type(value) not in (int, float) or not sound.MIN_LEVEL <= value <= 0:
            raise ValueError("level")
        return round(float(value), 1)

    @staticmethod
    def offset(value):
        if type(value) not in (int, float) or not -400 <= value <= 1000:
            raise ValueError("offset")
        return round(float(value), 2)

    def share_films(self):
        """Gives each speaker its place in the film's sound, and tells the receiver what goes there. Needs the lock."""
        wanted = sorted(self.films, key=lambda i: (i not in self.chosen, i not in self.slots, i))[:sound.SLOTS]
        self.slots = {i: slot for i, slot in self.slots.items() if i in wanted}
        free = [slot for slot in range(1, sound.SLOTS + 1) if slot not in self.slots.values()]
        for i in wanted:
            if i not in self.slots:
                self.slots[i] = free.pop(0)
        heard = [i for i in wanted if i in self.chosen] or wanted  # one that is silent doesn't make the others late
        places = {slot: i for i, slot in self.slots.items() if i in heard}
        mixes = sound.in_step([self.films[places[slot]] if slot in places else None for slot in range(1, sound.SLOTS + 1)])
        if mixes != self.mixes:
            self.mixes = mixes
            self.tell_mixes()

    def tell_mixes(self):
        if self.mixes and self.receiver.connection:
            self.receiver.answer(relay.control_record(mixes=self.mixes))

    def write_sound(self):
        """Returns the speakers that must connect again: those that got the sound as it came. The
        others follow at once. When it is on every speaker has its file, so nothing reconnects later."""
        with self.lock:
            self.share_films()
            special = set(self.channels) | set(self.offsets) | set(self.films)
            everyone = self.seen | special | set(self.levels) | set(self.eqs)
            wanted = {i: {"delay": self.offsets.get(i, 0), "channel": self.channels.get(i, "both"), "film": self.slots.get(i, 0),
                          "level": self.levels.get(i, 0) if self.sound else 0,
                          "eq": self.eqs.get(i, sound.FLAT) if self.sound else sound.FLAT}
                      for i in (everyone if self.sound else special)}
            files, new = sound.plan(wanted, self.eq if self.sound else sound.FLAT), set()
            for path in SOUND_DIR.iterdir():
                if path.name not in files:
                    path.unlink()
            for speaker, text in files.items():
                path = SOUND_DIR / speaker
                if not path.exists():
                    new.add(speaker)
                    self.connected_offsets[speaker] = self.offsets.get(speaker, 0)
                elif path.read_text() == text:
                    continue
                temporary = SOUND_DIR / (speaker + ".tmp")
                temporary.write_text(text)
                temporary.replace(path)
            return new

    def reconnect(self, speakers, volume=None):
        volume = self.volume if volume is None else volume
        for speaker in self.speakers() or []:
            if speaker["id"] in speakers and speaker["selected"]:
                self.put(speaker["id"], {"selected": False})
                if volume is not None:
                    self.put(speaker["id"], {"volume": volume})
                self.put(speaker["id"], {"selected": True})

    def change_sound(self, values):
        eq = sound.gains(values["eq"]) if "eq" in values else self.eq
        with self.lock:
            self.eq = eq
            if type(values.get("on")) is bool:
                self.sound = values["on"]
            new = self.write_sound()
            self.save()
        self.reconnect(new)

    def change_profile(self, values):
        name = str(values.get("name", "")).strip()[:40]
        if not name:
            raise ValueError("name")
        if values.get("action") == "delete":
            self.profiles.pop(name, None)
        elif values.get("action") == "save":
            keys = ("selected", "follow", "buffered", "channel", "film", "level", "eq", "offset_ms")
            speakers = self.speakers()
            if not speakers:
                raise ValueError("no speaker yet")
            self.profiles[name] = {"sound": self.sound, "eq": self.eq,
                                   "speakers": {s["id"]: {**{k: s[k] for k in keys}, "selected": s["chosen"]} for s in speakers}}
        elif values.get("action") == "apply" and name in self.profiles:
            profile = self.profiles[name]
            self.change_sound({"on": profile["sound"], "eq": profile["eq"]})
            # one saved while the speakers looked unticked chooses none: leave the choice alone
            chooses = any(s.get("selected") for s in profile["speakers"].values())
            for speaker in self.speakers() or []:
                wanted = profile["speakers"].get(speaker["id"], {"selected": False})
                different = {k: v for k, v in wanted.items() if v != speaker[k] and (chooses or k != "selected")}
                if chooses:
                    self.choose(speaker["id"], wanted.get("selected") is True)
                if different:
                    self.change({"id": speaker["id"], **different})
        else:
            raise ValueError("profile")
        self.save()

    def calibrate(self, volume, before=None, more=False, tone=None, only=None):
        """Each chosen speaker plays its own sweeps, once: something else listens, see calibration.html.
        `before`: "pause" or "reconnect" first, to see whether they then start at the same time as before,
        or "nothing". `more`: another one follows, the volume stays. `tone`: slow sweeps too, one of calibration.TONES.
        `only`: the id of the one that plays, the others are silent."""
        with self.lock:
            chosen = [s for s in self.speakers() or [] if s["selected"]]
            if only:
                chosen = [s for s in chosen if s["id"] == only]
                if not chosen:
                    raise ValueError("choose this speaker first")
            elif not 2 <= len(chosen) <= len(calibration.LEGS):
                raise ValueError(f"choose 2 to {len(calibration.LEGS)} speakers")
            if self.receiver.sound_until > time.monotonic_ns():
                raise ValueError("stop the music first")
            self.end_calibration(restore=False)
            if self.receiver.holding:
                self.control({"cut": True})
            self.no_stream = self.no_stream or not self.receiver.head
            for speaker in chosen:  # connecting sends the volume, the last one may be old and loud
                if speaker["follow"] or self.no_stream:
                    self.put(speaker["id"], {"volume": volume})
            self.receiver.begin()
            if not self.receiver.head:
                raise ValueError("OwnTone isn't ready")
            if before == "reconnect":
                self.reconnect({s["id"] for s in chosen}, volume)
            elif before == "pause":  # they stop, then start again for the test sounds
                self.ask(f"/api/player/cut?until_ns={time.monotonic_ns()}", "PUT")
            seconds = calibration.seconds(len(chosen), tone)
            lead = SHORT_LEAD if before in ("pause", "nothing") else CALIBRATION_LEAD
            at = time.monotonic_ns() + lead * 1_000_000_000
            self.calibration = {"at_ns": at, "seconds": seconds, "speakers": [s["id"] for s in chosen],
                                "plan": calibration.plan(len(chosen), tone)}
            for k, speaker in enumerate(chosen):
                (CALIBRATION_DIR / speaker["id"]).write_bytes(struct.pack("=q", at) + calibration.track(k, len(chosen), tone))
            end = threading.Timer(lead + seconds + (MORE_SECONDS if more else 0), self.end_calibration, [at])
            end.daemon = True
            end.start()
            self.add_log("sender", f"calibration of {', '.join(s['name'] for s in chosen)}, volume {volume}")

    def end_calibration(self, at=None, restore=True):
        """`at`: only the one that began then."""
        with self.lock:
            if at and (not self.calibration or self.calibration["at_ns"] != at):
                return
            for path in CALIBRATION_DIR.iterdir():
                path.unlink()
            if restore and self.calibration and self.volume is not None:
                self.apply_volume()
            self.calibration = None

    def listen_commands(self):
        """The buttons of the speakers, for the source."""
        Path(COMMANDS).unlink(missing_ok=True)
        commands = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
        commands.bind(COMMANDS)

        def loop():
            while True:
                command = commands.recv(64).decode("ascii", "replace")
                self.add_log("sender", f"a speaker asks: {command}")
                self.receiver.answer(relay.control_record(command=command))

        threading.Thread(target=loop, daemon=True).start()

    def tell_titles(self):
        """OwnTone passes them on to the speakers."""
        while True:
            time.sleep(0.5)
            with relay.going_on(self.add_log, "sender"):
                self.tell_title()

    def keep_choosing(self):
        while True:
            time.sleep(4)
            with relay.going_on(self.add_log, "sender"):
                self.keep_chosen()

    def tell_title(self):
        now = self.now
        if self.receiver.fd is None:
            self.told = None
        elif now and now != self.told:
            try:
                pipe = os.open(self.receiver.pipe + ".metadata", os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                return  # it isn't playing yet
            try:
                os.set_blocking(pipe, True)
                with open(pipe, "wb") as f:
                    f.write(metadata(now))
                self.told = now
            except OSError as error:
                self.add_log("sender", f"OwnTone doesn't take the titles: {error}")

    def control(self, values):
        if "now" in values:
            self.now = values["now"]
        if values.get("name") and values["name"] != self.virtual:
            self.virtual = str(values["name"])
            self.save()
        if values.get("connected") or values.get("session"):
            with self.lock:
                self.brought = dict.fromkeys(self.brought, 0)
            self.end_calibration()
            self.no_stream = False
            self.bring_back()
        if values.get("connected") and self.volume is not None:
            if not self.receiver.head:
                self.apply_volume(everyone=True)  # the last one known: the new one comes with the stream
            self.receiver.begin()
        elif values.get("begin"):
            self.volume = 25  # not the last ones OwnTone knows: they may be old, and loud
            self.apply_volume(everyone=True)
            self.receiver.begin()
        if values.get("hold"):
            self.hold()
        if "resume" in values and self.receiver.go_on():
            try:
                self.ask(f"/api/player/hold?shift_ns={int(values['resume'])}", "PUT")
                self.add_log("sender", "the speakers go on with the sound they kept")
            except (OSError, ValueError) as error:
                self.add_log("sender", f"OwnTone can't go on: {error}")
                self.receiver.sound_until = time.monotonic_ns() + 1_000_000_000
                self.control({"cut": True})
        if values.get("cut") and (until := self.receiver.cut()):
            try:
                began = time.monotonic_ns()
                self.ask(f"/api/player/cut?until_ns={until}", "PUT")
                self.add_log("sender", f"sound cut, {(until - began) // 1_000_000 + BUFFER_MS} ms were left"
                                       f" (order given in {(time.monotonic_ns() - began) // 1_000_000} ms)")
            except (OSError, ValueError) as error:
                self.add_log("sender", f"OwnTone can't cut the sound: {error}")
        if values.get("session"):
            self.new_session = True
        if "adopted" in values:  # set on the speakers themselves: OwnTone doesn't know
            self.volume, self.unsure = int(values["adopted"]), True
        if "volume" in values:
            self.volume = int(values["volume"])
            self.apply_volume(everyone=self.new_session or not self.receiver.head)  # none is connected: they will all take it
            if self.new_session:
                self.receiver.begin()  # only now: the speakers get their volume when they connect
            self.new_session = False

    def hold(self):
        """A pause that keeps the sound, see keep.py. Only for buffered speakers: the others would play on."""
        if not self.receiver.hold():
            return
        try:
            chosen = [s for s in self.speakers() or [] if s["selected"]]
            if all(s["buffered"] and not s["refused"] for s in chosen):
                self.ask("/api/player/hold", "PUT")
                self.add_log("sender", "pause, the speakers keep the sound")
                return
            self.add_log("sender", "a speaker isn't in instant pause: the sound can't be kept")
        except (OSError, ValueError) as error:
            self.add_log("sender", f"OwnTone can't keep the sound: {error}")
        self.control({"cut": True})
        self.receiver.dropping = True  # until the source is back

    def bring_back(self):
        """OwnTone only connects again to Apple's speakers. For the others, a WiiM for instance, it is done
        when the source comes back, not before: something else may be playing on them meanwhile."""
        dropped, self.dropped = self.dropped, set()
        if not dropped or not self.receiver.head:
            return  # they all connect at a new start
        for speaker in self.speakers() or []:
            if speaker["name"] in dropped and speaker["selected"]:  # it stays chosen, see patches/
                self.add_log("sender", f"{speaker['name']} had dropped out, connecting it again")
                self.change({"id": speaker["id"], "selected": True})

    def apply_volume(self, everyone=False):
        """`everyone`: OwnTone sends a volume to each speaker when it connects, so none may be
        left with an old, maybe loud, one. After that the fixed speakers are left alone."""
        for speaker in self.speakers() or []:
            if (speaker["follow"] or everyone) and (speaker["volume"] != self.volume or self.unsure):
                self.put(speaker["id"], {"volume": self.volume})
        self.unsure = False

    def recall(self, name):
        for speaker in self.speakers() or []:
            if speaker["name"] == name and self.volume is not None:
                self.put(speaker["id"], {"volume": self.volume})

    def put(self, speaker, values):
        try:
            self.ask(f"/api/outputs/{speaker}", "PUT", values)
        except OSError as error:
            self.add_log("sender", f"OwnTone refused {values} for speaker {speaker}: {error}")

    def change(self, values):
        speaker = values["id"]
        known = {s["id"]: s for s in self.speakers() or []}
        if speaker not in known:
            raise ValueError("unknown speaker")
        if "follow" in values:
            (self.fixed.discard if values["follow"] is True else self.fixed.add)(speaker)
            self.save()
        offset = self.offset(values["offset_ms"]) if "offset_ms" in values else self.offsets.get(speaker, 0)
        reconnect = False
        if type(values.get("buffered")) is bool:
            if values["buffered"]:
                self.buffered.add(speaker)
                (BUFFERED_DIR / speaker).touch()
            else:
                self.buffered.discard(speaker)
                (BUFFERED_DIR / speaker).unlink(missing_ok=True)
            self.save()
            reconnect = True
        if values.get("channel") in sound.CHANNELS or {"film", "level", "eq", "offset_ms"} & set(values):
            level = self.level(values["level"]) if "level" in values else self.levels.get(speaker, 0)
            eq = sound.gains(values["eq"]) if "eq" in values else self.eqs.get(speaker, sound.FLAT)
            channel = values.get("channel", self.channels.get(speaker, "both"))
            film = sound.film(values["film"]) if "film" in values else self.films.get(speaker, "stereo")
            if channel not in sound.CHANNELS:
                raise ValueError("channel")
            with self.lock:
                for settings, value, neutral in ((self.levels, level, 0), (self.eqs, eq, sound.FLAT), (self.channels, channel, "both"), (self.films, film, "stereo"),
                                                 (self.offsets, offset, 0)):
                    settings.pop(speaker, None)
                    if value != neutral:
                        settings[speaker] = value
                new = self.write_sound()
                self.save()
                if abs(offset - self.connected_offsets.setdefault(speaker, known[speaker]["offset_ms"])) > LIVE_MS:
                    self.connected_offsets[speaker] = offset
                    reconnect = True
            reconnect = reconnect or speaker in new
            self.reconnect(new - {speaker})
        if reconnect and known[speaker]["selected"]:  # they take effect when the speaker connects
            self.put(speaker, {"selected": False})
            values["selected"] = True
        if type(values.get("selected")) is bool:
            if not values["selected"]:
                self.refused.pop(known[speaker]["name"], None)
            if values["selected"] and self.volume is not None:
                self.put(speaker, {"volume": self.volume})
            self.put(speaker, {"selected": values["selected"]})

    def save(self):
        with self.lock:
            self.file.write_text(json.dumps({"chosen": None if self.learning and not self.chosen else sorted(self.chosen), "virtual": self.virtual,
                                             "fixed": sorted(self.fixed), "buffered": sorted(self.buffered),
                                             "channels": self.channels, "films": self.films, "sound": self.sound, "eq": self.eq,
                                             "levels": self.levels, "eqs": self.eqs, "offsets": self.offsets, "profiles": self.profiles}))

    def current_profile(self, speakers):
        """The name of the one whose settings are all in use, if any."""
        for name, profile in sorted(self.profiles.items()):
            if speakers and (profile["sound"], list(profile["eq"])) == (self.sound, list(self.eq)) and all(
                    v == s["chosen" if k == "selected" else k] for s in speakers
                    for k, v in profile["speakers"].get(s["id"], {"selected": False}).items()):
                return name

    def state(self):
        r, speakers = self.receiver, self.speakers()
        return {"version": app.VERSION, "speakers": speakers, "profile": self.current_profile(speakers), "playing": r.fd is not None,
                "lead_ms": r.lead_ms, "written": r.written, "late": r.late, "film": {"seconds": round(r.film_frames / relay.RATE, 1), "late": round(r.film_late / relay.RATE, 1), "lead_ms": r.film_lead_ms}, "volume": self.volume,
                "sound": self.sound, "eq": self.eq, "profiles": sorted(self.profiles),
                "receiver": self.receiver.peer, "calibration": self.calibration, "now_ns": time.monotonic_ns(),
                "log": list(self.log)[-60:]}

    def report(self):
        state = self.state()
        state.pop("log")
        speakers = [json.dumps(s, ensure_ascii=False) for s in state.pop("speakers") or ["OwnTone doesn't answer"]]
        return "\n".join([f"airplay-router sender {app.VERSION}, {time.strftime('%Y-%m-%d %H:%M:%S')}",
                          json.dumps(state), *speakers, "", "--- log ---", *list(self.log), ""])

    def post(self, path, values):
        if path == "/api/speaker":
            wanted = values.get("selected")
            self.change(values)
            if type(wanted) is bool:
                self.choose(values["id"], wanted)
                self.save()
        elif path == "/api/sound":
            self.change_sound(values)
        elif path == "/api/profile":
            self.change_profile(values)
        elif path == "/api/calibration" and values.get("stop"):
            self.end_calibration()
        elif path == "/api/calibration" and type(values.get("measured")) is str:  # for the report
            self.add_log("sender", "calibration: " + " ".join(values["measured"].split())[:4000])
        elif path == "/api/calibration" and type(values.get("volume")) is int and 0 < values["volume"] <= 60:
            self.calibrate(values["volume"], values.get("before"), values.get("more") is True,
                           values["tone"] if values.get("tone") in calibration.TONES else None, values.get("only"))
        else:
            return False
        return True


def metadata(now):
    """What plays, as Shairport Sync writes it and OwnTone reads it."""
    def item(kind, code, data):
        return (f"<item><type>{kind.encode().hex()}</type><code>{code.encode().hex()}</code><length>{len(data)}</length>\n"
                f'<data encoding="base64">\n{base64.b64encode(data).decode()}</data></item>\n')

    items = [item("core", code, (now.get(key) or " ").encode()) for code, key in
             (("minm", "title"), ("asar", "artist"), ("asal", "album"))]
    start, position, length = relay.RATE, now.get("position_ms") or 0, now.get("duration_ms") or 0
    if length:
        items.append(item("ssnc", "prgr", "/".join(str(start + ms * relay.RATE // 1000) for ms in (0, position, length)).encode()))
    if now.get("artwork"):
        items.append(item("ssnc", "PICT", base64.b64decode(now["artwork"])))
    return "".join(items).encode()


def write_config(data_dir):
    cache = data_dir / "owntone"
    cache.mkdir(parents=True, exist_ok=True)
    Path("/etc/owntone.conf").write_text(
        f'general {{\n  uid = "root"\n  db_path = "{cache}/songs3.db"\n  cache_dir = "{cache}"\n'
        f'  logfile = "/dev/null"\n  loglevel = info\n  trusted_networks = {{ "localhost" }}\n'
        f'  start_buffer_ms = {BUFFER_MS}\n}}\n'
        f'library {{\n  name = "airplay-router"\n  port = 3689\n  directories = {{ "{PIPE_DIR}" }}\n'
        f"  pipe_autostart = true\n  pipe_sample_rate = {relay.RATE}\n  pipe_bits_per_sample = 16\n}}\n"
        "mpd {\n  port = 0\n}\n"
    )


def main():
    app.DATA_DIR.mkdir(parents=True, exist_ok=True)
    PIPE_DIR.mkdir(parents=True, exist_ok=True)
    sender = Sender(app.DATA_DIR)
    interface = app.chosen_interface()
    sender.add_log("sender", f"airplay-router sender {app.VERSION}, interface {interface or 'any'}")
    app.write_avahi_config(interface, "airplay-router-sender")
    write_config(app.DATA_DIR)
    sender.receiver.start()  # creates the pipe before OwnTone looks for it
    sender.listen_commands()
    threading.Thread(target=sender.tell_titles, daemon=True).start()
    threading.Thread(target=sender.keep_choosing, daemon=True).start()
    services = app.Services(sender, [*app.Services.BUS, ("owntone", ["owntone", "-f", "-c", "/etc/owntone.conf"])])
    sender.kill = lambda: services.processes["owntone"].kill()  # Services starts it again
    app.serve(sender, services, app.HERE / "sender.html")
