"""Stands for go-librespot in the tests: same pipe, same API, without an account.

Track n is a burst of 0.2 s every 3 s, as loud as n thousand. Also asked by the test: POST /test/play
(a session starts), GET /test/orders.
"""
import base64
import hashlib
import json
import math
import os
import struct
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

RATE, BLOCK = 44100, 2048  # frames: 8192 bytes, as go-librespot writes
state = {"playing": False, "track": 4, "at": 0, "volume": 25}
orders, clients, lock = [], [], threading.Condition()


def tone(track, i):
    return int(track * 1000 * math.cos(i * 0.06)) if RATE <= i % (3 * RATE) < 1.2 * RATE else 0


sounds = {n: b"".join(struct.pack("<hh", tone(n, i), tone(n, i)) for i in range(3 * RATE)) for n in range(4, 9)}


def emit(kind, **data):
    text = json.dumps({"type": kind, "data": data}).encode()
    for client in list(clients):
        try:
            client.write(bytes([0x81, 126]) + struct.pack("!H", len(text)) + text)
            client.flush()
        except OSError:
            clients.remove(client)


def play():
    pipe = open(os.environ["PIPE"], "wb", buffering=0)
    while True:
        with lock:  # held while writing, as in go-librespot
            while not state["playing"]:
                lock.wait()
            sound, at = sounds[state["track"]], state["at"] % (3 * RATE)
            block = sound[at * 4 : (at + BLOCK) * 4]
            pipe.write(block)
            state["at"] += len(block) // 4
        time.sleep(0)


def load(track):
    emit("will_play")
    with lock:
        state.update(track=track, at=0, playing=True)
        lock.notify_all()
    emit("metadata", name=f"Track {track}", artist_names=["Fake"], album_name="Tests", duration=200000, position=0,
         album_cover_url="http://127.0.0.1:3678/cover.png")
    emit("playing", resume=False)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def reply(self, body=b"", kind="application/json"):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/events":
            key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
            self.send_response(101)
            self.send_header("Upgrade", "websocket")
            self.send_header("Connection", "Upgrade")
            self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
            self.end_headers()
            clients.append(self.wfile)
            self.rfile.read(1)
            self.close_connection = True
        elif self.path == "/player/volume":
            self.reply(json.dumps({"value": state["volume"], "max": 100}).encode())
        elif self.path == "/test/orders":
            self.reply(json.dumps(orders).encode())
        else:
            self.reply(b"\x89PNG\r\n\x1a\n" + bytes(3000), "image/png")

    def do_POST(self):
        values = json.loads(self.rfile.read(int(self.headers["Content-Length"] or 0)) or b"{}")
        order = self.path.rsplit("/", 1)[1]
        self.reply()
        if self.path.startswith("/player/"):
            orders.append(order)
        if order == "volume":
            state["volume"] = values["volume"]
        elif order == "pause":
            with lock:
                state["playing"] = False
            emit("paused")
        elif order == "resume":
            with lock:
                state["playing"] = True
                lock.notify_all()
            emit("playing", resume=True)
        elif order == "next":
            load(state["track"] + 1)
        elif order == "play":
            load(4)

    def log_message(self, *args):
        pass


threading.Thread(target=play, daemon=True).start()
ThreadingHTTPServer(("127.0.0.1", 3678), Handler).serve_forever()
