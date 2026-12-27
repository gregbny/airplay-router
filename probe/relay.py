"""The relay: audio with its play time, from the receiver's container to the sender's.

Receiver side (`Forwarder`): reads shairport-sync's blockaudio pipe, where each block has the time
it must be heard, and sends it in 100 ms chunks over TCP.
Sender side (`Receiver`): feeds a patched OwnTone, whose timed pipe keeps those times, so that the
speakers play in step with the source.

All times between the two are CLOCK_MONOTONIC in ns: both containers must run on the same machine.
"""

import fcntl
import json
import os
import select
import socket
import struct
import threading
import time
import traceback
import zlib
from array import array
from collections import deque
from contextlib import contextmanager

import resume
import ring

RATE = 44100
FRAME = 4  # bytes: 16 bits, 2 channels
CHUNK_FRAMES = RATE // 10
JUMP_NS = 5_000_000  # a block further than this from where it should be starts a new chunk

BLOCK = struct.Struct("=4sHHIIIHHIIQ")  # blockaudio header, version 1
TIMED, FLUSH, STOP = 1, 2, 4
MAX_BLOCK = 1 << 20

RECORD = struct.Struct("=4sIq")  # magic, length, time (0 for a control record)
AUDIO, CONTROL = b"ARTR", b"ARTC"
FILM = b"ARTM"  # what to play instead of the audio with the same time, see ring.py
OLD_FILM = b"ARTF"  # from a receiver that hasn't been updated: in another shape
RELAY_PORT = 8092


@contextmanager
def going_on(log, source):
    """Around one turn of a loop that must never end: an error nobody thought of is told, and the next turn comes."""
    try:
        yield
    except Exception as error:
        place = traceback.extract_tb(error.__traceback__)[-1]
        log(source, f"unexpected {error!r} at {os.path.basename(place.filename)}:{place.lineno}")


