"""Plexamp's part in the tests: aplay plays through /etc/asound.conf, and this answers for the player."""
import math
import os
import struct
import subprocess
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

sys.path.insert(0, "/app")
os.environ["ROUTER"] = "probe"
import run

RATE = 48000  # not the router's: ALSA converts
with wave.open("/tmp/bursts.wav", "wb") as f:
    f.setparams((2, 2, RATE, 0, "NONE", ""))
    f.writeframes(b"".join(struct.pack("<hh", *[int(9000 * math.cos(i * 0.05)) if RATE <= i % (3 * RATE) < 1.2 * RATE else 0] * 2)
                           for i in range(3 * RATE)) * 40)
state, orders = {"state": "stopped"}, []
players = []


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urlparse(self.path).path
        if path == "/test/play":
            players.append(subprocess.Popen(["aplay", "-q", "/tmp/bursts.wav"]))
            state["state"] = "playing"
        elif path == "/player/playback/pause":
            orders.append("pause")
            players[-1].send_signal(19)  # SIGSTOP
            state["state"] = "paused"
        body = " ".join(orders) if path == "/test/orders" else (
            f'<MediaContainer><Timeline type="music" state="{state["state"]}" time="1000"><Track ratingKey="1" title="Plex song"'
            ' grandparentTitle="Someone" parentTitle="Album" duration="120000"/></Timeline></MediaContainer>')
        self.send_response(200)
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *args):
        pass


run.PIPE.parent.mkdir(parents=True, exist_ok=True)
os.mkfifo(run.PIPE)
pipe = os.open(run.PIPE, os.O_RDWR)
run.fcntl.fcntl(pipe, 1031, run.PIPE_BYTES)
threading.Thread(target=run.forward, args=(pipe,), daemon=True).start()
ThreadingHTTPServer(("", 32500), Handler).serve_forever()
