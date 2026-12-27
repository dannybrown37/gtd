"""The SSH link, run for real against a stand-in `ssh`."""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import textwrap
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from gtd.tarn import link

from tests.conftest import SshBlockedError


FAKE_SSH = Path(__file__).with_name('fake_ssh.py')
SRC = Path(link.__file__).parents[2]


@pytest.fixture
def fake_ssh(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    script = tmp_path / 'ssh'
    script.write_text(
        f'#!/bin/sh\necho $$ > {tmp_path}/pid\n'
        f'exec {sys.executable} {FAKE_SSH} "$@"\n'
    )
    script.chmod(0o755)
    monkeypatch.setattr(link, 'find_ssh', lambda: str(script))
    return tmp_path / 'pid'


def _gone(pid: int, folder: Path) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return not folder.exists()
    return False


def _wait_gone(pid: int, folder: Path) -> None:
    deadline = time.monotonic() + 10
    while not _gone(pid, folder):
        assert time.monotonic() < deadline, 'ssh or its folder was left behind'
        time.sleep(0.02)


@pytest.mark.parametrize(
    'host',
    ['my-server', 'me@my-server', 'my.server.example', '192.0.2.7', 'a_b'],
)
def test_usable_hosts(host):
    assert link.checked_host(host) == host


@pytest.mark.parametrize(
    'host',
    [
        '-oProxyCommand=x',
        'me@-oProxyCommand=x',
        '-l@my-server',
        '',
        'a b',
        'a;b',
        'a$(b)',
        'a/b',
        'a\n',
        'a:22',
        'a@b@c',
        '@a',
        'a@',
        'ssh://a',
    ],
)
def test_unusable_hosts_are_refused_without_repeating_them(host):
    with pytest.raises(link.TarnError) as caught:
        link.ssh_command('ssh', host, Path('/tmp/s'))  # noqa: S108
    if host:
        assert host not in str(caught.value).split()


def test_the_command_is_strict_and_opens_no_tcp_port():
    command = link.ssh_command('ssh', 'my-server', Path('/run/x/s'))
    assert command[-2:] == ['--', 'my-server']
    assert command[command.index('-L') + 1] == '/run/x/s:127.0.0.1:4747'
    options = set(command)
    assert {'BatchMode=yes', 'ExitOnForwardFailure=yes'} <= options
    assert 'ConnectTimeout=10' in options
    assert not any(
        'HostKey' in part or 'KnownHosts' in part for part in command
    )


def test_the_suite_cannot_start_the_real_ssh():
    with pytest.raises(SshBlockedError):
        link.Tunnel('my-server')


def test_a_missing_ssh_is_a_plain_error(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(shutil, 'which', lambda _name: None)
    with pytest.raises(link.TarnError, match='Install OpenSSH'):
        link.find_ssh()


def test_it_opens_in_a_private_folder_and_closes_clean(fake_ssh: Path):
    tunnel = link.Tunnel('my-server')
    assert stat.S_IMODE(tunnel.folder.stat().st_mode) == 0o700
    assert tunnel.socket_path.is_socket()
    assert not tunnel.ended()
    pid = int(fake_ssh.read_text())
    tunnel.close()
    assert _gone(pid, tunnel.folder)


@pytest.mark.usefixtures('fake_ssh')
def test_a_failed_login_says_so_without_sshs_words(monkeypatch, capfd):
    monkeypatch.setenv('FAKE_SSH_FAILS', '1')
    with pytest.raises(link.TarnError, match='Could not open') as caught:
        link.Tunnel('my-server')
    shown = str(caught.value) + ''.join(capfd.readouterr())
    assert 'secret-host' not in shown
    assert 'my-server' not in shown


def test_one_link_is_shared_and_a_dead_one_is_replaced(
    fake_ssh: Path, monkeypatch
):
    monkeypatch.setenv('GTD_BACKEND', 'tarn')
    monkeypatch.setenv('GTD_TARN_HOST', 'my-server')
    shared = link._Link()  # noqa: SLF001
    first = shared.tunnel()
    assert shared.tunnel() is first
    os.kill(int(fake_ssh.read_text()), signal.SIGKILL)
    assert first.ended(within=5)
    shared.drop(first)
    second = shared.tunnel()
    assert second is not first
    # A second thread that also saw the first one die.
    shared.drop(first)
    assert shared.tunnel() is second
    shared.close()
    shared.close()
    assert not second.folder.exists()


@pytest.mark.parametrize(
    'ending', [signal.SIGKILL, signal.SIGTERM, signal.SIGHUP, None]
)
def test_ssh_ends_however_gtd_ends(fake_ssh: Path, tmp_path: Path, ending):
    program = textwrap.dedent(f"""
        import sys, time
        from gtd.tarn import link
        link.find_ssh = lambda: {str(tmp_path / 'ssh')!r}
        tunnel = link.link.tunnel()
        print(tunnel.folder, flush=True)
        if {ending is None}:
            sys.exit(3)
        time.sleep(60)
    """)
    gtd = subprocess.Popen(  # noqa: S603
        [sys.executable, '-c', program],
        stdout=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            'PYTHONPATH': str(SRC),
            'GTD_BACKEND': 'tarn',
            'GTD_TARN_HOST': 'my-server',
        },
    )
    assert gtd.stdout is not None
    folder = Path(gtd.stdout.readline().strip())
    pid = int(fake_ssh.read_text())
    if ending is not None:
        gtd.send_signal(ending)
    gtd.wait(10)
    gtd.stdout.close()
    _wait_gone(pid, folder)


@pytest.mark.parametrize('ending', [signal.SIGHUP, signal.SIGTERM])
def test_a_closed_terminal_leaves_no_text_on_disk(tmp_path: Path, ending):
    editor = tmp_path / 'editor'
    editor.write_text('#!/bin/sh\necho "$1"\nexec sleep 60\n')
    editor.chmod(0o755)
    gtd = subprocess.Popen(
        [sys.executable, '-c', 'from gtd.ui import edit_text; edit_text("x")'],
        stdout=subprocess.PIPE,
        text=True,
        env={**os.environ, 'PYTHONPATH': str(SRC), 'EDITOR': str(editor)},
    )
    assert gtd.stdout is not None
    opened = Path(gtd.stdout.readline().strip())
    assert stat.S_IMODE(opened.stat().st_mode) == 0o600
    gtd.send_signal(ending)
    gtd.wait(10)
    gtd.stdout.close()
    assert not opened.exists()


@pytest.mark.parametrize(
    'setting',
    [
        'localforward 8080 [localhost]:8080',
        'remoteforward 8080 [localhost]:8080',
        'dynamicforward 1080',
    ],
)
@pytest.mark.usefixtures('fake_ssh')
def test_a_host_with_forwards_of_its_own_is_refused(monkeypatch, setting):
    monkeypatch.setenv('FAKE_SSH_CONFIG', setting)
    with pytest.raises(link.TarnError, match='alias without them') as caught:
        link.Tunnel('my-server')
    assert 'secret-host' not in str(caught.value)


def test_one_failed_try_answers_everyone_who_was_waiting(monkeypatch):
    monkeypatch.setenv('GTD_BACKEND', 'tarn')
    monkeypatch.setenv('GTD_TARN_HOST', 'my-server')
    tries: list[str] = []

    def fail(host: str) -> None:
        tries.append(host)
        time.sleep(0.1)
        msg = 'no link'
        raise link.TarnError(msg)

    monkeypatch.setattr(link, 'Tunnel', fail)
    shared = link._Link()  # noqa: SLF001

    def ask(_n: int) -> str:
        with pytest.raises(link.TarnError) as caught:
            shared.tunnel()
        return caught.value.message

    with ThreadPoolExecutor(8) as pool:
        assert set(pool.map(ask, range(8))) == {'no link'}
    assert len(tries) == 1
    monkeypatch.setattr(link, 'FAILURE_HOLDS_S', 0)
    ask(0)
    assert len(tries) == 2
