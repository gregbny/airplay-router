"""What a source sends when it plays again after a pause: does it go on after the sound it had
already sent, or send some of it again? Only listens, and tells it in the log.

To keep that sound during a pause, instead of throwing it away, nothing of it must come twice.
"""

import threading
import time
from collections import deque

RATE, FRAME, NS = 44100, 4, 1_000_000_000  # as relay.py
STEP = 4  # samples made into one: enough to recognise a sound


def mono(audio):
    """The changes of the sound, so that the bass doesn't look alike everywhere."""
    import numpy as np  # only when there is something to compare

    samples = np.frombuffer(audio, "<i2").astype(np.float64).reshape(-1, 2).mean(axis=1)
    samples = samples[: len(samples) // STEP * STEP].reshape(-1, STEP).mean(axis=1)
    return np.diff(samples, prepend=samples[:1])


def sent_again(before, after, shortest=0.1):
    """(seconds, likeness): the end of `before` that `after` starts with, whatever their fades."""
    import numpy as np

    a, b = mono(before), mono(after)
    size = 1 << (len(a) + len(b)).bit_length()
    products = np.fft.irfft(np.fft.rfft(a, size) * np.conj(np.fft.rfft(b, size)), size)[: len(a)]
    start = np.arange(len(a))  # in `before`, where `after` would start
    common = np.minimum(len(a) - start, len(b))
    of_a, of_b = (np.concatenate(([0.0], np.cumsum(x * x))) for x in (a, b))
    energy = np.sqrt(np.maximum(of_a[start + common] - of_a[start], 1.0) * np.maximum(of_b[common], 1.0))
    likeness = np.where(common >= shortest * RATE / STEP, products / energy, 0)
    best = int(likeness.argmax())
    return (len(a) - best) * STEP / RATE, float(likeness[best])


class Resume:
    KEPT = 40  # chunks of 100 ms: a source sends 2 s ahead, and tells its pause late
    PIECE = 10
    PAUSE_NS = NS // 2
    ALIKE = 0.75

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
        seconds, likeness = sent_again(old, new)
        what = f"sends again its last {seconds * 1000:.0f} ms" if likeness >= self.ALIKE else "sends nothing again"
        line = f"after {pause / NS:.1f} s without sound, the source {what} (likeness {likeness:.2f})"
        self.told.append(f"{time.strftime('%H:%M:%S')} {line}")
        self.log("resume", line)
