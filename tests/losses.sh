#!/bin/sh
# For the CI only: a network that loses packets, as a Wi-Fi does. What is lost must be asked again and come in time (image: $1).
set -eu
image=$1
work=$(mktemp -d)
mkdir "$work/media"
chmod -R 777 "$work"
cleanup() {
  status=$?
  [ "$status" -eq 0 ] || for one in probe owntone; do echo "--- $one ---"; docker logs $one 2>&1 | tail -n 40; done
  docker rm -f probe owntone >/dev/null 2>&1 || true
  docker network rm losses-test >/dev/null 2>&1 || true
}
trap cleanup EXIT
python3 - "$work/media" <<'PY'
import math, struct, sys, wave
with wave.open(sys.argv[1] + "/tone.wav", "wb") as f:
    f.setparams((2, 2, 44100, 0, "NONE", ""))
    f.writeframes(b"".join(struct.pack("<hh", *[int(3000 * math.sin(i * 0.06))] * 2) for i in range(44100 * 90)))
PY
docker network create losses-test >/dev/null
# no sender there: only the settings of a relay matter (a name would be looked for, 5 s each time)
docker run -d --name probe --network losses-test --cap-add SYS_NICE -p 8091:8091 -e SENDER=127.0.0.1 -e PROBE_DROP=0.02 "$image" >/dev/null
# it sends the sound 2 s before its play time, as a Mac does
docker run -d --name owntone --network losses-test --cap-add SYS_NICE -p 3689:3689 -v "$work/media:/run/relay" -e ROLE=sender -e NAME=Source \
  --entrypoint sh "$image" -c 'sed -i -e "s/^BUFFER_MS = .*/BUFFER_MS = 2250/" -e "s/{{ .localhost. }}/{{ \"any\" }}/" /app/sender.py && exec tini -- python3 /app/app.py' >/dev/null
python3 - <<'PY'
import json, time, urllib.request

def ask(url, method="GET", body=None):
    request = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(), headers={"Content-Type": "application/json"})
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

PROBE, OWNTONE = "http://localhost:8091", "http://localhost:3689"
speaker = wait("speaker discovered", lambda: next((o for o in ask(OWNTONE + "/api/outputs")["outputs"] if o["name"] == "Maison"), None))
track = wait("library", lambda: ask(OWNTONE + "/api/search?type=tracks&query=tone")["tracks"]["items"])[0]
ask(f"{OWNTONE}/api/outputs/{speaker['id']}", "PUT", {"selected": True})
ask(f"{OWNTONE}/api/queue/items/add?uris={track['uri']}&playback=start", "POST")
found = wait("30 s of sound", lambda: next((s for s in ask(PROBE + "/api/state")["sessions"] if s["packets"] > 3800), None))
print({k: found[k] for k in ("type", "median", "minimum", "packets", "asked", "holes")}, flush=True)
with urllib.request.urlopen(PROBE + "/report.txt", timeout=5) as response:
    said = [line for line in response.read().decode().splitlines() if "lost by the network" in line]
print("\n".join(said[:4]), flush=True)
assert found["type"] == "realtime" and found["median"] > 1900, "not as a Mac sends it"
lost = found["asked"] + found["holes"]
assert lost > 30, "nothing was lost: the test proves nothing"
assert found["asked"] > 30 and said, "what is lost isn't asked again"
# not all of it: the requests and the answers are lost too, at the same rate. Without asking, 100 holes
assert found["holes"] * 6 < found["asked"], "what was asked again came too late"
PY
