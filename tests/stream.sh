#!/bin/sh
# End-to-end test, for the CI only: OwnTone streams a tone over AirPlay 2 to the image given as $1.
# Then the relay: OwnTone plays bursts on the relay and on a speaker ("Direct") at the same time, the
# relay plays them on another speaker ("Room"), and both must have the same play times.
# Last, the calibration: each speaker behind the relay plays its own sounds, measured as with a microphone.
# Both run on a private Docker network, so nothing reaches the local network.
set -eu
image=$1
work=$(mktemp -d)
mkdir "$work/media"
chmod -R 777 "$work"
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- probe ---"; docker logs -t probe 2>&1 | tail -n 80
    echo "--- sender ---"; docker logs -t sender 2>&1 | tail -n 120
    echo "--- room ---"; docker logs -t room 2>&1 | tail -n 30
    echo "--- owntone ---"; docker logs -t owntone 2>&1 | tail -n 60
  fi
  docker rm -f probe sender room direct refusing owntone >/dev/null 2>&1 || true
  docker network rm airplay-test >/dev/null 2>&1 || true
}
trap cleanup EXIT

python3 - "$work/media" <<'PY'
import math, random, struct, sys, wave
with wave.open(sys.argv[1] + "/tone.wav", "wb") as f:
    f.setparams((2, 2, 44100, 0, "NONE", ""))
    f.writeframes(b"".join(struct.pack("<hh", *[int(3000 * math.sin(i * 0.06))] * 2) for i in range(44100 * 60)))
with wave.open(sys.argv[1] + "/bursts.wav", "wb") as f:  # 0.2 s every 3 s, the right half as loud
    f.setparams((2, 2, 44100, 0, "NONE", ""))
    f.writeframes(b"".join(struct.pack("<hh", *[int(a * math.cos(i * 0.06)) if 66150 <= i % 132300 < 74970 else 0 for a in (12000, 6000)])
                           for i in range(44100 * 360)))
with wave.open(sys.argv[1] + "/noise.wav", "wb") as f:  # never twice the same
    f.setparams((2, 2, 44100, 0, "NONE", ""))
    noise = random.Random(1)
    f.writeframes(b"".join(struct.pack("<hh", *[noise.randrange(-2000, 2000)] * 2) for i in range(44100 * 40)))
PY

docker network create airplay-test >/dev/null
docker run -d --name probe --network airplay-test --cap-add SYS_NICE -p 8091:8091 -e SENDER=sender "$image" >/dev/null
docker run -d --name sender --network airplay-test --cap-add SYS_NICE -p 8092:8091 -e ROLE=sender "$image" >/dev/null
docker run -d --name room --network airplay-test --cap-add SYS_NICE -e NAME=Room "$image" >/dev/null
docker run -d --name direct --network airplay-test --cap-add SYS_NICE -e NAME=Direct "$image" >/dev/null
# like the HomePod that answered 500 to a pause: the relay must reconnect it, and go on with the others.
# It doesn't take buffered audio either: the relay must go back to realtime by itself
docker run -d --name refusing --network airplay-test --cap-add SYS_NICE -e NAME=Refusing -e PROBE_REFUSE_FLUSH=1 -e PROBE_REFUSE_ANCHOR=1 "$image" >/dev/null
docker cp tests/onsets.py room:/onsets.py; docker cp tests/onsets.py direct:/onsets.py; docker cp tests/onsets.py refusing:/onsets.py
docker cp tests/record.py room:/record.py; docker cp tests/record.py refusing:/record.py
# the source: the image's own OwnTone, which tells its playback state as an iPhone does, unlike the 29.4 release
docker run -d --name owntone --network airplay-test --cap-add SYS_NICE -p 3689:3689 -v "$work/media:/run/relay" -e ROLE=sender -e NAME=Source \
  --entrypoint sh "$image" -c 'sed -i -e "s/^BUFFER_MS = .*/BUFFER_MS = 2250/" -e "s/{{ .localhost. }}/{{ \"any\" }}/" /app/sender.py && exec tini -- python3 /app/app.py' >/dev/null

