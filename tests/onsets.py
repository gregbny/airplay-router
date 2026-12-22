"""Runs in a test speaker's container: prints when each burst of the test tone must be heard, and when the sound last was."""
import json
import os
import struct
import sys
import time

sys.path.insert(0, "/app")
import relay

parser, quiet, onsets, blocks, last, leads, flushes = relay.BlockParser(), 0, [], 0, None, [], []
peaks = [0, 0]
if "start" in sys.argv:  # nothing played before: a sound in the very first block counts too
    quiet = relay.RATE + 1
offset, began = relay.raw_to_monotonic(), time.monotonic()
fd = os.open("/run/probe/audio", os.O_RDWR)
deadline = time.monotonic() + float(sys.argv[1])
os.set_blocking(fd, False)
while time.monotonic() < deadline:
    try:
        data = os.read(fd, 65536)
    except BlockingIOError:
        time.sleep(0.01)
        continue
    for flags, play_time, audio in parser.feed(data):
        now = time.monotonic_ns() / 1e6
        if flags & relay.FLUSH:  # what isn't played yet must be dropped
            flushes.append(round(now))
            last = min(last or now, now)
        if not flags & relay.TIMED:
            continue
        blocks += 1
        leads.append(round((play_time + offset) / 1e6 - now))
        for i, (left, right) in enumerate(struct.iter_unpack("=hh", audio)):
            peaks = [max(peaks[0], left), max(peaks[1], right)]
            if abs(left) < 1000:
                quiet += 1
            else:
                if quiet > relay.RATE:  # after at least a second of silence
                    onsets.append((play_time + offset) / 1e6 + i * 1000 / relay.RATE)
                quiet = 0
                last = (play_time + offset) / 1e6 + i * 1000 / relay.RATE
ppm = (relay.raw_to_monotonic() - offset) / (time.monotonic() - began) / 1000
print(json.dumps({"onsets": onsets, "blocks": blocks, "last": last, "leads": [min(leads or [0]), max(leads or [0])], "flushes": flushes, "peaks": peaks, "ppm": round(ppm, 2)}))
