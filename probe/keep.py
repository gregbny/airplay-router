"""A pause that keeps the sound. A source sends its sound 1 to 2 s ahead, and after a pause it goes on after
what it had sent. So the speakers stop, but keep that sound: when the source plays again, they only
have to be told how much later than planned to play it, and they start at once.

For AirPlay. `Keep` follows the source to know that length, and drops the sound when what comes next
isn't its continuation: another track, another app, another place.

Some apps (Plexamp) fade out before a pause, and in after it. Joined, that would be heard as a hole a second
after the sound is back. So the end that fades isn't given to the speakers, but mixed with the sound that comes next.
"""

import functools
import struct
import threading
import time
from array import array
from collections import deque

import relay

MS, NS = 1_000_000, 1_000_000_000
REALTIME, BUFFERED = 96, 103


def levels(audio, window):
    """The loudest sample of each window, the last one ends with the audio."""
    samples = array("h", audio)
    size = 2 * window
    first = len(samples) % size
    parts = ([samples[:first]] if first else []) + [samples[i : i + size] for i in range(first, len(samples), size)]
    return [max(max(part), -min(part)) for part in parts]


def mix(audio, other, at):
    """`other` on top of `audio`, from this frame of it on (it may be negative)."""
    samples, added = array("h", audio), array("h", other)
    start = max(0, 2 * at)
    for i in range(start, min(len(samples), 2 * at + len(added))):
        samples[i] = max(-32768, min(32767, samples[i] + added[i - 2 * at]))
    return samples.tobytes()


def ns(audio):
    return len(audio) // relay.FRAME * NS // relay.RATE


def wav(audio):
    size = len(audio)
    return struct.pack("<4sI4s4sIHHIIHH4sI", b"RIFF", 36 + size, b"WAVE", b"fmt ", 16, 1, 2, relay.RATE,
                       relay.RATE * relay.FRAME, relay.FRAME, 16, b"data", size) + audio


def alone(method):
    @functools.wraps(method)
    def locked(self, *args, **options):
        with self.lock:
            return method(self, *args, **options)
    return locked


