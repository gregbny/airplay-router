#!/bin/sh
# For the CI only: a pause that keeps the sound, from the receiver's orders to a test speaker (image: $1).
# Shairport Sync, the test speaker, throws away what it has decoded at a pause (0.4 s here): it isn't expected.
set -eu
image=$1
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    echo "--- sender ---"; docker logs -t sender 2>&1 | tail -n 120
    echo "--- room ---"; docker logs -t room 2>&1 | tail -n 60
  fi
  docker rm -f sender room >/dev/null 2>&1 || true
  docker network rm keep-test >/dev/null 2>&1 || true
}
trap cleanup EXIT
docker network create keep-test >/dev/null
docker run -d --name sender --network keep-test --cap-add SYS_NICE -p 8092:8091 -e ROLE=sender -e PROBE_SEQ=${SEQ:-62830} "$image" >/dev/null
docker run -d --name room --network keep-test --cap-add SYS_NICE -e NAME=Room -e PROBE_DECODED=0.3 "$image" >/dev/null
docker cp tests/keep_hear.py room:/keep_hear.py

IMAGE="$image" python3 - <<'PY'
import json, os, subprocess, time, urllib.request
SENDER = "http://localhost:8092"
S = 10 ** 9

def ask(path, body=None):
    request = urllib.request.Request(SENDER + path, json.dumps(body).encode() if body else None, {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=5) as response:
        return json.loads(response.read() or b"null")

def room():
    try:
        return next((s for s in ask("/api/state")["speakers"] or [] if s["name"] == "Room"), None)
    except OSError:
        return None

deadline = time.time() + 60
while not room():
    assert time.time() < deadline, "no speaker"
    time.sleep(0.5)

def check(what, kept=True, mode="hold", **settings):
    for key, value in {"selected": True, "buffered": True, **settings}.items():
        ask("/api/speaker", {"id": room()["id"], key: value})
    time.sleep(2)
    hear = subprocess.Popen(["docker", "exec", "room", "python3", "/keep_hear.py", "50" if mode == "cut" else "42"], stdout=subprocess.PIPE, text=True)
    feed = subprocess.run(["docker", "run", "--rm", "--network", "keep-test", "-v", os.getcwd() + "/tests:/tests:ro", "--entrypoint", "python3",
                           os.environ["IMAGE"], "/tests/keep_feed.py", mode], stdout=subprocess.PIPE, text=True, check=True)
    moments, heard = json.loads(feed.stdout), json.loads(hear.communicate()[0])
    # (from, to, when the first sample is heard)
    starts = [0] + [back for _, back, _, _ in moments]
    ends = [pause for pause, *_ in moments] + [moments[-1][1] + 6 * S]
    lines = [moments[0][2]] + [m[3] for m in moments]
    print(f"--- {what}: {len(heard)} bursts heard", flush=True)
    for i, (start, end, line) in enumerate(zip(starts, ends, lines)):
        here = [h for h in heard if start < h[0] <= (starts[i + 1] if i < 2 else end)]
        numbers = [round((at - line) / S * 4) for at, _ in here]
        errors = [round((at - line - n * S / 4) / 1e6, 1) for n, (at, _) in zip(numbers, here)]
        first = (here[0][0] - start) / S if here else None
        late = [round((at - end) / S, 2) for at, _ in here if at > end]
        print(f"  {'before' if not i else f'after pause {i}'}: first {numbers[:1]} after {first and round(first, 2)} s, {len(here)} bursts,"
              f" errors {min(errors, default=None)} to {max(errors, default=None)} ms, heard after the pause: {late}", flush=True)
        if i == 1 and not kept:
            assert not here, "it was to be dropped"
            continue
        assert here, "silent"
        assert max(map(abs, errors)) < 6, errors
        assert max(late, default=0) < (0.3 if kept else 1.2), "the pause is late"  # the other plays what it has
        assert numbers == list(range(numbers[0], numbers[0] + len(numbers))) or not kept, f"holes: {numbers}"
        if not any(settings.get("eq", [])):
            # a burst that starts with the pause is cut short
            assert all(abs(loud - 3000 - 1000 * (n % 20)) < 300 for n, (at, loud) in zip(numbers, here) if kept or at < end - S / 100), "not the sound expected"
        if i:
            # after a cut the speaker starts with the sound, and may miss its first burst
            assert first < (1.3 if kept else 2.6 if mode == "cut" else 2.3), "the sound comes back late"
    time.sleep(10)

# The first pause drops the sound, and the count of the packets passes 65536 before it ends: what comes next isn't old
check("dropped", kept=False, mode="cut")
log = subprocess.run("docker logs room 2>&1", shell=True, stdout=subprocess.PIPE, text=True).stdout
until = [json.loads(l.split("event: ")[1])["until_seq"] for l in log.splitlines() if '"ev": "flush"' in l]
print("stopped at the packets", until, flush=True)
assert until[0] >> 16 < until[1] >> 16, "the count didn't pass 65536 during the pause"
check("kept")
ask("/api/sound", {"on": True})
check("with an equalizer", eq=[3, 0, 0, 0, -3])
check("a speaker that can't keep it", kept=False, buffered=False, eq=[0] * 5)
PY
docker logs sender 2>&1 | grep -E "sender: |plays buffered" | tail -n 30
