"""Starts Caldera Music, and sends its sound to the airplay-router container. Standard library only."""

import fcntl
import hashlib
import ipaddress
import json
import os
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.request
import xml.etree.ElementTree as ElementTree
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

import front

DATA = Path(os.environ.get("HOME", "/data"))
PREFERENCES = DATA / ".config/caldera-music/preferences.json"
PIPE = Path("/run/caldera/audio")
ROUTER, _, PORT = os.environ.get("ROUTER", "").strip().partition(":")
NAME = os.environ.get("PLAYER_NAME", "").strip() or "Maison"
RELEASES = "https://releases.caldera.homes/music/headless"
TESTED = "1.1.0"  # the version the tests play, and the archive they got
TESTED_SHA256 = "4768226a8077bf01c37caf622fdc2f317b02018a95d5fc0b1f7867b41fda189f"
PIPE_BYTES = 16384  # short, or a pause would be heard late
ARTWORK_PORT = 32501
# The volume belongs to the speakers, see front.py: Caldera starts at 20% otherwise
SETTINGS = {"audio.masterVolume": 100, "audio.sampleRate": 44100, "audio.channels": 2,
            "player.pauseFadeDuration": 0, "player.resumeFadeDuration": 0,  # the router joins both sides of a pause
            "audio.outputDeviceUid": "default", "companion.port": 32500, "companion.clientName": NAME}


def log(line):
    print(f"router: {line}", flush=True)


def fetch(address):
    """With curl, as Caldera's own installer: its site refuses Python's client."""
    return subprocess.run(["curl", "-fsSL", "--max-time", "300", address], check=True, stdout=subprocess.PIPE).stdout


def install():
    """The folder of the wanted version, by default the one that was tested. Caldera can't update itself in here."""
    version = os.environ.get("CALDERA_VERSION", "").strip() or TESTED
    if version == "latest":
        version = json.loads(fetch(f"{RELEASES}/latest/latest.json"))["version"]
    if not re.fullmatch(r"\d+(\.\d+)+(-beta\.\d+)?", version):
        raise ValueError(f"unexpected version: {version}")
    folder, temporary = DATA / f"app-{version}", DATA / "download"
    if not folder.exists():
        url = f"{RELEASES}/v{version}/caldera-music-{version}-linux-x86_64.tar.gz"
        log(f"downloading {url}")
        archive = fetch(url)
        if version == TESTED and hashlib.sha256(archive).hexdigest() != TESTED_SHA256:
            raise ValueError("this isn't the archive that was tested")
        subprocess.run(["rm", "-rf", str(temporary)], check=True)
        temporary.mkdir()
        subprocess.run(["tar", "-xz", "--no-same-owner", "-C", str(temporary)], input=archive, check=True)
        temporary.rename(folder)
    return folder


def caldera(folder, *options, preload="", **more):
    return subprocess.Popen([str(folder / "bin/caldera-music"), *options], cwd=DATA, stdin=subprocess.DEVNULL,
                            env={**os.environ, "LD_LIBRARY_PATH": str(folder / "lib"), "LD_PRELOAD": preload}, **more)


def token():
    try:
        return json.loads(PREFERENCES.read_text()).get("plex", {}).get("token")
    except (OSError, ValueError):
        return None


def forget():
    preferences = json.loads(PREFERENCES.read_text())
    preferences["plex"].pop("token", None)
    PREFERENCES.write_text(json.dumps(preferences, indent=2))


def forward(pipe):
    """The pipe to the router, which reads at the pace of the music: Caldera follows."""
    refused = False
    while True:
        try:
            with socket.socket() as connection:
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, PIPE_BYTES)
                connection.settimeout(5)
                connection.connect((ROUTER, int(PORT or 8093)))
                connection.settimeout(None)
                connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
                log(f"connected to {ROUTER}")
                refused = False
                while data := os.read(pipe, 4096):
                    connection.sendall(data)
        except OSError as error:
            if not refused:
                log(f"airplay-router ({ROUTER}) can't be reached: {error}")
            refused = True
            time.sleep(3)


