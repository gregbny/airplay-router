"""Listens to what AirPlay brings and recognises the film Plex says is playing. If that is wanted, gives what the speakers
play instead: see stage.py.

A program of its own, started by ear.py: if it is slow or fails, the sound doesn't know. It takes the
relay's records on its input and writes one JSON object per line on its output, the sound on another one.
"""

import http.client
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import numpy as np

import relay
from sound import soften
from stage import Stage, decibels, energy, samples
from surround import LOW, QUIET, RATE, Film, Follower, low_rate
from upmix import SIZE, Upmix

NS = 1_000_000_000
POLL_SECONDS = 3
MAX_TRACKS = 6
WINDOWS = ((20, 40), (90, 120))  # seconds before and after where Plex says the film is
IN_TIME_NS = 1_050_000_000  # when the sender's container gives a sound to OwnTone, before the play time


class Plex:
    """What it says is playing, and where the file is."""

    def __init__(self, address, token=""):
        if "://" not in address:
            address = "http://" + address
        parts = urllib.parse.urlsplit(address)
        self.address = f"{parts.scheme}://{parts.netloc}" + ("" if parts.port or parts.scheme == "https" else ":32400")
        self.token = token
        self.since = {}  # session: (offset it gave, when it changed)

    def ask(self, path):
        headers = {"Accept": "application/json", **({"X-Plex-Token": self.token} if self.token else {})}
        with urllib.request.urlopen(urllib.request.Request(self.address + path, headers=headers), timeout=5) as answer:
            return json.loads(answer.read())["MediaContainer"]

    def watching(self):
        """[{key, app, playing, offset, at}], those that play first."""
        found = []
        for item in self.ask("/status/sessions").get("Metadata", []):
            if item.get("type") not in ("movie", "episode", "clip") or not item.get("ratingKey"):
                continue
            player, now = item.get("Player", {}), time.monotonic_ns()
            session = str(item.get("sessionKey") or item["ratingKey"])
            offset, playing = int(item.get("viewOffset") or 0) / 1000, player.get("state") != "paused"
            before = self.since.get(session)
            if not before or before[0] != offset or not playing:
                self.since[session] = (offset, now)
            offset, at = self.since[session]
            found.append({"key": str(item["ratingKey"]), "app": player.get("product", "?"), "playing": playing, "offset": offset, "at": at})
        return sorted(found, key=lambda s: not s["playing"])

    def file(self, key):
        """(address of the original file, its sound tracks)"""
        item = self.ask(f"/library/metadata/{urllib.parse.quote(key, safe='')}")["Metadata"][0]
        media = sorted(item["Media"], key=lambda m: not m.get("selected"))[0]
        part = sorted(media["Part"], key=lambda p: not p.get("selected"))[0]
        tracks = sorted((s for s in part.get("Stream", []) if s.get("streamType") == 2 and "index" in s), key=lambda s: s["index"])
        query = {"download": 1, **({"X-Plex-Token": self.token} if self.token else {})}
        return f"{self.address}{part['key']}?{urllib.parse.urlencode(query)}", [
            {"codec": s.get("codec", "?"), "channels": s.get("channels"), "language": s.get("languageCode", "?")} for s in tracks][:MAX_TRACKS]


def useful(tracks):
    """The tracks to compare with. A stereo one is as good as the same in 5.1: left out if its language has both."""
    whole = {t["language"] for t in tracks if (t["channels"] or 0) > 2} - {"?", "und"}
    return [i for i, t in enumerate(tracks) if (t["channels"] or 6) > 2 or t["language"] not in whole]


def position(session, when):
    """Where the film should be at this time, in seconds, by what Plex last said."""
    return session["offset"] + ((when - session["at"]) / NS if session["playing"] else 0)


