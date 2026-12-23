"""A pretend Plex server: sessions, one film, its file with ranges. python3 fake_plex.py <port> <film> <tracks json>
POST /set {"offset": s, "state": "playing"} changes what it says."""

import json
import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

TOKEN = "secret-token"


def server(port, film, tracks):
    film, session = Path(film), {}

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def reply(self, status, body, **headers):
            self.send_response(status)
            for name, value in {"Content-Length": len(body), **headers}.items():
                self.send_header(name.replace("_", "-"), str(value))
            self.end_headers()
            try:
                self.wfile.write(body)
            except OSError:
                self.close_connection = True

        def do_POST(self):
            session.clear()
            session.update(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.reply(200, b"")

        def do_GET(self):
            if TOKEN not in (self.headers.get("X-Plex-Token") or self.path):
                return self.reply(401, b"")
            path = self.path.split("?")[0]
            if path == "/file/film.mkv":
                size = film.stat().st_size
                asked = re.match(r"bytes=(\d+)-(\d*)", self.headers.get("Range", ""))
                first = int(asked[1]) if asked else 0
                self.send_response(206 if asked else 200)
                self.send_header("Accept-Ranges", "bytes")
                self.send_header("Content-Range", f"bytes {first}-{size - 1}/{size}")
                self.send_header("Content-Length", str(size - first))
                self.end_headers()
                with film.open("rb") as f:
                    f.seek(first)
                    try:
                        while data := f.read(65536):
                            self.wfile.write(data)
                    except OSError:
                        self.close_connection = True
                return None
            items = []
            if path == "/status/sessions" and session:
                items = [{"type": "movie", "ratingKey": "42", "sessionKey": "1", "viewOffset": int(session["offset"] * 1000),
                          "Player": {"state": session["state"], "product": "Infuse"}}]
            if path == "/library/metadata/42":
                streams = [{"streamType": 1, "index": 0}] + [{"streamType": 2, "index": i + 1, **t} for i, t in enumerate(tracks)]
                items = [{"Media": [{"Part": [{"key": "/file/film.mkv", "Stream": streams}]}]}]
            return self.reply(200, json.dumps({"MediaContainer": {"Metadata": items}}).encode(), Content_Type="application/json")

        def log_message(self, *args):
            pass

    return ThreadingHTTPServer(("", port), Handler)


if __name__ == "__main__":
    server(int(sys.argv[1]), sys.argv[2], json.loads(sys.argv[3])).serve_forever()