class Keep:
    LIMIT_NS = 300 * NS  # after that, a normal start
    GAP_NS = 250 * MS  # a silence in a realtime stream: it has paused
    ASKED_NS = 5 * NS  # a source that still plays this long after a button doesn't obey
    CONFIRM_NS = NS  # an iPhone opens a new stream after a pause: which app is it?
    PACKET_NS = 352 * NS // relay.RATE
    AHEAD_NS = 2 * NS  # what a source has sent in advance, at most
    MOVED_NS = 3 * NS  # the sound may come back that much later than the pause was long, not more
    MOVED_SECONDS = 2  # in the track
    FADE_NS = 300 * MS  # the end of the sound that waits during a pause: does it fade?
    WINDOW = relay.RATE // 20

    def __init__(self, forwarder, source, log, file):
        self.forwarder = forwarder
        self.source = source  # inputs.AirPlay
        self.log = log
        self.file = file  # tells shairport-sync, see patches/
        self.lock = threading.RLock()
        self.on = False
        self.type = None
        self.end = None  # play time of the end of the last sound that came, realtime
        self.came = 0  # when it came
        self.lines = deque(maxlen=50)  # buffered: when the first position would be heard, by each packet
        self.first = None  # that position
        self.heard = None  # after a pause: the first sound that comes, for the log
        self.recent = deque(maxlen=12)  # the last chunks as they came, about a second
        self.joints = deque(maxlen=8)  # what the source sent around the last pauses, see sounds()
        self.loud = deque(maxlen=3)  # of the last chunks given to the speakers: what a fade is compared to
        self.reset()
        forwarder.keep = self

    @alone
    def reset(self):
        self.since = None  # the pause
        self.asked = self.stopped = self.other = False
        self.before = None  # play time of the end of the sound before the pause
        self.player = self.title = self.position = self.shift = self.pending = None
        self.waiting = []  # [(play time, sound)] not given to the speakers yet
        self.fade = None  # the end that fades: (play time, sound)
        self.over = None  # the same once the source is back: when it is to be mixed

    def switch(self, on):
        self.on = on
        if on:
            self.file.touch()
        else:
            self.file.unlink(missing_ok=True)
            if self.since:
                self.drop("switched off")

    @alone
    def paused(self, paused, asked):
        """Whether the pause, or its end, is taken care of here."""
        now = time.monotonic_ns()
        if not paused:
            if not self.since:
                return False
            going_on = now - self.came < self.GAP_NS // 2 if self.type == REALTIME else not self.stopped
            if self.asked and going_on:
                self.resume(0)  # the source hasn't stopped
            return True  # else its sound will tell
        if self.since:
            return True
        if not self.on or self.type not in (REALTIME, BUFFERED) or self.forwarder.sound_until < now:
            return False
        self.since, self.asked, self.title = now, asked, self.source.track.get("title")
        self.before, self.heard = self.end, None
        self.forwarder.quiet_until, self.forwarder.asked = 0, False
        self.forwarder.send(relay.control_record(hold=True))
        return True

    def resume(self, shift):
        away = time.monotonic_ns() - self.since
        if away > self.LIMIT_NS:
            return self.drop("a long pause")
        if not -50 * MS <= shift <= away + self.MOVED_NS:
            return self.drop(f"the source has moved by {(shift - away) / NS:.1f} s")
        fade, waiting, shift = self.fade, self.waiting, max(0, shift)
        self.reset()
        for start, audio in waiting:  # a short pause: the end of the sound isn't there yet
            self.forwarder.send(relay.audio_record(start, audio))
        if fade:  # what comes next is heard at its time: the sound kept ends sooner, so it starts later
            shift += ns(fade[1])
            self.over = fade[0] + shift, fade[1]
        self.heard = levels(fade[1], self.WINDOW) if fade else [], bytearray(), b"".join(self.recent).rstrip(b"\0")
        self.forwarder.sound_until = time.monotonic_ns() + self.AHEAD_NS
        self.forwarder.send(relay.control_record(resume=shift))
        self.log("keep", f"the sound goes on {shift / NS:.2f} s later, after a pause of {away / NS:.2f} s")

    @alone
    def forward(self, start, chunk):
        """The sound for the speakers, as it goes to them 1.3 s before it is heard."""
        sound = chunk.strip(b"\0")
        if self.heard and sound:
            self.listen(chunk)
        if sound or not self.since:
            self.recent.append(chunk)
        if self.over:
            at, fade = self.over
            if start + ns(chunk) > at:
                chunk = mix(chunk, fade, round((at - start) * relay.RATE / NS))
            if start > at + ns(fade):
                self.over = None
        if self.since and self.type == REALTIME:
            if sound:
                if self.fade:  # it wasn't the end
                    self.waiting, self.fade = [self.fade], None
                self.waiting.append((start, chunk))
                end = start + ns(chunk)
                while self.waiting and self.waiting[0][0] + ns(self.waiting[0][1]) <= end - self.FADE_NS:
                    self.give(*self.waiting.pop(0))
                return
            self.settle()
        self.give(start, chunk)

    def give(self, start, chunk):
        if self.type == REALTIME and chunk.strip(b"\0"):
            self.loud += levels(chunk, relay.RATE)
        self.forwarder.send(relay.audio_record(start, chunk))

    @alone
    def settle(self):
        """The sound has stopped. Its end goes to the speakers, but not what fades."""
        if not self.waiting:
            return
        first, audio = self.waiting[0][0], bytearray()
        for start, chunk in self.waiting:  # there may be a hole
            at = round((start - first) * relay.RATE / NS) * relay.FRAME
            audio += bytes(max(0, at - len(audio)))
            audio[at:] = chunk
        self.waiting = []
        end = len(audio.rstrip(b"\0"))
        audio = bytes(audio[: (end + relay.FRAME - 1) // relay.FRAME * relay.FRAME])
        loud = levels(audio, self.WINDOW)
        windows, before = 0, max([*loud, *self.loud], default=0)
        if loud and loud[-1] < before / 4:
            while windows < min(len(loud), self.FADE_NS // (50 * MS)) and loud[-1 - windows] < before / 2:
                windows += 1
        cut = max(0, len(audio) - windows * self.WINDOW * relay.FRAME)
        if windows:
            self.fade = first + ns(audio[:cut]), audio[cut:]
        if cut:
            self.give(first, audio[:cut])

    def listen(self, chunk):
        before, sound, last = self.heard
        silence = 0 if sound else len(chunk) - len(chunk.lstrip(b"\0"))
        sound += chunk[silence // relay.FRAME * relay.FRAME :]
        if len(sound) >= relay.RATE * relay.FRAME:
            first = bytes(sound[: 8 * self.WINDOW * relay.FRAME])
            self.log("keep", f"loudness by 50 ms: the end that fades {before}, then the source comes back with {levels(first, self.WINDOW)}")
            last += bytes(-len(last) % relay.FRAME)
            size = relay.RATE * relay.FRAME
            self.joints.append(last[-size:].rjust(size, b"\0") + bytes(sound[:size]))
            self.heard = None

    @alone
    def sounds(self):
        """The last pauses, to find out what is heard there: for each, the last second before it and the first after it,
        as the source sent them. Only in memory."""
        return wav(b"".join(self.joints))

    @alone
    def drop(self, why, go_on=False):
        """`go_on`: the source plays, and must be heard."""
        end = self.since + self.AHEAD_NS if self.type == BUFFERED else self.before or 0
        self.log("keep", f"the sound kept is dropped: {why}")
        self.forwarder.cut()  # resets
        self.forwarder.quiet_until = 0 if go_on else end

    def back(self, shift):
        if self.other:
            self.pending = (shift, time.monotonic_ns())
        else:
            self.resume(shift)

    @alone
    def session(self, kind):
        if self.since:
            if kind == self.type == REALTIME:
                self.other = True
            else:
                self.drop("another stream")
        self.type = kind
        self.lines.clear()
        self.first = None

    @alone
    def event(self, event):
        """Of the stream that is heard."""
        kind, now = event["ev"], time.monotonic_ns()
        if kind == "packet" and event["type"] == REALTIME:
            if event.get("peak", -1) > 0 and 0 < event["lead"] < 4000:
                self.sound(now + int(event["lead"] * MS), now)
        elif kind == "packet" and event.get("rate"):
            self.lines.append(self.line(event["rtp"], event["rate"], now + int(event["lead"] * MS)))
            if self.since and not self.stopped and now - self.since > self.ASKED_NS:
                self.drop("the source plays on", go_on=True)
        elif kind == "anchor" and event.get("rate") and event["ahead"] is not None:
            line = self.line(event["rtp"], event["rate"], now + int(event["ahead"] * MS))
            # a packet is told a little late sometimes, never early
            self.shift = line - min(self.lines) if self.lines else None
            self.lines.clear()
            self.lines.append(line)
        elif kind == "pause":
            self.stopped = True
        elif kind == "play":
            self.stopped = False
            if self.since and self.shift is None:
                self.drop("no telling where the source is")
            elif self.since:
                self.resume(self.shift)
        elif kind == "mrp" and event["type"] == 4 and self.since:
            self.app(event["player"], event["state"])

    def line(self, position, rate, at):
        if self.first is None:
            self.first = position
        gone = (position - self.first + (1 << 31)) % (1 << 32) - (1 << 31)
        return at - gone * NS // rate

    def sound(self, start, now):
        if self.since:
            gap = start - self.end if self.end else 0
            if self.pending:
                if now - self.pending[1] > self.CONFIRM_NS:
                    self.drop("a new stream, perhaps another app")
            elif gap > self.GAP_NS:
                self.before = self.end
                self.back(gap)
            elif now - self.since > self.ASKED_NS:
                self.drop("the source plays on", go_on=True)
            else:
                self.before = start + self.PACKET_NS
        self.end, self.came = start + self.PACKET_NS, now

    def app(self, player, state):
        if state == 2 and self.player is None and not self.other:
            self.player = player
        elif state == 1:
            if self.player not in (None, player) or self.other and self.player is None:
                self.drop("another app")
            elif self.other:
                self.other = False
                if self.pending:
                    self.resume(self.pending[0])

    @alone
    def told(self, values):
        """What the source says of its track, in pieces."""
        if not self.since:
            return
        title = values.get("kMRMediaRemoteNowPlayingInfoTitle")
        position = values.get("kMRMediaRemoteNowPlayingInfoElapsedTime")
        if title and self.title and title != self.title:
            self.drop("another track")
        elif position is not None:
            if self.position is not None and abs(position - self.position) > self.MOVED_SECONDS:
                self.drop("another place in the track")
            else:
                self.position = position
