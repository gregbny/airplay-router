"""Gives the AirPlay audio to listener.py, a separate program, and keeps what it says for the page.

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
        self.on = False
        self.queue = deque(maxlen=QUEUE)  # when full, the oldest go
        self.ready = threading.Condition()
        self.process = None
        self.status = "idle"
        self.films = []  # numbers of each film, see listener.Watched
        self.runs = 0

    def start(self):
        threading.Thread(target=self.feed, daemon=True).start()

    def switch(self, on):
        self.on = on and bool(self.address)
        if not self.on:
            self.queue.clear()
            self.status = "idle"
            if self.process:
                self.process.kill()

    def hear(self, start, audio):
        if self.on:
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
                self.process.stdin.write(relay.audio_record(start, audio))
                self.process.stdin.flush()
            except (OSError, ValueError) as error:
                if self.on:
                    self.log("films", f"the recognition stopped ({type(error).__name__}), starting again in 10 s")
                    self.status = "trouble"
                    time.sleep(10)

    def run(self):
        # one thread for the computing: the rest of the machine is for the sound
        env = {**os.environ, "PLEX_URL": self.address, "PLEX_TOKEN": self.token, "OPENBLAS_NUM_THREADS": "1", "OMP_NUM_THREADS": "1"}
        self.process = subprocess.Popen(self.COMMAND, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env)
        self.runs += 1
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

    def take(self, said, run):
        if "log" in said:
            self.log("films", said["log"])
        self.status = said.get("status", self.status) if self.on else "idle"
        if film := said.get("film"):
            film["id"] = f"{run}.{film['number']}"
            self.films = [f for f in self.films if f["id"] != film["id"]][-MAX_FILMS + 1 :] + [film]

    def state(self):
        return {"plex": bool(self.address), "on": self.on, "status": self.status, "films": self.films}

    def lines(self):
        """For the report."""
        lines = ["", "--- films recognised (listening only) ---", f"on={self.on} plex={bool(self.address)} status={self.status}"]
        for f in self.films:
            lines.append(f"film {f['id']} [{f['app']}] tracks={json.dumps(f['tracks'])}")
            lines.append("   " + " ".join(f"{k}={f[k]}" for k in ("track", "heard", "matched", "in_time", "first", "found", "lost", "slips",
                                                                  "error", "gain", "levels", "plex_off", "reading")))
        return lines
