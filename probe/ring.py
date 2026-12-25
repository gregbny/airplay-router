"""Where the sender's container leaves the sound of a film for OwnTone, which reads it at the time of the stereo it
replaces: see film_apply() in patches/. What isn't there in time isn't missed, the stereo is played.

Eight channels: left and right for each of the sound.SLOTS speakers that have a part in it. A frame's place is its time, in frames.
"""

import mmap
import os
import struct

RATE = 44100
FRAME = 16  # bytes: 16 bits, 8 channels
SIZE = 1 << 18  # frames, about 6 s
SPANS = struct.Struct("=4q")  # two spans of frames that are there
INDEX = 8  # after a version and the size: two indexes, the version's last bit tells which one is good
DATA = 128
NEAR = 2  # frames: less than this is rounding


def place(ns):
    return (ns * RATE + 500_000_000) // 1_000_000_000


class Ring:
    def __init__(self, path):
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
        try:
            os.ftruncate(fd, DATA + SIZE * FRAME)
            self.memory = mmap.mmap(fd, DATA + SIZE * FRAME)
        finally:
            os.close(fd)
        self.version = 0
        self.spans = [(0, 0), (0, 0)]  # the one that grows, the one before
        self.head()
        self.memory[4:INDEX] = struct.pack("=I", SIZE)

    def head(self):
        """In the index that isn't in use, then it is: OwnTone never finds one half written, even if we are held up here."""
        self.version = (self.version + 1) % (1 << 32)
        at = INDEX + self.version % 2 * SPANS.size
        self.memory[at : at + SPANS.size] = SPANS.pack(*self.spans[0], *self.spans[1])
        self.memory[0:4] = struct.pack("=I", self.version)

    def write(self, at, sound):
        """From this place on. Returns where the next one would be."""
        (first, end), before = self.spans
        if abs(at - end) <= NEAR:
            at = end
        else:
            if first < end:
                before = first, end
            first = end = at
        after = at + len(sound) // FRAME
        # what is overwritten isn't there any more
        first = max(first, after - SIZE)
        before = max(before[0], after - SIZE), min(before[1], first) if before[0] < first else before[1]
        if before[0] >= before[1] or before[0] >= first:
            before = 0, 0
        self.spans = [(first, end), before]
        self.head()
        begin, cut = at % SIZE * FRAME, (SIZE - at % SIZE) * FRAME
        self.memory[DATA + begin : DATA + begin + min(cut, len(sound))] = sound[:cut]
        if len(sound) > cut:
            self.memory[DATA : DATA + len(sound) - cut] = sound[cut:]
        self.spans[0] = first, after
        self.head()
        return after

    def read(self, at, count):
        """What is there, for the tests: as OwnTone does. None if not all of it is."""
        if not any(first <= at and at + count <= end for first, end in self.spans):
            return None
        sound = b"".join(self.memory[DATA + i % SIZE * FRAME : DATA + i % SIZE * FRAME + FRAME] for i in range(at, at + count))
        return sound
