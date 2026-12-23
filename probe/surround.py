"""Finds which moment of a film is in the stereo we receive, to put the film's own 5.1 in its place.

The stereo stays the clock and the fallback. Each chunk is compared with the film BEFORE it is
replaced: whatever does not match is played as it came.

`Film` gives the sound of the file, `Follower` takes the chunks one by one and says for each one
which 5.1 goes with it, if any.
"""

import subprocess

import numpy as np

RATE = 44100
LOW = 2100  # Hz, to search in a whole film: 21 of our samples for one
FINE = 4  # the comparison ignores what is above 5.5 kHz: half a sample of delay is a lot up there
CHANNELS = 6  # front left, front right, centre, bass, left, right
# What players do to make stereo from 5.1, but for the volume. The real one is measured on the way.
DOWNMIX = np.array([[1, 0, 0.707, 0, 0.707, 0], [0, 1, 0.707, 0, 0, 0.707]], np.float32).T
QUIET = 3e-4  # -70 dBFS: nothing to compare
SAME = 0.25  # at most this much of the energy may differ, on a second
WRONG = 0.6  # and on a single chunk
SEARCH = (3, 6, 10, 15)  # seconds of sound to look for: short first, then longer
FADE = RATE // 20


def ffmpeg(path, track, *options, start=0):
    command = ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{start:.3f}", "-i", str(path), "-map", f"0:a:{track}", *options]
    return subprocess.Popen([*command, "-f", "f32le", "-"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)


class Film:
    """One sound track of a file: all of it at a low rate, and at the full rate around where we are."""

    AHEAD = 20 * RATE

    def __init__(self, path, track=0):
        self.path, self.track = path, track
        process = ffmpeg(path, track, "-ac", "1", "-ar", str(LOW))
        self.low = np.frombuffer(process.communicate()[0], np.float32)
        if process.returncode or not len(self.low):
            raise OSError("no sound in this file")
        self.process, self.first, self.sound = None, 0, np.zeros((0, CHANNELS), np.float32)

    def read(self, start, count):
        """Frames of 5.1. Silence before the beginning and after the end."""
        if start < self.first or start > self.first + len(self.sound) + 30 * RATE or not self.process:
            self.open(max(0, start - 2 * RATE))
        while start + count > self.first + len(self.sound):
            data = self.process.stdout.read(RATE * CHANNELS * 4)
            if not data:
                break
            self.sound = np.concatenate((self.sound, np.frombuffer(data, np.float32).reshape(-1, CHANNELS)))
        if len(self.sound) > 3 * self.AHEAD:
            gone = min(len(self.sound) - 2 * self.AHEAD, max(0, start - self.first - self.AHEAD))
            self.first, self.sound = self.first + gone, self.sound[gone:]
        at = start - self.first
        part = self.sound[max(0, at) : max(0, at + count)]
        before = min(count, max(0, -at))
        return np.pad(part, ((before, count - before - len(part)), (0, 0)))

    def open(self, start):
        self.close()
        self.process = ffmpeg(self.path, self.track, "-ac", "6", "-ar", str(RATE), start=start / RATE)
        self.first, self.sound = start, self.sound[:0]

    def close(self):
        if self.process:
            self.process.kill()
            self.process.stdout.close()
            self.process.wait()
            self.process = None


def fewer(x, step):
    """One value for `step`: the mean, which is filter enough here."""
    n = len(x) // step
    return x[: n * step].reshape(n, step, *x.shape[1:]).mean(1)


def correlate(needle, hay):
    """How much `needle` looks like each place of `hay`: -1 to 1."""
    n, m = len(needle), len(hay)
    size = 1 << (n + m - 1).bit_length()
    product = np.fft.irfft(np.fft.rfft(hay, size) * np.conj(np.fft.rfft(needle, size)), size)[: m - n + 1]
    energy = np.concatenate(([0.0], np.cumsum(hay.astype(np.float64) ** 2)))
    local = np.maximum(energy[n:] - energy[:-n], n * QUIET**2)
    return product / np.sqrt(local * np.sum(needle.astype(np.float64) ** 2) + 1e-20)


def sharpen(x):
    """Brings out the changes: without it, low notes look alike everywhere."""
    return np.diff(x, prepend=x[:1])


def candidates(low, stereo, hint=None, around=40, count=4):
    """The places of the film which look the most like this sound: [(likeness, frame)]."""
    step = RATE // LOW
    needle = sharpen(fewer(stereo.mean(1), step))
    first = 0
    if hint is not None:
        first = max(0, int((hint - around) * LOW))
        low = low[first : int((hint + around) * LOW) + len(needle)]
    if len(low) <= len(needle) or np.sqrt(np.mean(needle**2)) < QUIET / 10:
        return []
    found, likeness = [], correlate(needle, sharpen(low))
    for _ in range(count):
        best = int(np.argmax(likeness))
        if likeness[best] < 0.3:
            break
        found.append((float(likeness[best]), (first + best) * step))
        likeness[max(0, best - LOW // 50) : best + LOW // 50] = -1
    return found


class Mix:
    """How the player made its stereo: measured, starting from the usual way."""

    def __init__(self):
        self.xx, self.xy = np.zeros((CHANNELS, CHANNELS)), np.zeros((CHANNELS, 2))
        self.matrix, self.gain = DOWNMIX, 1.0

    def learn(self, six, stereo, keep=0.98):
        x, y = fewer(six, FINE).astype(np.float64), fewer(stereo, FINE).astype(np.float64)
        self.xx, self.xy = keep * self.xx + x.T @ x, keep * self.xy + x.T @ y
        usual = np.sum(DOWNMIX * (self.xx @ DOWNMIX))
        if usual <= 0:
            return
        self.gain = float(np.sum(DOWNMIX * self.xy) / usual)
        # a channel that says nothing keeps its usual share
        rest = np.eye(CHANNELS) * (1e-3 * np.trace(self.xx) + 1e-9)
        self.matrix = np.linalg.solve(self.xx + rest, self.xy + rest @ (self.gain * DOWNMIX))

    def differs(self, six, stereo):
        """(energy which is not explained, energy)"""
        x, y = fewer(six, FINE), fewer(stereo, FINE)
        return float(np.sum((y - x @ self.matrix) ** 2)), float(np.sum(y**2))

    def louder(self, six, stereo):
        """The player's volume moved: by how much, if that explains the difference."""
        x, y = fewer(six, FINE) @ self.matrix, fewer(stereo, FINE)
        scale = float(np.sum(x * y) / (np.sum(x**2) + 1e-12))
        return scale if scale > 0.01 and np.sum((y - scale * x) ** 2) < SAME / 2 * np.sum(y**2) else 1

    def scale(self, by):
        self.xy, self.matrix, self.gain = self.xy * by, self.matrix * by, self.gain * by


def refine(film, stereo, frame, around):
    """The exact frame, near this one."""
    six = film.read(frame - around, len(stereo) + 2 * around)
    likeness = correlate(sharpen(stereo.sum(1)), sharpen((six @ DOWNMIX).sum(1)))
    best = int(np.argmax(likeness))
    return frame - around + best, float(likeness[best])


class Follower:
    """push(stereo) -> (six, share): the 5.1 for this chunk and how much of it to play, frame by
    frame (0: the stereo, 1: the 5.1). `six` is None when the stereo is all there is."""

    def __init__(self, films):
        self.films = films  # the sound tracks this may come from
        self.hint = None  # seconds, from the player or Plex
        self.around = 40
        self.next = None  # where the film should be for the next chunk
        self.near = None  # seconds, when it should be within 3 s: after a pause, or told by the player
        self.film = None  # the one being followed
        self.recent = np.zeros((0, 2), np.float32)
        self.restart()
        self.log = []
        self.checks = self.slips = 0
        self.received = 0

    def restart(self):
        """The source jumped: what comes next has nothing to do with what came before."""
        if self.next is not None:
            self.near = self.next / RATE
        self.next, self.playing, self.mix = None, False, Mix()
        self.waited = 0
        self.errors, self.audible, self.due, self.bad = [], 0, SEARCH[0], 0
        self.recent = self.recent[:0]

    def push(self, stereo):
        self.recent = np.concatenate((self.recent, stereo))[-SEARCH[-1] * RATE :]
        self.received += len(stereo)
        if np.sqrt(np.mean(stereo**2)) > QUIET:
            self.audible += len(stereo)
        if self.next is None and not self.search():
            return None, np.zeros(len(stereo), np.float32)
        six = self.film.read(self.next - len(stereo) if self.fresh else self.next, len(stereo))
        if self.fresh:  # the search already counted this chunk
            self.next -= len(stereo)
            self.fresh = False
        good = self.check(six, stereo)
        old = None
        if self.slipped(good):
            old, six = six, self.film.read(self.next, len(stereo))
            good = self.check(six, stereo)
        self.next += len(stereo)
        share = self.fade(good, len(stereo))
        if old is not None and self.playing and good:  # from the old place to the new one, unheard
            ramp = np.minimum(1, np.arange(len(six), dtype=np.float32) / FADE)[:, None]
            six = old * (1 - ramp) + six * ramp
        gain = self.mix.gain
        if not good and self.bad >= 10:
            self.say("lost")
            recent = self.recent[-self.bad * len(stereo) :]
            self.restart()
            self.near -= len(recent) / RATE
            self.recent = recent
        return six * gain, share

    def fade(self, good, n):
        before, self.playing = self.playing, good
        share = np.full(n, float(good), np.float32)
        if before != good:
            length = min(FADE, n)
            ramp = np.sin(np.linspace(0, np.pi / 2, length)) ** 2
            share[:length] = ramp if good else 1 - ramp
        return share

    def slipped(self, good):
        """The player dropped or repeated a few samples, or its clock differs: follow it."""
        self.checks += 1
        if good and self.checks % 10:
            return False
        heard = self.recent[-RATE // 2 if good else -RATE // 10 :]
        if np.sqrt(np.mean(heard**2)) < 10 * QUIET:
            return False
        ends = self.next + RATE // 10
        frame, likeness = refine(self.film, heard, ends - len(heard), 4 if good else RATE // 20)
        off = frame + len(heard) - ends
        if not off or likeness < 0.8:
            return False
        self.next += off
        self.errors = []
        self.slips += 1
        return True

    def check(self, six, stereo):
        """Is this chunk really this moment of the film?"""
        error, energy = self.mix.differs(six, stereo)
        if error > SAME / 2 * energy and (by := self.mix.louder(six, stereo)) != 1:
            self.mix.scale(by)
            self.errors = []
            error, energy = self.mix.differs(six, stereo)
        floor = len(stereo) / FINE * 2 * QUIET**2
        if energy < floor and error < 4 * floor:
            return self.playing  # silence proves nothing: go on as before
        if error > WRONG * energy:
            self.bad += 1
            return False
        self.mix.learn(six, stereo)
        self.errors = [*self.errors, (error, energy)][-10:]
        total = np.sum(self.errors, axis=0)
        good = total[0] < SAME * total[1]
        self.bad = 0 if good else self.bad + 1
        return bool(good)

    def search(self):
        if self.near is not None and self.audible >= RATE and self.waited < 5:
            self.waited += 1
            if self.resume():
                return True
        if self.audible < self.due * RATE:
            return False
        self.due = next((s for s in SEARCH if s > self.due), self.due + 5)
        heard = self.recent
        found = []
        for film in self.films:
            places = candidates(film.low, heard, self.hint, self.around) if self.hint is not None else []
            if not places or places[0][0] < 0.6:
                places = candidates(film.low, heard) or places
            for _, frame in places:
                found.append((*self.measure(film, heard, frame), film))
        found.sort(key=lambda f: f[0])
        if not found or found[0][0] > SAME:
            return False
        error, frame, mix, film = found[0]
        if len(found) > 1:  # looking elsewhere has moved the decoder
            error, frame, mix = self.measure(film, heard, frame)
        # the same place in two tracks is no doubt: they are the same there, or the best one wins later
        others = [f[0] for f in found[1:] if abs(f[1] - frame) > RATE // 10]
        if others and others[0] < 1.5 * error + 0.003:
            return False  # this sound is at several places: wait for more of it
        self.film, self.mix, self.next, self.fresh = film, mix, frame + len(heard), True
        self.errors, self.bad = [], 0
        self.say("found", error=error)
        return True

    def resume(self):
        """The usual case after a pause: the same track, about where it stopped."""
        heard = self.recent[-RATE:]
        about = int(self.near * RATE) + len(self.recent) - len(heard)
        for film in [self.film] if self.film else self.films:
            frame, likeness = refine(film, heard, about, 3 * RATE)
            if likeness > 0.8:
                error, frame, mix = self.measure(film, heard, frame)
                if error < SAME / 2:
                    self.film, self.mix, self.next, self.fresh = film, mix, frame + len(heard), True
                    self.errors, self.bad = [], 0
                    self.say("resumed", error=error)
                    return True
        return False

    def measure(self, film, heard, frame):
        """(share of the energy that differs, exact frame, mix) if the sound came from there."""
        last = heard[-4 * RATE :]
        # decoding from another place may shift the sound by one codec frame (32 ms)
        frame, _ = refine(film, last, frame + len(heard) - len(last), RATE // 20)
        frame -= len(heard) - len(last)
        six, mix = film.read(frame, len(heard)), Mix()
        for at in range(0, len(heard), RATE):
            mix.learn(six[at : at + RATE], heard[at : at + RATE], 1)
        # each second counts the same: a loud one must not hide the others
        shares = []
        for at in range(0, len(heard) - RATE + 1, RATE):
            error, energy = mix.differs(six[at : at + RATE], heard[at : at + RATE])
            if energy > RATE / FINE * 2 * QUIET**2:
                shares.append(error / energy)
        return (float(np.mean(shares)) if shares else 1.0), frame, mix

    def say(self, what, **more):
        self.log.append((self.received / RATE, what, self.films.index(self.film), self.next / RATE, more))
