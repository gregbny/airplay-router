"""Runs in a test speaker's container: what it plays from a given time on, as a perfect microphone would hear it."""
import os
import sys
import time

sys.path.insert(0, "/app")
import relay

start, seconds = int(sys.argv[1]), float(sys.argv[2])  # CLOCK_MONOTONIC in ns, the same for all containers
audio = bytearray(int(seconds * relay.RATE) * relay.FRAME)
parser, offset = relay.BlockParser(), relay.raw_to_monotonic()
fd = os.open("/run/probe/audio", os.O_RDWR)
os.set_blocking(fd, False)
while time.monotonic_ns() < start + seconds * 1e9:
    try:
        data = os.read(fd, 65536)
    except BlockingIOError:
        time.sleep(0.01)
        continue
    for flags, play_time, block in parser.feed(data):
        at = round((play_time + offset - start) * relay.RATE / 1e9) * relay.FRAME
        if flags & relay.TIMED and 0 <= at <= len(audio) - len(block):
            audio[at : at + len(block)] = block
sys.stdout.buffer.write(audio)
