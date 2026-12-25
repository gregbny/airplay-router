#!/bin/sh
# For the CI only: OwnTone must survive hundreds of pauses, for $2 seconds (image: $1). No network.
set -eu
docker run -d --name pauses --network none --cap-add SYS_NICE -e ROLE=sender "$1" >/dev/null
docker cp tests/pauses.py pauses:/pauses.py
sleep 8
status=0; docker exec pauses python3 /pauses.py "$2" || status=$?
docker logs pauses 2>&1 | grep -v "INFO\|WARN" | tail -n 25 | cut -c1-200
docker rm -f pauses >/dev/null
exit $status
