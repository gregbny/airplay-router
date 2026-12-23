#!/bin/sh
# End-to-end test of the other sources, for the CI only. $1 is the image, $2 the one of Caldera.
# A stand-in plays Spotify's part, there is no account here. Caldera is the real one, with
# a stand-in for its Plex server and for plex.tv. The speakers are two copies of the image, on a private Docker network.
set -eu
image=$1 caldera=$2
here=$(cd "$(dirname "$0")" && pwd)
cleanup() {
  status=$?
  if [ "$status" -ne 0 ]; then
    for name in probe sender room other caldera; do echo "--- $name ---"; docker logs -t "$name" 2>&1 | tail -n 70; done
  fi
  docker rm -f probe sender room other caldera >/dev/null 2>&1 || true
  docker network rm inputs-test >/dev/null 2>&1 || true
}
trap cleanup EXIT

docker network create inputs-test >/dev/null
run() { name=$1; shift; docker run -d --name "$name" --network inputs-test --cap-add SYS_NICE "$@" >/dev/null; }
run probe -p 8091:8091 -e SENDER=sender -e DATA_DIR=/data "$image"
run sender -p 8092:8091 -e ROLE=sender "$image"
run room -e NAME=Room -e PROBE_LOG_TITLES=1 "$image"
run other -e NAME=Other "$image"
printf 'FROM %s\nRUN apt-get update -q && apt-get install -qy --no-install-recommends flac openssl procps\n' "$caldera" | docker build -q -t caldera-test - >/dev/null
docker create --name caldera --network inputs-test --add-host plex.tv:127.0.0.1 --add-host clients.plex.tv:127.0.0.1 \
  -e ROUTER=probe --entrypoint python3 caldera-test /plex_music.py >/dev/null
docker cp "$here/plex_music.py" caldera:/plex_music.py
docker start caldera >/dev/null
for name in room other; do docker cp "$here/onsets.py" "$name:/onsets.py"; done
docker cp "$here/fake_spotify.py" probe:/fake_spotify.py
python3 "$here/inputs_check.py"