class Watched:
    """One film: what is recognised of it, in numbers."""

    def __init__(self, number, session, path, tracks):
        self.number, self.app, self.key, self.path, self.tracks = number, session["app"], session["key"], path, tracks
        self.films = [Film(path, i) for i in useful(tracks)]
        self.follower = Follower(self.films)
        self.window, self.size = None, 0
        self.heard = self.matched = self.in_time = 0  # frames that are not silence
        self.first = self.plex_off = None
        self.stage, self.replaced = Stage(), 0
        self.found = None, None  # 5.1 of the last chunk, and how much of it there is, for each frame
        self.surround = 1.0  # 0 when the track found is itself in stereo: nothing to put in the place of what came
        self.unknown = 40  # seconds of sound without finding it, before telling
        self.errors, self.energy = np.zeros(2), np.zeros(6)
        self.reading = 0.0  # seconds spent on the last read of the file

    def look(self, at):
        """Reads the file around this moment, further away if it was not there."""
        inside = self.window and self.window[0] + 15 < at < self.window[1] - 25
        if inside and (self.size == len(WINDOWS) or self.follower.audible < 12 * RATE * self.size):
            return
        self.size = min(self.size + 1, len(WINDOWS)) if inside else 1
        before, after = WINDOWS[self.size - 1]
        self.window = max(0, at - before), at + after
        begin = time.monotonic()
        for film, low in zip(self.films, low_rate(self.path, [f.track for f in self.films], *self.window)):
            film.low, film.low_first = low, int(self.window[0] * LOW)
        self.reading = time.monotonic() - begin
        self.follower.due = 0

    def push(self, stereo, start, session, replace=False):
        """What it says, and what the speakers play instead of this chunk, or None. `replace` None: see `found`."""
        follower = self.follower
        if follower.next is None and np.sqrt(np.mean(stereo**2)) > QUIET:
            self.look(position(session, start))
        said = len(follower.log)
        was = follower.playing
        six, share = follower.push(stereo)
        before, self.surround = self.surround, float(not follower.film or (self.tracks[follower.film.track]["channels"] or 6) > 2)
        given = share * np.linspace(before if was else self.surround, self.surround, len(share), dtype=np.float32)
        self.found = six, given
        out = self.stage.push(stereo, six, given, follower.gain or 1) if replace else None
        if out is not None or replace is None and given.max():
            self.replaced += len(stereo)
        if np.sqrt(np.mean(stereo**2)) > QUIET:
            self.heard += len(stereo)
            if share.min() == 1:
                self.matched += len(stereo)
                self.in_time += len(stereo) * (start - time.monotonic_ns() > IN_TIME_NS)
                self.errors += follower.mix.differs(six / follower.mix.gain, stereo)
                self.energy += np.sum(six**2, axis=0)
        if len(follower.log) > said and follower.log[-1][1] != "lost":
            self.plex_off = position(session, start + len(stereo) * NS // RATE) - follower.next / RATE
            self.unknown = 40
            if self.first is None:
                self.first = self.heard / RATE
        return follower.log[said:], out

    def lost(self):
        """Now and then, while it isn't found: what was tried."""
        if self.follower.next is not None or self.follower.audible < self.unknown * RATE:
            return None
        self.unknown = 2 * self.unknown if self.unknown < 600 else 600 + self.unknown
        likeness, error = self.follower.best
        window = "nothing" if not self.window else f"{self.window[0]:.0f} to {self.window[1]:.0f} s"
        size = [round(len(f.low) / LOW) for f in self.films]
        return f"not found after {self.follower.audible / RATE:.0f} s: read {window} ({size} s), best likeness {likeness:.2f}, difference {error:.2f}"

    def numbers(self):
        level = 10 * np.log10(self.energy / max(1, self.matched) + 1e-12)
        track = self.follower.film.track if self.follower.film else None
        return {
            "number": self.number, "app": self.app, "tracks": self.tracks, "track": track,
            "now": self.follower.next is not None, "heard": round(self.heard / RATE), "matched": round(self.matched / RATE),
            "in_time": round(self.in_time / RATE), "first": self.first and round(self.first, 1),
            "found": sum(e[1] != "lost" for e in self.follower.log), "lost": sum(e[1] == "lost" for e in self.follower.log),
            "slips": self.follower.slips, "plex_off": self.plex_off and round(self.plex_off, 1), "reading": round(self.reading, 1),
            "error": round(float(self.errors[0] / self.errors[1]), 4) if self.errors[1] else None,
            "gain": round(float(self.follower.mix.gain), 2), "levels": [round(float(x)) for x in level] if self.matched else None,
            "best": [round(x, 2) for x in self.follower.best], "replaced": round(self.replaced / RATE),
        }

    def close(self):
        for film in self.films:
            film.close()


class Listener:
    def __init__(self, plex, say, play=lambda start, sound: None):
        self.plex, self.say = plex, say
        self.play = play  # the sound of the film
        self.films, self.replace, self.evening, self.bass, self.mixes = plex is not None, False, False, 0.0, None
        self.upmix, self.strength, self.stage = None, 1.0, Stage()  # for all that isn't a film found: see upmix.py
        self.sessions = []
        self.trouble = None
        self.watched = None
        self.number = 0
        self.expected = None
        self.last_sound = -60.0
        self.told = 0.0
        self.refused = {}  # films whose file could not be read, and when

    def poll(self):
        while True:
            if self.films and time.monotonic() - self.last_sound < 15:
                self.refresh()
            time.sleep(POLL_SECONDS if self.sessions else 1)

    def refresh(self):
        try:
            self.sessions, trouble = self.plex.watching(), None
        except urllib.error.HTTPError as error:  # not the address: it could tell the token
            self.sessions, trouble = [], f"Plex answers {error.code}"
        except (OSError, ValueError, KeyError, http.client.HTTPException) as error:
            self.sessions, trouble = [], f"Plex: {getattr(error, 'reason', None) or type(error).__name__}"
        if trouble != self.trouble and trouble:
            self.say(log=trouble)
        self.trouble = trouble

    def status(self):
        if self.trouble:
            return "trouble"
        if not self.sessions:
            return "nothing"
        return "recognised" if self.watched and self.watched.follower.next is not None else "searching"

    def choose(self):
        """The film to compare with. With several, the next one when this one can't be recognised."""
        if not self.films:
            return None
        usable = [s for s in self.sessions if time.monotonic() - self.refused.get(s["key"], -600) > 300]
        if not usable:
            return None
        current = next((s for s in usable if self.watched and s["key"] == self.watched.key), None)
        stuck = current and self.watched.follower.next is None and self.watched.follower.audible > 40 * RATE
        if current and not (stuck and len(usable) > 1):
            return current
        return usable[(usable.index(current) + 1) % len(usable)] if current else usable[0]

    def hear(self, start, audio):
        self.last_sound = time.monotonic()
        stereo = np.frombuffer(audio, np.int16).reshape(-1, 2).astype(np.float32) / 32768
        jumped = self.expected is not None and abs(start - self.expected) > 50_000_000
        self.expected = start + len(stereo) * NS // RATE
        if self.upmix and jumped:
            self.upmix = Upmix()
        session = self.choose()
        six, share = self.look(stereo, start, session, jumped) if session else (None, None)
        if self.upmix:
            self.set_stage(self.stage)
            guess = self.upmix.push(stereo)
            share = np.zeros(len(stereo)) if share is None or not self.replace else share
            before, six, share = self.upmix.late(stereo, six, share)
            first = min(self.upmix.nothing, len(stereo))
            self.upmix.nothing -= first
            if first < len(stereo):
                if share[first:].mean() < 0.5:  # a guess: it may be softened, not the film itself
                    self.stage.mixes = soften(self.stage.mixes, self.strength)
                out = self.stage.push(before[first:], (guess * (1 - share) + six)[first:], np.ones(len(stereo) - first))
                start += (first - SIZE) * NS // RATE
                self.play(start, samples(out))
                self.levels(start, before[first:], self.stage, "film" if share[first:].mean() >= 0.5 else "guess")
        else:
            self.levels(start, stereo, self.watched.stage if six is not None and self.replace else None, "film")
        self.tell()

    def levels(self, start, stereo, stage, kind):
        """For the meters of the page: what the speakers play at that time. Too late for them, or hardly begun: the stereo."""
        meter = stage and stage.meter
        if not meter or stage.there < 0.5 or start - time.monotonic_ns() < IN_TIME_NS:
            meter, kind = {}, "stereo"
        self.say(levels={"start": start, "kind": kind, "stereo": decibels(energy(stereo)), **meter})

    def set_stage(self, stage):
        stage.evening, stage.bass, stage.mixes = self.evening, self.bass, self.mixes or stage.mixes

    def look(self, stereo, start, session, jumped):
        """For the film in this sound: its 5.1 and how much of it there is, or None twice."""
        if not self.watched or self.watched.key != session["key"]:
            if self.watched:
                self.say(film=self.watched.numbers())
                self.watched.close()
                self.watched = None
            try:
                path, tracks = self.plex.file(session["key"])
                if not tracks:
                    raise ValueError("no sound track")
            except (OSError, ValueError, KeyError, IndexError, http.client.HTTPException) as error:
                self.refused[session["key"]] = time.monotonic()
                self.say(log=f"film: no file from Plex ({type(error).__name__} {getattr(error, 'code', '')})")
                return None, None
            self.number += 1
            self.watched = Watched(self.number, session, path, tracks)
            self.say(log=f"film {self.number}: {session['app']}, tracks {tracks}")
        elif jumped:
            self.watched.follower.restart()
        w = self.watched
        self.set_stage(w.stage)
        said, out = w.push(stereo, start, session, None if self.upmix else self.replace)
        if out is not None:
            self.play(start, samples(out))
        if lost := w.lost():
            self.say(log=f"film {w.number}: {lost}")
        for _, what, track, at, more in said:
            self.say(log=f"film {w.number}: {what} at {at:.1f} s, track {w.films[track].track}, after {w.heard / RATE:.1f} s of sound"
                     + (f", difference {more['error']:.4f}, Plex {w.plex_off:+.1f} s off" if more else ""))
            self.told = 0
        return w.found

    def set(self, values):
        self.replace, self.evening = values.get("replace") is True, values.get("evening") is True
        self.bass, self.mixes = float(values.get("bass") or 0), values.get("mixes")
        self.films = self.plex is not None and values.get("find") is not False
        self.strength = float(values.get("strength") or 100) / 100
        if (values.get("upmix") is True) != bool(self.upmix):
            self.upmix = None if self.upmix else Upmix()

    def tell(self):
        if time.monotonic() - self.told > 5:
            self.told = time.monotonic()
            self.say(status=self.status(), **({"film": self.watched.numbers()} if self.watched else {}))


def main():
    os.nice(15)
    output, lock = sys.stdout, threading.Lock()

    def say(**values):
        with lock:
            print(json.dumps(values), file=output, flush=True)

    films = open(int(os.environ["FILM_FD"]), "wb") if "FILM_FD" in os.environ else None

    def play(start, sound):
        if films:
            films.write(relay.film_record(start, sound))
            films.flush()

    listener = Listener(Plex(os.environ["PLEX_URL"], os.environ.get("PLEX_TOKEN", "")) if os.environ["PLEX_URL"] else None, say, play)
    threading.Thread(target=listener.poll, daemon=True).start()
    source = sys.stdin.buffer
    while len(head := source.read(relay.RECORD.size)) == relay.RECORD.size:
        kind, length, start = relay.RECORD.unpack(head)
        body = source.read(length)
        if kind == relay.CONTROL:
            listener.set(json.loads(body))
        else:
            listener.hear(start, body)


if __name__ == "__main__":
    main()
