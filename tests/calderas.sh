#!/bin/sh
# Two real Calderas on one network, the router's and one like a Mac's: each must see the speakers' volume, whichever way it
# was changed. tests/calderas.sh IMAGE CALDERA_IMAGE
set -u
docker network create calderas >/dev/null
trap 'docker rm -f c-router c-sender c-maison c-other >/dev/null 2>&1; docker network rm calderas >/dev/null 2>&1' EXIT
docker run -d --name c-router --network calderas --cap-add SYS_NICE -e SENDER=c-sender -e DATA_DIR=/data "$1" >/dev/null
docker run -d --name c-sender --network calderas --cap-add SYS_NICE -e ROLE=sender "$1" >/dev/null
printf 'FROM %s\nRUN apt-get update -q && apt-get install -qy --no-install-recommends flac openssl procps\n' "$2" | docker build -q -t calderas:test - >/dev/null
for name in maison other; do
  [ $name = maison ] && router=c-router || router=127.0.0.1  # the other one has no router: nothing is changed in it
  docker run -d --name c-$name --network calderas --cap-add SYS_NICE --add-host plex.tv:127.0.0.1 --add-host clients.plex.tv:127.0.0.1 \
    -e PLAYER_NAME=$name -e ROUTER=$router -v "$PWD/tests:/tests" --entrypoint sh calderas:test \
    -c 'cp /tests/plex_music.py /plex_music.py; exec python3 /plex_music.py' >/dev/null
done
cat > /tmp/calderas.py <<'PYTHON'
import json, subprocess, sys, time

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

def expect(volume, what):
    for _ in range(6):
        both = {who: seen(who)[1] for who in ("maison", "other")}
        if all(v == volume for one in both.values() for v in one.values()):
            return print(f"{what}: {volume} everywhere")
        time.sleep(0.5)
    print(f"{what}: {volume} expected, {both}")
    wrong.append(what)

def finish():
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
expect(25, "at the start")
get("maison", f"32500/player/playback/setSinkVolume?sink={uuid}&volume=37")
expect(37, "set on it")
get("other", f"32500/player/playback/setSinkVolume?sink={uuid}&volume=52")
expect(52, "set through the other one")
get("maison", "32501/volume?set=8")
expect(8, "set by the speakers")
time.sleep(8)
expect(8, "a while later")
subprocess.run(["docker", "restart", "c-other"], check=True, stdout=subprocess.DEVNULL)
time.sleep(5)
expect(8, "for one that comes back")
finish()
PYTHON
python3 /tmp/calderas.py
