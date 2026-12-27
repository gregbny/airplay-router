"""Starts Spotify Soloist, sends its sound and what it plays to the airplay-router container, and keeps it up to
date: Spotify's builds stop working after 90 days. Standard library, and python3-websocket."""

import array
import fcntl
import json
import os
import re
import select
import signal
import socket
import struct
import subprocess
import sys
import termios
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).parent
DATA = Path(os.environ.get("HOME", "/data"))
SOLOIST, KEY_SAVED, SESSION = DATA / "app/soloist", DATA / "key-saved", DATA / "soloist"
RUN = Path("/run/spotify")
ROUTER, _, ROUTER_PORT = os.environ.get("ROUTER", "").strip().partition(":")
NAME = os.environ.get("PLAYER_NAME", "").strip() or "Maison"
PORT = int(os.environ.get("PORT") or 8091)
API = "127.0.0.1:9090"
BUILD = "https://soloist-builds.spotifycdn.com/soloist_release_x86_64.tar.gz"
EXPIRED = 10  # the exit code of a build that is too old
RENEW_DAYS = 30  # of the 90
QUIET_SECONDS = 600  # without music, before a new build replaces the one that runs
FRAME = 4  # bytes
CHUNK = 352 * FRAME
PIPE_BYTES = 16384  # short, or a pause would be heard late
FAILED_SECONDS = 60
# airplay-router takes the sound in bursts. PulseAudio must not feel them: it puts silence where Soloist is late.
# Never ask it for more reserve instead (PULSE_LATENCY_MSEC): it would wait for sound that Soloist doesn't write.
PACE = 1.1  # of the music, at most
MUTE_SECONDS = 3  # playing without any sound for this long: look why
AUDIO = struct.Struct("!QI")  # serial, length
NEAR_END_MS = 15000  # a new track so late in the last one follows by itself, maybe with a crossfade
JUMP_MS = 1500


class Log:
    def __init__(self):
        self.lines = deque(maxlen=1500)
        self.secret = None

    def __call__(self, line):
        line = re.sub(r"\x1b?\[[\d;]*m", "", line)
        if self.secret:
            line = line.replace(self.secret, "(key)")
        line = re.sub(r"[\w+/=.-]{60,}", "(long)", line)  # Soloist's own messages may hold tokens
        self.lines.append(f"{time.strftime('%H:%M:%S')} {line}")
        print(line, flush=True)


log = Log()


def name_of(entity):
    return (((entity or {}).get("decorations") or {}).get("identity") or {}).get("name")


def describe(item):
    """The track of an entity, as airplay-router wants it."""
    more = item.get("decorations") or {}
    parent = (more.get("parent") or {}).get("entity") or {}
    artists = [name_of(c.get("entity")) for c in more.get("creators") or []]
    covers = [e.get("decorations", {}).get("visual_identity", {}).get("cover") or [] for e in (item, parent)]
    sizes = {c.get("size"): c.get("url") for c in covers[0] or covers[1]}
    return {"title": name_of(item), "artist": ", ".join(a for a in artists if a) or None, "album": name_of(parent),
            "duration_ms": (more.get("playback") or {}).get("duration_ms"),
            "artwork": next((sizes[s] for s in ("large", "default", "xlarge", "small") if sizes.get(s)), None)}


