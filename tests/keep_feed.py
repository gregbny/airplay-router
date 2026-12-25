"""Runs in a container: plays the receiver's part for tests/keep.sh, with a source that pauses twice.
A burst of the test sound every 0.25 s says by its loudness which one it is.
With "cut", the pauses drop the sound, as when it isn't to be kept, and the first one lasts longer.
Prints the moments of each pause and of its end, and how much later the sound is from then on."""
import json
import math
import struct
import sys
import time

sys.path.insert(0, "/app")
import relay

S = 10 ** 9
STEP, AHEAD, LEAD = relay.RATE // 4, 2 * S, 15 * S // 10  # app.RELAY_LEAD


def chunk(at):
    """100 ms, from this sample on."""
    out = bytearray()
    for i in range(at, at + relay.CHUNK_FRAMES):
        k, j = divmod(i, STEP)
        out += struct.pack("<h", int((3000 + 1000 * (k % 20)) * math.cos(j * 0.06)) if j < 2205 else 0) * 2
    return bytes(out)


forwarder = relay.Forwarder("sender", lambda *line: print(*line, file=sys.stderr, flush=True))
forwarder.connected(begin=True)
forwarder.set_percent(30)
line = time.monotonic_ns() + 10 * S  # when the first sample is heard
at, moments = 0, []


def play(until):
    """What a source sends up to this moment, as early as the receiver passes it on."""
    global at
    while (due := line + at * S // relay.RATE) - AHEAD < until:
        time.sleep(max(0, due - LEAD - time.monotonic_ns()) / S)
        forwarder.send(relay.audio_record(due, chunk(at)))
        at += relay.CHUNK_FRAMES


def order(moment, **values):
    time.sleep(max(0, moment - time.monotonic_ns()) / S)
    forwarder.send(relay.control_record(**values))


CUT = "cut" in sys.argv
pause = line + 6 * S
for played, stopped in ((1, 12 if CUT else 5), (6, 3)):  # the second time, only the sound kept is heard so far
    # what is sent before the pause goes on arriving after it
    before = pause - (AHEAD - LEAD)
    play(before)
    order(pause, **{"cut" if CUT else "hold": True})
    if not CUT:
        play(pause)
    back = pause + stopped * S
    shift = back + AHEAD - (line + at * S // relay.RATE)
    if not CUT:
        order(back, resume=shift)
    line += shift
    moments.append([pause, back, line - shift, line])
    pause = back + played * S
play(pause)
time.sleep(2)
print(json.dumps(moments))