def raw_to_monotonic():
    """What to add to shairport-sync's clock (CLOCK_MONOTONIC_RAW) to get CLOCK_MONOTONIC (ns)."""
    raw = getattr(time, "CLOCK_MONOTONIC_RAW", None)
    if raw is None:
        return 0
    best = None
    for _ in range(3):  # keep the reading that was interrupted the least
        before = time.monotonic_ns()
        middle = time.clock_gettime_ns(raw)
        after = time.monotonic_ns()
        if best is None or after - before < best[0]:
            best = (after - before, (before + after) // 2 - middle)
    return best[1]


def percent(db):
    """AirPlay volume (-30 to 0 dB, -144 for mute) to 0..100."""
    if not -30 < db <= 0:
        return 100 if db > 0 else 0
    return round((db + 30) / 30 * 100)


class BlockParser:
    """Bytes of the blockaudio pipe -> (flags, play time, audio)."""

    def __init__(self):
        self.data = bytearray()

    def header(self, at):
        """The header at this place, or None: audio may contain its magic by chance."""
        if len(self.data) < at + BLOCK.size:
            return None
        head = bytes(self.data[at : at + BLOCK.size])
        _, version, size, length, _, crc, flags, _, _, _, play_time = BLOCK.unpack(head)
        valid = version == 1 and size == BLOCK.size and length <= MAX_BLOCK
        if not valid or zlib.crc32(head[:16] + bytes(4) + head[20:]) != crc:
            return None
        return length, flags, play_time

    def next_header(self, start, end):
        while 0 <= (start := self.data.find(b"SSBA", start, end)):
            if self.header(start):
                return start
            start += 1
        return None

    def feed(self, data):
        self.data += data
        while True:
            start = self.data.find(b"SSBA")
            if start < 0:
                del self.data[:-3]
                return
            del self.data[:start]
            if len(self.data) < BLOCK.size:
                return
            header = self.header(0)
            if not header:
                del self.data[:4]
                continue
            length, flags, play_time = header
            end = BLOCK.size + length
            # shairport-sync can stop in the middle of a block: the next header is then inside it
            cut = self.next_header(BLOCK.size, end)
            if cut:
                del self.data[:cut]
                continue
            if len(self.data) < end:
                return
            audio = bytes(self.data[BLOCK.size : end])
            del self.data[:end]
            yield flags, play_time, audio


class Chunker:
    """Joins blocks into chunks of 100 ms, each with the time of its first frame."""

    def __init__(self):
        self.audio = bytearray()
        self.start = 0

    def add(self, play_time, audio):
        chunks = []
        frames = len(self.audio) // FRAME
        if frames and abs(self.start + frames * 1_000_000_000 // RATE - play_time) > JUMP_NS:
            chunks.append(self.take())
        if not self.audio:
            self.start = play_time
        self.audio += audio
        if len(self.audio) >= CHUNK_FRAMES * FRAME:
            chunks.append(self.take())
        return chunks

    def take(self):
        chunk = (self.start, bytes(self.audio))
        self.audio.clear()
        return chunk


def calmest(audio):
    """The frame where the sound changes the least."""
    samples = array("h", audio)
    step = [abs(samples[i + 2] - samples[i]) + abs(samples[i + 3] - samples[i + 1]) for i in range(0, len(samples) - 2, 2)]
    return step.index(min(step)) + 1 if step else 0


def stretch(audio, longer, at=None, frame=FRAME):
    """One frame more, or less, where it can't be heard."""
    at = (calmest(audio) if at is None else at) * frame
    return audio[: at + frame] + audio[at:] if longer else audio[:at] + audio[at + frame :]


def audio_record(play_time, audio):
    return RECORD.pack(AUDIO, len(audio), play_time) + audio


def film_record(play_time, sound):
    return RECORD.pack(FILM, len(sound), play_time) + sound


def control_record(**values):
    body = json.dumps(values).encode()
    return RECORD.pack(CONTROL, len(body), 0) + body


class Heard:
    """The last minute of sound given to the speakers, whatever the source and after all that is done to it. Only in
    memory: to listen to what is odd, see /heard.wav. A silence of more than a second is shortened."""

    SECONDS = 60

    def __init__(self):
        self.lock = threading.Lock()
        self.chunks = deque()  # (play time, audio)
        self.size = self.silent = 0

    def add(self, start, audio):
        with self.lock:
            self.silent = 0 if audio.strip(b"\0") else self.silent + len(audio)
            if self.silent > RATE * FRAME:
                return
            self.chunks.append((start, audio))
            self.size += len(audio)
            while self.size > self.SECONDS * RATE * FRAME:
                self.size -= len(self.chunks.popleft()[1])

    def cut(self):
        """What the speakers had in advance isn't heard."""
        now = time.monotonic_ns()
        with self.lock:
            while self.chunks and self.chunks[-1][0] >= now:
                self.size -= len(self.chunks.pop()[1])

    def sound(self):
        with self.lock:
            return b"".join(audio for _, audio in self.chunks)


class Forwarder:
    """Receiver side: from the blockaudio pipe to the sender's container."""

    REALTIME_LEAD_NS = 2_000_000_000
    ASKED_NS = 5_000_000_000  # an iPhone goes on for a second or so after a speaker's button, 2 s ahead
    RESTART_NS = 250_000_000  # sound after that much silence: it has paused, and plays again

    def __init__(self, address, log):
        self.address = address
        self.log = log
        self.lock = threading.Lock()
        self.connection = None
        self.retry = 0
        self.name = None  # of the virtual speaker
        self.volume = None
        self.failed = False
        self.connections = 0
        self.chunks = 0
        self.quiet_until = 0  # play time: the audio due before it is dropped, the sender's container fills in
        self.asked = False  # quiet because of a button, not because the source said so
        self.sound_until = 0  # play time of the last sound sent
        self.source_until = 0  # the same for the last one received
        self.on_command = lambda command: None  # a button of a speaker
        self.on_mixes = lambda mixes: None  # what the speakers play of a film
        self.ear = None  # also gets the audio, see ear.py
        self.resume = resume.Resume(log)
        self.router = None  # when there are other sources than AirPlay, see inputs.py
        self.keep = None  # see keep.py
        self.heard = Heard()

    def start(self, pipe):
        if not os.path.exists(pipe):
            os.mkfifo(pipe, 0o666)
        # read and write: never an end of file when shairport-sync closes its side
        fd = os.open(pipe, os.O_RDWR)
        threading.Thread(target=self.loop, args=(fd,), daemon=True).start()

    def loop(self, fd):
        parser, chunker = BlockParser(), Chunker()
        while True:
            for block in parser.feed(os.read(fd, 65536)):
                with going_on(self.log, "relay"):
                    self.block(chunker, *block)

    def block(self, chunker, flags, play_time, audio):
        if flags & (FLUSH | STOP):
            start, chunk = chunker.take()
            if chunk and self.held():  # nothing is lost
                self.forward(start, chunk)
            if self.held():
                self.keep.settle()
        if flags & STOP and not self.router:
            self.stop()  # else at the end of the connection: an iPhone closes its stream at each pause
        if flags & TIMED and audio:
            for start, chunk in chunker.add(play_time + raw_to_monotonic(), audio):
                self.forward(start, chunk)

    def forward(self, start, chunk):
        self.chunks += 1
        self.resume.hear(start, chunk)
        if self.router and not self.router.offer("airplay", chunk):
            return
        sound = chunk.strip(b"\0")
        if self.asked and sound and start - self.source_until > self.RESTART_NS:
            self.quiet_until, self.asked = 0, False
        if sound:
            self.source_until = start + len(chunk) // FRAME * 1_000_000_000 // RATE
        if start >= self.quiet_until:
            if self.keep:
                self.keep.forward(start, chunk)
            else:
                self.play(start, chunk)
            if sound:
                self.sound_until = self.source_until
            if self.ear:
                self.ear.hear(start, chunk)

    def held(self):
        """In a pause that keeps the sound."""
        return bool(self.keep and self.keep.since)

    def paused(self, paused, asked=False):
        """A realtime stream goes on during a pause, with silence. What it sent before the
        pause is up to 2 s ahead: drop it. Later audio plays, so a wrong pause is short.
        An iPhone only tells its pause once it is heard: there is then nothing left to stop.
        `asked`: by a button, the source hasn't paused yet. What it sends until then is dropped too,
        or the speakers would start again for a moment."""
        if self.keep and self.keep.paused(paused, asked):
            return
        now = time.monotonic_ns()
        if paused and self.sound_until < now:
            return
        self.quiet_until = max(self.quiet_until, now + (self.ASKED_NS if asked else self.REALTIME_LEAD_NS)) if paused else 0
        self.asked = paused and (asked or self.asked)
        if paused:
            self.cut()

    def stop(self):
        """Nothing more to play: the speakers are released."""
        if self.held():
            self.cut()  # or they would stay stopped, whatever plays next
        self.send(control_record(stop=True))

    def cut(self):
        """The sound stops now, or jumps: what the speakers have in advance must not be heard."""
        if self.keep:
            self.keep.reset()
        self.heard.cut()
        self.send(control_record(cut=True))

    def set_volume(self, db):
        self.set_percent(percent(db))

    def set_percent(self, volume):
        self.volume = volume
        self.send(control_record(volume=volume))

    def adopt(self, volume):
        """The speakers have it already."""
        self.volume = volume
        self.send(control_record(adopted=volume))

    def connected(self, begin=False):
        """A sender is there: its stream comes a second or two later, the speakers can get ready.
        `begin`: even if the volume isn't known."""
        self.send(control_record(connected=True, begin=begin))

    def play(self, start, audio):
        self.heard.add(start, audio)
        self.send(audio_record(start, audio))

    def rename(self, name):
        """Told on a new connection: the sender may have restarted since the last order, and what is sent
        on the old one would be lost without an error."""
        with self.lock:
            self.name = name
            self.close()
            self.retry = 0
            self.connect()

    def session(self):
        self.quiet_until, self.asked = 0, False
        self.send(control_record(session=True))

    def send(self, record):
        with self.lock:
            if not self.connection and not self.connect():
                return
            try:
                self.connection.sendall(record)
            except OSError as error:
                self.log("relay", f"connection to the sender lost: {error}")
                self.close()

    def connect(self):
        if time.monotonic() < self.retry:
            return False
        try:
            self.connection = socket.create_connection((self.address, RELAY_PORT), timeout=0.5)
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            if self.name:  # so that the sender doesn't offer us among its speakers
                self.connection.sendall(control_record(name=self.name))
            if self.volume is not None:
                self.connection.sendall(control_record(volume=self.volume))
            self.log("relay", f"connected to the sender {self.address}")
            self.failed = False
            self.connections += 1
            threading.Thread(target=self.listen, args=(self.connection,), daemon=True).start()
            return True
        except OSError as error:
            if not self.failed:
                self.log("relay", f"the sender {self.address} doesn't answer: {error}")
            self.failed = True
            self.close()
            return False

    def listen(self, connection):
        """What the sender's container answers: the buttons of the speakers. Never changes the
        connection's timeout, `send` relies on it."""
        data = b""
        try:
            while self.connection is connection:
                if not select.select([connection], [], [], 2)[0]:
                    continue
                received = connection.recv(4096)
                if not received:
                    return  # `send` will find out
                data += received
                while len(data) >= RECORD.size:
                    magic, length, _ = RECORD.unpack(data[: RECORD.size])
                    if magic != CONTROL or length > 4096:
                        raise ValueError("not an answer")
                    if len(data) < RECORD.size + length:
                        break
                    body, data = data[RECORD.size : RECORD.size + length], data[RECORD.size + length :]
                    values = json.loads(body)
                    if command := values.get("command"):
                        self.on_command(command)
                    if "mixes" in values:
                        self.on_mixes(values["mixes"])
        except (OSError, ValueError) as error:
            if self.connection is connection:
                self.log("relay", f"the speakers' buttons are lost: {error}")

    def close(self):
        if self.connection:
            self.connection.close()
        self.connection = None
        self.retry = time.monotonic() + 2


class Turns:
    """One connection at a time. A container that is replaced may vanish without closing its own: when it comes back, the
    new one takes the place of the old one, which would be waited for otherwise."""

    def __init__(self, serve, leave=lambda: None):
        self.serve = serve  # (connection, address), until it is over
        self.leave = leave  # what it waits for won't come
        self.connection = self.address = self.thread = None

    def accept(self, server):
        while True:
            connection, (address, _) = server.accept()
            connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            for name, seconds in (("TCP_KEEPIDLE", 10), ("TCP_KEEPINTVL", 5), ("TCP_KEEPCNT", 3)):
                if hasattr(socket, name):
                    connection.setsockopt(socket.IPPROTO_TCP, getattr(socket, name), seconds)
            if self.thread:
                if address == self.address:
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass  # it was over
                    self.leave()
                self.thread.join()
            self.connection, self.address = connection, address
            self.thread = threading.Thread(target=self.serve, args=(connection, address), daemon=True)
            self.thread.start()


class Receiver:
    """Sender side: from the TCP connection to OwnTone's pipe."""

    MIN_LEAD_MS = 400  # audio due sooner can't reach the speakers in time
    FILL_NS = 600_000_000  # without audio, silence is sent this long before its play time
    CUT_FILL_NS, CUT_SECONDS = 1_200_000_000, 0.6  # a speaker that was cut starts again better with a full reserve
    TOLERANCE_NS = 10_000_000  # smaller differences are the clocks' drift
    DRIFT_NS = 100_000  # corrected beyond this, one frame per chunk
    START_SECONDS = 60  # without any audio
    PAUSE_SECONDS = 1800
    BACK_SECONDS = 3  # an iPhone may connect again just before it closes its old connection
    STUCK_SECONDS = 2  # rest after OwnTone stopped reading, while it is restarted
    FILM_MARGIN = RATE // 50  # frames: how soon OwnTone looks for the film, to go back to the stereo without a click
    LATE_SECONDS = 5  # late sound of a film within that time makes one line of the log
    PIPE_BYTES = 1 << 18  # 1.5 s: OwnTone takes the audio 1 s before its play time, it comes sooner
    STOP_SECONDS = 8  # an app that jumps in a film closes its stream and opens a new one

    def __init__(self, pipe, buffer_ms, on_control, log, on_stuck=lambda: None):
        self.pipe = pipe
        self.buffer_ns = buffer_ms * 1_000_000
        self.on_control = on_control
        self.on_stuck = on_stuck
        self.blocked_until = 0
        self.log = log
        self.fd = None
        self.connection = self.peer = None
        self.lock = threading.Lock()
        self.idle_at = 0
        self.audio_at = self.connected_at = self.stopped_at = -self.PAUSE_SECONDS
        self.kept_until = 0  # idle_at before the last stop
        self.head = None  # play time of what comes after the last record written, None if closed
        self.silent = True  # the last record written was silence
        self.drift = 0  # how late the source is on what we write, averaged (ns)
        self.sound_until = 0  # play time
        self.holding = False  # the speakers are stopped, and keep the sound
        self.dropping = False  # they can't: the sound from before the pause isn't for them
        self.cut_at = -self.CUT_SECONDS
        self.written = self.late = 0
        self.lead_ms = None
        self.ring = None  # see ring.py
        self.on_receiver = lambda: None  # one has connected
        # where the last audio went: its own time, its frames, those left out at its start, the frame doubled or left out
        # (see stretch), the place in the ring of the first one written
        self.pieces = deque(maxlen=40)
        self.film_frames = self.film_late = 0
        self.film_lead_ms = None
        self.film_missed = None  # since the last line of the log: [when, its time, frames, the worst lead, that of the stereo then]

    def start(self):
        for path in (self.pipe, self.pipe + ".metadata"):
            if not os.path.exists(path):
                os.mkfifo(path, 0o666)
        server = socket.create_server(("", RELAY_PORT))
        threading.Thread(target=Turns(self.accepted).accept, args=(server,), daemon=True).start()
        threading.Thread(target=self.watch, daemon=True).start()

    def accepted(self, connection, address):
        self.peer = address
        self.log("relay", f"receiver connected from {address}")
        with going_on(self.log, "relay"):
            try:
                with connection, connection.makefile("rb") as stream:
                    self.connection = connection
                    self.on_receiver()
                    self.serve(stream)
            except (OSError, ValueError) as error:
                self.log("relay", f"connection dropped: {error}")
        self.connection = None
        self.log("relay", "receiver disconnected")
        self.idle_at = 0

    def answer(self, record):
        try:
            self.connection.sendall(record)
        except (AttributeError, OSError):
            self.log("relay", "no receiver to tell")

    def serve(self, stream):
        while len(header := stream.read(RECORD.size)) == RECORD.size:
            magic, length, play_time = RECORD.unpack(header)
            if magic not in (AUDIO, CONTROL, FILM, OLD_FILM) or length > MAX_BLOCK:
                raise ValueError("not a relay stream")
            body = stream.read(length)
            if len(body) < length:
                return
            if magic == AUDIO:
                if not self.dropping:
                    self.audio(play_time, body)
            elif magic == FILM:
                self.film(play_time, body)
            elif magic == CONTROL:
                values = json.loads(body)
                self.come_and_go(values)
                self.on_control(values)

    def come_and_go(self, values):
        """An iPhone that has been in pause for 8 minutes disconnects, and connects again within a second
        or two: it hasn't left, and the speakers must still be there when it plays."""
        now = time.monotonic()
        if values.get("connected"):
            self.connected_at = now
            if now < self.stopped_at + self.STOP_SECONDS:
                self.idle_at = max(self.idle_at, self.kept_until)
        elif values.get("stop") and not self.audio_at < now - self.BACK_SECONDS < self.connected_at:
            self.stopped_at, self.kept_until = now, self.idle_at
            self.idle_at = min(self.idle_at, now + self.STOP_SECONDS)

    def audio(self, play_time, body):
        """Speakers dislike a stream that stops, or that is emptied: Apple's crackle, and some answer
        500 and are lost. So a pause or a jump is filled with silence.
        What we write has no gap and a constant pace, by our clock: a buffered speaker is told once when
        to play. The source's clock runs a little faster or slower: we follow it frame by frame."""
        self.lead_ms = (play_time - time.monotonic_ns()) // 1_000_000
        if self.lead_ms < self.MIN_LEAD_MS:
            self.late += 1
            return
        with self.lock:
            self.audio_at = time.monotonic()
            self.idle_at = self.audio_at + self.PAUSE_SECONDS
            source, frames, skip, change = play_time, len(body) // FRAME, 0, None
            if self.head:
                gap = play_time - self.head
                if self.silent or abs(gap) > self.TOLERANCE_NS:
                    self.drift = 0
                    self.silence(play_time)
                    if gap < 0:  # after a jump, over what was already sent
                        skip = -gap * RATE // 1_000_000_000
                        body = body[skip * FRAME :]
                else:
                    self.drift += (gap - self.drift) // 20
                    if abs(self.drift) > self.DRIFT_NS:
                        change = calmest(body), self.drift > 0
                        body = stretch(body, change[1], change[0])
                        self.drift -= 1_000_000_000 // RATE * (1 if self.drift > 0 else -1)
                play_time = self.head or play_time
            if body:
                self.write(play_time, body)
                self.silent = False
                if self.ring:
                    self.pieces.append((source, frames, skip, change, ring.place(play_time - self.buffer_ns)))
                if body.strip(b"\0"):  # a source that pauses may go on with silence: nothing to cut
                    self.sound_until = self.head or 0

    def film(self, play_time, sound):
        """What a film's speakers play instead of the audio that had this time: at the same place, with the same changes."""
        if not self.ring:
            return
        with self.lock:
            now, count = ring.place(time.monotonic_ns()), len(sound) // ring.FRAME
            # the audio of a pause may have been cut in other chunks: else it is the last one with this time
            same = [piece for piece in self.pieces if piece[0] == play_time]
            for source, frames, skip, change, place in same[-1:] or self.pieces:
                shift = round((play_time - source) * RATE / 1_000_000_000)  # of the film on this piece
                first, end = max(skip, shift), min(frames, shift + count)
                if first >= end:
                    continue
                part, at = sound[(first - shift) * ring.FRAME : (end - shift) * ring.FRAME], place + first - skip
                if change and change[0] < first - skip:
                    at += 1 if change[1] else -1
                elif change and change[0] < end - skip:
                    part = stretch(part, change[1], change[0] - (first - skip), ring.FRAME)
                self.film_lead_ms = (at - now) * 1000 // RATE
                if at < now + self.FILM_MARGIN:
                    self.film_late += end - first
                    self.missed(end - first)
                else:
                    self.film_frames += end - first
                    self.ring.write(at, part)

    def missed(self, frames):
        """Needs the lock."""
        when, clock, before, worst, stereo = self.film_missed or (time.monotonic(), time.strftime("%H:%M:%S"), 0, self.film_lead_ms, self.lead_ms)
        if self.film_lead_ms < worst:
            worst, stereo = self.film_lead_ms, self.lead_ms
        self.film_missed = when, clock, before + frames, worst, stereo

    def tell_missed(self):
        """Needs the lock. If the stereo came in time, the recognition was slow; else the network or this machine."""
        if self.film_missed and time.monotonic() - self.film_missed[0] > self.LATE_SECONDS:
            (_, clock, frames, worst, stereo), self.film_missed = self.film_missed, None
            self.log("relay", f"film: from {clock}, {frames * 1000 // RATE} ms of its sound came too late, the stereo was heard:"
                              f" {worst} ms before OwnTone needed it at worst, the stereo {stereo} ms before its play time")

    def cut(self):
        """Until when what we wrote must not be heard, in OwnTone's time. None if it is silence."""
        with self.lock:
            holding, self.holding, self.dropping = self.holding, False, False
            if not self.head or self.sound_until < time.monotonic_ns() and not holding:
                return None
            self.sound_until = 0
            self.cut_at = time.monotonic()
            return self.head - self.buffer_ns

    def hold(self):
        """A pause: whether there is sound to keep."""
        with self.lock:
            self.holding = bool(self.head) and self.sound_until >= time.monotonic_ns()
            return self.holding

    def go_on(self):
        """The end of that pause: whether there is still something kept."""
        with self.lock:
            holding, self.holding, self.dropping = self.holding, False, False
            if holding:
                self.sound_until = time.monotonic_ns() + 2_000_000_000
            return holding

    def silence(self, until):
        """Needs the lock."""
        while self.head and (frames := min(RATE // 10, (until - self.head) * RATE // 1_000_000_000)) > 0:
            self.write(self.head, bytes(frames * FRAME))
            self.silent = True

    def begin(self):
        """Silence before the first audio, so that the speakers have the time to connect."""
        with self.lock:
            self.idle_at = max(self.idle_at, time.monotonic() + self.START_SECONDS)
            if not self.head:
                self.write(time.monotonic_ns() + self.buffer_ns + 200_000_000, bytes(RATE // 10 * FRAME))

    def write(self, play_time, audio):
        """Needs the lock."""
        if time.monotonic() < self.blocked_until:
            return
        if self.fd is None:
            try:
                self.fd = os.open(self.pipe, os.O_WRONLY | os.O_NONBLOCK)
            except OSError:
                return  # OwnTone isn't ready
            try:
                fcntl.fcntl(self.fd, getattr(fcntl, "F_SETPIPE_SZ", 1031), self.PIPE_BYTES)
            except OSError as error:  # 8 or 64 kB, 0.05 or 0.4 s: it works, but may block for a moment
                self.log("relay", f"OwnTone's pipe stays small: {error}")
        record = RECORD.pack(AUDIO, len(audio), play_time - self.buffer_ns) + audio
        done, deadline = 0, time.monotonic() + 1
        while done < len(record):
            try:
                done += os.write(self.fd, record[done:])
            except BlockingIOError:
                if time.monotonic() > deadline:
                    self.log("relay", "OwnTone doesn't read its pipe: restarting playback")
                    self.close()  # never leave half a record in front of the next one
                    self.blocked_until = time.monotonic() + self.STUCK_SECONDS
                    # not in this thread: the audio must not queue up, it would all be late
                    threading.Thread(target=self.on_stuck, daemon=True).start()
                    return
                select.select([], [self.fd], [], 0.1)
            except OSError:
                self.close()
                return
        self.written += 1
        self.head = play_time + len(audio) // FRAME * 1_000_000_000 // RATE

    def watch(self):
        while True:
            time.sleep(0.05)
            with going_on(self.log, "relay"), self.lock:
                self.fill()
                self.tell_missed()

    def fill(self):
        """Needs the lock."""
        if not self.head:
            return
        if time.monotonic() > self.idle_at:
            self.log("relay", "end of the stream, the speakers are released")
            self.close()
            return
        now = time.monotonic_ns()
        fill = self.CUT_FILL_NS if time.monotonic() < self.cut_at + self.CUT_SECONDS else self.FILL_NS
        if self.head < now + fill:
            if self.head < now + self.MIN_LEAD_MS * 1_000_000:  # we were held up
                self.head = now + self.FILL_NS
            self.silence(now + fill + 100_000_000)

    def close(self):
        """Needs the lock. OwnTone stops playing at the end of the file."""
        if self.fd is not None:
            os.close(self.fd)
        self.fd = self.head = None
        self.silent = True
        self.holding = self.dropping = False
