"""The tarn twin of each `@switched` function that reads or writes items.

Tarn's own endpoints do the work, so its rules apply: what Done writes, how a
recurring item moves, which defaults triage fills in.
"""

from __future__ import annotations

import contextlib
import shlex
import socketserver
import sys
import tempfile
import threading
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Never, override

from gtd import backend
from gtd.notion.log import _is_recurring
from gtd.notion.models import ProjectEntry, parse_steps
from gtd.notion.schema import STATUSES
from gtd.tarn.api import (
    GTD_FOLDER,
    TarnConflictError,
    TarnError,
    TarnGoneError,
    call,
    is_gtd_note,
)
from gtd.untyped import text_or_none

if TYPE_CHECKING:
    from collections.abc import Generator


# `build_property_update` argument → tarn's frontmatter key.
_KEYS = {
    'name': 'title',
    'status': 'status',
    'context': 'context',
    'list_category': 'list_category',
    'area': 'area',
    'next_step': 'next_step',
    'success_condition': 'success',
    'due_date': 'due',
    'follow_up_date': 'follow_up',
}

# `build_property_update` argument → the name tarn's triage gives it.
_ANSWERS = {
    'status': 'status',
    'context': 'context',
    'list_category': 'listCategory',
    'area': 'area',
    'next_step': 'nextStep',
    'success_condition': 'success',
    'due_date': 'due',
    'follow_up_date': 'followUp',
}

_OPTIONS = {
    'Context': 'contexts',
    'Area': 'areas',
    'List Category': 'listCategories',
}

# Old path → new path for notes this run renamed, for rows still on screen.
_renamed: dict[str, str] = {}


class NoteText(str):
    """A note's body, with the version of the note it was read from."""

    __slots__ = ('base',)
    base: str

    @classmethod
    def read(cls, text: str, base: str) -> NoteText:
        note = cls(text)
        note.base = base
        return note


def _path(page_id: str) -> str:
    return _renamed.get(page_id, page_id)


def _today() -> str:
    return date.today().isoformat()


# region Read


def _entry(item: dict[str, Any]) -> ProjectEntry:
    def text(key: str) -> str:
        return text_or_none(item.get(key)) or ''

    return ProjectEntry(
        page_id=text('path'),
        header=text('header'),
        status=text('status'),
        context=text('context'),
        next_step=text('nextStep'),
        success_condition=text('success'),
        due_date=text('due') or None,
        follow_up_date=text('followUp') or None,
        created_date=text('created'),
        list_category=text('listCategory'),
        updated_date=text('updated'),
        area=text('area'),
        snooze_until=text('snoozeUntil') or None,
        last_done=text('lastDone') or None,
    )


def fetch_entries(
    filter_obj: dict[str, Any] | None = None,  # noqa: ARG001
) -> list[ProjectEntry]:
    """Every item that isn't Done. The predicates in `views` do the rest."""
    # Not the names changed while this list was on its way.
    renamed_before = set(_renamed)
    items = call('GET', '/api/gtd/items').get('items')
    if not isinstance(items, list):
        msg = 'Tarn sent a list that gtd cannot read.'
        raise TarnError(msg)
    entries = [
        _entry(item)
        for item in items
        if isinstance(item, dict) and is_gtd_note(item.get('path'))
    ]
    for path in renamed_before & {entry.page_id for entry in entries}:
        _renamed.pop(path, None)
    return entries


def get_select_options(property_name: str) -> list[str]:
    if property_name == 'Status':
        return list(STATUSES)
    found = call('GET', '/api/gtd/items').get(_OPTIONS[property_name])
    if not isinstance(found, list):
        return []
    return [name for name in found if isinstance(name, str)]


def _read_note(path: str) -> dict[str, Any]:
    return call('GET', '/api/note', query={'path': path})


def get_page_body(page_id: str) -> str:
    note = _read_note(_path(page_id))
    body, version = note.get('body'), note.get('hash')
    if not isinstance(body, str) or not isinstance(version, str):
        msg = 'Tarn sent a note that gtd cannot read.'
        raise TarnError(msg)
    return NoteText.read(body, version)


# endregion Read

# region Write


def build_property_update(**fields: str | None) -> dict[str, Any]:
    """The same fields as tarn's frontmatter patch. Blank clears a field."""
    return {
        _KEYS[name]: value or None
        for name, value in fields.items()
        if value is not None
    }


def update_page(page_id: str, properties: dict[str, Any]) -> dict[str, Any]:
    patch = dict(properties)
    renames = 'title' in patch
    title = patch.pop('title', None)
    if renames and not title:
        msg = 'An item needs a name.'
        raise TarnError(msg)
    if patch:
        call(
            'POST',
            '/api/gtd/update',
            body={'path': _path(page_id), 'patch': patch},
        )
    if renames:
        _retitle(page_id, str(title))
    return {}


def _retitle(page_id: str, title: str) -> None:
    old = _path(page_id)
    reply = call('POST', '/api/retitle', body={'path': old, 'title': title})
    new = reply.get('path')
    if not isinstance(new, str) or not is_gtd_note(new) or new == old:
        return
    for before, after in list(_renamed.items()):
        if after == old:
            _renamed[before] = new
    _renamed[old] = new
    _renamed.pop(new, None)


def _done(page_id: str, action: str, **extra: str) -> None:
    body = {'path': _path(page_id), 'action': action, **extra}
    call('POST', '/api/gtd/done', body=body)


def complete_page(page_id: str) -> None:
    _done(page_id, 'complete')


def advance_step(page_id: str, next_step: str) -> None:
    """Names the step, so a tick that arrives twice moves on only once."""
    _done(page_id, 'advance', step=next(iter(parse_steps(next_step)), ''))


