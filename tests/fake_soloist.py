#!/usr/bin/python3
"""Stands for Spotify Soloist in the tests: same options, same WebSocket messages, and it plays through PulseAudio,
without an account.

Track n is a burst of 0.2 s every 3 s, as loud as n thousand. Also asked by the test, over HTTP on port 9091:
/play (the phone chooses the speaker), /resume, /orders.
"""
import base64
import ctypes
import hashlib
import json
import math
import struct
import sys
import threading
import time
from array import array
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

if "--version" in sys.argv:
    print(f"soloist 9.9.9.9 build {int(time.time())} (20261224) (gtest) (linux/x86_64)")
    sys.exit()
assert sys.argv[1] != "setup-api-key", "the test gives the key to the real one"
assert "--volume-passthrough" in sys.argv

RATE, BLOCK = 44100, 1024  # frames
state = {"status": "idle", "track": 4, "at": 0, "volume": int(sys.argv[sys.argv.index("-i") + 1]), "active": False}
orders, clients, reserves, lock = [], [], [], threading.Condition()


def tone(track, i):
    return track * 1000 / 32768 * math.cos(i * 0.06) if RATE <= i < 1.2 * RATE else (i % 2 * 2 - 1) * 3 / 32768  # never a real silence


sounds = {n: array("f", [v for i in range(3 * RATE) for v in [tone(n, i)] * 2]).tobytes() for n in range(4, 8)}


def send(client, message):
    text = json.dumps(message).encode()
    try:
        client.write(bytes([0x81, 126]) + struct.pack("!H", len(text)) + text)
        client.flush()
    except OSError:
        clients.remove(client)


def emit(kind, **data):
    for client in list(clients):
        send(client, {"type": kind, **data})


def named(name, **more):
    return {"uri": "spotify:test:" + name, "entity_type": "track", "decorations": {"identity": {"name": name}, **more}}


def item():
    cover = [{"url": "http://spotify:9091/cover.png", "size": "large"}]
    return named(f"Track {state['track']}", parent={"entity": named("Tests")}, creators=[{"entity": named("Fake")}],
                 visual_identity={"cover": cover}, playback={"duration_ms": 200000})


def position():
    return {"position_ms": state["at"] * 1000 // RATE, "timestamp_ms": int(time.time() * 1000), "speed": float(state["status"] == "playing")}


def snapshot():
    return {"type": "playback_state", "status": state["status"], "item": item(), "position": position(), "volume": state["volume"], "is_active": state["active"]}


def play():
    """With the simple interface of libpulse. A pause: nothing more is written, what was goes on."""
    class Format(ctypes.Structure):
        _fields_ = [("format", ctypes.c_int), ("rate", ctypes.c_uint32), ("channels", ctypes.c_uint8)]

    pulse, error = ctypes.CDLL("libpulse-simple.so.0"), ctypes.c_int()
    pulse.pa_simple_new.restype, pulse.pa_simple_get_latency.restype = ctypes.c_void_p, ctypes.c_uint64
    out = ctypes.c_void_p(pulse.pa_simple_new(None, b"fake", 1, None, b"music", ctypes.byref(Format(5, RATE, 2)), None, None, ctypes.byref(error)))
    assert out, f"PulseAudio refuses: {error.value}"
    track = None
    while True:
        with lock:
            while state["status"] != "playing":
                lock.wait()
            if track not in (None, state["track"]):
                pulse.pa_simple_flush(out, None)
            track = state["track"]
            start = state["at"] % (3 * RATE)
            block = sounds[track][start * 8 : (start + BLOCK) * 8]
            state["at"] += len(block) // 8
        assert pulse.pa_simple_write(out, block, len(block), ctypes.byref(error)) == 0
        reserves.append(pulse.pa_simple_get_latency(out, None) // 1000)


def load(track):
    with lock:
        state.update(track=track, at=0, status="playing", active=True)
        lock.notify_all()
    emit("track_changed", item=item())
    emit("position_sync", position=position())
    for client in list(clients):
        send(client, snapshot())


def command(client, message):
    name = message["command"]
    orders.append(name)
    if client:
        send(client, {"type": "command_result", "command": name})
    if name == "set_volume":
        state["volume"] = message["volume"]
        emit("volume_changed", volume=state["volume"])
    elif name in ("play", "pause"):
        with lock:
            state["status"] = {"play": "playing", "pause": "paused"}[name]
            lock.notify_all()
        emit("playback_changed", status=state["status"])
        emit("position_sync", position=position())
    elif name == "skip_next":
        load(state["track"] + 1)


class Api(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        key = self.headers["Sec-WebSocket-Key"] + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", base64.b64encode(hashlib.sha1(key.encode()).digest()).decode())
        self.end_headers()
        clients.append(self.wfile)
        send(self.wfile, {"type": "auth_state", "logged_in": True, "is_active": state["active"], "device_name": "Test"})
        send(self.wfile, snapshot())
        while len(head := self.rfile.read(2)) == 2:
            size = head[1] & 127
            mask = self.rfile.read(4)
            text = bytes(b ^ mask[i % 4] for i, b in enumerate(self.rfile.read(size)))
            if head[0] == 0x81:
                command(self.wfile, json.loads(text))
        self.close_connection = True

    def log_message(self, *args):
        pass


class Test(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/play":
            load(4)
        elif self.path == "/resume":
            command(None, {"command": "play"})
        elif self.path == "/reserves":
            print("reserve in ms:", reserves[-400::10], flush=True)
        body = b"\x89PNG\r\n\x1a\n" + bytes(3000) if self.path == "/cover.png" else json.dumps(orders).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


threading.Thread(target=play, daemon=True).start()
threading.Thread(target=ThreadingHTTPServer(("", 9091), Test).serve_forever, daemon=True).start()
ThreadingHTTPServer(("127.0.0.1", 9090), Api).serve_forever()
