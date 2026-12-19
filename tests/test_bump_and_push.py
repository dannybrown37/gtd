"""Guards on `scripts/bump_and_push.sh`, the release step of CI.

Three merges seconds apart once left a published tag whose bump commit never
reached `main`, which blocked every later release.

Runs the real script, git and commitizen against a throwaway remote.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / 'scripts' / 'bump_and_push.sh'

PYPROJECT = """\
[project]
name = "demo"
version = "0.1.0"
requires-python = ">=3.12"

[tool.commitizen]
name = "cz_conventional_commits"
version_provider = "pep621"
tag_format = "v$version"
major_version_zero = true
update_changelog_on_bump = true
"""


class ReleaseSandbox:
    """A bare `origin` plus the clone that merges land from."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.env = {
            **{
                k: v for k, v in os.environ.items() if not k.startswith('GIT_')
            },
            'GIT_CONFIG_GLOBAL': os.devnull,
            'GIT_CONFIG_NOSYSTEM': '1',
            'GIT_AUTHOR_NAME': 'Demo',
            'GIT_AUTHOR_EMAIL': 'demo@example.com',
            'GIT_COMMITTER_NAME': 'Demo',
            'GIT_COMMITTER_EMAIL': 'demo@example.com',
        }
        self.bare = root / 'origin.git'
        self.dev = root / 'dev'
        self.git(root, 'init', '-q', '--bare', '-b', 'main', str(self.bare))
        self.git(root, 'clone', '-q', str(self.bare), str(self.dev))
        self.git(self.dev, 'checkout', '-q', '-B', 'main')
        (self.dev / 'pyproject.toml').write_text(PYPROJECT)
        self.run(self.dev, 'uv', 'lock', '-q')
        self.git(self.dev, 'add', '.')
        self.git(self.dev, 'commit', '-qm', 'chore: start')
        self.git(self.dev, 'tag', 'v0.1.0')
        self.git(self.dev, 'push', '-q', 'origin', 'main', 'v0.1.0')

    def run(self, cwd: Path, *cmd: str) -> str:
        return subprocess.run(  # noqa: S603
            cmd,
            cwd=cwd,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def git(self, cwd: Path, *args: str) -> str:
        return self.run(cwd, 'git', *args)

    def merge(self, message: str) -> str:
        self.git(self.dev, 'commit', '-q', '--allow-empty', '-m', message)
        self.git(self.dev, 'push', '-q', 'origin', 'main')
        return self.git(self.dev, 'rev-parse', 'HEAD')

    def checkout(self, sha: str) -> Path:
        runner = self.root / f'runner-{sha[:7]}'
        self.git(self.root, 'clone', '-q', str(self.bare), str(runner))
        self.git(runner, 'checkout', '-q', '-B', 'main', sha)
        return runner

    def release(self, runner: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(  # noqa: S603
            [str(SCRIPT), 'main'],
            cwd=runner,
            env=self.env,
            check=False,
            capture_output=True,
            text=True,
        )

    def tags(self) -> list[str]:
        return self.git(self.bare, 'tag').splitlines()

    def file_on_main(self, name: str) -> str:
        return self.git(self.bare, 'show', f'main:{name}')


@pytest.fixture
def sandbox(tmp_path: Path) -> ReleaseSandbox:
    return ReleaseSandbox(tmp_path)


def assert_released(sandbox: ReleaseSandbox, version: str) -> None:
    tag = sandbox.git(sandbox.bare, 'rev-parse', f'v{version}')
    assert tag == sandbox.git(sandbox.bare, 'rev-parse', 'main')
    assert f'version = "{version}"' in sandbox.file_on_main('pyproject.toml')
    assert f'version = "{version}"' in sandbox.file_on_main('uv.lock')


@pytest.mark.parametrize(
    'order',
    [(0, 1, 2), (0, 2, 1), (2, 1, 0)],
    ids=['in-order', 'as-on-2026-12-19', 'reversed'],
)
def test_close_merges_release_once(
    sandbox: ReleaseSandbox,
    order: tuple[int, ...],
) -> None:
    shas = [
        sandbox.merge(message)
        for message in ('fix: one', 'ci: two', 'ci: three')
    ]

    for index in order:
        result = sandbox.release(sandbox.checkout(shas[index]))
        assert result.returncode == 0, result.stderr

    assert sandbox.tags() == ['v0.1.0', 'v0.1.1']
    assert_released(sandbox, '0.1.1')


def test_merge_landing_mid_bump_leaves_no_stray_tag(
    sandbox: ReleaseSandbox,
) -> None:
    runner = sandbox.checkout(sandbox.merge('fix: one'))
    hook = runner / '.git' / 'hooks' / 'post-commit'
    hook.write_text(
        '#!/bin/sh\n'
        'unset $(git rev-parse --local-env-vars)\n'
        f'cd "{sandbox.dev}" || exit\n'
        'git commit -q --allow-empty -m "fix: two"\n'
        'git push -q origin main\n',
    )
    hook.chmod(0o755)

    result = sandbox.release(runner)

    assert result.returncode == 0, result.stderr
    assert sandbox.tags() == ['v0.1.0']

    tip = sandbox.git(sandbox.bare, 'rev-parse', 'main')
    assert sandbox.release(sandbox.checkout(tip)).returncode == 0
    assert_released(sandbox, '0.1.1')


def test_refused_push_fails_the_job_and_leaves_no_tag(
    sandbox: ReleaseSandbox,
) -> None:
    runner = sandbox.checkout(sandbox.merge('fix: one'))
    hook = sandbox.bare / 'hooks' / 'update'
    hook.write_text('#!/bin/sh\n[ "$1" != refs/heads/main ]\n')
    hook.chmod(0o755)

    assert sandbox.release(runner).returncode != 0
    assert sandbox.tags() == ['v0.1.0']


def test_nothing_to_release_is_a_clean_no_op(sandbox: ReleaseSandbox) -> None:
    sha = sandbox.merge('ci: nothing users see')

    assert sandbox.release(sandbox.checkout(sha)).returncode == 0
    assert sandbox.tags() == ['v0.1.0']
    assert sandbox.git(sandbox.bare, 'rev-parse', 'main') == sha