def reschedule_page(page_id: str, day: str) -> None:
    _done(page_id, 'reschedule', date=day)


def snooze_entry(entry: ProjectEntry, day: str) -> None:
    """tarn's `snoozePatch`: a recurring item's old due date moves along."""
    patch: dict[str, Any] = {'follow_up': day, 'snooze_until': None}
    if _is_recurring(entry) and bool(entry.due_date) and entry.due_date < day:
        patch['due'] = day
    update_page(entry.page_id, patch)


def triage_entry(entry: ProjectEntry, **fields: str | None) -> None:
    answers = {
        _ANSWERS[name]: value for name, value in fields.items() if bool(value)
    }
    path = _path(entry.page_id)
    if 'nextStep' not in answers:
        # Tarn writes "Do it" when no step is sent, over any it has.
        props = _read_note(path).get('props')
        step = props.get('next_step') if isinstance(props, dict) else None
        if isinstance(step, str) and step.strip():
            answers['nextStep'] = step
    call('POST', '/api/gtd/triage', body={'path': path, 'answers': answers})


def archive_page(page_id: str) -> dict[str, Any]:
    """Move the note to tarn's trash."""
    return call('DELETE', '/api/note', query={'path': _path(page_id)})


def create_inbox_item(header: str) -> dict[str, Any]:
    # Tarn makes an item per line, and one capture is one item.
    return call(
        'POST', '/api/gtd/capture', body={'text': ' '.join(header.split())}
    )


def _create_note(title: str, body: str, props: dict[str, str]) -> None:
    call(
        'POST',
        '/api/note',
        body={
            'folder': GTD_FOLDER,
            'title': title,
            'body': body,
            'props': {**props, 'created': _today()},
        },
    )


def create_list_item(name: str, category: str, extra: str = '') -> None:
    props = {'status': 'List', 'list_category': category}
    if extra:
        props['success'] = extra
    _create_note(name, '', props)


def replace_page_body(page_id: str, text: str, *, was: str = '') -> str:
    """Save notes typed over `was`; tarn merges what changed there meanwhile.

    Saving to a path with no note would make one, so a note that was moved or
    deleted meanwhile is looked for first. When the text can't go where it was
    meant to, it becomes an Inbox item: the words are never lost.
    """
    if not isinstance(was, NoteText):
        msg = 'These notes were not read from tarn. Open them again.'
        raise TarnError(msg)
    path = _path(page_id)
    body = {'path': path, 'body': text, 'baseHash': was.base}
    try:
        _read_note(path)
        reply = call('PUT', '/api/note', body=body)
    except (TarnConflictError, TarnGoneError) as error:
        _keep_as_new_item(path, text)
        reason = (
            'The notes also changed in tarn'
            if isinstance(error, TarnConflictError)
            else 'That item was moved or deleted in tarn'
        )
        msg = f'{reason}. Your text is now a new Inbox item, "(unsaved ...)".'
        raise type(error)(msg) from None
    merged = reply.get('body')
    return merged if isinstance(merged, str) else text


def _keep_as_new_item(path: str, text: str) -> None:
    stamp = datetime.now().strftime('%Y-%m-%d %H%M')
    title = f'{Path(path).stem} (unsaved {stamp})'
    _create_note(title, text, {'status': 'Triage'})


# endregion Write

# region Not in tarn


def ensure_context(name: str) -> None:
    """Nothing to do: a context exists once an item uses it."""


def init_database(*, upgrade: bool = False) -> None:  # noqa: ARG001
    """There is no database to make: tarn's items are its own notes."""
    backend.refuse_tarn('`gtd init`')


def _refuse_option_edit() -> Never:
    backend.require_editable_options()
    raise AssertionError


def add_option(name: str) -> None:  # noqa: ARG001
    _refuse_option_edit()


def remove_option(name: str) -> None:  # noqa: ARG001
    _refuse_option_edit()


def rename_option(old_name: str, new_name: str) -> None:  # noqa: ARG001
    _refuse_option_edit()


# endregion Not in tarn

# region fzf preview


@contextlib.contextmanager
def entry_preview(
    entries: list[ProjectEntry], *, include_body: bool
) -> Generator[str]:
    """The fzf preview command, answered by this process over a socket.

    So items never touch the disk, and notes come through the one SSH link.
    """
    from gtd.notion.entries import _entry_preview_text

    by_header = {e.header.strip(): e for e in entries}
    notes: dict[str, str] = {}

    def text_for(header: str) -> str:
        entry = by_header.get(header)
        if entry is None:
            return ''
        if include_body and entry.page_id not in notes:
            try:
                notes[entry.page_id] = get_page_body(entry.page_id)
            except TarnError:
                return _entry_preview_text(entry)
        return _entry_preview_text(entry, notes.get(entry.page_id, ''))

    class Answer(socketserver.StreamRequestHandler):
        @override
        def handle(self) -> None:
            header = self.rfile.read().decode(errors='replace')
            with contextlib.suppress(BrokenPipeError):
                self.wfile.write(text_for(header).encode())

    class Server(socketserver.ThreadingUnixStreamServer):
        daemon_threads = True
        block_on_close = False

    with tempfile.TemporaryDirectory(prefix='gtd-preview-') as folder:
        socket_path = str(Path(folder) / 's')
        script = Path(__file__).with_name('preview.py')
        with Server(socket_path, Answer) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                command = [sys.executable, '-I', str(script), socket_path]
                yield f'{shlex.join(command)} {{}}'
            finally:
                server.shutdown()


# endregion fzf preview
