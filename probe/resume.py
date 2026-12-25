"""What a source sends when it plays again after a pause: does it go on after the sound it had
already sent, or send some of it again? Only listens, and tells it in the log.

To keep that sound during a pause, instead of throwing it away, nothing of it must come twice.
"""

import threading
import time
from collections import deque

RATE, FRAME, NS = 44100, 4, 1_000_000_000  # as relay.py
SMOOTH = 4  # samples: the finest sounds change when an app starts between two samples


def mono(audio):
    """The changes of the sound, so that the bass doesn't look alike everywhere."""
    import numpy as np  # only when there is something to compare

    samples = np.frombuffer(audio, "<i2").astype(np.float64).reshape(-1, 2).mean(axis=1)
    return np.convolve(samples[SMOOTH:] - samples[:-SMOOTH], np.ones(SMOOTH), "valid")


def sent_again(before, after, window=0.15, alike=0.8):
    """How much of the end of `before` comes again in `after`: [(seconds, likeness)] for each short window
    of `after` found in `before`. One by one: fades change little in each, and a hole between two may hide."""
    import numpy as np

    a, size = mono(before), int(window * RATE)
    if len(a) < size:
        return []
    length = 1 << (len(a) + size).bit_length()
    spectrum = np.fft.rfft(a, length)
    energy = np.concatenate(([0.0], np.cumsum(a * a)))
    energy = energy[size:] - energy[:-size]
    b, found = mono(after), []
    for at in range(0, len(b) - size + 1, size):
        part = b[at : at + size]
        products = np.fft.irfft(spectrum * np.conj(np.fft.rfft(part, length)), length)[: len(energy)]
        likeness = products / np.sqrt(np.maximum(energy, size) * max(float(part @ part), size))
        best = int(likeness.argmax())
        if likeness[best] >= alike:
            found.append(((len(a) + 2 * SMOOTH - 1 - best + at) / RATE, float(likeness[best])))
    return found


def after(tail, sound, alike=0.8):
    """The bytes of `sound` to leave out when it begins before the end of `tail`, which was already played: all until
    after it. None if it isn't there. Without the highest sounds: after a change of rate, its samples may fall half-way
    between the first ones."""
    import numpy as np

    a, b = (np.convolve(np.frombuffer(x, "<i2").astype(np.float64).reshape(-1, 2).mean(axis=1), np.ones(6) / 6, "same") for x in (tail, sound))
    if not 0 < len(a) <= len(b):
        return None
    length = 1 << (len(a) + len(b)).bit_length()
    products = np.fft.irfft(np.fft.rfft(b, length) * np.conj(np.fft.rfft(a, length)), length)[: len(b) - len(a) + 1]
    energy = np.concatenate(([0.0], np.cumsum(b * b)))
    energy = energy[len(a) :] - energy[: len(energy) - len(a)]
    likeness = products / np.sqrt(np.maximum(energy, len(a)) * max(float(a @ a), len(a)))
    best = int(likeness.argmax())
    return (best + len(a)) * FRAME if likeness[best] >= alike else None


class Resume:
    KEPT = 40  # chunks of 100 ms: a source sends 2 s ahead, and tells its pause late
    PIECE = 10
    PAUSE_NS = NS // 2

    def __init__(self, log):
        self.log = log
        self.before = deque(maxlen=self.KEPT)
        self.end = None  # play time of the end of the last sound
        self.old = None  # the sound before the pause, while the one after it is gathered
        self.pause = 0
        self.told = deque(maxlen=100)  # for the report: the log may be long gone

    def hear(self, start, audio):
        if not audio.strip(b"\0"):
            return
        gap = 0 if self.end is None else start - self.end
        self.end = start + len(audio) // FRAME * NS // RATE
        if abs(gap) > self.PAUSE_NS:  # before the end, for a source that jumps back
            self.old, self.pause = b"".join(self.before), gap
            self.before.clear()
        elif gap > 0 and self.before:
            self.before.append(bytes(gap * RATE // NS * FRAME))
        self.before.append(audio)
        if self.old is not None and len(self.before) >= self.PIECE:
            old, self.old = self.old, None
            threading.Thread(target=self.tell, args=(old, b"".join(self.before), self.pause), daemon=True).start()

    def tell(self, old, new, pause):
        if len(old) < RATE * FRAME // 2:
            return
        found, parts = sent_again(old, new), []
        for seconds, _ in found:
            if not parts or abs(parts[-1] - seconds) > 0.003:
                parts.append(seconds)
        what = " then ".join(f"{p * 1000:.0f} ms" for p in parts)
        what = f"sends again its last {what} ({len(found)} parts alike)" if parts else "sends nothing again"
        line = f"after {pause / NS:.1f} s without sound, the source {what}"
        self.told.append(f"{time.strftime('%H:%M:%S')} {line}")
        self.log("resume", line)