WORK="$work" python3 - <<'PY'
import json, os, subprocess, time, urllib.request
WORK = os.environ["WORK"]

def ask(url, method="GET", body=None):
    request = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        data = response.read()
    return json.loads(data) if data else None

def wait(what, check, seconds=60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        try:
            result = check()
            if result:
                print("ok:", what, flush=True)
                return result
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    raise SystemExit(f"timeout: {what}")

PROBE, OWNTONE = "http://localhost:8091", "http://localhost:3689"
wait("web page", lambda: ask(PROBE + "/api/state"))
ask(PROBE + "/api/settings", "POST", {"announced": 500, "label": "OwnTone"})

INFO = r"""
import socket, plistlib
s = socket.create_connection(("127.0.0.1", 7000), 5)
s.sendall(b"GET /info RTSP/1.0\r\nCSeq: 1\r\n\r\n")
data = b""
while b"\r\n\r\n" not in data: data += s.recv(4096)
head, body = data.split(b"\r\n\r\n", 1)
size = int([l for l in head.split(b"\r\n") if l.lower().startswith(b"content-length")][0].split(b":")[1])
while len(body) < size: body += s.recv(4096)
print(plistlib.loads(body)["audioLatencies"][0]["outputLatencyMicros"])
"""
wait("announced latency in /info", lambda: subprocess.run(
    ["docker", "exec", "probe", "python3", "-c", INFO], capture_output=True, text=True).stdout.strip() == "500000")

def output(name="Maison"):
    found = [o for o in ask(OWNTONE + "/api/outputs")["outputs"] if o["name"] == name]
    return found and found[0]
speaker = wait("speaker discovered", output)
print(speaker)
tracks = wait("library", lambda: ask(OWNTONE + "/api/search?type=tracks&query=tone")["tracks"]["items"])
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": True})
ask(f"{OWNTONE}/api/queue/items/add?uris={tracks[0]['uri']}&playback=start", "POST")
session = wait("measurement", lambda: [s for s in ask(PROBE + "/api/state")["sessions"] if s["packets"] > 500])[0]
print(json.dumps(session, indent=1))
assert session["announced"] == 500 and session["label"] == "OwnTone"
assert 0 < session["median"] < 5000, session["median"]
assert "shk" not in json.dumps(session["stream"])
with urllib.request.urlopen(PROBE + "/report.txt", timeout=5) as response:
    report = response.read().decode()
wire = report.split("--- control connections")[1].splitlines()
print("\n".join([l for l in report.splitlines() if '"request"' in l or '"answer"' in l][:12] + wire[:12]))
assert any(" -> " in l for l in wire) and any(" <- " in l for l in wire)
assert '"ev": "request"' in report and '"ev": "answer"' in report and '"ev": "sender"' in report

# The relay
SENDER = "http://localhost:8092"

def speakers():
    return {s["name"]: s for s in ask(SENDER + "/api/state")["speakers"] or []}

ask(OWNTONE + "/api/player/stop", "PUT")
time.sleep(3)  # the relay plays what it already has, before the silence
wait("relay speakers", lambda: {"Room", "Direct", "Refusing"} <= set(speakers()))
assert "Maison" not in speakers()
for name in ("Room", "Refusing"):
    ask(SENDER + "/api/speaker", "POST", {"id": speakers()[name]["id"], "selected": True})
    ask(SENDER + "/api/speaker", "POST", {"id": speakers()[name]["id"], "buffered": True})
    wait(name + " selected", lambda: speakers()[name]["selected"])
ask(f"{OWNTONE}/api/outputs/{wait('Direct', lambda: output('Direct'))['id']}", "PUT", {"selected": True})
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"volume": 40})
bursts = wait("bursts", lambda: ask(OWNTONE + "/api/search?type=tracks&query=bursts")["tracks"]["items"])

