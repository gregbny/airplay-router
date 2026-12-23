# What Caldera's headless player does with a token that isn't one. In a throwaway container only.
(apt-get update -qq; apt-get install -y -qq curl iproute2 procps binutils) >/dev/null 2>&1
echo "=== begin"
version=1.1.0
mkdir -p /c /data /run/plexamp; cd /c; export HOME=/data LD_LIBRARY_PATH=/c/lib
curl -fsSL "https://releases.caldera.homes/music/headless/v$version/caldera-music-$version-linux-x86_64.tar.gz" | tar xz
sha256sum bin/caldera-music; ldd bin/caldera-music | grep -v "/c/lib"
mkfifo /run/plexamp/audio; sleep 1000 <>/run/plexamp/audio &
bin/caldera-music --prefs 2>&1 | head -150
echo "=== run"; bin/caldera-music --token not-a-token --player-name Maison --device default --sample-rate 44100 --channels 2 --verbose > /tmp/log 2>&1 & sleep 12
head -c 7000 /tmp/log; ss -ltnup; ps -eo rss,nlwp,args | grep "[c]aldera-music"
for p in $(ss -ltnH | awk '{print $4}' | sed 's/.*://' | sort -un); do for u in /resources "/player/timeline/poll?wait=0&commandID=1&includeMetadata=1" /api/state /api/status /api/now-playing /api/prefs/schema; do echo "--- $p $u"; curl -s -m 3 -H "X-Plex-Client-Identifier: test" -i "http://127.0.0.1:$p$u" | head -c 1500; echo; done; done
echo "=== strings"; strings -n 5 bin/caldera-music | grep -E "^/(player|api|resources|xita|timeline)[a-zA-Z0-9/_:?=&%-]*$" | sort -u | head -120
strings -n 8 bin/caldera-music | grep -iE "playMedia|containerKey|snd_pcm|EPIPE|pause.*(drop|drain)|update\.(auto|channel|enabled)|plex pass" | sort -u | head -60
echo "=== end"