class Artwork(BaseHTTPRequestHandler):
    """For the router. The pictures of the Plex server that plays: Caldera doesn't say with which token to get them.
    And the volume."""

    volume = None
    PATH = re.compile(r"/library/metadata/\d+/(thumb|art)/\d+")

    def do_GET(self):
        url = urlparse(self.path)
        if url.path == "/volume":
            return self.tell_volume({name: int(value[0]) for name, value in parse_qs(url.query).items() if value[0].isdecimal()})
        try:
            if not self.PATH.fullmatch(self.path):
                raise ValueError(self.path)
            poll = urllib.request.Request(f"http://127.0.0.1:{front.INSIDE}/player/timeline/poll?wait=0&commandID=1",
                                          headers={"X-Plex-Client-Identifier": "airplay-router-artwork"})
            with urllib.request.urlopen(poll, timeout=2) as response:
                line = next(t for t in ElementTree.fromstring(response.read()).iter("Timeline") if t.get("address"))
            host, protocol = line.get("address"), line.get("protocol") or "http"
            try:
                ipaddress.ip_address(host)
                protocol = "http"  # no certificate is for an address
            except ValueError:
                pass
            # A cover can weigh 10 MB: Plex makes it light. As it is if it can't
            light = "/photo/:/transcode?" + urlencode({"width": 800, "height": 800, "minSize": 1, "upscale": 0, "format": "jpeg", "url": self.path})
            for path in (light, self.path):
                try:
                    picture = urllib.request.Request(f"{protocol}://{host}:{line.get('port') or 32400}{path}", headers={"X-Plex-Token": token() or ""})
                    with urllib.request.urlopen(picture, timeout=5) as response:
                        body, kind = response.read(1 << 24), response.headers.get("Content-Type", "image/jpeg")
                    if kind.startswith("image/"):
                        break
                except OSError:
                    if path == self.path:
                        raise
        except (OSError, ValueError, StopIteration, ElementTree.ParseError):
            return self.send_error(404)
        self.answer(kind, body)

    def tell_volume(self, values):
        """`set`: the speakers have that one. `known`: answered once it is another one."""
        if "set" in values:
            self.volume.by = "the speakers"
            self.volume.set(values["set"])
            level = self.volume.level
        else:
            level = self.volume.wait(values.get("known"))
        self.answer("application/json", json.dumps({"volume": level, "by": self.volume.by}).encode())

    def answer(self, kind, body):
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    if not ROUTER:
        sys.exit("ROUTER is missing: the IP address of the airplay-router container")
    DATA.mkdir(parents=True, exist_ok=True)
    PIPE.parent.mkdir(parents=True, exist_ok=True)
    if not PIPE.exists():
        os.mkfifo(PIPE, 0o600)
    pipe = os.open(PIPE, os.O_RDWR)  # read and write: never an end of file
    try:
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, PIPE_BYTES)
    except OSError as error:  # root has many pipes on this server: Linux gave a shorter one, 8 kB, which does as well
        log(f"the pipe keeps its size, {fcntl.fcntl(pipe, fcntl.F_GETPIPE_SZ)} bytes: {error}")
    threading.Thread(target=forward, args=(pipe,), daemon=True).start()
    Artwork.volume = front.start(log)
    threading.Thread(target=ThreadingHTTPServer(("", ARTWORK_PORT), Artwork).serve_forever, daemon=True).start()
    process = None

    def stop(*_):
        if process:
            process.terminate()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while True:
        try:
            folder = install()
            if not token():
                log("scan the QR code below with a phone, or type the code on https://plex.tv/link")
                process = caldera(folder, "--login", "--player-name", NAME, "--device", "default")
                process.wait()
                if not token():
                    log("not signed in, here is another code")
                    time.sleep(5)
                    continue
                log("signed in")
            process = caldera(folder, *[option for name, value in SETTINGS.items() for option in ("--set", f"{name}={value}")])
            process.wait()
            process = caldera(folder, preload="/app/port.so", stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")
            refused = False
            for line in process.stdout:
                print(line, end="", flush=True)
                refused = refused or "auth_expired" in line
            log(f"Caldera stopped with code {process.wait()}")
            if refused:
                forget()
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
            log(f"Caldera can't start: {error!r}, trying again")
        time.sleep(10)


if __name__ == "__main__":
    main()
