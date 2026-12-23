"""A Plex server with one album of two tones, for the tests of the music player. Answers JSON or XML, as asked."""
import json
import math
import re
import ssl
import struct
import subprocess
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse
from xml.sax.saxutils import quoteattr

SECONDS, MACHINE = 60, "0123456789abcdef0123456789abcdef01234567"
TONES = {1: (44100, 1000), 2: (48000, 500)}

pins = []


def make():
    for number, (rate, tone) in TONES.items():
        with wave.open(f"/tmp/{number}.wav", "wb") as f:
            f.setparams((2, 2, rate, 0, "NONE", ""))
            f.writeframes(b"".join(struct.pack("<hh", *[int(8000 * math.sin(2 * math.pi * tone * i / rate))] * 2)
                                   for i in range(rate)) * SECONDS)
        subprocess.run(["flac", "-sf", f"/tmp/{number}.wav", "-o", f"/tmp/{number}.flac"], check=True)


def track(number):
    part = {"id": number, "key": f"/library/parts/{number}/1/file.flac", "duration": SECONDS * 1000, "container": "flac",
            "file": f"/music/{number}.flac", "size": len(open(f"/tmp/{number}.flac", "rb").read()),
            "Stream": [{"id": number, "streamType": 2, "selected": True, "codec": "flac", "channels": 2, "bitDepth": 16,
                        "samplingRate": TONES[number][0], "bitrate": 700}]}
    return {"ratingKey": str(number), "key": f"/library/metadata/{number}", "type": "track", "title": f"Song {number}",
            "parentRatingKey": "10", "grandparentRatingKey": "20", "grandparentTitle": "Someone", "parentTitle": "Album",
            "thumb": "/library/metadata/10/thumb/1", "parentThumb": "/library/metadata/10/thumb/1", "index": number,
            "duration": SECONDS * 1000, "playQueueItemID": number, "librarySectionID": 1,
            "Media": [{"id": number, "duration": SECONDS * 1000, "bitrate": 700, "audioChannels": 2, "audioCodec": "flac",
                       "container": "flac", "Part": [part]}]}


def xml(name, value):
    inner = "".join(xml(k, v) for k, items in value.items() if isinstance(items, list) for v in items)
    return f"<{name}" + "".join(f" {k}={quoteattr(str(v))}" for k, v in value.items() if not isinstance(v, list)) + f">{inner}</{name}>"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = urlparse(self.path).path
        print("plex:", self.command, self.path[:300], "accept", self.headers.get("Accept"), self.headers.get("Range") or "", flush=True)
        content, status, more = "application/json", 200, {}
        if found := re.match(r"/library/parts/(\d+)/", path):
            body, content = open(f"/tmp/{found[1]}.flac", "rb").read(), "audio/flac"
            if part := re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or ""):
                start, end = int(part[1]), min(int(part[2] or len(body)), len(body) - 1)
                more, status = {"Content-Range": f"bytes {start}-{end}/{len(body)}"}, 206
                body = body[start:end + 1]
        else:
            answer = {"size": 1, "machineIdentifier": MACHINE, "version": "1.40.0.0", "friendlyName": "Test", "claimed": True}
            if path.startswith("/playQueues"):
                answer = {"size": 2, "playQueueID": 1, "playQueueSelectedItemID": 1, "playQueueSelectedItemOffset": 0,
                          "playQueueTotalCount": 2, "playQueueVersion": 1, "playQueueShuffled": False, "Metadata": [track(1), track(2)]}
            elif found := re.match(r"/library/metadata/(\d+)$", path):
                answer = {"size": 1, "Metadata": [track(int(found[1]))]} if int(found[1]) in TONES else {"size": 0}
            elif path.startswith("/api/v2/pins"):  # as if the code had been accepted at the second question
                pins.append(path)
                done = len([p for p in pins if p != "/api/v2/pins"]) > 1
                answer = {"id": 7, "code": "ABCD", "qr": "https://plex.tv/api/v2/pins/qr/ABCD", "product": "Caldera", "trusted": False,
                          "clientIdentifier": "test", "expiresIn": 900, "createdAt": "2026-01-01T00:00:00Z",
                          "expiresAt": "2036-01-01T00:00:00Z", "authToken": "not-a-token" if done else None}
            elif path == "/api/v2/resources":  # plex.tv's part: where the server is
                answer = [{"name": "Test", "product": "Plex Media Server", "productVersion": "1.40.0.0", "platform": "Linux",
                           "provides": "server", "clientIdentifier": MACHINE, "accessToken": "not-a-token", "owned": True,
                           "presence": True, "httpsRequired": False, "publicAddress": "127.0.0.1", "publicAddressMatches": True,
                           "connections": [{"protocol": "http", "address": "127.0.0.1", "port": 32400, "local": True,
                                            "relay": False, "IPv6": False, "uri": "http://127.0.0.1:32400"}]}]
            elif path == "/library/sections":
                answer = {"size": 1, "Directory": [{"key": "1", "type": "artist", "title": "Music", "uuid": "u"}]}
            if path.startswith("/api/v2/"):
                body = json.dumps(answer).encode()
            elif "json" in (self.headers.get("Accept") or ""):
                body = json.dumps({"MediaContainer": answer}).encode()
            else:
                body, content = xml("MediaContainer", answer).replace("Metadata", "Track").encode(), "text/xml"
        self.send_response(status)
        for name, value in {"Content-Type": content, "Content-Length": len(body), "Accept-Ranges": "bytes", **more}.items():
            self.send_header(name, str(value))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_POST = do_PUT = do_GET

    def log_message(self, *args):
        pass


def play(ask, number=1):
    """What the phone sends: the queue, on this server."""
    return ask("playback/playMedia", key=f"/library/metadata/{number}", containerKey="/playQueues/1?own=1", machineIdentifier=MACHINE,
               protocol="http", address="127.0.0.1", port=32400, token="not-a-token", offset=0)


def serve():
    """The server, and plex.tv: the container's /etc/hosts sends it here, with a certificate made on the spot."""
    make()
    names = "subjectAltName=DNS:plex.tv,DNS:*.plex.tv"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=plex.tv", "-addext", names,
                    "-keyout", "/tmp/key.pem", "-out", "/usr/local/share/ca-certificates/test.crt"], check=True, capture_output=True)
    subprocess.run(["update-ca-certificates"], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain("/usr/local/share/ca-certificates/test.crt", "/tmp/key.pem")
    secure = ThreadingHTTPServer(("", 443), Handler)
    secure.socket = context.wrap_socket(secure.socket, server_side=True)
    for server in (secure, ThreadingHTTPServer(("", 32400), Handler)):
        threading.Thread(target=server.serve_forever, daemon=True).start()