class Player:
    """What Soloist says, made simple: a snapshot, told to airplay-router at each change.

    `serial` changes when what was already sent must not be heard: another track was chosen, or another place in it."""

    def __init__(self):
        self.changed = threading.Condition()
        self.logged_in = self.active = False
        self.status, self.uri, self.track, self.volume = "idle", None, {}, None
        self.position, self.moving, self.at = 0, False, time.monotonic()
        self.serial = time.time_ns()  # above those of the previous start
        self.moved = -10  # when a new place came that may be the one of a new track
        self.last_music = self.last_sound = time.monotonic()
        self.socket = None

    def now(self):
        return self.position + (time.monotonic() - self.at) * 1000 if self.moving else self.position

    def snapshot(self):
        with self.changed:
            plays = self.logged_in and self.active and self.uri
            state = {"playing": "playing", "buffering": "playing", "paused": "paused"}.get(self.status, "stopped") if plays else "stopped"
            return {"state": state, "track": self.track if state != "stopped" else {}, "position_ms": round(self.now()),
                    "serial": self.serial, "volume": self.volume, "logged_in": self.logged_in}

    def event(self, message):
        kind = message.get("type")
        with self.changed:
            if kind in ("auth_state", "device_changed", "playback_state"):
                self.logged_in = message.get("logged_in", self.logged_in or kind == "playback_state")
                self.active = message.get("is_active", self.active)
            if message.get("volume") is not None:
                self.volume = round(message["volume"])
            if "item" in message:
                self.play(message["item"] or {})
            if message.get("position"):
                self.move(message["position"])
            if message.get("status"):
                self.status = message["status"]
            if self.status in ("playing", "buffering"):
                self.last_music = time.monotonic()
            if kind == "error":
                log(f"Soloist refused: {message.get('message')}")
            self.changed.notify_all()

    def play(self, item):
        uri, length = item.get("uri") or None, self.track.get("duration_ms") or 0
        if uri != self.uri:
            by_itself = length and self.now() > length - NEAR_END_MS
            if self.uri and not by_itself and time.monotonic() - self.moved > 0.5:
                self.serial += 1
            self.uri, self.position, self.at = uri, 0, time.monotonic()
        self.track = describe(item) if uri else {}

    def move(self, position):
        """`timestamp_ms` is by the clock of this very machine."""
        length, before = self.track.get("duration_ms") or 0, self.now()
        speed = position.get("speed", 1)
        place = position.get("position_ms") or 0
        if speed and position.get("timestamp_ms"):
            place += max(0, min(5000, time.time() * 1000 - position["timestamp_ms"])) * speed
        starts = time.monotonic() - self.at < 3 and self.position == 0
        if self.uri and abs(place - before) > JUMP_MS and not starts:
            if not (length and before > length - NEAR_END_MS and place < 3000):  # the next track, by itself
                self.serial += 1
            self.moved = time.monotonic()
        self.position, self.moving, self.at = place, bool(speed), time.monotonic()

    def order(self, message):
        """From airplay-router."""
        command = message.get("command")
        if command == "play_pause":
            command = "pause" if self.status in ("playing", "buffering") else "play"
        command = {"next": "skip_next", "previous": "skip_prev"}.get(command, command)
        if command not in ("play", "pause", "skip_next", "skip_prev", "set_volume"):
            return
        values = {"volume": max(0, min(100, int(message["volume"])))} if command == "set_volume" else {}
        try:
            self.socket.send(json.dumps({"type": "command", "command": command, **values}))
        except Exception as error:  # not started, or the library's own exceptions
            log(f"{command} can't be sent to Soloist: {error!r}")

    def listen(self):
        import websocket

        while True:
            try:
                self.socket = websocket.create_connection(f"ws://{API}", timeout=5)
                self.socket.settimeout(None)
                while text := self.socket.recv():
                    self.event(json.loads(text))
            except (OSError, ValueError, websocket.WebSocketException):
                pass
            self.socket = None
            with self.changed:
                self.logged_in = self.active = False
                self.changed.notify_all()
            time.sleep(1)


def connect(kind):
    connection = socket.socket()
    try:
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, PIPE_BYTES)
        connection.settimeout(5)
        connection.connect((ROUTER, int(ROUTER_PORT or 8094)))
        connection.settimeout(None)
        connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        connection.sendall(kind + b"\n")
    except OSError:
        connection.close()
        raise
    return connection


