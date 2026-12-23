# What Caldera's headless player is and does without an account. In a throwaway container only.
apt-get update -qq >/dev/null; apt-get install -y -qq curl iproute2 procps binutils alsa-utils >/dev/null 2>&1
base=https://releases.caldera.homes/music/headless
curl -fsSL $base/latest/latest.json; echo; curl -fsSL $base/beta/latest/latest.json; echo
version=$(curl -fsSL $base/latest/latest.json | sed -n 's/.*"version"[^"]*"\([^"]*\)".*/\1/p')
mkdir -p /c /data /run/plexamp; cd /c; export HOME=/data
curl -fsSL "$base/v$version/caldera-music-$version-linux-x86_64.tar.gz" | tar xz
find . | head -50; du -sh .; cat *.service; ls | grep -i -E "licen|readme|notice" | xargs -r head -c 3000
ldd ./caldera-music
mkfifo /run/plexamp/audio; sleep 1000 <>/run/plexamp/audio & 
for o in --help --version --list-devices; do echo "=== $o"; timeout 15 ./caldera-music $o 2>&1 | head -120; done
echo "=== login"; timeout 6 ./caldera-music --login --player-name Maison 2>&1 | sed -E 's/[A-Za-z0-9]{20,}/***/g' | head -20
echo "=== run"; (timeout 25 ./caldera-music 2>&1 | sed -E 's/[A-Za-z0-9]{24,}/***/g' | head -80) & sleep 8
ss -ltnup; ps -eo rss,nlwp,args | grep [c]aldera-music
for p in $(ss -ltnH | awk '{print $4}' | sed 's/.*://' | sort -un); do for u in / /resources /player/timeline/poll?wait=0\&commandID=1 /api/prefs/schema /api/prefs/options; do echo "--- $p $u"; curl -s -m 3 -H "X-Plex-Client-Identifier: test" -i "http://127.0.0.1:$p$u" | head -c 6000; echo; done; done
wait %2 2>/dev/null
echo "=== files"; find /data -type f | head -30; find /data -name "*.json" -o -name "*.toml" -o -name "*.conf" | xargs -r head -c 2500
echo "=== strings"; strings -n 6 ./caldera-music | grep -E "^/(player|api|resources)[a-zA-Z0-9/_:-]*$" | sort -u | head -150
strings -n 5 ./caldera-music | grep -E "^(audio|output|device|streaming|update|player|playback|multichannel|cache|network|loudness)\.[a-zA-Z.]+$" | sort -u | head -80
