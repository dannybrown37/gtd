"""This repo is public: no tracked file may hold a private network address."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).parent.parent

# Tailscale names, and the shared range its addresses are in, 100.64/10.
PRIVATE = re.compile(
    r'[a-z0-9-]+\.ts\.net\b'
    r'|(?<![\d.])100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])(?:\.\d{1,3}){2}(?![\d.])',
    re.IGNORECASE,
)


@pytest.mark.parametrize(
    ('text', 'private'),
    [
        ('box.tail0000' + '.ts.' + 'net', True),
        ('100.' + '64.0.1', True),
        ('100.' + '127.255.254', True),
        ('100.' + '63.0.1', False),
        ('100.' + '128.0.1', False),
        ('my-server', False),
    ],
)
def test_the_pattern(text, private):
    assert bool(PRIVATE.search(text)) is private


def test_no_tracked_file_holds_a_private_address():
    listed = subprocess.run(
        [  # noqa: S607
            'git',
            'ls-files',
            '-z',
            '--cached',
            '--others',
            '--exclude-standard',
        ],
        cwd=ROOT,
        capture_output=True,
        check=True,
        text=True,
    ).stdout
    # Names only: the address itself must not land in a CI log.
    found = [
        name
        for name in listed.split('\0')
        if name
        and (ROOT / name).is_file()
        and PRIVATE.search((ROOT / name).read_text(errors='ignore'))
    ]
    assert found == []
