"""The sender's container (ROLE=sender): OwnTone plays what the receiver sends on the chosen speakers.

Its web page chooses the speakers. Standard library only.
"""

import json
import os
import struct
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from http.server import ThreadingHTTPServer
from pathlib import Path

import app
import calibration
import relay

OWNTONE = "http://127.0.0.1:3689"
PIPE_DIR = Path("/run/relay")
# A file named after the id of each speaker that gets buffered audio. OwnTone removes it if the speaker refuses.
BUFFERED_DIR = Path("/run/buffered")
# Likewise for each speaker that gets a single channel: "left" or "right"
CHANNELS_DIR = Path("/run/channels")
# What each speaker plays instead of the relay's silence, see patches/ and calibration.py
CALIBRATION_DIR = Path("/run/calibration")
CALIBRATION_LEAD = 8  # seconds: the speakers connect and measure our clock
# How long before its play time OwnTone takes a chunk in: more than Wi-Fi speakers need (about
# 250 ms), less than what the receiver sends ahead (app.RELAY_LEAD).
BUFFER_MS = 1000
SIDES = ("left", "right")


class Sender:
    FILES = {"/calibration": ("calibration.html", "text/html"), "/calibration.mjs": ("calibration.mjs", "text/javascript"),
             "/microphone.py": ("microphone.py", "text/plain")}

    def __init__(self, data_dir):
        self.lock = threading.RLock()
        self.file = data_dir / "sender.json"
        self.fixed = set()  # speakers whose volume something else drives, e.g. wiim-volsync
        self.buffered = set()  # speakers that can be silenced at once, see patches/
        self.channels = {}  # id: "left" or "right", for speakers that don't get stereo
        self.log = deque(maxlen=600)
        self.volume = None
        self.new_session = True
        self.calibration = None
        self.no_stream = True  # nothing but calibrations since the speakers were last released
        self.receiver = relay.Receiver(str(PIPE_DIR / "router.timed"), BUFFER_MS, self.control, self.add_log,
                                       self.restart)
        try:
            saved = json.loads(self.file.read_text())
            self.fixed = {str(i) for i in saved["fixed"]}
            self.buffered = {str(i) for i in saved.get("buffered", []) if str(i).isdigit()}
            self.channels = {i: c for i, c in dict(saved.get("channels", {})).items() if i.isdigit() and c in SIDES}
        except FileNotFoundError:
            pass
        except (ValueError, KeyError, TypeError) as error:
            self.add_log("sender", f"{self.file} can't be read: {error!r}")
        BUFFERED_DIR.mkdir(parents=True, exist_ok=True)
        for speaker in self.buffered:
            (BUFFERED_DIR / speaker).touch()
        CHANNELS_DIR.mkdir(parents=True, exist_ok=True)
        for speaker, side in self.channels.items():
            (CHANNELS_DIR / speaker).write_text(side)
        CALIBRATION_DIR.mkdir(parents=True, exist_ok=True)
        self.end_calibration()  # none may be left: its time could come again after a restart

    def add_log(self, source, line):
        self.log.append(f"{time.strftime('%H:%M:%S')} {source}: {line}")
        print(f"{source}: {line}", flush=True)

    def ask(self, path, method="GET", body=None):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(OWNTONE + path, data, {"Content-Type": "application/json"}, method=method)
        with urllib.request.urlopen(request, timeout=5) as response:
            answer = response.read()
        return json.loads(answer) if answer else None

    def restart(self):
        """OwnTone no longer reads its pipe: once stopped, it empties it and starts at the next audio."""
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
        return [
            {"id": o["id"], "name": o["name"], "type": o["type"], "selected": o["selected"],
             "volume": o["volume"], "offset_ms": o["offset_ms"], "follow": o["id"] not in self.fixed,
             "channel": self.channels.get(o["id"], "both"), "buffered": o["id"] in self.buffered,
             "refused": o["id"] in self.buffered and not (BUFFERED_DIR / o["id"]).exists()}
            for o in outputs
            if o["type"].startswith("AirPlay") and o["name"] != app.NAME
        ]

    def calibrate(self, volume):
        """Each chosen speaker plays its own sweeps, once: something else listens, see calibration.html."""
        with self.lock:
            chosen = [s for s in self.speakers() or [] if s["selected"]]
            if not 2 <= len(chosen) <= len(calibration.LEGS):
                raise ValueError(f"choose 2 to {len(calibration.LEGS)} speakers")
            if self.receiver.sound_until > time.monotonic_ns():
                raise ValueError("stop the music first")
            self.end_calibration()
            self.no_stream = self.no_stream or not self.receiver.head
            for speaker in chosen:  # connecting sends the volume, the last one may be old and loud
                if speaker["follow"] or self.no_stream:
                    self.put(speaker["id"], {"volume": volume})
            self.receiver.begin()
            if not self.receiver.head:
                raise ValueError("OwnTone isn't ready")
            seconds = calibration.seconds(len(chosen))
            at = time.monotonic_ns() + CALIBRATION_LEAD * 1_000_000_000
            self.calibration = {"at_ns": at, "seconds": seconds, "speakers": [s["id"] for s in chosen],
                                "plan": calibration.plan(len(chosen))}
            for k, speaker in enumerate(chosen):
                (CALIBRATION_DIR / speaker["id"]).write_bytes(struct.pack("=q", at) + calibration.track(k, len(chosen)))
            end = threading.Timer(CALIBRATION_LEAD + seconds, self.end_calibration, [at])
            end.daemon = True
            end.start()
            self.add_log("sender", f"calibration of {', '.join(s['name'] for s in chosen)}, volume {volume}")

    def end_calibration(self, at=None):
        """`at`: only the one that began then."""
        with self.lock:
            if at and (not self.calibration or self.calibration["at_ns"] != at):
                return
            for path in CALIBRATION_DIR.iterdir():
                path.unlink()
            if self.calibration and self.volume is not None:
                self.apply_volume()
            self.calibration = None

    def control(self, values):
        if values.get("connected") or values.get("session"):
            self.end_calibration()
            self.no_stream = False
        if values.get("connected") and self.volume is not None:
            if not self.receiver.head:
                self.apply_volume(everyone=True)  # the last one known: the new one comes with the stream
            self.receiver.begin()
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
        if "volume" in values:
            self.volume = int(values["volume"])
            self.apply_volume(everyone=self.new_session)
            if self.new_session:
                self.receiver.begin()  # only now: the speakers get their volume when they connect
            self.new_session = False

    def apply_volume(self, everyone=False):
        """`everyone`: OwnTone sends a volume to each speaker when it connects, so none may be
        left with an old, maybe loud, one. After that the fixed speakers are left alone."""
        for speaker in self.speakers() or []:
            if (speaker["follow"] or everyone) and speaker["volume"] != self.volume:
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
        if values.get("channel") in ("both", *SIDES) and values["channel"] != known[speaker]["channel"]:
            if values["channel"] == "both":
                del self.channels[speaker]
                (CHANNELS_DIR / speaker).unlink(missing_ok=True)
            else:
                self.channels[speaker] = values["channel"]
                (CHANNELS_DIR / speaker).write_text(values["channel"])
            self.save()
            reconnect = True
        if type(values.get("offset_ms")) is int and -400 <= values["offset_ms"] <= 1000:
            self.put(speaker, {"offset_ms": values["offset_ms"]})
            reconnect = reconnect or values["offset_ms"] != known[speaker]["offset_ms"]
        if reconnect and known[speaker]["selected"]:  # they take effect when the speaker connects
            self.put(speaker, {"selected": False})
            values["selected"] = True
        if type(values.get("selected")) is bool:
            if values["selected"] and self.volume is not None:
                self.put(speaker, {"volume": self.volume})
            self.put(speaker, {"selected": values["selected"]})

    def save(self):
        with self.lock:
            self.file.write_text(json.dumps({"fixed": sorted(self.fixed), "buffered": sorted(self.buffered),
                                             "channels": self.channels}))

    def state(self):
        r = self.receiver
        return {"version": app.VERSION, "speakers": self.speakers(), "playing": r.fd is not None,
                "lead_ms": r.lead_ms, "written": r.written, "late": r.late, "volume": self.volume,
                "calibration": self.calibration, "now_ns": time.monotonic_ns(),
                "log": list(self.log)[-60:]}

    def report(self):
        state = self.state()
        state.pop("log")
        speakers = [json.dumps(s, ensure_ascii=False) for s in state.pop("speakers") or ["OwnTone doesn't answer"]]
        return "\n".join([f"airplay-router sender {app.VERSION}, {time.strftime('%Y-%m-%d %H:%M:%S')}",
                          json.dumps(state), *speakers, "", "--- log ---", *list(self.log), ""])

    def post(self, path, values):
        if path == "/api/speaker":
            self.change(values)
        elif path == "/api/calibration" and values.get("stop"):
            self.end_calibration()
        elif path == "/api/calibration" and type(values.get("volume")) is int and 0 < values["volume"] <= 60:
            self.calibrate(values["volume"])
        else:
            return False
        return True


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
    services = app.Services(sender, [*app.Services.BUS, ("owntone", ["owntone", "-f", "-c", "/etc/owntone.conf"])])
    app.serve(sender, services, app.HERE / "sender.html")
