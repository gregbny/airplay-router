import json, os, subprocess, sys, time
sys.path.insert(0, "/t")
import plex_music
plex_music.serve()
env = {**os.environ, "LD_LIBRARY_PATH": "/c/lib", "HOME": "/data"}
binary = "/c/bin/caldera-music"
print("no token:", repr(subprocess.run([binary, "--get", "plex.token"], env=env, capture_output=True, text=True)))
for extra in (["--device", "default"], []):
    at = time.time()
    try:
        r = subprocess.run([binary, "--login", "--player-name", "Maison", *extra], env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, timeout=20)
        print("login", extra, "code", r.returncode, f"{time.time() - at:.1f} s"); print(r.stdout[-3500:])
    except subprocess.TimeoutExpired as e: print("login", extra, "still there after 20 s"); print((e.stdout or b"").decode()[-3500:])
    print("token:", subprocess.run([binary, "--get", "plex.token"], env=env, capture_output=True, text=True).stdout)
    plex_music.pins.clear()
print(open("/data/.config/caldera-music/preferences.json").read())
subprocess.run("ls -la /c /c/bin; cat /c/upgrade.sh; strings -n 6 /c/bin/caldera-music | grep -iE 'upgrade|latest.json|self.?update|auto.?update|releases.caldera' | sort -u | head -50", shell=True)
