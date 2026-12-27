"""Drive the real TUI by its keys, against an in-memory Notion.

`FakeNotion` stands in for the client functions the TUI calls. Writes are the
real `build_property_update` payloads, read back onto the stored entries, so a
test asserts what Notion would hold afterwards rather than which mock ran.

`open_tui` boots `GTDApp` and hands back a `Tui`, whose methods answer modals
the way a person does: `choose` fails if the option isn't on the list.
"""

from __future__ import annotations

import contextlib
import dataclasses
import time
from pathlib import Path
from typing import Any, TYPE_CHECKING

import pytest
from textual.screen import Screen
from textual.widgets import Input, Label, ListItem, ListView, Static
from textual.widgets import TabbedContent, TabPane, TextArea
from textual.worker import WorkerCancelled

from gtd import gcal, storage, ui
from gtd.gtd_tui import (
    BaseEntryContent,
    CelebrationScreen,
    EditNotesModal,
    GTDApp,
    InboxContent,
    ListsContent,
    NextStepsContent,
    ProjectsContent,
    RecurringContent,
    SomedayContent,
    WaitingForContent,
)
from gtd.notion import capture, client, config, views
from gtd.notion.models import ProjectEntry
from gtd.tui import ConfirmModal, InputModal, SelectModal, VimListView

if TYPE_CHECKING:
    from textual.pilot import Pilot
    from textual.app import ComposeResult
    from collections.abc import AsyncIterator, Callable


SIZE = (140, 45)
# Generous: it only runs out when a test is failing, or a machine is swamped.
TIMEOUT_S = 30.0

_KEY_NAMES = {
    '+': 'plus',
    '-': 'minus',
    '(': 'left_parenthesis',
    ')': 'right_parenthesis',
    '/': 'slash',
}

_FIELDS = {
    'Header': 'header',
    'Status': 'status',
    'Context': 'context',
    'List Category': 'list_category',
    'Area': 'area',
    'Next Actionable Step': 'next_step',
    'Success Condition': 'success_condition',
    'Due Date': 'due_date',
    'Follow-Up Date': 'follow_up_date',
}


def make_entry(page_id: str = 'p1', **fields: str | None) -> ProjectEntry:
    """A plain active project, with any field overridden."""
    defaults: dict[str, Any] = {
        'header': 'Paint fence',
        'status': 'Current Project',
        'context': 'Home',
        'next_step': 'Buy paint',
        'success_condition': 'Fence is blue',
        'due_date': None,
        'follow_up_date': None,
        'created_date': '2026-07-01T00:00:00Z',
    }
    return ProjectEntry(page_id=page_id, **{**defaults, **fields})


def _read_property(prop: dict[str, Any]) -> str | None:
    kind, value = next(iter(prop.items()))
    if kind == 'select':
        return value['name'] if value else ''
    if kind == 'date':
        return value['start'] if value else None
    return ''.join(part['text']['content'] for part in value)


class FakeNotion:
    """The database, held as entries by page id."""

    def __init__(self, *entries: ProjectEntry) -> None:
        self.entries = {e.page_id: e for e in entries}
        self.notes: dict[str, str] = {}
        self.contexts = ['Errand', 'Home', '@Sam']
        self.categories = ['Books', 'Movies']
        self.areas = ['Family', 'Health']
        self.write_count = 0
        self.write_error: Exception | None = None

    def _write(self) -> None:
        if self.write_error is not None:
            raise self.write_error
        self.write_count += 1

    def all(self) -> list[ProjectEntry]:
        """Copies, as a fetch returns: editing a row never edits Notion."""
        return [dataclasses.replace(e) for e in self.entries.values()]

    def with_status(
        self, status: str | list[str], *, follow_up: str | None = None
    ) -> list[ProjectEntry]:
        wanted = [status] if isinstance(status, str) else status
        return [
            e
            for e in self.all()
            if e.status in wanted
            and (follow_up != 'future' or e.follow_up_date is not None)
        ]

    def update_page(self, page_id: str, props: dict[str, Any]) -> None:
        self._write()
        for name, prop in props.items():
            setattr(self.entries[page_id], _FIELDS[name], _read_property(prop))

    def archive_page(self, page_id: str) -> None:
        self._write()
        del self.entries[page_id]

    def capture(self, header: str) -> None:
        self._write()
        page_id = f'new-{len(self.entries)}'
        self.entries[page_id] = make_entry(
            page_id, header=header, status='Triage', context=''
        )

    def replace_body(self, page_id: str, body: str, *, was: str) -> str:
        assert was == self.notes.get(page_id, '')
        self._write()
        self.notes[page_id] = body
        return body

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def add_to(options: list[str]) -> Callable[[str], None]:
            def add(name: str) -> None:
                self._write()
                options.append(name)

            return add

        def remove_from(options: list[str]) -> Callable[[str], None]:
            def remove(name: str) -> None:
                self._write()
                options.remove(name)

            return remove

        def rename_in(options: list[str]) -> Callable[[str, str], None]:
            def rename(old: str, new: str) -> None:
                self._write()
                options[options.index(old)] = new

            return rename

        fakes: dict[str, object] = {
            'update_page': self.update_page,
            'archive_page': self.archive_page,
            'get_page_body': lambda pid: self.notes.get(pid, ''),
            'replace_page_body': self.replace_body,
            'get_select_options': lambda _prop: list(self.contexts),
            'add_context': add_to(self.contexts),
            'remove_context': remove_from(self.contexts),
            'get_list_categories': lambda: list(self.categories),
            'add_list_category': add_to(self.categories),
            'remove_list_category': remove_from(self.categories),
            'rename_list_category': rename_in(self.categories),
            'get_areas': lambda: list(self.areas),
            'add_area': add_to(self.areas),
            'remove_area': remove_from(self.areas),
            'rename_area': rename_in(self.areas),
        }
        for name, fake in fakes.items():
            monkeypatch.setattr(client, name, fake)
        monkeypatch.setattr(capture, '_create_page', self.capture)
        monkeypatch.setattr(views, 'entries_for_status', self.with_status)
        monkeypatch.setattr(
            views,
            'next_steps_entries',
            lambda: self.with_status('Current Project'),
        )
        monkeypatch.setattr(
            views, 'inbox_entries', lambda: self.with_status('Triage')
        )
        monkeypatch.setattr(views, 'searchable_entries', self.all)


