import array, os, subprocess, sys, threading, time, urllib.parse, urllib.request
sys.path.insert(0, "/t")
import plex_music
plex_music.serve()
subprocess.run("strings -n 6 /c/bin/caldera-music | grep -iE 'libcurl/|mbedtls|openssl [0-9]|/etc/(ssl|pki)|SSL_CERT' | sort -u | head -20", shell=True)
os.makedirs("/run/plexamp", exist_ok=True); os.mkfifo("/run/plexamp/audio")
pipe = os.open("/run/plexamp/audio", os.O_RDWR)
import fcntl; fcntl.fcntl(pipe, 1031, 16384)
heard = []
def read():
    start, count = time.monotonic(), 0
    while True:
        data = os.read(pipe, 4096); now = time.monotonic()
        heard.append((now, data)); 
        if now - start - count / 176400 > .2: start, count = now, 0
        count += len(data); time.sleep(max(0, start + count / 176400 - time.monotonic()))
threading.Thread(target=read, daemon=True).start()
log = open("/tmp/log", "w")
env = {**os.environ, "LD_LIBRARY_PATH": "/c/lib", "HOME": "/data"}
binary = "/c/bin/caldera-music"
for setting in ("audio.masterVolume=100", "audio.sampleRate=44100", "audio.channels=2", "companion.clientName=Maison", "plex.token=not-a-token"):
    print(setting, subprocess.run([binary, "--set", setting], env=env, capture_output=True, text=True).stdout.strip()[:200])
player = subprocess.Popen([binary, "--verbose"], env=env, stdout=log, stderr=log)
n = 0
def ask(path, **v):
    global n; n += 1
    q = urllib.parse.urlencode({"commandID": n, "type": "music", **v})
    r = urllib.request.Request(f"http://127.0.0.1:32500/player/{path}?{q}", headers={"X-Plex-Client-Identifier": "airplay-router", "X-Plex-Device-Name": "airplay-router"})
    try:
        with urllib.request.urlopen(r, timeout=5) as a: return a.read().decode()[:1800]
    except Exception as e: return repr(e) + (e.read().decode()[:300] if hasattr(e, "read") else "")
def sound(label, since):
    s = array.array("h", b"".join(d for t, d in heard if t >= since)); left = s[::2]
    loud = max(left, default=0); up = sum(a < 0 <= b for a, b in zip(left, left[1:]))
    late = next((round(t - since, 3) for t, d in heard if t >= since and max(array.array("h", d)) > 200), None)
    last = next((round(t - since, 3) for t, d in reversed(heard) if t >= since and max(array.array("h", d)) > 200), None)
    print(f"[{label}] {len(left)/44100:.2f} s, peak {loud}, {up/max(len(left),1)*44100:.0f} Hz, first loud {late}, last loud {last}, jumps {sum(abs(a-b)>1400 for a,b in zip(left,left[1:]))}", flush=True)
def poll(): print("   ", ask("timeline/poll", wait=0, includeMetadata=1), flush=True)
time.sleep(5); print("alive:", player.poll()); poll(); sound("idle", time.monotonic() - 3)
def step(label, action, wait=4):
    at = time.monotonic(); print(">>", label, action()); time.sleep(wait); sound(label, at); poll()
step("play", lambda: plex_music.play(ask), 6)
step("steady", lambda: None)
step("pause", lambda: ask("playback/pause"))
step("resume", lambda: ask("playback/play"))
step("next", lambda: ask("playback/skipNext"))
step("previous", lambda: ask("playback/skipPrevious"))
step("volume", lambda: ask("playback/setParameters", volume=30))
step("stop", lambda: ask("playback/stop"))
print("alive:", player.poll(), subprocess.run("ps -eo rss,pcpu,nlwp,args | grep '[c]aldera-music'", shell=True, capture_output=True, text=True).stdout)
player.terminate(); time.sleep(1); print("=== log"); print(open("/tmp/log").read()[:14000])
