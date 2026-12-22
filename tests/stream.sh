#!/bin/sh
# End-to-end test, for the CI only: OwnTone streams a tone over AirPlay 2 to the image given as $1.
# Both run on a private Docker network, so nothing reaches the local network.
set -eu
image=$1
work=$(mktemp -d)
mkdir "$work/media" "$work/cache"
chmod -R 777 "$work"
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- probe ---"; docker logs probe 2>&1 | tail -n 80
    echo "--- owntone ---"; docker logs owntone 2>&1 | tail -n 60
  fi
  docker rm -f probe owntone >/dev/null 2>&1 || true
  docker network rm airplay-test >/dev/null 2>&1 || true
}
trap cleanup EXIT

python3 - "$work/media/tone.wav" <<'PY'
import math, struct, sys, wave
with wave.open(sys.argv[1], "wb") as f:
    f.setparams((2, 2, 44100, 0, "NONE", ""))
    f.writeframes(b"".join(struct.pack("<hh", *[int(3000 * math.sin(i * 0.06))] * 2) for i in range(44100 * 60)))
PY

docker network create airplay-test >/dev/null
docker run -d --name probe --network airplay-test --cap-add SYS_NICE -p 8091:8091 "$image" >/dev/null
docker run -d --name owntone --network airplay-test -p 3689:3689 -v "$work/media:/srv/media" -v "$work/cache:/var/cache/owntone" owntone/owntone:latest >/dev/null

python3 - <<'PY'
import json, subprocess, time, urllib.request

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

def output():
    found = [o for o in ask(OWNTONE + "/api/outputs")["outputs"] if o["name"] == "Maison (test)"]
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
PY
