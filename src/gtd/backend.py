"""Where the data lives: Notion (the default) or tarn. The one switch.

A function that reads or writes data is written once for Notion and marked
`@switched`. In tarn mode the same call runs its twin in `gtd.tarn`, so no
caller asks which one is in use. Where the two *rules* differ rather than the
transport, the difference is a named field on `Rules`.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import wraps
from importlib import import_module
from typing import TYPE_CHECKING, Any, cast

import click

from gtd.notion import config

if TYPE_CHECKING:
    from collections.abc import Callable, Mapping


NOTION = 'notion'
TARN = 'tarn'
BACKENDS = (NOTION, TARN)

BACKEND_ENV = 'GTD_BACKEND'
TARN_HOST_ENV = 'GTD_TARN_HOST'

# Every switched function, as (Notion function, tarn module, tarn name).
SWITCHED: list[tuple[Callable[..., object], str, str]] = []


class BackendError(click.ClickException):
    """A setting is wrong, or this action has no place in the chosen backend.

    A `ClickException`, so every command prints it as one plain line.
    """


@dataclass(frozen=True)
class Rules:
    """Where the two projects disagree about GTD itself."""

    # What an error message calls it.
    title: str = 'Notion'
    # Inbox: only an active item needs a context and a step, and a success
    # condition is optional.
    quick_triage: bool = False
    # Contexts, areas and list categories are a stored list that can be
    # edited. In tarn they are whatever the items use.
    options_editable: bool = True
    # Capture files "@Sam: ..." as a Current Project at once.
    capture_files_agendas: bool = True
    # The review looks at live projects and incubating ones separately.
    review_splits_projects: bool = False
    done_label: str = 'Mark done (moves to trash)'
    done_question: str = 'Delete'
    done_result: str = 'deleted'
    extra_cadences: Mapping[str, int] = field(default_factory=dict)


NOTION_RULES = Rules()
TARN_RULES = Rules(
    title='Tarn',
    quick_triage=True,
    options_editable=False,
    capture_files_agendas=False,
    review_splits_projects=True,
    done_label='Mark done',
    done_question='Mark done',
    done_result='done',
    extra_cadences={'monthly': 30, 'yearly': 365},
)


def stored_settings() -> dict[str, Any]:
    """The config file, or a plain error if it can't be read as one."""
    try:
        stored = config.load_config()
    except ValueError:
        stored = None
    if not isinstance(stored, dict):
        msg = 'The gtd config file is not valid JSON. Fix it and try again.'
        raise BackendError(msg)
    return stored


def _setting(env: str, key: str) -> object:
    """The env var if it is set, else the config file's value."""
    from_env = os.environ.get(env, '').strip()
    if from_env:
        return from_env
    return stored_settings().get(key)


def current() -> str:
    """`notion` or `tarn`. Anything else is an error, never a fall back."""
    value = _setting(BACKEND_ENV, 'backend')
    if value is None:
        return NOTION
    if value not in BACKENDS:
        msg = (
            f'Unknown backend in {BACKEND_ENV} or the config file. '
            f'Use one of: {", ".join(BACKENDS)}.'
        )
        raise BackendError(msg)
    return str(value)


def tarn_host() -> str:
    """The SSH host from the settings, checked before anything uses it."""
    from gtd.tarn.link import checked_host

    host = stored_tarn_host()
    if host is None:
        msg = 'No tarn host set. Run: gtd config backend tarn --host my-server'
        raise BackendError(msg)
    return checked_host(host)


def stored_tarn_host() -> str | None:
    """The host already set, if any, for a command that can ask for one."""
    host = _setting(TARN_HOST_ENV, 'tarn_host')
    return host if isinstance(host, str) and host else None


def rules() -> Rules:
    return TARN_RULES if current() == TARN else NOTION_RULES


def check() -> None:
    """Fail now, in plain words, rather than on the first screen."""
    if current() == TARN:
        tarn_host()


def refuse_tarn(what: str) -> None:
    """Stop here in tarn mode: `what` only works with Notion."""
    if current() == TARN:
        msg = f'{what} works with Notion only, and gtd is set to use tarn.'
        raise BackendError(msg)


def require_editable_options() -> None:
    if not rules().options_editable:
        msg = (
            'Tarn has no stored list of contexts, areas or list categories. '
            'One exists while an item uses it, so set it on an item instead.'
        )
        raise BackendError(msg)


def switched[**P, R](
    module: str, name: str | None = None
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """Run `gtd.tarn.<module>.<name>` instead when tarn is the backend."""

    def mark(notion: Callable[P, R]) -> Callable[P, R]:
        twin = name or str(getattr(notion, '__name__', ''))
        SWITCHED.append((notion, module, twin))

        @wraps(notion)
        def call(*args: P.args, **kwargs: P.kwargs) -> R:
            if current() == NOTION:
                return notion(*args, **kwargs)
            tarn = import_module(f'gtd.tarn.{module}')
            # Same signature: `test_backend.py` compares every pair.
            run = cast('Callable[P, R]', getattr(tarn, twin))
            return run(*args, **kwargs)

        return call

    return mark
