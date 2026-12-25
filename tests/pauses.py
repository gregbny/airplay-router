"""Inside a sender's container that nothing else feeds: OwnTone is paused and restarted again and again while its pipe
is fed. It used to free the same buffer twice now and then, and died."""
import os
import struct
import subprocess
import sys
import threading
import time
import urllib.request

FRAMES, RATE = 1470, 44100


def feed():
    pipe, at = None, 0
    while True:
        now = time.monotonic_ns()
        at = max(at, now + 200_000_000)
        if at > now + 700_000_000:
            time.sleep(0.02)
            continue
        try:
            if pipe is None:
                pipe = os.open("/run/relay/router.timed", os.O_WRONLY)
            data = struct.pack("=4sIq", b"ARTR", FRAMES * 4, at) + b"\1\0\1\0" * FRAMES
            while data:
                data = data[os.write(pipe, data) :]
        except OSError:
            pipe = None
            time.sleep(0.1)
        at += FRAMES * 1_000_000_000 // RATE


def ask(action):
    request = urllib.request.Request(f"http://127.0.0.1:3689/api/player/{action}", method="PUT")
    try:
        urllib.request.urlopen(request, timeout=5).read()
    except urllib.error.HTTPError:
        pass  # nothing to pause at that moment


def number():
    return subprocess.run(["pidof", "owntone"], capture_output=True, text=True).stdout.strip()


threading.Thread(target=feed, daemon=True).start()
time.sleep(5)
first, end, done = number(), time.monotonic() + float(sys.argv[1]), 0
while time.monotonic() < end:
    try:
        for action in ("pause", "play"):
            ask(action)
            time.sleep(0.03)
    except OSError as error:
        sys.exit(f"after {done} pauses OwnTone doesn't answer: {error!r}")
    done += 1
    if number() != first:
        sys.exit(f"after {done} pauses OwnTone had died")
print(f"{done} pauses, and OwnTone is still there")
