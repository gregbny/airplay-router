#!/bin/sh
# End-to-end test of the other sources, for the CI only. $1 is the image, $2 the one of Plexamp.
# A stand-in plays Spotify's part, there is no account here; Plexamp's sound is played by aplay, through the
# same ALSA configuration. The speakers are two copies of the image, on a private Docker network.
set -eu
image=$1 plexamp=$2
here=$(cd "$(dirname "$0")" && pwd)
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    for name in probe sender room other plexamp real; do echo "--- $name ---"; docker logs -t "$name" 2>&1 | tail -n 70; done
  fi
  docker rm -f probe sender room other plexamp real >/dev/null 2>&1 || true
  docker network rm inputs-test >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create inputs-test >/dev/null
run() { name=$1; shift; docker run -d --name "$name" --network inputs-test --cap-add SYS_NICE "$@" >/dev/null; }
run probe -p 8091:8091 -e SENDER=sender -e DATA_DIR=/data "$image"
run sender -p 8092:8091 -e ROLE=sender "$image"
run room -e NAME=Room -e PROBE_LOG_TITLES=1 "$image"
run other -e NAME=Other "$image"
# the real Plexamp, to see that it installs and starts: it can't go further without an account
run real -e ROUTER=nowhere "$plexamp"
printf 'FROM %s\nRUN apt-get update -q && apt-get install -qy --no-install-recommends alsa-utils\n' "$plexamp" | docker build -q -t plexamp-test - >/dev/null
run plexamp -e ROUTER=probe --entrypoint sleep plexamp-test infinity
for name in room other; do docker cp "$here/onsets.py" "$name:/onsets.py"; done
docker cp "$here/fake_spotify.py" probe:/fake_spotify.py
docker cp "$here/fake_plexamp.py" plexamp:/fake_plexamp.py
python3 "$here/inputs_check.py"
