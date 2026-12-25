"""ear.py and listener.py with a pretend Plex, in real time: python3 films_check.py <film> [folder of the app]
The film has a French and an English 5.1 track. Needs numpy and ffmpeg. Nothing is heard."""

import json
import subprocess
import sys
import threading
import time
import urllib.request
from pathlib import Path

sys.path[:0] = [sys.argv[2] if len(sys.argv) > 2 else str(Path(__file__).parent.parent / "probe"), str(Path(__file__).parent)]
import ear  # noqa: E402
import fake_plex  # noqa: E402
import ring  # noqa: E402
import sound  # noqa: E402

PORT, NS, CHUNK = 32499, 1_000_000_000, 17640
film = sys.argv[1]
TRACKS = [{"codec": "eac3", "channels": 6, "languageCode": "fre"}, {"codec": "ac3", "channels": 6, "languageCode": "eng"}]
threading.Thread(target=fake_plex.server(PORT, film, TRACKS).serve_forever, daemon=True).start()
logs = []


def log(source, line):
    logs.append(line)
    print(f"  {time.monotonic() - begin:5.1f} {source}: {line}", flush=True)


def plex(**values):
    urllib.request.urlopen(urllib.request.Request(f"http://127.0.0.1:{PORT}/set", json.dumps(values).encode()), timeout=5).close()


def stereo(track, start, seconds):
    return subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-i", film, "-map", f"0:a:{track}", "-t", str(seconds), "-ac", "2",
                           "-ar", "44100", "-af", "volume=0.5", "-f", "s16le", "-"], check=True, stdout=subprocess.PIPE).stdout


def play(one, sound):
    """At the pace of AirPlay, 1.3 s before the play time."""
    slowest, first = 0, time.monotonic_ns()
    for i in range(0, len(sound) - CHUNK + 1, CHUNK):
        due = first + i // 4 * NS // 44100
        time.sleep(max(0, due - time.monotonic_ns()) / NS)
        before = time.monotonic()
        one.hear(due + 1_300_000_000, sound[i : i + CHUNK])
        slowest = max(slowest, time.monotonic() - before)
    return slowest


begin = time.monotonic()
sounds = [stereo(1, 70, 14), stereo(1, 5, 10), stereo(0, 40, 10), stereo(0, 50, 5)]
played = []  # (play time, how long before it, frames)
one = ear.Ear(f"127.0.0.1:{PORT}", fake_plex.TOKEN, log)
one.play = lambda start, audio: played.append((start, start - time.monotonic_ns(), len(audio) // ring.FRAME))
one.start()
one.set(replace=True, mixes=[sound.film("front"), sound.film("back"), None, None])
one.switch(True)
refused = ear.Ear(f"127.0.0.1:{PORT}", "wrong", log)
refused.start()
refused.switch(True)
threading.Thread(target=play, args=(refused, sounds[0]), daemon=True).start()

plex(offset=62, state="playing")  # 8 s late
slowest = play(one, sounds[0])
time.sleep(1)
print(json.dumps(one.state()["films"]), flush=True)
assert one.status == "recognised"
plex(offset=11, state="playing")  # far away, and 6 s early
slowest = max(slowest, play(one, sounds[1]))
plex(offset=40, state="playing")  # the other language
slowest = max(slowest, play(one, sounds[2]))
time.sleep(1.5)  # a pause: the film goes on where it was
back = time.monotonic_ns() + 1_300_000_000
slowest = max(slowest, play(one, sounds[3]))
time.sleep(6)
print("\n".join(one.lines()), f"\nhear() took at most {slowest * 1000:.2f} ms", flush=True)
f = one.films[0]
found = [line for line in logs if " at " in line and "lost" not in line]
assert len(one.films) == 1 and len(found) == 4 and "resumed" in found[3] and "track 0" in found[2] and all("track 1" in line for line in found[:2]), found
assert f["heard"] >= 28 and f["matched"] >= 0.6 * f["heard"] and f["error"] < 0.05, f
again = min(start for start, _, _ in played if start > back)
leads = sorted(lead for _, lead, _ in played)
print(f"5.1 for {sum(n for _, _, n in played) / 44100:.1f} s, {(again - back) / 1e9:.1f} s after the pause,"
      f" {leads[0] / 1e6:.0f} to {leads[-1] / 1e6:.0f} ms ahead, median {leads[len(leads) // 2] / 1e6:.0f}")
assert sum(n for _, _, n in played) > 0.95 * 44100 * f["matched"] - 44100 and again - back < 600_000_000 and leads[len(leads) // 10] > 1_050_000_000
assert slowest < 0.1  # once, when the program starts: the sound is 1.3 s ahead
assert refused.status == "trouble" and "Plex answers 401" in logs and not refused.films
assert fake_plex.TOKEN not in "\n".join([*logs, *one.lines()])
one.switch(False)
time.sleep(1)
assert one.process.poll() is not None and one.status == "idle"
print("ok")
