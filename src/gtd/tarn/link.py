"""The SSH link to tarn: one per run, opened on first use.

    httpx ─► unix socket in a 0700 folder ─► ssh -N -L ─► 127.0.0.1:4747

No TCP port opens on this machine, so nothing else here can reach tarn. Host
key checks are left as the user has them. What ssh prints is thrown away: it
can name the host.
"""

from __future__ import annotations

import atexit
import contextlib
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import click

from gtd import backend


REMOTE = '127.0.0.1:4747'
CONNECT_TIMEOUT_S = 10
OPEN_TIMEOUT_S = 20.0
CLOSE_TIMEOUT_S = 5.0
_POLL_S = 0.05
FAILURE_HOLDS_S = 3.0

_NAME = r'[A-Za-z0-9_][A-Za-z0-9._-]*'
_HOST = re.compile(rf'(?:{_NAME}@)?{_NAME}')
_KEEPER = Path(__file__).with_name('keeper.py')


class TarnError(click.ClickException):
    """Tarn could not do it. Never holds a reply, item text or the host."""


def checked_host(host: str) -> str:
    """The host, or an error: it becomes an argument to `ssh`."""
    if not _HOST.fullmatch(host):
        msg = (
            'That is not a usable SSH host. Use a host name, an alias from '
            'your SSH config, or user@host.'
        )
        raise TarnError(msg)
    return host


def find_ssh() -> str:
    found = shutil.which('ssh')
    if found is None:
        msg = 'The `ssh` command was not found. Install OpenSSH first.'
        raise TarnError(msg)
    return found


def ssh_command(ssh: str, host: str, socket_path: Path) -> list[str]:
    return [
        ssh,
        '-N',
        '-T',
        '-a',
        '-x',
        '-o',
        'BatchMode=yes',
        '-o',
        'ExitOnForwardFailure=yes',
        '-o',
        f'ConnectTimeout={CONNECT_TIMEOUT_S}',
        '-o',
        'ServerAliveInterval=15',
        '-o',
        'ServerAliveCountMax=2',
        # A shared master connection would keep the forward open after we go.
        '-o',
        'ControlMaster=no',
        '-o',
        'ControlPath=none',
        '-L',
        f'{socket_path}:{REMOTE}',
        '--',
        checked_host(host),
    ]


def refuse_other_forwards(ssh: str, host: str) -> None:
    """The user's SSH settings may add forwards of their own to this host.

    Those would open ports, and one that is in use would end our link.
    """
    command = [ssh, '-G', '--', checked_host(host)]
    try:
        found = subprocess.run(  # noqa: S603
            command,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            errors='replace',
            check=False,
            timeout=CONNECT_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        msg = 'Reading your SSH settings took too long.'
        raise TarnError(msg) from None
    keys = {line.split(' ')[0].lower() for line in found.stdout.splitlines()}
    if keys & {'localforward', 'remoteforward', 'dynamicforward'}:
        msg = (
            'Your SSH settings for that host open port forwards of their own '
            '(LocalForward, RemoteForward or DynamicForward). '
            'Use a host alias without them.'
        )
        raise TarnError(msg)


class Tunnel:
    """One running `ssh`, and the socket it listens on."""

    def __init__(self, host: str) -> None:
        ssh = find_ssh()
        refuse_other_forwards(ssh, host)
        self.folder = Path(tempfile.mkdtemp(prefix='gtd-tarn-'))
        self.socket_path = self.folder / 's'
        command = ssh_command(ssh, host, self.socket_path)
        self._keeper = subprocess.Popen(  # noqa: S603
            [sys.executable, '-I', str(_KEEPER), str(self.folder), *command],
            stdin=subprocess.PIPE,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            # Ctrl+C in a prompt must cancel the prompt, not the link.
            start_new_session=True,
        )
        try:
            self._wait_until_open()
        except BaseException:
            self.close()
            raise

    def _answers(self) -> bool:
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(self.socket_path))
            except OSError:
                return False
        return True

    def _wait_until_open(self) -> None:
        deadline = time.monotonic() + OPEN_TIMEOUT_S
        while not self._answers():
            if self.ended() or time.monotonic() > deadline:
                msg = (
                    'Could not open the SSH link to tarn. Check that you can '
                    'log in with `ssh` yourself, without a password prompt.'
                )
                raise TarnError(msg)
            time.sleep(_POLL_S)

    def ended(self, within: float = 0) -> bool:
        """Has `ssh` stopped, now or in the next `within` seconds?"""
        if within:
            with contextlib.suppress(subprocess.TimeoutExpired):
                self._keeper.wait(within)
        return self._keeper.poll() is not None

    def close(self) -> None:
        if self._keeper.stdin is not None:
            with contextlib.suppress(OSError):
                self._keeper.stdin.close()
        try:
            self._keeper.wait(CLOSE_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(self._keeper.pid, signal.SIGKILL)
            self._keeper.wait()
        shutil.rmtree(self.folder, ignore_errors=True)


class _Link:
    """The process's one tunnel."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tunnel: Tunnel | None = None
        self._closes_at_exit = False
        self._failure: tuple[float, str] | None = None
        # Set while testing a host that isn't in the settings yet.
        self.host: str | None = None

    def tunnel(self) -> Tunnel:
        asked = time.monotonic()
        with self._lock:
            if self._tunnel is None:
                self._raise_recent_failure(asked)
                try:
                    self._tunnel = Tunnel(self.host or backend.tarn_host())
                except TarnError as error:
                    self._failure = (time.monotonic(), error.message)
                    raise
                if not self._closes_at_exit:
                    atexit.register(self.close)
                    self._closes_at_exit = True
            return self._tunnel

    def _raise_recent_failure(self, asked: float) -> None:
        """Every tab asks at once: one failed try must answer them all."""
        if self._failure is None:
            return
        failed_at, message = self._failure
        if failed_at > asked - FAILURE_HOLDS_S:
            raise TarnError(message)

    def drop(self, broken: Tunnel) -> None:
        """Forget a dead tunnel, unless another thread already replaced it."""
        with self._lock:
            if self._tunnel is broken:
                self._tunnel = None
                broken.close()

    def close(self) -> None:
        with self._lock:
            if self._tunnel is not None:
                self._tunnel.close()
                self._tunnel = None


link = _Link()
