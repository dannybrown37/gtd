"""Runs `ssh` for one gtd process, and never outlives it.

    gtd ──pipe──► keeper ──► ssh -N -L ...

A child process, not a thread or an exit hook: gtd holds the other end of
stdin, and the system closes that however gtd ends, `kill -9` included. Then
this stops `ssh` and removes the socket's folder. Standard library only.
"""

import os
import shutil
import signal
import subprocess
import sys
import threading


def main() -> None:
    folder, *command = sys.argv[1:]
    ssh = subprocess.Popen(command, stdin=subprocess.DEVNULL)  # noqa: S603
    signal.signal(signal.SIGTERM, lambda *_: ssh.terminate())

    def stop_with_gtd() -> None:
        os.read(0, 1)
        ssh.terminate()
        try:
            ssh.wait(3)
        except subprocess.TimeoutExpired:
            ssh.kill()

    threading.Thread(target=stop_with_gtd, daemon=True).start()
    ssh.wait()
    shutil.rmtree(folder, ignore_errors=True)
    os._exit(0)


if __name__ == '__main__':
    main()
