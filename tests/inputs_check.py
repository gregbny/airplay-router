"""The checks of inputs.sh."""
import json
import subprocess
import time
import urllib.parse
import urllib.request

PROBE, SENDER, SPOTIFY = "http://localhost:8091", "http://localhost:8092", "http://localhost:8093"


def ask(url, body=None):
    request = urllib.request.Request(url, None if body is None else json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read())


def docker(name, *command):
    done = subprocess.run(["docker", "exec", name, *command], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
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


def spotify(path):
    """What the phone does, and the orders received."""
    return docker("spotify", "python3", "-c", f"import urllib.request as u; print(u.urlopen('http://127.0.0.1:9091{path}', timeout=4).read().decode())")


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


def between(found):
    """Waits for the silence after a burst: the rest of one that a pause cuts would be taken for another one."""
    last = max(one["onsets"][-1] for one in found.values())
    time.sleep((400 - (time.monotonic() * 1000 - last)) % 3000 / 1000)


def steady(found, apart=3000):
    for name, one in found.items():
        gaps = [b - a for a, b in zip(one["onsets"], one["onsets"][1:])]
        assert gaps and all(abs(g - apart) < 1 for g in gaps), f"{name}: the pace isn't constant {gaps}"
    a, b = (one["onsets"] for one in found.values())
    errors = [min(abs(x - y) for y in b) for x in a if b[0] - 100 < x < b[-1] + 100]
    print("  speakers apart by, in ms:", [round(e, 2) for e in errors], flush=True)
    assert errors and max(errors) < 5, "the speakers are not in sync"
    return found


# The real Soloist: installed, then given a key, it waits for a phone
wait("receiver", lambda: ask(PROBE + "/api/state")["relay"])
assert ask(PROBE + "/api/now") == {"state": "idle"}
wait("Soloist is installed", lambda: ask(SPOTIFY + "/api/state") == {"step": "key", "name": "Test", "installed": True}, 60)
assert ask(PROBE + "/api/state")["spotify"]["step"] == "key"
ask(SPOTIFY + "/api/key", {"key": "made-up-for-the-tests"})
wait("Soloist waits for a phone", lambda: "5353" in docker("spotify", "python3", "-c", "print([int(l.split()[1].split(':')[1], 16) for l in open('/proc/net/udp').readlines()[1:]])"))
wait("the next step is told", lambda: ask(PROBE + "/api/state")["spotify"]["step"] == "login")
time.sleep(3)
print(logs("spotify"), flush=True)
assert logs("spotify").count("Soloist stopped") == 0 and "made-up-for-the-tests" not in logs("spotify")
docker("spotify", "sh", "-c", "rm /data/app/soloist; install -m 755 /fake_soloist.py /data/app/soloist; kill $(pidof soloist)")
wait("the stand-in", lambda: ask(PROBE + "/api/state")["spotify"]["step"] == "ready")

wait("speakers", lambda: {"Room", "Other"} <= set(speakers()))
for name in ("Room", "Other"):
    ask(SENDER + "/api/speaker", {"id": speakers()[name]["id"], "selected": True})
ask(SENDER + "/api/speaker", {"id": speakers()["Room"]["id"], "buffered": True})
time.sleep(4)

print("Spotify starts", flush=True)
listening = Listening(65)  # long enough to see a reserve run out
spotify("/play")
found = listening.heard()
steady(found)
assert len(found["room"]["onsets"]) > 17
assert all(3900 < one["peaks"][0] <= 4000 for one in found.values()), "the sound was changed on the way"
now = ask(PROBE + "/api/now")
print(now, flush=True)
assert (now["source"], now["state"], now["title"], now["artist"]) == ("spotify", "playing", "Track 4", "Fake")
with urllib.request.urlopen(PROBE + now["artwork"], timeout=5) as response:
    assert response.read(4)[:3] in (b"\x89PN", b"\xff\xd8\xff")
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

print("Caldera takes over", flush=True)
wait("Caldera is installed and signed in", lambda: "Waiting for Companion commands" in logs("caldera"), 60)
print("\n".join(logs("caldera").splitlines()[:60]), flush=True)
wait("Caldera connected", lambda: ask(PROBE + "/api/state")["caldera"])


def player(path, **values):
    """What the phone sends."""
    query = urllib.parse.urlencode({"commandID": 1, "type": "music", **values})
    return docker("caldera", "python3", "-c", "import urllib.request as u; print(u.urlopen(u.Request("
                  f"'http://127.0.0.1:32500/player/{path}?{query}', headers={{'X-Plex-Client-Identifier': 'phone'}}), timeout=5).read().decode())")


player("playback/playMedia", key="/library/metadata/1", containerKey="/playQueues/1?own=1", offset=0, token="not-a-token",
       machineIdentifier="0123456789abcdef0123456789abcdef01234567", protocol="http", address="127.0.0.1", port=32400)
now = wait("Caldera is heard", lambda: (n := ask(PROBE + "/api/now")).get("title") == "Song 1" and n)
assert (now["source"], now["state"], now["artist"], now["album"]) == ("caldera", "playing", "Someone", "Album"), now
wait("Spotify is paused", lambda: "pause" in json.loads(spotify("/orders"))[-2:])
with urllib.request.urlopen(PROBE + now["artwork"], timeout=5) as response:
    assert response.read(4)[:3] in (b"\x89PN", b"\xff\xd8\xff")
time.sleep(3)
found = Listening(13).heard()
steady(found)
assert found["room"]["peaks"][0] > 3000 and abs(found["room"]["peaks"][0] - found["other"]["peaks"][0]) < 10, "not Caldera's level"

print("One volume: Caldera's slider and the speakers'", flush=True)
MESH = """
import json, sys, urllib.request as u
stream = u.urlopen('http://127.0.0.1:32500/:/eventsource/notifications/mesh', timeout=5)
own = json.loads(next(l for l in stream if l.startswith(b'data:'))[5:])[0]
routes = json.loads(next(l for l in stream if l.startswith(b'data:'))[5:])
assert own['companionPort'] == 32500, own
print(json.dumps([own['uuid'], own['volume'], [r['volume'] for r in routes if r['playerUuid'] == own['uuid']]]))
"""


def shown():
    """What the phone shows, and Caldera's name for itself."""
    uuid, volume, routes = json.loads(docker("caldera", "python3", "-c", MESH))
    timeline = int(player("timeline/poll", wait=0).split(' volume="')[1].split('"')[0])
    assert [volume] == routes == [timeline], (volume, routes, timeline)
    return volume, uuid


level, uuid = shown()
print("  the phone shows", level, "and the speakers are at", speakers()["Room"]["volume"], flush=True)
assert abs(level - speakers()["Room"]["volume"]) <= 1 and level < 60
for order, values in (("setSinkVolume", {"sink": uuid, "volume": 38}), ("setParameters", {"volume": 12})):
    listening = Listening(7)
    player("playback/" + order, **values)
    moved = time.monotonic()
    wait("the speakers follow", lambda: all(abs(speakers()[name]["volume"] - values["volume"]) <= 1 for name in ("Room", "Other")), 5)
    print(f"  after {(time.monotonic() - moved) * 1000:.0f} ms", flush=True)
    assert shown()[0] == values["volume"]
    heard = listening.heard()
    assert all(abs(heard[name]["peaks"][0] - found[name]["peaks"][0]) < 30 for name in heard), "Caldera made its sound quieter by itself"
discovered = docker("caldera", "python3", "-c", "import socket as s; c = s.socket(s.AF_INET, s.SOCK_DGRAM); c.settimeout(4); "
                    "c.sendto(b'M-SEARCH * HTTP/1.1\\r\\n\\r\\n', ('127.0.0.1', 32412)); print(c.recv(2000).decode())")
print(discovered, flush=True)
told = [line for line in logs("caldera").splitlines() if "plex.tv was told" in line]
print(told, flush=True)
assert "Port: 32500" in discovered and ":32500'" in told[-1] and "32510" not in "".join(told) + discovered, "the phone wouldn't find it"

print("Its pause, longer than it keeps its output open", flush=True)
listening = Listening(9)
between(heard)
paused = time.monotonic() * 1000
ask(PROBE + "/api/control", {"action": "pause"})
found = listening.heard()
assert not found["room"]["last"] or found["room"]["last"] - paused < 1500, "the pause is late"
assert ask(PROBE + "/api/now")["state"] == "paused"


# Caldera forgets the 250 ms it had ready: the router makes it go back, and leaves out what comes twice
listening = Listening(14)
ask(PROBE + "/api/control", {"action": "play"})
heard = steady(listening.heard())

print("A pause from the phone, known later", flush=True)
between(heard)
player("playback/pause")
wait("the pause is known", lambda: ask(PROBE + "/api/now")["state"] == "paused")
time.sleep(2)
silence, slowest = Listening(12), 0
for _ in range(10):  # held up by the router, it would answer nobody after a few seconds, and the sound came back by itself
    asked = time.monotonic()
    assert 'state="paused"' in player("timeline/poll", wait=0)
    slowest = max(slowest, time.monotonic() - asked)
    time.sleep(1)
assert not any(one["last"] for one in silence.heard().values()), "a sound during the pause"
print(f"  Caldera answers in {slowest * 1000:.0f} ms at most during its pause", flush=True)
assert slowest < 1.5 and "what it plays is unknown: TimeoutError" not in logs("probe")
listening = Listening(14)
player("playback/play")
steady(listening.heard())

print("The next track, at another rate", flush=True)
ask(PROBE + "/api/control", {"action": "next"})
wait("next track", lambda: ask(PROBE + "/api/now")["title"] == "Song 2")
time.sleep(3)
between(steady(Listening(12).heard()))
ask(PROBE + "/api/control", {"action": "pause"})
time.sleep(3)
listening = Listening(12)
ask(PROBE + "/api/control", {"action": "play"})
steady(listening.heard())
assert "doesn't come again" not in logs("probe"), "a pause wasn't joined"
print(docker("caldera", "sh", "-c", "ps -eo rss,pcpu,args | grep '[a]pp-\\|[p]lex_music'"), flush=True)

print("Spotify takes it back", flush=True)
spotify("/resume")
wait("Spotify is heard", lambda: ask(PROBE + "/api/now")["source"] == "spotify")
wait("Caldera is paused", lambda: 'state="paused"' in player("timeline/poll", wait=0))

print("The account is refused: a new code", flush=True)
docker("caldera", "sh", "-c", "touch /tmp/expired; pkill -f [b]in/caldera-music")
wait("signed in again", lambda: logs("caldera").count("router: signed in") == 2, 50)
wait("Caldera is back", lambda: "Timeline" in player("timeline/poll", wait=0))
assert "not-a-token" not in logs("caldera"), "the token is in the log"