def isolate_local_state(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Keep the developer's own config, habits and calendar out of it."""

    def no_calendar(**_kw: object) -> None:
        hint = 'not set up'
        raise gcal.CalendarUnavailableError(hint)

    monkeypatch.delenv('GTD_API_URL', raising=False)
    monkeypatch.delenv('GTD_API_KEY', raising=False)
    monkeypatch.setattr(config, 'CONFIG_PATH', tmp_path / 'config.json')
    monkeypatch.setattr(storage, 'OUTPUT_PATH', tmp_path)
    monkeypatch.setattr(storage, 'HABITS_PATH', tmp_path / 'habits.json')
    monkeypatch.setattr(gcal, 'merged_events', no_calendar)


def fake_editor(
    monkeypatch: pytest.MonkeyPatch, edit: Callable[[str], str]
) -> None:
    """Stand in for $EDITOR: `edit` maps the opened text to the saved text."""

    def run(argv: list[str], **_kw: object) -> None:
        path = Path(argv[-1])
        path.write_text(edit(path.read_text()))

    monkeypatch.setattr(ui.subprocess, 'run', run)
    monkeypatch.setattr(GTDApp, 'suspend', contextlib.nullcontext)


class Tui:
    def __init__(self, app: GTDApp, pilot: Pilot[None]) -> None:
        self.app = app
        self.pilot = pilot

    async def until(self, ready: Callable[[], bool], what: str) -> None:
        deadline = time.monotonic() + TIMEOUT_S
        while not ready():
            if time.monotonic() > deadline:
                pytest.fail(f'timed out waiting for {what}')
            await self.pilot.pause(0.01)

    async def press(self, *keys: str) -> None:
        # Not `pilot.press`: it waits on the widgets of the screen it pressed
        # in, and times out when the key swaps that screen for another.
        for key in keys:
            self.app.simulate_key(_KEY_NAMES.get(key, key))
            await self.pilot.pause()

    # ── the active tab ───────────────────────────────────────────────────

    @property
    def pane(self) -> TabPane:
        tabs = self.app.query_one('#tabs', TabbedContent)
        return tabs.get_pane(tabs.active)

    @property
    def list(self) -> VimListView:
        return self.pane.query_one(VimListView)

    def rows(self) -> list[str]:
        return [
            str(label.render())
            for item in self.list.query(ListItem)
            for label in item.query(Label)
        ]

    def _list_ready(self) -> bool:
        """False while the list is being rebuilt: emptied, or half drawn."""
        items = self.list.query(ListItem)
        if not items:
            return 'empty' in self.header()
        return all(item.query(Label) for item in items)

    def detail(self) -> str:
        return str(self.pane.query_one('#entry-detail', Static).render())

    def header(self) -> str:
        return str(self.pane.query_one('#entry-list-header', Static).render())

    async def open_tab(self, tab: str) -> None:
        self.app.query_one('#tabs', TabbedContent).active = f'tab-{tab}'
        await self.pilot.pause()
        self.list.focus()
        await self.until(lambda: self.list.has_focus, f'the {tab} tab')

    async def highlight(self, text: str) -> None:
        """Put the cursor on the row that reads `text`."""

        def index() -> int | None:
            return next(
                (
                    i
                    for i, row in enumerate(self.rows())
                    if text in row and not self.list.children[i].disabled
                ),
                None,
            )

        await self.until(
            lambda: self._list_ready() and index() is not None,
            f'a row {text!r}',
        )
        self.list.index = index()
        await self.pilot.pause()

    async def row_gone(self, text: str) -> None:
        await self.until(
            lambda: (
                self._list_ready()
                and not any(text in row for row in self.rows())
            ),
            f'row {text!r} to go',
        )

    # ── modals ───────────────────────────────────────────────────────────

    async def modal[S: Screen[Any]](self, kind: type[S]) -> S:
        await self.until(
            lambda: isinstance(self.app.screen, kind), kind.__name__
        )
        await self.pilot.pause()
        screen = self.app.screen
        assert isinstance(screen, kind)
        return screen

    async def _closed(self, screen: Screen[Any]) -> None:
        await self.until(
            lambda: self.app.screen is not screen, f'{screen} to close'
        )

    def offered(self, screen: SelectModal) -> list[str]:
        labels = screen.query_one('#select-list', ListView).query(Label)
        return [str(label.content) for label in labels]

    async def choose(self, option: str) -> None:
        screen = await self.modal(SelectModal)
        offered = self.offered(screen)
        assert option in offered
        options = screen.query_one('#select-list', ListView)
        options.index = offered.index(option)
        await self.press('enter')
        await self._closed(screen)

    async def choose_new(self, text: str) -> None:
        """Type something the list doesn't have, and create it."""
        screen = await self.modal(SelectModal)
        await self.press('tab', *text, 'enter')
        await self._closed(screen)

    async def fill(self, text: str) -> None:
        screen = await self.modal(InputModal)
        screen.query_one(Input).value = text
        await self.press('enter')
        await self._closed(screen)

    async def confirm(self, *, yes: bool = True) -> None:
        screen = await self.modal(ConfirmModal)
        await self.press('y' if yes else 'n')
        await self._closed(screen)

    async def edit_notes(self, text: str, *, save: bool = True) -> None:
        screen = await self.modal(EditNotesModal)
        screen.query_one(TextArea).text = text
        await self.press('ctrl+s' if save else 'escape')
        await self._closed(screen)

    async def celebrate(self) -> str:
        """Wait for the fanfare, dismiss it, and say what it was for."""
        screen = await self.modal(CelebrationScreen)
        what = str(screen.query_one('.cel-header', Static).render())
        await self.press('enter')
        await self._closed(screen)
        return what

    async def cancel(self, kind: type[Screen[Any]] = SelectModal) -> None:
        screen = await self.modal(kind)
        await self.press('escape')
        await self._closed(screen)

    # ── outcomes ─────────────────────────────────────────────────────────

    def toasts(self) -> list[str]:
        return [n.message for n in self.app._notifications]  # noqa: SLF001

    async def told(self, text: str) -> None:
        await self.until(
            lambda: any(text in toast for toast in self.toasts()),
            f'a toast saying {text!r} (got {self.toasts()})',
        )

    async def settle(self) -> None:
        """Let the background writes and fetches started so far finish."""
        while True:
            # Cancelled means a newer worker replaced it: wait for that one.
            with contextlib.suppress(WorkerCancelled):
                await self.app.workers.wait_for_complete()
                break
        await self.pilot.pause()


# Next Steps hosts the weekly review, whose triage step runs on the Inbox tab.
_PANES: dict[str, list[type[BaseEntryContent]]] = {
    'next-steps': [NextStepsContent, InboxContent],
    'inbox': [InboxContent],
    'projects': [ProjectsContent],
    'waiting': [WaitingForContent],
    'recurring': [RecurringContent],
    'someday': [SomedayContent],
    'lists': [ListsContent],
}


class _TrimmedApp(GTDApp):
    """The real app with only the panes a test needs: nine are slow to boot."""

    def __init__(self, tab: str) -> None:
        super().__init__()
        self._panes = _PANES[tab]
        self._tab = tab

    def compose(self) -> ComposeResult:
        with TabbedContent(id='tabs'):
            for content in self._panes:
                tab = 'inbox' if content is InboxContent else self._tab
                with TabPane(content.TITLE, id=f'tab-{tab}'):
                    yield content()


@contextlib.asynccontextmanager
async def open_tui(
    tab: str = 'next-steps', *, every_tab: bool = False
) -> AsyncIterator[Tui]:
    app = GTDApp() if every_tab else _TrimmedApp(tab)
    async with app.run_test(size=SIZE) as pilot:
        tui = Tui(app, pilot)
        await tui.settle()
        await tui.open_tab(tab)
        yield tui
