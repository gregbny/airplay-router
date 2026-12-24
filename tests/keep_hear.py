"""Runs in the test speaker's container: prints when each burst of keep_feed.py is heard, and how loud."""
import json
import os
import struct
import sys
import time

sys.path.insert(0, "/app")
import relay

parser, quiet, heard = relay.BlockParser(), relay.RATE, []
offset = relay.raw_to_monotonic()
fd = os.open("/run/probe/audio", os.O_RDWR)
os.set_blocking(fd, False)
deadline = time.monotonic() + float(sys.argv[1])
while time.monotonic() < deadline:
    try:
        data = os.read(fd, 65536)
    except BlockingIOError:
        time.sleep(0.005)
        continue
    for flags, play_time, audio in parser.feed(data):
        if flags & relay.FLUSH:
            now = time.monotonic_ns()
            heard = [h for h in heard if h[0] <= now]
        if not flags & relay.TIMED:
            continue
        for i, (left, _) in enumerate(struct.iter_unpack("=hh", audio)):
            if abs(left) < 500:
                quiet += 1
                continue
            if quiet > relay.RATE // 10:
                heard.append([play_time + offset + i * 10 ** 9 // relay.RATE, 0])
            quiet = 0
            if heard:
                heard[-1][1] = max(heard[-1][1], abs(left))
print(json.dumps(heard))
