"""Runs in Caldera's container, for the tests: a Plex server with one album, and plex.tv, which accepts any code. Then
starts the container's own program. The real Caldera signs in and plays, without an account."""
import base64
import json
import math
import random
import re
import ssl
import struct
import subprocess
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlparse

SECONDS, MACHINE = 120, "0123456789abcdef0123456789abcdef01234567"
RATES = {1: 44100, 2: 48000}  # the second isn't the router's: it must be converted
EXPIRED = Path("/tmp/expired")  # when it is there, plex.tv refuses the account
PICTURE = base64.b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg==")
questions = []


def make():
    """A burst every 3 seconds, on a faint noise: as in music, no moment is like another one, and there are no zeros."""
    for number, rate in RATES.items():
        with wave.open(f"/tmp/{number}.wav", "wb") as f:
            f.setparams((2, 2, rate, 0, "NONE", ""))
            noise = random.Random(number)
            f.writeframes(b"".join(struct.pack("<hh", *[noise.randrange(-300, 301) + int(9000 * math.cos(i * 0.05)) * (rate <= i % (3 * rate) < 1.2 * rate)] * 2)
                                   for i in range(SECONDS * rate)))
        subprocess.run(["flac", "-sf", f"/tmp/{number}.wav", "-o", f"/tmp/{number}.flac"], check=True)


def track(number):
    part = {"id": number, "key": f"/library/parts/{number}/1/file.flac", "duration": SECONDS * 1000, "container": "flac",
            "file": f"/music/{number}.flac", "size": len(open(f"/tmp/{number}.flac", "rb").read()),
            "Stream": [{"id": number, "streamType": 2, "selected": True, "codec": "flac", "channels": 2, "bitDepth": 16,
                        "samplingRate": RATES[number], "bitrate": 700}]}
    return {"ratingKey": str(number), "key": f"/library/metadata/{number}", "type": "track", "title": f"Song {number}",
            "parentRatingKey": "10", "grandparentRatingKey": "20", "grandparentTitle": "Someone", "parentTitle": "Album",
            "thumb": "/library/metadata/10/thumb/1", "parentThumb": "/library/metadata/10/thumb/1", "index": number,
            "duration": SECONDS * 1000, "playQueueItemID": number, "librarySectionID": 1,
            "Media": [{"id": number, "duration": SECONDS * 1000, "bitrate": 700, "audioChannels": 2, "audioCodec": "flac",
                       "container": "flac", "Part": [part]}]}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self):
        path = urlparse(self.path).path
        if path.startswith("/devices/"):  # where it says the phones can reach it
            sent = unquote(self.path) + unquote(self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode())
            print("plex.tv was told:", re.findall(r"https?://[0-9.]+:\d+", sent), flush=True)
        content, status, more = "application/json", 200, {}
        if found := re.match(r"/library/parts/(\d+)/", path):
            body, content = open(f"/tmp/{found[1]}.flac", "rb").read(), "audio/flac"
            if part := re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range") or ""):
                start, end = int(part[1]), min(int(part[2] or len(body)), len(body) - 1)
                more, status = {"Content-Range": f"bytes {start}-{end}/{len(body)}"}, 206
                body = body[start:end + 1]
        elif "/thumb/" in path:
            body, content, status = PICTURE, "image/png", 200 if self.headers.get("X-Plex-Token") == "not-a-token" else 401
        elif path.startswith("/devices/") and EXPIRED.exists():
            body, status = b"{}", 401
        else:
            answer = {"size": 1, "machineIdentifier": MACHINE, "version": "1.40.0.0", "friendlyName": "Test", "claimed": True}
            if path.startswith("/playQueues"):
                answer = {"size": 2, "playQueueID": 1, "playQueueSelectedItemID": 1, "playQueueSelectedItemOffset": 0,
                          "playQueueTotalCount": 2, "playQueueVersion": 1, "playQueueShuffled": False, "Metadata": [track(1), track(2)]}
            elif found := re.match(r"/library/metadata/(\d+)$", path):
                answer = {"size": 1, "Metadata": [track(int(found[1]))]} if int(found[1]) in RATES else {"size": 0}
            elif path.startswith("/api/v2/pins"):  # as if the code was typed before the second question
                questions[:] = [*questions, path] if self.command == "GET" else []
                accepted = len(questions) > 1
                if accepted:
                    EXPIRED.unlink(missing_ok=True)
                answer = {"id": 7, "code": "ABCD", "expiresIn": 900, "expiresAt": "2036-01-01T00:00:00Z",
                          "authToken": "not-a-token" if accepted else None}
            elif path == "/api/v2/resources":  # plex.tv's part: where the server is
                answer = [{"name": "Test", "product": "Plex Media Server", "productVersion": "1.40.0.0", "platform": "Linux",
                           "provides": "server", "clientIdentifier": MACHINE, "accessToken": "not-a-token", "owned": True,
                           "presence": True, "httpsRequired": False, "publicAddress": "127.0.0.1", "publicAddressMatches": True,
                           "connections": [{"protocol": "http", "address": "127.0.0.1", "port": 32400, "local": True,
                                            "relay": False, "IPv6": False, "uri": "http://127.0.0.1:32400"}]}]
            elif path == "/library/sections":
                answer = {"size": 1, "Directory": [{"key": "1", "type": "artist", "title": "Music", "uuid": "u"}]}
            body = json.dumps(answer if path.startswith("/api/v2/") else {"MediaContainer": answer}).encode()
        self.send_response(status)
        for name, value in {"Content-Type": content, "Content-Length": len(body), "Accept-Ranges": "bytes", **more}.items():
            self.send_header(name, str(value))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    do_HEAD = do_POST = do_PUT = do_GET

    def log_message(self, *args):
        pass


def serve():
    """The server, and plex.tv: the container's /etc/hosts sends it here, with a certificate made on the spot."""
    make()
    certificate = "/usr/local/share/ca-certificates/test.crt"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2", "-subj", "/CN=plex.tv", "-addext",
                    "subjectAltName=DNS:plex.tv,DNS:*.plex.tv", "-keyout", "/tmp/key.pem", "-out", certificate], check=True, capture_output=True)
    subprocess.run(["update-ca-certificates"], check=True, capture_output=True)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(certificate, "/tmp/key.pem")
    secure = ThreadingHTTPServer(("", 443), Handler)
    secure.socket = context.wrap_socket(secure.socket, server_side=True)
    for server in (secure, ThreadingHTTPServer(("", 32400), Handler)):
        threading.Thread(target=server.serve_forever, daemon=True).start()


if __name__ == "__main__":
    serve()
    sys.path.insert(0, "/app")
    import run
    run.main()
