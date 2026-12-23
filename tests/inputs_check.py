"""The checks of inputs.sh."""
import json
import subprocess
import time
import urllib.request

PROBE, SENDER = "http://localhost:8091", "http://localhost:8092"


def ask(url, body=None):
    request = urllib.request.Request(url, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def docker(name, *command, detach=False):
    done = subprocess.run(["docker", "exec", *(["-d"] if detach else []), name, *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return done.stdout


def logs(name):
    return subprocess.run(["docker", "logs", name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout


def wait(what, check, seconds=30):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            if result := check():
                print("ok:", what, flush=True)
                return result
        except (OSError, ValueError, KeyError, TypeError):
            pass
        time.sleep(0.3)
    raise SystemExit(f"timeout: {what}")


def spotify(path, post=False):
    code = f"import urllib.request as u; print(u.urlopen(u.Request('http://127.0.0.1:3678{path}', {b'{}' if post else None!r}), timeout=4).read().decode())"
    return docker("probe", "python3", "-c", code)


def speakers():
    return {s["name"]: s for s in ask(SENDER + "/api/state")["speakers"] or []}


class Listening:
    def __init__(self, seconds, *names):
        self.runs = {name: subprocess.Popen(["docker", "exec", name, "python3", "/onsets.py", str(seconds)], stdout=subprocess.PIPE, text=True)
                     for name in names or ("room", "other")}
        time.sleep(0.5)

    def heard(self):
        found = {name: json.loads(run.communicate()[0]) for name, run in self.runs.items()}
        for name, one in found.items():
            print(f"  {name}: bursts in s {[round((o - one['onsets'][0]) / 1000, 4) for o in one['onsets']]} peaks {one['peaks']}", flush=True)
        return found


def steady(found, apart=3000):
    for name, one in found.items():
        gaps = [b - a for a, b in zip(one["onsets"], one["onsets"][1:])]
        assert gaps and all(abs(g - apart) < 1 for g in gaps), f"{name}: the pace isn't constant {gaps}"
    a, b = (one["onsets"] for one in found.values())
    errors = [min(abs(x - y) for y in b) for x in a if b[0] - 100 < x < b[-1] + 100]
    print("  speakers apart by, in ms:", [round(e, 2) for e in errors], flush=True)
    assert errors and max(errors) < 5, "the speakers are not in sync"


# The real go-librespot: it starts when asked, tells its volume and can be found
wait("receiver", lambda: ask(PROBE + "/api/state")["relay"])
assert ask(PROBE + "/api/now") == {"state": "idle"}
ask(PROBE + "/api/inputs", {"spotify": True})
wait("go-librespot answers", lambda: '"value":25' in spotify("/player/volume").replace(" ", ""))
print("\n".join(l for l in logs("probe").splitlines() if l.startswith("spotify:")), flush=True)
wait("go-librespot is announced", lambda: "zeroconf" in logs("probe").lower())
ask(PROBE + "/api/inputs", {"spotify": False})
wait("go-librespot stops", lambda: "refused" in spotify("/player/volume"))

wait("speakers", lambda: {"Room", "Other"} <= set(speakers()))
for name in ("Room", "Other"):
    ask(SENDER + "/api/speaker", {"id": speakers()[name]["id"], "selected": True})
ask(SENDER + "/api/speaker", {"id": speakers()["Room"]["id"], "buffered": True})
docker("probe", "sh", "-c", "PIPE=/run/probe/spotify exec python3 /fake_spotify.py", detach=True)
wait("events", lambda: spotify("/test/orders").strip() == "[]")
time.sleep(4)

print("Spotify starts", flush=True)
listening = Listening(17)
spotify("/player/play", post=True)
found = listening.heard()
steady(found)
assert all(3900 < one["peaks"][0] <= 4000 for one in found.values()), "the sound was changed on the way"
now = ask(PROBE + "/api/now")
print(now, flush=True)
assert (now["source"], now["state"], now["title"], now["artist"]) == ("spotify", "playing", "Track 4", "Fake")
with urllib.request.urlopen(PROBE + now["artwork"], timeout=5) as response:
    assert response.read(4) == b"\x89PNG"
assert abs(speakers()["Room"]["volume"] - 25) <= 1
wait("the title reaches the speaker", lambda: '"Track 4"' in logs("room"))

print("Pause, then the rest", flush=True)
listening = Listening(5)
time.sleep(1)
paused = time.monotonic() * 1000
ask(PROBE + "/api/control", {"action": "pause"})
found = listening.heard()
print("  sound after the pause, in ms:", {n: one["last"] and round(one["last"] - paused) for n, one in found.items()}, flush=True)
assert not found["room"]["last"] or found["room"]["last"] - paused < 300, "the pause is late"
assert ask(PROBE + "/api/now")["state"] == "paused"
listening = Listening(9)
ask(PROBE + "/api/control", {"action": "play"})
steady(listening.heard())

print("A button of the speaker", flush=True)
listening = Listening(11)
docker("room", "python3", "-c", "import socket; socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM).sendto(b'nitm', '/run/probe/remote.sock')")
wait("next track", lambda: ask(PROBE + "/api/now")["title"] == "Track 5")
found = listening.heard()
assert all(one["peaks"][0] > 4900 for one in found.values()), "the next track isn't heard"

print("Level and equalizer", flush=True)
ask(SENDER + "/api/sound", {"on": True})
time.sleep(6)  # both connect again, once
connections = logs("sender").count("Clock of")
ask(SENDER + "/api/speaker", {"id": speakers()["Room"]["id"], "level": -6})
time.sleep(3)
found = Listening(9).heard()
steady(found)
assert abs(found["room"]["peaks"][0] - 2506) < 40 and found["other"]["peaks"][0] > 4900, "wrong level"
ask(SENDER + "/api/sound", {"eq": [0, 9, 0, 0, 0]})  # the bursts are at 421 Hz
time.sleep(3)
found = Listening(9).heard()
steady(found)
ratio = found["room"]["peaks"][0] / found["other"]["peaks"][0]
assert abs(ratio - 0.501) < 0.02, f"the balance has changed: {ratio}"
assert logs("sender").count("Clock of") == connections, "a setting made a speaker connect again"
ask(SENDER + "/api/speaker", {"id": speakers()["Room"]["id"], "level": 0})
ask(SENDER + "/api/sound", {"on": False, "eq": [0, 0, 0, 0, 0]})

print("Plexamp takes over", flush=True)
docker("plexamp", "python3", "/fake_plexamp.py", detach=True)
wait("Plexamp connected", lambda: ask(PROBE + "/api/state")["plexamp"])
player = lambda path: docker("plexamp", "python3", "-c", f"import urllib.request as u; print(u.urlopen('http://127.0.0.1:32500{path}').read().decode())")
wait("player", lambda: "Timeline" in player("/"))
player("/test/play")
wait("Plexamp is heard", lambda: ask(PROBE + "/api/now").get("title") == "Plex song")
wait("Spotify is paused", lambda: "pause" in json.loads(spotify("/test/orders"))[-2:])
time.sleep(3)
found = Listening(13).heard()
steady(found)
# up to 12% over: the resampler's filter rings on such a sharp start
assert all(8700 < one["peaks"][0] < 10100 for one in found.values()), "not Plexamp's sound"

print("Spotify takes it back", flush=True)
ask(PROBE + "/api/state")
spotify("/player/resume", post=True)
wait("Spotify is heard", lambda: ask(PROBE + "/api/now")["source"] == "spotify")
wait("Plexamp is paused", lambda: "pause" in player("/test/orders"))

print("The real Plexamp", flush=True)
wait("Plexamp starts", lambda: "Starting Plexamp" in logs("real"), 60)
print("\n".join(logs("real").splitlines()[:25]))
libraries = docker("real", "sh", "-c", "cd /data/app-*/plexamp && find . -name '*.node' -o -name '*.so*' | while read f; do echo \"$f\"; ldd \"$f\"; done")
print(libraries, flush=True)
assert "not found" not in libraries, "Plexamp misses a library"
print(docker("real", "sh", "-c", """cd /data/app-*/plexamp; ls -a . js; cat package.json | head -30
  grep -oE 'PLEXAMP_[A-Z_]+' -rh js | sort | uniq -c; grep -oE '.{80}(audioDevice|outputDevice).{80}' js/index.js | head -12
  cat /proc/net/tcp /proc/net/tcp6 | awk '$4 == "0A" {print $2}'; ls -aR /data/.local /data/.config 2>/dev/null | head -40"""))
