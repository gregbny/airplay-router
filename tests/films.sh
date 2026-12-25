#!/bin/sh
# The recognition of films, for the CI only, with the image given as $1. First alone, with a pretend Plex.
# Then through AirPlay: OwnTone plays the film's stereo to the receiver, which must find it in the file, and three
# speakers play what comes out: the stereo, the front and the back of the film.
set -eu
image=$1
work=$(mktemp -d)
mkdir "$work/media"
chmod -R 777 "$work"
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- probe ---"; docker logs -t probe 2>&1 | tail -n 60
    echo "--- sender ---"; docker logs -t sender 2>&1 | tail -n 60
    echo "--- owntone ---"; docker logs -t owntone 2>&1 | tail -n 30
  fi
  docker rm -f probe plex owntone sender plain front back >/dev/null 2>&1 || true
  docker network rm films-test >/dev/null 2>&1 || true
}
trap cleanup EXIT
tool="docker run --rm --entrypoint python3 -v $PWD/tests:/tests:ro -v $work:/work"
$tool "$image" /tests/make_film.py /work
mv "$work/stereo.wav" "$work/media/"
$tool "$image" /tests/films_check.py /work/film.mkv /app

docker network create films-test >/dev/null
docker run -d --name plex --network films-test -p 32400:32400 --entrypoint python3 -v "$PWD/tests:/tests:ro" -v "$work:/work:ro" "$image" \
  /tests/fake_plex.py 32400 /work/film.mkv '[{"codec": "eac3", "channels": 6, "languageCode": "fre"}, {"codec": "ac3", "channels": 6, "languageCode": "eng"}]' >/dev/null
docker run -d --name probe --network films-test --cap-add SYS_NICE -p 8091:8091 -e SENDER=sender -e PLEX_URL=plex -e PLEX_TOKEN=secret-token "$image" >/dev/null
docker run -d --name sender --network films-test --cap-add SYS_NICE -p 8092:8091 -e ROLE=sender "$image" >/dev/null
for room in plain front back; do
  docker run -d --name $room --network films-test --cap-add SYS_NICE -e NAME=$room "$image" >/dev/null
  docker cp tests/record.py $room:/record.py
done
docker run -d --name owntone --network films-test --cap-add SYS_NICE -p 3689:3689 -v "$work/media:/run/relay" -e ROLE=sender -e NAME=Source \
  --entrypoint sh "$image" -c 'sed -i -e "s/^BUFFER_MS = .*/BUFFER_MS = 2250/" -e "s/{{ .localhost. }}/{{ \"any\" }}/" /app/sender.py && exec tini -- python3 /app/app.py' >/dev/null

WORK="$work" IMAGE="$image" python3 - <<'PY'
import json, os, subprocess, time, urllib.request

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
            if result := check():
                print("ok:", what, flush=True)
                return result
        except (OSError, ValueError):
            pass
        time.sleep(0.5)
    raise SystemExit(f"timeout: {what}")

PROBE, OWNTONE, SENDER = "http://localhost:8091", "http://localhost:3689", "http://localhost:8092"
ROOMS = {"plain": "stereo", "front": "front", "back": {"voices": None, "front": 0, "surround": -3, "bass": 2, "swapped": True}}  # one made to measure
wait("web page", lambda: ask(PROBE + "/api/state"))
found = wait("three rooms", lambda: [s for s in ask(SENDER + "/api/state")["speakers"] or [] if s["name"] in ROOMS][2:] and
             [s for s in ask(SENDER + "/api/state")["speakers"] if s["name"] in ROOMS])
for s in found:
    ask(SENDER + "/api/speaker", "POST", {"id": s["id"], "selected": True, "buffered": s["name"] == "front", "film": ROOMS[s["name"]]})

def record(name, seconds):
    """What each room hears, at the same time."""
    start = time.monotonic_ns() + 1_500_000_000
    jobs = {}
    for room in ROOMS:
        with open(f"{os.environ['WORK']}/{name}-{room}.raw", "wb") as out:
            jobs[room] = subprocess.Popen(["docker", "exec", room, "python3", "/record.py", str(start), str(seconds)], stdout=out)
    assert not any(job.wait() for job in jobs.values())

assert ask(PROBE + "/api/state")["films"]["on"] is False, "off until it is ticked"
assert ask(PROBE + "/api/inputs", "POST", {"films": True, "replace": True})["films"]["on"] is True
speaker = wait("speaker discovered", lambda: [o for o in ask(OWNTONE + "/api/outputs")["outputs"] if o["name"] == "Maison"])[0]
track = wait("library", lambda: ask(OWNTONE + "/api/search?type=tracks&query=stereo")["tracks"]["items"])[0]
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": True})
ask(f"{OWNTONE}/api/queue/items/add?uris={track['uri']}&playback=start", "POST")
ask("http://localhost:32400/set", "POST", {"offset": 15, "state": "playing"})  # Plex is some seconds off
wait("the film is recognised", lambda: ask(PROBE + "/api/state")["films"]["status"] == "recognised")
time.sleep(6)
record("film", 10)
print("sender:", ask(SENDER + "/api/state")["film"], flush=True)
ask(PROBE + "/api/inputs", "POST", {"replace": False})
time.sleep(2)
record("stereo", 4)
subprocess.run(["docker", "run", "--rm", "--entrypoint", "python3", "-v", os.getcwd() + "/tests:/tests:ro", "-v", os.environ["WORK"] + ":/work",
                os.environ["IMAGE"], "/tests/film_heard.py", "/work", "/app", *[m if type(m) is str else json.dumps(m) for m in (ROOMS["front"], ROOMS["back"])]], check=True)
film = ask(PROBE + "/api/state")["films"]["films"][0]
with urllib.request.urlopen(PROBE + "/report.txt", timeout=5) as response:
    report = response.read().decode()
print(report.split("--- films")[1].split("--- log")[0], flush=True)
print(subprocess.run("docker stats --no-stream probe; docker exec probe ps -o pid,nice,rss,args", shell=True, stdout=subprocess.PIPE, text=True).stdout.replace("secret-token", "***"))
assert film["track"] == 1 and film["lost"] == 0 and film["error"] < 0.05, film
assert film["matched"] >= film["heard"] - 12 and film["in_time"] >= 0.9 * film["matched"], film
assert "secret-token" not in report
ask(PROBE + "/api/inputs", "POST", {"films": False, "upmix": True, "upmix_music": True})  # the same sound, without its film: a guess. This player always gives an album
time.sleep(6)
before = ask(SENDER + "/api/state")["film"]
record("guess", 6)
after = ask(SENDER + "/api/state")["film"]
print("made out of the stereo:", before, after, flush=True)
assert after["seconds"] - before["seconds"] > 5 and after["late"] == before["late"], "too late for the speakers"
subprocess.run(["docker", "run", "--rm", "--entrypoint", "python3", "-v", os.getcwd() + "/tests:/tests:ro", "-v", os.environ["WORK"] + ":/work",
                os.environ["IMAGE"], "/tests/guess_heard.py", "/work"], check=True)
ask(PROBE + "/api/inputs", "POST", {"upmix": False})
wait("the program stops", lambda: "listener.py" not in subprocess.run(["docker", "exec", "probe", "ps", "-o", "args"], stdout=subprocess.PIPE, text=True).stdout, 10)
PY
