"""Takes the calls for Caldera, on its port, so that there is one volume: the speakers'. Caldera always plays at 100%, or
its sound would lose precision; its slider moves the speakers, and it shows where they are. Everything else goes through
as it is, and so does the volume when no airplay-router asks for it."""

import http.client
import json
import os
import re
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

PORT, INSIDE = 32500, 32510  # see port.c
LEVEL = "/run/caldera/level"  # for port.c: what the other Calderas are told, three characters, or nothing
EVENTS = "/:/eventsource/notifications/mesh"  # where the apps see the volumes
HOP = {"connection", "keep-alive", "transfer-encoding", "content-length", "upgrade", "te", "trailer"}


class Volume:
    FIRST = 25  # when nobody has told another one: a last one could be old, and loud
    HOLD, LINKED = 10, 15  # s
    AGAIN = 1, 4, 10  # s after another Caldera has come: it isn't ready for it at once

    def __init__(self, log, inside=INSIDE, file=LEVEL):
        self.log, self.inside, self.file = log, inside, file
        self.written = None
        self.others, self.again = set(), []  # the other Calderas, and when to tell them once more
        self.changed = threading.Condition()
        self.level = self.FIRST
        self.asked = -self.LINKED
        self.by = ""  # who gave the last order, for the router's log
        self.identifier = self.uuid = None  # Caldera's
        self.events = {}  # name: the last one, as Caldera sent it
        self.serial = 0  # of the last event, or of the last change of the volume
        self.stream = 0  # which connection to its events, 0 for none

    def linked(self):
        return time.monotonic() - self.asked < self.LINKED

    def set(self, level):
        with self.changed:
            level = max(0, min(100, round(level)))
            if level != self.level:
                self.level = level
                self.serial += 1
                self.write()
                self.changed.notify_all()

    def write(self):
        text = f"{self.level:3d}" if self.linked() else ""
        if text != self.written:
            self.written = text
            try:
                with open(self.file + ".new", "w") as file:
                    file.write(text)
                os.replace(self.file + ".new", self.file)
            except OSError as error:
                self.log(f"the other Calderas won't have the right volume: {error}")

    def keep_telling(self):
        """Caldera tells the others its volume when it is given one: so it is, again, once ours has changed, and when
        another one comes, which believes 100 until then."""
        told = None
        due = lambda: self.again and time.monotonic() >= self.again[0]
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.linked() and self.level != told or due(), 0.5 if self.again else 5)
                self.write()
                new, told = self.linked() and (self.level != told or bool(due())), self.level if self.linked() else None
                if due():
                    self.again.pop(0)
            if new:
                self.full()
                time.sleep(0.2)

    def wait(self, known):
        """For the router: the volume, once it isn't that one, or after a while."""
        with self.changed:
            new, self.asked = not self.linked(), time.monotonic()
        if new:
            self.log("the volume is the speakers' one")
            with self.changed:
                self.write()
            self.full()
        with self.changed:
            self.changed.wait_for(lambda: self.level != known, self.HOLD)
            self.asked = time.monotonic()
            return self.level

    def full(self):
        try:
            call = http.client.HTTPConnection("127.0.0.1", self.inside, timeout=3)
            path = f"setSinkVolume?sink={self.uuid}&volume=100" if self.uuid else "setParameters?type=music&commandID=1&volume=100"
            call.request("GET", "/player/playback/" + path, headers={"X-Plex-Client-Identifier": "airplay-router-volume"})
            call.getresponse().read()
            call.close()
        except (OSError, http.client.HTTPException) as error:
            self.log(f"Caldera's own volume can't be set: {error!r}")

    # What Caldera is told

    def order(self, path, by=""):
        """The order for Caldera, instead of this one that sets the volume."""
        url = urlparse(path)
        values = parse_qs(url.query)
        ours = url.path == "/player/playback/setParameters" or url.path == "/player/playback/setSinkVolume" and values.get("sink", [None])[0] in (self.uuid, None)
        if not ours or "volume" not in values or not self.linked():
            return path
        self.by = f"{by} {url.path.rpartition('/')[2]}={values['volume'][0][:6]}"
        try:
            self.set(float(values["volume"][0]))
        except (ValueError, OverflowError):
            return path
        return re.sub(r"([?&]volume=)[^&]*", r"\g<1>100", path)

    # What it tells

    def timeline(self, body):
        return re.sub(rb'(<Timeline type="music"[^>]* volume=")\d+', rb"\g<1>%d" % self.level, body) if self.linked() else body

    def event(self, name, data):
        """The event for the apps."""
        if not self.linked() or name not in ("players", "routes", "state"):
            return data
        try:
            entries = json.loads(data)
            if name == "state":  # of Caldera itself, on the stream of one player
                if "volume" in entries:
                    entries["volume"] = self.level
            for entry in entries if name != "state" else ():
                if self.uuid and entry.get("uuid" if name == "players" else "playerUuid") == self.uuid:
                    entry["volume"] = self.level
            return json.dumps(entries, separators=(",", ":"), ensure_ascii=False)
        except (ValueError, AttributeError, TypeError):
            return data

    def received(self, name, data):
        own = None
        try:
            entries = json.loads(data) if name in ("players", "routes") else ()
            if name == "players":
                others = {(p.get("uuid"), p.get("address"), p.get("alive")) for p in entries if p.get("playerIdentifier") != self.identifier}
                if others - self.others:
                    self.again = [time.monotonic() + wait for wait in self.AGAIN]
                self.others = others
            for entry in entries:
                if name == "players" and entry.get("playerIdentifier") == self.identifier:
                    self.uuid = entry.get("uuid")
                elif name == "routes" and self.uuid and entry.get("playerUuid") == self.uuid:
                    own = entry.get("volume")
        except (ValueError, AttributeError, TypeError):
            pass
        with self.changed:
            self.events[name] = data
            self.serial += 1
            self.changed.notify_all()
        if own not in (None, 100) and self.linked():  # an app went through another Caldera of the house
            self.log(f"its volume was set to {own} by another player")
            self.by = f"another player={own}"
            self.set(own)
            self.full()

    def follow(self):
        """Caldera's events, on one connection for all the apps."""
        count = 0
        while True:
            call = http.client.HTTPConnection("127.0.0.1", self.inside, timeout=5)
            try:
                call.request("GET", "/resources")
                found = re.search(rb'machineIdentifier="([^"]+)"', call.getresponse().read())
                self.identifier = found and found[1].decode()
                call.request("GET", EVENTS, headers={"Accept": "text/event-stream"})
                call.sock.settimeout(None)
                answer = call.getresponse()
                if answer.status == 200:
                    count += 1
                    self.stream = count
                    name, data = "message", []
                    while line := answer.readline():
                        line = line.decode(errors="replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            name = line[6:].strip()
                        elif line.startswith("data:"):
                            data.append(line[5:].removeprefix(" "))
                        elif not line:
                            if data:
                                self.received(name, "\n".join(data))
                            name, data = "message", []
            except (OSError, http.client.HTTPException, AttributeError):
                pass  # it isn't there yet, or it has stopped
            finally:
                call.close()
                with self.changed:
                    self.stream, self.events = 0, {}
                    self.changed.notify_all()
            time.sleep(1)


class Front(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    wbufsize = -1  # the headers and the body together
    disable_nagle_algorithm = True
    timeout = 300
    HEARTBEAT = 15  # s: to find out that an app has gone
    volume = None

    def do_GET(self):
        path = self.path
        if "upgrade" in self.headers.get("Connection", "").lower():
            return self.tunnel()
        if urlparse(path).path == EVENTS and self.command == "GET":
            return self.events()
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        call = http.client.HTTPConnection("127.0.0.1", self.volume.inside, timeout=60)
        try:
            call.putrequest(self.command, self.volume.order(path, self.client_address[0].removeprefix("::ffff:")), skip_accept_encoding=True, skip_host=True)
            for name, value in self.headers.items():
                if name.lower() not in HOP:
                    call.putheader(name, value)
            if body or self.command in ("POST", "PUT"):
                call.putheader("Content-Length", str(len(body)))
            call.endheaders(body or None)
            answer = call.getresponse()
            if (answer.getheader("Content-Type") or "").startswith("text/event-stream"):
                return self.follow(call, answer)
            sound = answer.read()
        except (OSError, http.client.HTTPException):
            self.close_connection = True
            return self.send_error(502)
        finally:
            call.close()
        if urlparse(path).path.startswith("/player/timeline/"):
            sound = self.volume.timeline(sound)
        self.send_response_only(answer.status, answer.reason)
        for name, value in answer.getheaders():
            if name.lower() not in HOP:
                self.send_header(name, value)
        length = answer.getheader("Content-Length") if self.command == "HEAD" else str(len(sound))
        if length and answer.status not in (204, 304):
            self.send_header("Content-Length", length)
        self.end_headers()
        self.wfile.write(sound)

    do_HEAD = do_POST = do_PUT = do_DELETE = do_OPTIONS = do_GET

    def events(self):
        volume = self.volume
        self.close_connection = True
        with volume.changed:
            stream = volume.stream
        if not stream:
            return self.send_error(503)
        self.send_response_only(200)
        for name, value in {"Content-Type": "text/event-stream", "Cache-Control": "no-cache", "Connection": "keep-alive",
                            "Access-Control-Allow-Origin": "*", "Transfer-Encoding": "chunked"}.items():
            self.send_header(name, value)
        self.end_headers()
        serial, sent = -1, {}
        while True:
            with volume.changed:
                volume.changed.wait_for(lambda: volume.serial != serial or volume.stream != stream, self.HEARTBEAT)
                if volume.stream != stream:
                    self.wfile.write(b"0\r\n\r\n")
                    return
                serial, events = volume.serial, dict(volume.events)
            text = ""
            for name, data in events.items():
                data = volume.event(name, data)
                if sent.get(name) != data:
                    sent[name] = data
                    text += f"event: {name}\n" + "".join(f"data: {line}\n" for line in data.split("\n")) + "\n"
            text = (text or ":\n\n").encode()
            self.wfile.write(b"%x\r\n%s\r\n" % (len(text), text))
            self.wfile.flush()

    def follow(self, call, answer):
        """Another stream of events, which has no end: the other players and the apps follow a player on it. Each event
        goes on as it comes, and the last state again when the volume changes."""
        volume = self.volume
        self.close_connection = True
        sock = answer.fp.raw._sock
        sock.settimeout(None)
        sending, states = threading.Lock(), {}

        def send(text):
            text = text.encode()
            with sending:
                self.wfile.write(b"%x\r\n%s\r\n" % (len(text), text))
                self.wfile.flush()

        def tell(name, data):
            data = volume.event(name, data)
            states[name] = data
            send(f"event: {name}\n" + "".join(f"data: {line}\n" for line in data.split("\n")) + "\n")

        def watch():
            level = volume.level
            try:
                while not over.is_set():
                    with volume.changed:
                        volume.changed.wait_for(lambda: volume.level != level or over.is_set(), self.HEARTBEAT)
                        new, level = volume.level != level, volume.level
                    if over.is_set():
                        return
                    if not new:
                        send(":\n\n")
                    elif last and volume.event("state", last[0]) != states.get("state"):
                        tell("state", last[0])
            except OSError:
                sock.shutdown(socket.SHUT_RDWR)  # the app has gone

        over, last = threading.Event(), []
        self.send_response_only(answer.status, answer.reason)
        for name, value in answer.getheaders():
            if name.lower() not in HOP:
                self.send_header(name, value)
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.end_headers()
        self.wfile.flush()
        threading.Thread(target=watch, daemon=True).start()
        try:
            name, data = "message", []
            while line := answer.readline():
                line = line.decode(errors="replace").rstrip("\r\n")
                if line.startswith("event:"):
                    name = line[6:].strip()
                elif line.startswith("data:"):
                    data.append(line[5:].removeprefix(" "))
                elif not line:
                    if data:
                        if name == "state":
                            last[:] = ["\n".join(data)]
                        tell(name, "\n".join(data))
                    name, data = "message", []
                else:
                    send(line + "\n")
            with sending:
                self.wfile.write(b"0\r\n\r\n")
        finally:
            over.set()

    def tunnel(self):
        """A WebSocket: as it is."""
        self.close_connection = True
        with socket.create_connection(("127.0.0.1", self.volume.inside), timeout=5) as inside:
            inside.settimeout(None)
            self.connection.settimeout(None)
            inside.sendall(f"{self.requestline}\r\n{self.headers}".encode("latin-1"))

            def back():
                try:
                    while data := inside.recv(65536):
                        self.connection.sendall(data)
                    self.connection.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

            threading.Thread(target=back, daemon=True).start()
            while data := self.rfile.read1(65536):
                inside.sendall(data)
            inside.shutdown(socket.SHUT_RDWR)

    def handle(self):
        try:
            super().handle()
        except OSError:
            pass  # the app has gone

    def finish(self):
        try:
            super().finish()
        except OSError:
            pass

    def log_message(self, *args):
        pass


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32
    address_family = socket.AF_INET6

    def server_bind(self):
        self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        super().server_bind()


class Server4(Server):
    address_family = socket.AF_INET
    server_bind = ThreadingHTTPServer.server_bind


def start(log, port=PORT, inside=INSIDE, file=LEVEL):
    volume = Volume(log, inside, file)
    handler = type("Front", (Front,), {"volume": volume})
    try:
        server = Server(("", port), handler)
    except OSError:  # no IPv6 here
        server = Server4(("", port), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=volume.follow, daemon=True).start()
    threading.Thread(target=volume.keep_telling, daemon=True).start()
    volume.server = server
    return volume
