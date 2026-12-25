#!/bin/sh
# Two real Calderas on one network, the router's and one like a Mac's: each must see the speakers' volume, whichever way it
# was changed. tests/calderas.sh IMAGE CALDERA_IMAGE
set -u
OTHER=1.2.0-beta.34  # a Mac's version on 25 December 2026
# First what port.c does to each message, whichever call sends it
docker run --rm -e LD_PRELOAD=/app/port.so --entrypoint python3 "$2" -c '
import os, socket
os.makedirs("/run/caldera", exist_ok=True)
a, b = socket.socketpair()
calls = {"send": a.send, "write": lambda m: os.write(a.fileno(), m), "sendmsg": lambda m: a.sendmsg([b"head", m, b"tail"]),
         "writev": lambda m: os.writev(a.fileno(), [b"head", m, b"tail"])}
def heard(call, method, volume=100):
    text = b"""{"data":{"volume":%d},"method":"%s"}""" % (volume, method.encode())
    calls[call](text)
    return b.recv(1000).replace(b"head", b"").replace(b"tail", b"") , text
for level, wanted in ((" 11", b" 11"), ("  0", b"  0"), ("100", b"100"), ("", b"100")):
    open("/run/caldera/level", "w").write(level)
    for call in calls:
        for method in ("SetState", "SetNodeState"):
            got, text = heard(call, method)
            assert got == text.replace(b"100", wanted), (level, call, method, got)
        for method, volume in (("MeshUpdate", 100), ("SetState", 64)):
            got, text = heard(call, method, volume)
            assert got == text, got
    text = lambda volume: b"""\x81\x7e{"data":{"volume":%s},"method":"SetNodeState"}..{"data":[],"method":"MeshUpdate"}""" % volume
    other = b"""..{"data":{"volume":100},"method":"SetVolume"}"""  # what another one is asked, not what this one tells
    for call in calls:  # several messages at once
        calls[call](text(b"100") + other + text(b"100"))
        got = b.recv(1000).replace(b"head", b"").replace(b"tail", b"")
        assert got == text(wanted) + other + text(wanted), (level, call, got)
    def masked(text, mask=b"\x17\xa3\x00\x5c"):
        head = bytes([0x81, 0x80 | len(text)]) if len(text) < 126 else b"\x81\xfe" + len(text).to_bytes(2, "big")
        return head + mask + bytes(c ^ mask[i % 4] for i, c in enumerate(text))
    for size in (0, 200, 3000):  # and masked, in one piece or not, one message or two
        one = lambda volume: masked(b"""{"data":{"pad":"%s","volume":%s},"method":"SetNodeState"}""" % (b"x" * size, volume))
        for number in (1, 2):
            sent, right = one(b"100") * number, one(wanted) * number
            a.send(sent)
            assert (got := b.recv(20000)) == right, (level, size, number, got[:80])
            for call in (a.sendmsg, lambda parts: os.writev(a.fileno(), parts)):
                call([sent[:2], sent[2:9], sent[9:]])
                assert (got := b.recv(20000)) == right, (level, size, number, got[:80])
print("messages: the right volume in each")
' || exit 1
docker network create calderas >/dev/null
trap 'docker rm -f c-router c-sender c-maison c-other >/dev/null 2>&1; docker network rm calderas >/dev/null 2>&1' EXIT
docker run -d --name c-router --network calderas --cap-add SYS_NICE -e SENDER=c-sender -e DATA_DIR=/data "$1" >/dev/null
docker run -d --name c-sender --network calderas --cap-add SYS_NICE -e ROLE=sender "$1" >/dev/null
printf 'FROM %s\nRUN apt-get update -q && apt-get install -qy --no-install-recommends flac openssl procps\n' "$2" | docker build -q -t calderas:test - >/dev/null
for name in maison other; do
  [ $name = maison ] && router=c-router || router=127.0.0.1  # the other one has no router: nothing is changed in it
  docker run -d --name c-$name --network calderas --cap-add SYS_NICE --add-host plex.tv:127.0.0.1 --add-host clients.plex.tv:127.0.0.1 \
    -e PLAYER_NAME=$name -e ROUTER=$router -e CALDERA_VERSION=$([ $name = other ] && echo $OTHER) -v "$PWD/tests:/tests" --entrypoint sh calderas:test \
    -c 'cp /tests/plex_music.py /plex_music.py; exec python3 /plex_music.py' >/dev/null
done
cat > /tmp/calderas.py <<'PYTHON'
import json, subprocess, sys, threading, time

def get(who, path, wait=2):
    return subprocess.run(["docker", "exec", "c-maison", "curl", "-s", "-m", str(wait), "-N", f"http://c-{who}:{path}", "-H", "X-Plex-Client-Identifier: test"],
                          capture_output=True, text=True).stdout

