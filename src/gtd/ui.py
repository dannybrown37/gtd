"""fzf helpers, prompts, and formatting shared across CLI commands."""

import os
import shutil
import signal
import subprocess
import tempfile
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Literal, NoReturn, overload

from iterfzf import BUNDLED_EXECUTABLE

__all__ = [
    'PREVIEW_ENV_VAR',
    'CancelAction',
    'edit_text',
    'fzf_on_a_list',
    'pause',
    'prompt_input',
]


FZF_CTRL_C_CODE = 130

# Prefer a system fzf (picks up the user's own config/theme/version) and
# fall back to the binary iterfzf bundles, so `uv tool install gtd-tui`
# works without requiring a separate fzf install.
FZF_EXECUTABLE = shutil.which('fzf') or str(BUNDLED_EXECUTABLE)

# fzf expands `{}`/`{q}`/`{fzf:prompt}` inside --preview before handing it to
# the shell, so no quoting of item text in the template is safe. Notion text
# reaches the preview pane through the environment instead.
PREVIEW_ENV_VAR = 'GTD_FZF_PREVIEW'
_PREVIEW_FROM_ENV = f'printf \'%s\\n\' "${PREVIEW_ENV_VAR}"'


@overload
def fzf_on_a_list(
    items: list[str],
    *,
    multiple: Literal[True],
    prompt: str = '',
    preview: str | None = None,
    preview_text: str | None = None,
) -> list[str] | None: ...


@overload
def fzf_on_a_list(
    items: list[str],
    *,
    multiple: Literal[False] = False,
    prompt: str = '',
    preview: str | None = None,
    preview_text: str | None = None,
) -> str | None: ...


def fzf_on_a_list(
    items: list[str],
    *,
    multiple: bool = False,
    prompt: str = '',
    preview: str | None = None,
    preview_text: str | None = None,
) -> str | list[str] | None:
    """Run fzf on a list of strings.

    `preview` is an fzf command template and must not contain item text;
    pass static text to show in the preview pane as `preview_text`.
    """
    prompt = f'{prompt}: ' if prompt and not prompt.endswith(': ') else prompt
    if multiple:
        cmd = [
            FZF_EXECUTABLE,
            '-m',
            '--prompt',
            f'{prompt}Shift+Tab to unselect > ',
        ]
    else:
        cmd = [FZF_EXECUTABLE, '--prompt', prompt]
    env = None
    if preview_text is not None:
        preview = _PREVIEW_FROM_ENV
        env = {**os.environ, PREVIEW_ENV_VAR: preview_text}
    if preview is not None:
        cmd.extend(['--preview', preview, '--preview-window', 'up:wrap'])
    result = subprocess.run(  # noqa: S603
        cmd,
        input='\n'.join(items),
        stdout=subprocess.PIPE,
        text=True,
        check=False,
        env=env,
    )
    if result.returncode == FZF_CTRL_C_CODE:
        raise CancelAction
    if not multiple:
        return result.stdout.strip() or None
    return [item.strip() for item in result.stdout.split('\n') if item.strip()]


@contextmanager
def _exit_on_hangup() -> Generator[None]:
    """Turn a closed terminal into `SystemExit`, so `finally` still runs."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def leave(number: int, _frame: object) -> NoReturn:
        raise SystemExit(128 + number)

    before = {
        number: signal.signal(number, leave)
        for number in (signal.SIGHUP, signal.SIGTERM)
    }
    try:
        yield
    finally:
        for number, handler in before.items():
            signal.signal(number, handler)


def edit_text(text: str, *flags: str) -> str:
    """Open $EDITOR on `text` and return what was saved.

    The file is 0600 (`mkstemp`) and goes away whatever the editor does.
    """
    fd, name = tempfile.mkstemp(suffix='.md')
    path = Path(name)
    try:
        with _exit_on_hangup():
            with os.fdopen(fd, 'w') as f:
                f.write(text)
            editor = os.environ.get('EDITOR', 'nvim')
            subprocess.run([editor, *flags, name], check=False)  # noqa: S603
            return path.read_text()
    finally:
        path.unlink(missing_ok=True)


def pause(label: str = 'Press Enter to go back to menu...') -> None:
    try:
        input(f'\n{label}')
    except KeyboardInterrupt:
        print()


class CancelAction(Exception):  # noqa: N818
    """Raised when user presses Ctrl+C to abort the current action."""


def prompt_input(label: str) -> str | None:
    """Like input() but Ctrl+C raises CancelAction to return to menu."""
    try:
        return input(label).strip()
    except KeyboardInterrupt:
        print()
        raise CancelAction from None
