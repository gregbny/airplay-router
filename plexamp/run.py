"""Starts Plexamp, and sends its sound to the airplay-router container. Standard library only."""

import fcntl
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
from pathlib import Path

DATA = Path(os.environ.get("HOME", "/data"))
PIPE = Path("/run/plexamp/audio")
ROUTER, _, PORT = os.environ.get("ROUTER", "").strip().partition(":")
VERSION_URL = "https://plexamp.plex.tv/headless/version.json"
SOURCE = re.compile(r"https://plexamp\.plex\.tv/headless/Plexamp-Linux-headless-v([\d.]+)\.tar\.bz2")
PIPE_BYTES = 16384  # short, or a pause would be heard late


def log(line):
    print(f"router: {line}", flush=True)


def install():
    """The folder of the wanted version, by default the first one that was installed."""
    installed = sorted(DATA.glob("app-*/plexamp/js/index.js"), key=lambda p: p.stat().st_mtime)
    wanted = os.environ.get("PLEXAMP_VERSION", "").strip()
    for path in reversed(installed):
        if wanted in ("", path.parts[-4][4:]):
            return path
    url = f"https://plexamp.plex.tv/headless/Plexamp-Linux-headless-v{wanted}.tar.bz2"
    if not wanted or wanted == "latest":
        with urllib.request.urlopen(VERSION_URL, timeout=30) as response:
            url = json.load(response)["updateUrl"]
    match = SOURCE.fullmatch(url)
    if not match:
        raise ValueError(f"unexpected address: {url}")
    folder, temporary = DATA / f"app-{match[1]}", DATA / "download"
    if not (folder / "plexamp/js/index.js").exists():
        log(f"downloading {url}")
        subprocess.run(["rm", "-rf", str(temporary)], check=True)
        temporary.mkdir()
        with urllib.request.urlopen(url, timeout=60) as response:
            subprocess.run(["tar", "-xj", "--no-same-owner", "-C", str(temporary)], input=response.read(), check=True)
        temporary.rename(folder)
    return folder / "plexamp/js/index.js"


def forward(pipe):
    """The pipe to the router, which reads at the pace of the music: Plexamp follows."""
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


def main():
    if not ROUTER:
        sys.exit("ROUTER is missing: the IP address of the airplay-router container")
    DATA.mkdir(parents=True, exist_ok=True)
    PIPE.parent.mkdir(parents=True, exist_ok=True)
    if not PIPE.exists():
        os.mkfifo(PIPE, 0o600)
    pipe = os.open(PIPE, os.O_RDWR)  # read and write: never an end of file
    fcntl.fcntl(pipe, 1031, PIPE_BYTES)  # F_SETPIPE_SZ
    threading.Thread(target=forward, args=(pipe,), daemon=True).start()
    process = None

    def stop(*_):
        if process:
            process.terminate()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    while True:
        try:
            process = subprocess.Popen(["node", str(install())], cwd=DATA, stdin=subprocess.DEVNULL)
            log(f"Plexamp stopped with code {process.wait()}, restarting in 10 s")
        except (OSError, ValueError, KeyError, subprocess.CalledProcessError) as error:
            log(f"Plexamp can't start: {error!r}, trying again in 10 s")
        time.sleep(10)


if __name__ == "__main__":
    main()