def seen(who):
    """The volumes of the router's Caldera: {players: volume, routes: volume}."""
    name, last = "", {}
    for line in get(who, "32500/:/eventsource/notifications/mesh").splitlines():
        if line.startswith("event:"):
            name = line[6:].strip()
        elif line.startswith("data:") and name in ("players", "routes"):
            last[name] = json.loads(line[5:])
    uuid = next((p["uuid"] for p in last.get("players", []) if p.get("host") == "maison" or p.get("playerName") == "maison"), None)
    return uuid, {"players": next((p.get("volume") for p in last.get("players", []) if p.get("uuid") == uuid), None),
                  "routes": next((r.get("volume") for r in last.get("routes", []) if r.get("playerUuid") == uuid), None)}

told = []  # each volume of maison that the other one has given to its apps

def listen():
    while True:
        stream = subprocess.Popen(["docker", "exec", "c-maison", "curl", "-s", "-N", "http://c-other:32500/:/eventsource/notifications/mesh"], stdout=subprocess.PIPE, text=True)
        name = ""
        for line in stream.stdout:
            if line.startswith("event:"):
                name = line[6:].strip()
            elif line.startswith("data:") and name in ("players", "routes"):
                for one in json.loads(line[5:]):
                    if uuid in (one.get("uuid"), one.get("playerUuid")):
                        told.append((round(time.monotonic() - began, 1), name, one.get("volume")))
        time.sleep(0.2)

def expect(volume, what):
    for _ in range(6):
        both = {who: seen(who)[1] for who in ("maison", "other")}
        if all(v == volume for one in both.values() for v in one.values()):
            return print(f"{what}: {volume} everywhere")
        time.sleep(0.5)
    print(f"{what}: {volume} expected, {both}")
    wrong.append(what)

def finish():
    print("what the other one's apps were told:", told)
    # Its slider follows the routes. Its player starts at 50, then 100, by itself, when it finds one again: gone at once
    for i, (when, name, volume) in enumerate(told):
        if volume == 100 and (name == "routes" or not any(n == name and v != 100 and w - when < 0.5 for w, n, v in told[i + 1:])):
            break
    else:
        when = None
    if when is not None:
        wrong.append("100, even for a moment")
        print(f"100 expected nowhere, even for a moment: {name} at {when}")
    if not wrong:
        return
    print(subprocess.run("docker logs c-maison 2>&1 | tail -40; docker logs c-router 2>&1 | tail -15", shell=True, capture_output=True, text=True).stdout)
    sys.exit(1)

wrong = []
end = time.monotonic() + 90
while not (uuid := seen("other")[0]):
    if time.monotonic() > end:
        sys.exit("they don't see each other")
    time.sleep(1)
began = time.monotonic()
expect(25, "at the start")
threading.Thread(target=listen, daemon=True).start()
time.sleep(1)
get("maison", f"32500/player/playback/setSinkVolume?sink={uuid}&volume=37")
expect(37, "set on it")
get("other", f"32500/player/playback/setSinkVolume?sink={uuid}&volume=52")
expect(52, "set through the other one")
for n in range(12):  # as a finger on the slider, then left there
    for volume in (60 - n, 40 + n):
        get("other", f"32500/player/playback/setSinkVolume?sink={uuid}&volume={volume}")
    expect(40 + n, f"slider, {n + 1}")
get("maison", "32501/volume?set=8")
expect(8, "set by the speakers")
time.sleep(8)
expect(8, "a while later")
subprocess.run(["docker", "restart", "c-other"], check=True, stdout=subprocess.DEVNULL)
time.sleep(5)
expect(8, "for one that comes back")
def play():
    """As the phone asks: a track, so that nothing below is only true of a silent player."""
    values = "commandID=1&type=music&key=/library/metadata/1&containerKey=/playQueues/1%3Fown=1&offset=0&token=not-a-token&protocol=http" \
             "&machineIdentifier=0123456789abcdef0123456789abcdef01234567&address=127.0.0.1&port=32400"
    get("maison", f"32500/player/playback/playMedia?{values}", 5)

play()
time.sleep(5)
expect(8, "while it plays")
for away in (15, 40):  # as a Mac that sleeps: the link is lost, and made again
    subprocess.run(["docker", "pause", "c-other"], check=True, stdout=subprocess.DEVNULL)
    time.sleep(away)
    subprocess.run(["docker", "unpause", "c-other"], check=True, stdout=subprocess.DEVNULL)
    time.sleep(3)
    for _ in range(5):
        expect(8, f"after {away} s away")
        time.sleep(1)
finish()
PYTHON
python3 /tmp/calderas.py