def sender_log():
    done = subprocess.run(["docker", "logs", "sender"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    return done.stdout

# A HomePod or a WiiM measures the sender's clock, nqptp doesn't: do it for one of the two speakers
MEASURE = r"""
import socket, time
s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
for i in range(80):
    s.sendto(bytes([0x11, 2, 0, 44]) + bytes(26) + i.to_bytes(2, "big") + bytes(12), ("sender", 319))
    time.sleep(0.25)
"""
subprocess.run(["docker", "exec", "-d", "room", "python3", "-c", MEASURE], check=True)
ask(OWNTONE + "/api/player/play", "PUT")
wait("back to realtime", lambda: speakers()["Refusing"]["refused"])
assert not speakers()["Room"]["refused"] and "'Room' plays buffered audio" in sender_log()

print("\n".join(l for l in sender_log().splitlines() if "Clock of" in l), flush=True)
assert "Clock of 'Room' ready" in sender_log() and "Clock of 'Refusing' unknown" in sender_log()

# The pause: how long the sound goes on
time.sleep(5)
runs = {name: subprocess.Popen(["docker", "exec", name, "python3", "/onsets.py", "6"], stdout=subprocess.PIPE, text=True)
        for name in ("room", "refusing")}
time.sleep(2)
paused = time.monotonic() * 1000
print("  pause at", time.strftime("%H:%M:%S", time.gmtime()), time.time() % 1, flush=True)
ask(OWNTONE + "/api/player/pause", "PUT")
heard = {name: json.loads(run.communicate()[0]) for name, run in runs.items()}
for name, one in heard.items():
    print(f"  {name}: blocks read {one['leads']} ms ahead, emptied at {[round(f - paused) for f in one['flushes']]} ms")
after = {name: one["last"] - paused for name, one in heard.items()}
print("sound after the pause, in ms:", {name: round(ms) for name, ms in after.items()}, flush=True)
print("\n".join(l for l in subprocess.run("docker logs -t probe 2>&1; docker logs -t sender 2>&1; docker logs -t room 2>&1", shell=True,
      stdout=subprocess.PIPE, text=True).stdout.splitlines() if any(w in l for w in ('"FLUSH', "SETRATE", '"state": 2', '"pause"', '"play"', "sound cut", '"flush"'))), flush=True)
assert -500 < after["room"] < 200 and after["refusing"] < 1300, "the pause is late"
reserve = int(sender_log().split("'Room' plays buffered audio, reserve ")[-1].split()[0])
assert reserve > 750, f"only {reserve} ms in advance after the pause"
def starts():
    return [l for l in sender_log().splitlines() if "'Room' plays buffered audio" in l]
count = len(starts())
assert "clock measured" in starts()[-1] and count == 1, starts()  # a paused speaker is left alone until there is sound
ask(OWNTONE + "/api/player/play", "PUT")
wait("Room starts again with the sound", lambda: len(starts()) > count, 10)
print("\n".join(starts()), flush=True)
time.sleep(3)
assert len(starts()) == count + 1, starts()
ask(OWNTONE + "/api/player/stop", "PUT")
wait("speakers released", lambda: not ask(SENDER + "/api/state")["playing"], 30)
time.sleep(3)  # at the end of a stream OwnTone empties the speakers, then keeps them 10 s more

def compare(what, seconds, offsets=(0, 0)):
    names = ("direct", "room", "refusing")
    runs = [subprocess.Popen(["docker", "exec", name, "python3", "/onsets.py", str(seconds), what],
                             stdout=subprocess.PIPE, text=True) for name in names]
    direct, *relayed = [json.loads(run.communicate()[0]) for run in runs]
    assert direct["onsets"], "the source is silent"
    print("  direct bursts in s:", [round((o - direct["onsets"][0]) / 1000, 3) for o in direct["onsets"]])
    print(f"{what}: blocks direct={direct['blocks']}, clocks apart by {direct['ppm']} ppm", flush=True)
    # "Direct" may connect after the first burst: that one, 3 s before its first, can't be compared. Nor the one after
    # its last, which a speaker that plays earlier may already have at the end of the recording
    results = [[round(r - o - min(direct["onsets"], key=lambda d: abs(d - r)), 2) for r in one["onsets"]
                if direct["onsets"][0] - 1500 < r - o < direct["onsets"][-1] + 1500] for one, o in zip(relayed, offsets)]
    for name, one, errors in zip(names[1:], relayed, results):
        print(f"  {name}: blocks={one['blocks']}, relay error in ms: {errors}", flush=True)
    for name, errors in zip(names[1:], results):
        assert len(errors) >= 3, f"{name} is silent"
        assert max(map(abs, errors)) < 5, f"{name} is out of sync"
    print("  peaks:", [one["peaks"] for one in (direct, *relayed)], flush=True)
    return [[round(p / 6000, 1) for p in one["peaks"]] for one in (direct, *relayed)]

ask(OWNTONE + "/api/queue/clear", "PUT")
ask(f"{OWNTONE}/api/queue/items/add?uris={bursts[0]['uri']}&playback=start", "POST")
assert compare("start", 14) == [[2, 1]] * 3, "the channels are mixed up"
now = ask(PROBE + "/api/now")
print(now, flush=True)
assert now["source"] == "airplay" and "bursts" in now["title"] and now["state"] in ("playing", "paused"), "the title is lost"
ask(PROBE + "/api/control", "POST", {"action": "next"})
wait("the source gets the button", lambda: "a speaker asks: next" in subprocess.run(["docker", "logs", "owntone"], stdout=subprocess.PIPE, text=True).stdout, 5)
REFUSED = "Response to FLUSH from 'Refusing' was negative"
refused = sender_log().count(REFUSED)
volume = speakers()["Room"]["volume"]
assert abs(volume - 40) <= 2, volume
ask(OWNTONE + "/api/player/pause", "PUT")
time.sleep(4)
ask(OWNTONE + "/api/player/play", "PUT")
compare("after a pause", 14)
with urllib.request.urlopen(PROBE + "/report.txt", timeout=5) as response:
    states = [l for l in response.read().decode().splitlines() if '"ev": "command"' in l]
print("\n".join(states), flush=True)
assert any('"state": 2' in l for l in states) and any('"state": 1' in l for l in states), "the pause was not told"
ask(OWNTONE + "/api/player/seek?position_ms=60000", "PUT")
compare("after a jump", 14)
assert sender_log().count(REFUSED) == refused and "restarting" not in sender_log(), "a pause must not reach the speakers"
subprocess.run(["docker", "exec", "sender", "python3", "-c",  # the safety net: a player that stays paused
                "import urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:3689/api/player/pause', method='PUT'))"], check=True)
wait("playback restarted", lambda: "restarting playback" in sender_log())
assert sender_log().count(REFUSED) > refused, "the refusal was not tested"
time.sleep(5)
compare("after a stuck player", 14)

def in_sender(code):
    subprocess.run(["docker", "exec", "-d", "sender", "python3", "-c", code], check=True)

FAILED = "Autostarting pipe '/run/relay/router.timed'"
print("OwnTone can't start to play for a moment, as while it scans its library", flush=True)
in_sender("import sqlite3, time; c = sqlite3.connect('/data/owntone/songs3.db', timeout=5); c.execute('BEGIN EXCLUSIVE'); time.sleep(5); c.execute('ROLLBACK')")
time.sleep(1)
in_sender("import urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:3689/api/player/stop', method='PUT'))")
wait("its start failed", lambda: any(FAILED in l and "failed" in l for l in sender_log().splitlines()), 8)
time.sleep(10)
compare("after a failed start", 14)
assert "starting it again" not in sender_log()
print("OwnTone is frozen", flush=True)
in_sender("import os, signal, subprocess; os.kill(int(subprocess.check_output(['pidof', 'owntone'])), signal.SIGSTOP)")
wait("it is started again", lambda: "OwnTone still reads nothing" in sender_log(), 25)
wait("the speakers are back", lambda: (s := speakers()) and all(s[n]["selected"] for n in ("Room", "Refusing")), 30)
time.sleep(15)
compare("after OwnTone was started again", 14)
offsets = {"Room": 150, "Refusing": -80}  # while they play, one buffered and one realtime
for name, ms in offsets.items():
    ask(SENDER + "/api/speaker", "POST", {"id": speakers()[name]["id"], "offset_ms": ms,
                                          "channel": "right" if name == "Room" else "left"})
time.sleep(5)
peaks = compare("with offsets of 150 and -80 ms, right and left only", 14, (150, -80))
assert peaks == [[2, 1], [1, 1], [2, 2]], "wrong channels"
sessions = sender_log().count("SETUP")
for name, ms in (("Room", 160.4), ("Refusing", -95)):  # small changes: heard at once, nothing reconnects
    ask(SENDER + "/api/speaker", "POST", {"id": speakers()[name]["id"], "offset_ms": ms})
time.sleep(3)
compare("with other offsets while it plays", 14, (160.4, -95))
assert all(s["selected"] for s in speakers().values() if s["name"] != "Direct")
assert ask(SENDER + "/api/state")["speakers"] and sender_log().count("SETUP") == sessions, "a speaker reconnected"
for name in offsets:
    ask(SENDER + "/api/speaker", "POST", {"id": speakers()[name]["id"], "offset_ms": 0, "channel": "both"})
time.sleep(5)
if int(os.environ.get("SOAK") or 0):  # does the error settle or grow?
    ask(OWNTONE + "/api/player/repeat?state=single", "PUT")
    compare("soak", int(os.environ["SOAK"]))

def resumes():
    with urllib.request.urlopen(PROBE + "/report.txt", timeout=5) as response:
        return [l for l in response.read().decode().split("--- what the source sends after a pause ---")[1].split("---")[0].splitlines() if l]

noise = wait("the noise", lambda: ask(OWNTONE + "/api/search?type=tracks&query=noise")["tracks"]["items"])
ask(OWNTONE + "/api/queue/clear", "PUT")
ask(f"{OWNTONE}/api/queue/items/add?uris={noise[0]['uri']}&playback=start", "POST")
time.sleep(8)
before = len(resumes())
ask(OWNTONE + "/api/player/pause", "PUT")
time.sleep(4)
ask(OWNTONE + "/api/player/play", "PUT")
wait("what the source sends after a pause", lambda: len(resumes()) > before, 10)
print("\n".join(resumes()), flush=True)
assert "again its last" in resumes()[-1], "OwnTone sends again what a paused speaker has not played: not recognised"

# The same with a buffered stream, as YouTube on an iPhone sends it
ask(OWNTONE + "/api/player/stop", "PUT")
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": False})
subprocess.run(["docker", "exec", "owntone", "sh", "-c", f"mkdir -p /run/buffered && touch /run/buffered/{speaker['id']}"], check=True)
time.sleep(2)
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": True})
ask(OWNTONE + "/api/queue/clear", "PUT")
ask(f"{OWNTONE}/api/queue/items/add?uris={bursts[0]['uri']}&playback=start", "POST")
wait("a buffered source", lambda: ask(PROBE + "/api/state")["sessions"][-1]["type"] == "buffered", 20)
time.sleep(8)
compare("buffered source", 14)
print(ask(PROBE + "/api/state")["sessions"][-1], flush=True)

# It leaves during a pause that was to keep the sound: the next one must be heard
ask(PROBE + "/api/inputs", "POST", {"keep": True})
ask(OWNTONE + "/api/player/pause", "PUT")
time.sleep(2)
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": False})
time.sleep(3)
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": True})
ask(OWNTONE + "/api/player/play", "PUT")
time.sleep(10)
compare("another stream after such a pause", 10)
print("\n".join(l for l in sender_log().splitlines()[-40:] if " sender: " in l), flush=True)
ask(PROBE + "/api/inputs", "POST", {"keep": False})
ask(OWNTONE + "/api/player/stop", "PUT")
wait("speakers released", lambda: not ask(SENDER + "/api/state")["playing"], 30)
with urllib.request.urlopen(SENDER + "/report.txt", timeout=5) as response:
    print("\n".join(response.read().decode().splitlines()[:6]))

time.sleep(13)  # OwnTone now lets the speakers go: they close their connections, and must stay chosen
print("  after the end:", {s["name"]: s["selected"] for s in speakers().values()}, flush=True)
assert all(speakers()[name]["selected"] for name in ("Room", "Refusing")), "a speaker is unticked after the end"

# The calibration, without a source: each speaker gets its own sweeps, one is buffered and one is realtime
OFFSETS = {"Room": 30, "Refusing": -20}

def calibrate(channel):
    for name, ms in OFFSETS.items():
        ask(SENDER + "/api/speaker", "POST", {"id": speakers()[name]["id"], "offset_ms": ms, "channel": channel if name == "Room" else "both"})
    state = ask(SENDER + "/api/calibration", "POST", {"volume": 30})
    calibration, names = state["calibration"], {s["id"]: s["name"] for s in state["speakers"]}
    names = [names[i] for i in calibration["speakers"]]
    assert sorted(names) == ["Refusing", "Room"], names
    runs = [subprocess.Popen(["docker", "exec", name.lower(), "python3", "/record.py", str(calibration["at_ns"] - 1_000_000_000),
                              str(calibration["seconds"] + 2)], stdout=subprocess.PIPE) for name in names]
    for name, run in zip(names, runs):
        with open(f"{WORK}/{name}.raw", "wb") as f:
            f.write(run.communicate()[0])

    def listen(**gains):
        done = subprocess.run(["node", "tests/listen.mjs", json.dumps(calibration["plan"]), *[f"{WORK}/{n}.raw:{g}" for n, g in gains.items()]],
                              stdout=subprocess.PIPE, text=True, check=True)
        print("calibration", gains, done.stdout, flush=True)
        return json.loads(done.stdout)

    heard = listen(**{names[0]: 1, names[1]: 0.25})
    for name, arrivals in zip(names, heard["arrivals"]):  # when they had to be heard, the recording began 1 s before
        assert arrivals and all(a and abs(a * 1000 - 1000 - OFFSETS[name]) < 5 for a in arrivals), f"{name} plays at the wrong time"
    one = heard["compared"][1]
    assert abs(one["delay"] - (OFFSETS[names[1]] - OFFSETS[names[0]])) < 1, "wrong delay"
    assert abs(one["level"] + 12) < 0.5, "wrong level"
    for i, name in enumerate(names):  # each one plays its own sweeps, and only them
        assert [a is not None for a in listen(**{name: 1})["arrivals"]] == [i == 0, i == 1], f"{name} plays another speaker's sound"
    wait("end of the calibration", lambda: not ask(SENDER + "/api/state")["calibration"], 10)

calibrate("both")
calibrate("right")  # OwnTone then has two streams

# The speakers stay chosen after a restart, even if OwnTone has forgotten them. All through the router's page.
# Once it has stopped: it writes them when it ends
subprocess.run("docker stop sender && docker run --rm --volumes-from sender --entrypoint rm $(docker inspect -f '{{.Config.Image}}' sender) /data/owntone/songs3.db"
               " && docker start sender", shell=True, check=True)
def through():
    try:
        return {s["name"]: s for s in ask(PROBE + "/sender/api/state")["speakers"] or []}
    except OSError:
        return {}
wait("speakers chosen again", lambda: all(through().get(n, {}).get("selected") for n in ("Room", "Refusing")), 90)
print("\n".join(l for l in sender_log().splitlines() if "left out" in l), flush=True)
assert "is chosen but was left out" in sender_log() and not through().get("Direct", {}).get("chosen")

# Another name and icon
INFO = INFO.replace('["audioLatencies"][0]["outputLatencyMicros"]', '["model"]')
ask(PROBE + "/api/settings", "POST", {"name": "Chez nous", "model": "homepod"})
wait("new icon", lambda: subprocess.run(["docker", "exec", "probe", "python3", "-c", INFO], capture_output=True, text=True).stdout.strip() == "AudioAccessory6,1", 30)
wait("new name", lambda: output("Chez nous"), 60)
time.sleep(5)
assert "Chez nous" not in through() and "Maison" not in through(), through().keys()
PY
