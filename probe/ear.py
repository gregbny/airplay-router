"""Gives the AirPlay audio to listener.py, a separate program, and keeps what it says for the page. What it makes of the
film goes on to the sender's container, if that is wanted.

`hear` only puts the chunk in a list: the sound never waits for the recognition. Standard library only.
"""

import json
import os
import subprocess
import sys
import threading
import time
from collections import deque
from pathlib import Path

import relay

QUEUE = 900  # chunks of 100 ms: reading the file for the first time may take a while
MAX_FILMS = 20


class Ear:
    COMMAND = [sys.executable, str(Path(__file__).parent / "listener.py")]

    def __init__(self, address, token, log):
        self.address, self.token, self.log = address, token, log
        self.on = False  # for the films, or
        self.upmix = False  # to make a 5.1 of any sound,
        self.upmix_music = False  # music included,
        self.music = False  # which it is now
        self.queue = deque(maxlen=QUEUE)  # when full, the oldest go
        self.ready = threading.Condition()
        self.process = None
        self.status = "idle"
        self.films = []  # numbers of each film, see listener.Watched
        self.levels = deque(maxlen=100)  # of the chunks to come, see listener.levels
        self.runs = 0
        self.settings = {"replace": False, "evening": False, "bass": 0, "mixes": None, "find": False, "upmix": False, "strength": 60}  # no mixes: a sender that hasn't told them
        self.play = lambda start, sound: None  # what the speakers get instead of the stereo, see stage.py
        self.new_settings = False

    def start(self):
        threading.Thread(target=self.feed, daemon=True).start()

    def switch(self, on, upmix=False):
        self.on, self.upmix = on and bool(self.address), upmix
        self.set(find=self.on, upmix=self.guesses())
        if not self.on:
            self.status = "idle"
        if not self.on and not upmix:
            self.queue.clear()
            if self.process:
                self.process.kill()

    def guesses(self):
        return self.upmix and (self.upmix_music or not self.music)

    def plays(self, music):
        """Told often: whether it is music, or the sound of a video."""
        self.music = music
        if self.guesses() != self.settings["upmix"]:
            self.set(upmix=self.guesses())

    def set(self, **settings):
        self.settings = {**self.settings, **settings}
        self.new_settings = True

    def hear(self, start, audio):
        if self.on or self.guesses():
            self.queue.append((start, audio))
            if self.ready.acquire(blocking=False):
                self.ready.notify()
                self.ready.release()

    def feed(self):
        while True:
            with self.ready:
                if not self.queue:
                    self.ready.wait(1)
            try:
                start, audio = self.queue.popleft()
            except IndexError:
                continue
            try:
                if not self.process or self.process.poll() is not None:
                    self.run()
                if self.new_settings:
                    self.new_settings = False
                    self.process.stdin.write(relay.control_record(**self.settings))
                self.process.stdin.write(relay.audio_record(start, audio))
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                if self.on or self.upmix:
                    self.log("films", f"the recognition stopped ({type(error).__name__}), starting again in 10 s")
                    self.status = "trouble"
                    time.sleep(10)

    def run(self):
        # one thread for the computing: the rest of the machine is for the sound
        env = {**os.environ, "PLEX_URL": self.address, "PLEX_TOKEN": self.token, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        films, output = os.pipe()
        env["FILM_FD"] = str(output)
        try:
            self.process = subprocess.Popen(self.COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env,
                                            pass_fds=(output,))
        except OSError:
            os.close(films)
            raise
        finally:
            os.close(output)
        self.runs += 1
        self.new_settings = True
        threading.Thread(target=self.film, args=(films,), daemon=True).start()
        threading.Thread(target=self.read, args=(self.process, self.runs), daemon=True).start()

    def read(self, process, run):
        for line in process.stdout:
            line = line.decode(errors="replace").rstrip()
            try:
                said = json.loads(line)
                self.take(said, run)
            except (ValueError, TypeError, KeyError, AttributeError):  # an error message
                self.log("films", line.replace(self.token, "***") if self.token else line)
        process.wait()

    def film(self, pipe):
        with open(pipe, "rb") as stream:
            while len(head := stream.read(relay.RECORD.size)) == relay.RECORD.size:
                _, length, start = relay.RECORD.unpack(head)
                sound = stream.read(length)
                if (self.on and self.settings["replace"] or self.guesses()) and self.settings["mixes"] and len(sound) == length:
                    self.play(start, sound)

    def take(self, said, run):
        if "levels" in said:
            return self.levels.append(said["levels"])
        if "log" in said:
            self.log("films", said["log"])
        self.status = said.get("status", self.status) if self.on else "idle"
        if film := said.get("film"):
            film["id"] = f"{run}.{film['number']}"
            self.films = [f for f in self.films if f["id"] != film["id"]][-MAX_FILMS + 1 :] + [film]

    def state(self):
        return {"plex": bool(self.address), "on": self.on, "status": self.status, "films": self.films, **self.settings, "upmix": self.upmix, "upmix_music": self.upmix_music}

    def meters(self):
        """What is heard now and in the next second or so, each with the ms left before it is."""
        now = time.monotonic_ns()
        return [{**level, "start": (level["start"] - now) // 1_000_000} for level in list(self.levels) if level["start"] > now - 300_000_000]

    def lines(self):
        """For the report."""
        lines = ["", "--- films recognised ---", f"on={self.on} plex={bool(self.address)} status={self.status} music={self.music} {self.settings}"]
        for f in self.films:
            lines.append(f"film {f['id']} [{f['app']}] tracks={json.dumps(f['tracks'])}")
            lines.append("   " + " ".join(f"{k}={f[k]}" for k in ("track", "heard", "matched", "in_time", "first", "found", "lost", "slips",
                                                                  "error", "gain", "levels", "plex_off", "reading", "best", "replaced")))
        return lines