def forward(pipe, player, connection):
    """The sound, which airplay-router reads at the pace of the music: Soloist follows."""
    rest, serial, due = b"", player.serial, 0
    while True:
        if (early := due - time.monotonic()) > 0:
            time.sleep(early)
        empty = not select.select([pipe], [], [], 0)[0]
        if empty and len(rest) >= FRAME and not select.select([pipe], [], [], 0.1)[0]:
            whole = len(rest) // FRAME * FRAME
            connection.sendall(AUDIO.pack(serial, whole) + rest[:whole])
            rest = rest[whole:]
        select.select([pipe], [], [])
        if serial != player.serial:
            serial = player.serial
            if not empty:  # it was there before
                waiting = array.array("i", [0])
                fcntl.ioctl(pipe, termios.FIONREAD, waiting)
                rest = (rest + os.read(pipe, waiting[0]))
                rest = rest[len(rest) // FRAME * FRAME :]
                continue
            rest = rest[len(rest) // FRAME * FRAME :]
        rest += os.read(pipe, CHUNK - len(rest))
        if len(rest) == CHUNK:
            due = max(due, time.monotonic() - 0.01) + CHUNK / FRAME / 44100 / PACE
            connection.sendall(AUDIO.pack(serial, CHUNK) + rest)
            player.last_sound = time.monotonic()
            rest = b""


def tell(player, connection):
    """What plays, and the orders that come back."""

    def orders():
        try:
            for line in connection.makefile("rb"):
                player.order(json.loads(line))
        except (OSError, ValueError, KeyError, TypeError) as error:
            log(f"orders of airplay-router: {error!r}")
        try:
            connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    threading.Thread(target=orders, daemon=True).start()
    while True:
        with player.changed:
            now = {**player.snapshot(), "step": step(player), "port": PORT}
            connection.sendall(json.dumps(now).encode() + b"\n")
            player.changed.wait(5)


def explain(player):
    """In the log, what PulseAudio knows when Soloist plays and nothing comes."""
    told = None
    while True:
        time.sleep(1)
        with player.changed:
            playing = player.active and player.status in ("playing", "buffering")
        if not playing:
            told, player.last_sound = None, time.monotonic()
        elif told != player.uri and time.monotonic() - player.last_sound > MUTE_SECONDS:
            told = player.uri
            log(f"no sound for {MUTE_SECONDS} s although Soloist is {player.status}")
            for what in ("sinks", "sink-inputs"):
                try:
                    text = subprocess.run(["pactl", "list", what], env={**os.environ, "PULSE_SERVER": f"unix:{RUN}/pulse"},
                                          capture_output=True, text=True, timeout=5).stdout
                except (OSError, subprocess.SubprocessError) as error:
                    text = repr(error)
                for line in text.strip().splitlines() or [f"no {what}"]:
                    if line.strip():
                        log(f"pulseaudio: {line.strip()}")


def keep(what, kind, *values):
    """Connected to airplay-router, again and again."""
    refused = False
    while True:
        try:
            with connect(kind) as connection:
                log(f"connected to {ROUTER} for {kind.decode().lower()}")
                refused = False
                what(*values, connection)
        except OSError as error:
            if not refused:
                log(f"airplay-router ({ROUTER}) can't be reached: {error}")
            refused = True
        time.sleep(3)


def step(player):
    """What remains to be done on the page."""
    return "ready" if player.logged_in else "login" if KEY_SAVED.exists() else "key"


def built(program):
    """When this build was made. Fails if it isn't Soloist."""
    text = subprocess.run([str(program), "--version"], capture_output=True, text=True, timeout=20).stdout.strip()
    found = re.match(r"soloist \S+ build (\d{10}) ", text)
    if not found:
        raise ValueError(f"unexpected version: {text[:100]!r}")
    return int(found[1]), text


def install():
    """The latest build. False if it is the one that is already there."""
    temporary = DATA / "download"
    subprocess.run(["rm", "-rf", str(temporary)], check=True)
    temporary.mkdir(parents=True)
    log(f"downloading {BUILD}")
    archive = temporary / "soloist.tar.gz"
    subprocess.run(["curl", "-fsSL", "--proto", "=https", "--max-time", "600", "--max-filesize", "300000000", "-o", str(archive), BUILD], check=True)
    subprocess.run(["tar", "-xzf", str(archive), "--no-same-owner", "-C", str(temporary)], check=True)
    archive.unlink()
    when, text = built(temporary / "soloist")
    if SOLOIST.exists() and built(SOLOIST)[0] == when:
        return False
    log(text)
    subprocess.run(["rm", "-rf", str(SOLOIST.parent)], check=True)
    temporary.rename(SOLOIST.parent)
    return True


class Soloist:
    def __init__(self, player):
        self.player = player
        self.process = None
        self.wake = threading.Event()  # a key was given

    def age(self):
        try:
            return (time.time() - built(SOLOIST)[0]) / 86400
        except (OSError, ValueError, subprocess.SubprocessError):
            return None

    def renew(self, force=False):
        """A newer build when this one is old. Without it, the old one goes on as long as it can."""
        age = self.age()
        if age is None or force or age > RENEW_DAYS:
            try:
                return install()
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                log(f"no new Soloist: {error}")
        return False

    def save(self, key):
        if not re.fullmatch(r"[!-~]{1,4096}", key):
            raise ValueError("key")
        if not SOLOIST.exists():
            raise ValueError("early")
        log.secret = key
        SESSION.mkdir(parents=True, exist_ok=True)
        self.stop()  # one at a time in that folder
        done = subprocess.run([str(SOLOIST), "setup-api-key", "-D", str(SESSION)], input=key + "\n", capture_output=True, text=True, timeout=20)
        if done.returncode:
            log(f"the key wasn't saved: {done.stdout} {done.stderr}")
            raise ValueError("key")
        KEY_SAVED.touch()
        log("key saved")
        self.wake.set()

    def stop(self):
        process = self.process
        if process and process.poll() is None:
            process.terminate()
            try:
                process.wait(10)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()

    def run(self):
        force = False
        while True:
            if not self.renew(force) and force:
                log("this build has expired and there is no newer one: trying again in an hour")
                time.sleep(3600)
                continue
            if SOLOIST.exists() and KEY_SAVED.exists():
                self.wake.clear()
                self.process = subprocess.Popen(
                    [str(SOLOIST), "-n", NAME, "-D", str(SESSION), "-C", str(DATA / "cache"), "-z", "1000", "-w", API,
                     "-i", str(self.player.volume or 25), "--volume-passthrough", "-v"],
                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace",
                    env={**os.environ, "PULSE_SERVER": f"unix:{RUN}/pulse"})
                for line in self.process.stdout:
                    log(f"soloist: {line.rstrip()}")
                code = self.process.wait()
                log(f"Soloist stopped with code {code}")
                force = code == EXPIRED
                time.sleep(2)
            else:
                force = False
                if SOLOIST.exists():
                    log("open the page of this container to enter the key")
                self.wake.wait(3600 if SOLOIST.exists() else 60)
                self.wake.clear()

    def watch(self):
        while True:
            time.sleep(6 * 3600)
            while time.monotonic() - self.player.last_music < QUIET_SECONDS or self.player.status == "playing":
                time.sleep(60)
            if (self.age() or 0) > RENEW_DAYS and self.renew():
                self.stop()


def make_handler(player, soloist):
    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, body, kind="application/json"):
            body = body if isinstance(body, bytes) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", kind + "; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/":
                self.reply(200, (HERE / "index.html").read_bytes(), "text/html")
            elif self.path == "/api/state":
                self.reply(200, {"step": step(player), "name": NAME, "installed": SOLOIST.exists()})
            elif self.path == "/report.txt":
                self.reply(200, "\n".join(log.lines).encode(), "text/plain")
            else:
                self.reply(404, {"error": "not found"})

        def do_POST(self):
            # JSON only, so that another web site can't post here from a browser at home
            if self.headers.get_content_type() != "application/json":
                return self.reply(415, {"error": "JSON expected"})
            try:
                values = json.loads(self.rfile.read(min(10000, int(self.headers["Content-Length"]))))
                if self.path != "/api/key":
                    return self.reply(404, {"error": "not found"})
                soloist.save(str(values["key"]).strip())
            except (ValueError, TypeError, KeyError) as error:
                return self.reply(400, {"error": str(error) if str(error) in ("key", "early") else "key"})
            except (OSError, subprocess.SubprocessError) as error:
                log(f"the key wasn't saved: {type(error).__name__}")
                return self.reply(500, {"error": "early"})
            self.reply(200, {"step": step(player), "name": NAME, "installed": True})

        def log_message(self, *args):
            pass

    return Handler


def sound_server():
    """PulseAudio, whose only output is the pipe that `forward` reads. Without it there is nothing left to do."""
    process = subprocess.Popen(
        ["pulseaudio", "-n", "--daemonize=no", "--use-pid-file=no", "--exit-idle-time=-1", "--log-level=error", "--resample-method=speex-float-5",
         f"--load=module-native-protocol-unix socket={RUN}/pulse auth-anonymous=1",
         f"--load=module-pipe-sink file={RUN}/audio format=s16le rate=44100 channels=2 sink_name=router",
         "--load=module-suspend-on-idle timeout=5"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, errors="replace")

    def watch():
        for line in process.stdout:
            if "system_bus_socket" not in line:  # there is none here
                log(f"pulseaudio: {line.rstrip()}")
        log(f"PulseAudio stopped with code {process.wait()}: this container starts again in {FAILED_SECONDS} s")
        time.sleep(FAILED_SECONDS)  # Unraid shows no log of a container that is always starting
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def main():
    if not ROUTER:
        sys.exit("ROUTER is missing: the IP address of the airplay-router container")
    DATA.mkdir(parents=True, exist_ok=True)
    RUN.mkdir(parents=True, exist_ok=True)
    os.environ["HOME"] = str(RUN)  # PulseAudio refuses one that isn't its user's, as the folders that Unraid makes
    (RUN / "audio").unlink(missing_ok=True)
    os.mkfifo(RUN / "audio", 0o600)
    pipe = os.open(RUN / "audio", os.O_RDWR)  # read and write: never an end of file
    try:
        fcntl.fcntl(pipe, fcntl.F_SETPIPE_SZ, PIPE_BYTES)
    except OSError as error:  # root has many pipes on this server: Linux gave a shorter one, 8 kB, which does as well
        log(f"the pipe keeps its size, {fcntl.fcntl(pipe, fcntl.F_GETPIPE_SZ)} bytes: {error}")
    player = Player()
    soloist = Soloist(player)

    def stop(*_):
        if soloist.process:
            soloist.process.terminate()
        os._exit(0)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    sound_server()
    for target, *values in ((keep, forward, b"SOUND", pipe, player), (keep, tell, b"STATE", player), (player.listen,), (explain, player),
                            (soloist.watch,), (soloist.run,)):
        threading.Thread(target=target, args=values, daemon=True).start()
    ThreadingHTTPServer(("", PORT), make_handler(player, soloist)).serve_forever()


if __name__ == "__main__":
    main()
