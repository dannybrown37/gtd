"""Weekly review state, kept by tarn and shared with its own review screen.

Tarn stores the numbers of the ticked steps, so gtd shows tarn's steps in
tarn's order. A review stays open until it is completed or reset.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date
from typing import Any

from gtd.tarn.api import TarnError, call
from gtd.untyped import text_or_none


REVIEW_STEPS: list[tuple[str, str]] = [
    ('Process Inbox', 'triage'),
    ('Review Current Projects', 'projects'),
    ('Review Waiting For', 'waiting'),
    ('Review Incubation', 'incubation'),
    ('Review Someday/Maybe', 'someday'),
    ('Review Horizons of Focus', 'areas'),
    ('Review Calendar (Past & Upcoming)', 'manual'),
    ("Plan Next Week's Priorities", 'manual'),
]


@dataclass(frozen=True)
class State:
    done: tuple[int, ...] = ()
    last_completed: str | None = None
    started_at: str | None = None


# What the reminder row shows. It is drawn on the UI thread, which must not
# wait for the network, so a worker fills this in first.
_shown: State | None = None


def _parse(reply: dict[str, Any]) -> State:
    done = reply.get('done')
    return State(
        done=tuple(
            n for n in done if isinstance(n, int) and not isinstance(n, bool)
        )
        if isinstance(done, list)
        else (),
        last_completed=text_or_none(reply.get('lastCompleted')),
        started_at=text_or_none(reply.get('startedAt')),
    )


def _read() -> State:
    global _shown  # noqa: PLW0603
    _shown = _parse(call('GET', '/api/gtd/review'))
    return _shown


def _write(state: State) -> None:
    global _shown  # noqa: PLW0603
    body = {
        'done': list(state.done),
        'lastCompleted': state.last_completed,
        'startedAt': state.started_at,
    }
    _shown = _parse(call('PUT', '/api/gtd/review', body=body))


def remote_base() -> tuple[str, str] | None:
    """Never the gtd API server: tarn's state stays in tarn."""
    return None


def review_steps() -> list[tuple[str, str]]:
    return REVIEW_STEPS


def refresh_review_state() -> None:
    global _shown  # noqa: PLW0603
    try:
        _read()
    except TarnError:
        # The list next to it reports the same failure.
        _shown = _shown or State()


def get_weekly_habit_date(key: str) -> str | None:  # noqa: ARG001
    if _shown is None:
        refresh_review_state()
    last = _shown.last_completed if _shown else None
    return last[:10] if bool(last) else None


def set_weekly_habit_date(key: str) -> None:  # noqa: ARG001
    """Done for this week, which also clears the ticks, as in tarn."""
    _write(State(last_completed=date.today().isoformat()))


def load_review_state(num_steps: int) -> list[bool]:
    done = _read().done
    return [i in done for i in range(num_steps)]


def save_review_state(steps_done: list[bool]) -> None:
    state = _read()
    _write(
        replace(
            state,
            done=tuple(i for i, done in enumerate(steps_done) if done),
            started_at=state.started_at or date.today().isoformat(),
        )
    )


def set_review_step(index: int, *, done: bool) -> list[bool]:
    steps = load_review_state(len(REVIEW_STEPS))
    if not 0 <= index < len(steps):
        msg = f'step index {index} out of range 0..{len(steps) - 1}'
        raise IndexError(msg)
    steps[index] = done
    save_review_state(steps)
    return steps


def reset_review_state() -> None:
    _write(replace(_read(), done=(), started_at=None))
