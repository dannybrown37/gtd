"""Stands in for `ssh -N -L <socket>:<host>:<port>`: a local relay.

Takes the real command line, but forwards to FAKE_SSH_PORT on this machine
instead of a server. With no port it only accepts and hangs up.
"""

import contextlib
import os
import socket
import sys
import threading


def _pump(source: socket.socket, target: socket.socket) -> None:
    with contextlib.suppress(OSError):
        while data := source.recv(65536):
            target.sendall(data)
    with contextlib.suppress(OSError):
        target.shutdown(socket.SHUT_WR)


def _relay(inside: socket.socket, port: int) -> None:
    with inside, socket.create_connection(('127.0.0.1', port)) as outside:
        back = threading.Thread(target=_pump, args=(outside, inside))
        back.start()
        _pump(inside, outside)
        back.join()


def main() -> None:
    if '-G' in sys.argv:
        print('hostname secret-host')
        print(os.environ.get('FAKE_SSH_CONFIG', 'clearallforwardings no'))
        return
    if os.environ.get('FAKE_SSH_FAILS'):
        print('ssh: could not reach secret-host', file=sys.stderr)
        sys.exit(255)
    forward = sys.argv[sys.argv.index('-L') + 1]
    port = int(os.environ.get('FAKE_SSH_PORT', '0'))
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as server:
        server.bind(forward.split(':')[0])
        server.listen()
        while True:
            inside, _ = server.accept()
            if port:
                threading.Thread(
                    target=_relay, args=(inside, port), daemon=True
                ).start()
            else:
                inside.close()


if __name__ == '__main__':
    main()
