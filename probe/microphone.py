"""Runs on the computer that has the microphone: opens the sender's calibration page.

A browser gives the microphone only to an https page or to this computer's own pages. So this passes
http://localhost on to the sender, and does nothing else. It is for this computer only.
"""

import socket
import sys
import threading
import webbrowser

PORT = 8093


def copy(source, target):
    try:
        while data := source.recv(65536):
            target.sendall(data)
    except OSError:
        pass
    try:
        target.shutdown(socket.SHUT_WR)
    except OSError:
        pass


def serve(connection, address):
    with connection:
        try:
            sender = socket.create_connection(address, 5)
        except OSError as error:
            return print(f"{address[0]}:{address[1]} doesn't answer: {error}", flush=True)
        with sender:
            sender.settimeout(None)
            threading.Thread(target=copy, args=(connection, sender), daemon=True).start()
            copy(sender, connection)


def main():
    if len(sys.argv) != 2:
        sys.exit("The sender's address is missing, e.g. 192.168.1.20:8091")
    host, _, port = sys.argv[1].partition(":")
    server = socket.create_server(("127.0.0.1", PORT))
    print(f"http://localhost:{PORT}/calibration\nCtrl-C to stop", flush=True)
    webbrowser.open(f"http://localhost:{PORT}/calibration")
    try:
        while True:
            connection, _ = server.accept()
            threading.Thread(target=serve, args=(connection, (host, int(port or 8091))), daemon=True).start()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
