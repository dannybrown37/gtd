"""What each entry key does to the Notion database, and to the list."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest

from gtd import clipboard
from gtd.notion import config
from gtd.notion.schema import default_waiting_for_follow_up
from gtd.tui import InputModal, SelectModal, TwoFieldModal
from gtd.gtd_tui import EditNotesModal, NextStepsContent

from textual.widgets import Input

from tests.tui_driver import (
    FakeNotion,
    fake_editor,
    isolate_local_state,
    make_entry,
    open_tui,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures('notion')]


@pytest.fixture
def notion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeNotion:
    isolate_local_state(monkeypatch, tmp_path)
    fake = FakeNotion(make_entry('p1'), make_entry('p2', header='Mow lawn'))
    fake.install(monkeypatch)
    return fake


def _days_from_now(days: int) -> str:
    return (datetime.now() + timedelta(days=days)).strftime('%Y-%m-%d')


# ── Update: one field at a time ─────────────────────────────────────────────


@pytest.mark.parametrize(
    ('field', 'typed', 'attribute', 'expected'),
    [
        ('Name', 'Stain fence', 'header', 'Stain fence'),
        ('Success condition', '', 'success_condition', ''),
        ('Follow-up date', '2030-01-02', 'follow_up_date', '2030-01-02'),
        ('Due date', '2030-03-04', 'due_date', '2030-03-04'),
    ],
)
async def test_update_writes_a_typed_field(
    notion: FakeNotion, field: str, typed: str, attribute: str, expected: str
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose(field)
        await tui.fill(typed)
        await tui.told('updated')

    assert getattr(notion.entries['p1'], attribute) == expected
    assert notion.entries['p2'] == make_entry('p2', header='Mow lawn')


async def test_update_clears_a_date_when_left_blank(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].due_date = '2030-01-01'
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Due date')
        await tui.fill('')
        await tui.told('updated')

    assert notion.entries['p1'].due_date is None


async def test_update_status_moves_the_entry_off_the_tab(
    notion: FakeNotion,
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Status')
        await tui.choose('Someday/Maybe')
        await tui.row_gone('Paint fence')

    assert notion.entries['p1'].status == 'Someday/Maybe'


async def test_update_context_hides_people_until_asked_for(
    notion: FakeNotion,
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Context')
        picker = await tui.modal(SelectModal)
        assert tui.offered(picker) == ['Errand', 'Home']
        await tui.choose('Errand')
        await tui.told('updated')

    assert notion.entries['p1'].context == 'Errand'


@pytest.mark.parametrize('tab', ['projects', 'next-steps'])
async def test_update_steps_saves_what_the_editor_left(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch, tab: str
) -> None:
    fake_editor(monkeypatch, lambda text: text + '\nOpen the tin')
    async with open_tui(tab) as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Steps')
        await tui.told('updated')

    assert notion.entries['p1'].next_step == '1. Buy paint\n2. Open the tin'


@pytest.mark.parametrize('backs_out_at', ['field', 'value'])
async def test_backing_out_of_update_writes_nothing(
    notion: FakeNotion, backs_out_at: str
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        if backs_out_at == 'field':
            await tui.cancel()
        else:
            await tui.choose('Name')
            await tui.cancel(InputModal)
        await tui.settle()

    assert notion.write_count == 0


# ── Update on Next Steps and Inbox: leaving needs a context and a step ──────


@pytest.mark.parametrize('tab', ['next-steps', 'inbox'])
async def test_status_change_asks_for_what_is_missing(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch, tab: str
) -> None:
    status = 'Triage' if tab == 'inbox' else 'Current Project'
    notion.entries = {
        'p1': make_entry('p1', status=status, context='', next_step='')
    }
    fake_editor(monkeypatch, lambda _text: 'Buy paint')
    async with open_tui(tab) as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Status')
        await tui.choose('Recurring')
        await tui.choose('Errand')
        await tui.row_gone('Paint fence')

    entry = notion.entries['p1']
    assert (entry.status, entry.context) == ('Recurring', 'Errand')
    assert entry.next_step == '1. Buy paint'


@pytest.mark.parametrize('tab', ['next-steps', 'inbox'])
@pytest.mark.parametrize('missing', ['context', 'steps'])
async def test_status_change_is_refused_without_context_and_steps(
    notion: FakeNotion,
    monkeypatch: pytest.MonkeyPatch,
    tab: str,
    missing: str,
) -> None:
    status = 'Triage' if tab == 'inbox' else 'Current Project'
    notion.entries = {
        'p1': make_entry(
            'p1',
            status=status,
            context='' if missing == 'context' else 'Home',
            next_step='',
        )
    }
    fake_editor(monkeypatch, lambda _text: '')
    async with open_tui(tab) as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Status')
        await tui.choose('Recurring')
        if missing == 'context':
            await tui.cancel()
        await tui.told(f'{missing.capitalize()} required')

    assert notion.write_count == 0


@pytest.mark.parametrize('tab', ['next-steps', 'inbox'])
@pytest.mark.parametrize('backs_out_at', ['field', 'name', 'status'])
async def test_backing_out_on_next_steps_and_inbox_writes_nothing(
    notion: FakeNotion, tab: str, backs_out_at: str
) -> None:
    if tab == 'inbox':
        notion.entries['p1'].status = 'Triage'
    async with open_tui(tab) as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        if backs_out_at == 'name':
            await tui.choose('Name')
            await tui.cancel(InputModal)
        else:
            if backs_out_at == 'status':
                await tui.choose('Status')
            await tui.cancel()
        await tui.settle()

    assert notion.write_count == 0


@pytest.mark.parametrize('tab', ['next-steps', 'inbox'])
async def test_renaming_on_next_steps_and_inbox(
    notion: FakeNotion, tab: str
) -> None:
    if tab == 'inbox':
        notion.entries['p1'].status = 'Triage'
    async with open_tui(tab) as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Name')
        await tui.fill('Stain fence')
        await tui.highlight('Stain fence')

    assert notion.entries['p1'].header == 'Stain fence'


# ── Done, drop, move ────────────────────────────────────────────────────────


async def test_done_archives_the_page_and_celebrates(
    notion: FakeNotion,
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('D')
        await tui.confirm()
        assert await tui.celebrate() == '"Paint fence"'
        await tui.settle()
        assert 'Projects  (1)' in tui.header()

    assert list(notion.entries) == ['p2']


async def test_declining_done_keeps_the_page(notion: FakeNotion) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('D')
        await tui.confirm(yes=False)
        await tui.settle()

    assert notion.write_count == 0


async def test_removing_the_last_entry_shows_the_empty_state(
    notion: FakeNotion,
) -> None:
    del notion.entries['p2']
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('M')
        await tui.settle()
        assert tui.header() == 'Projects — empty'
        assert tui.detail() == 'No active projects.'

    assert notion.entries['p1'].status == 'Someday/Maybe'


@pytest.mark.parametrize('yes', [True, False])
async def test_drop_asks_first(notion: FakeNotion, *, yes: bool) -> None:
    notion.entries['p1'].status = 'Recurring'
    async with open_tui('recurring') as tui:
        await tui.highlight('Paint fence')
        await tui.press('D')
        await tui.confirm(yes=yes)
        await tui.settle()

    assert ('p1' in notion.entries) is not yes


async def test_activate_makes_a_waiting_item_current(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].status = 'Waiting For'
    async with open_tui('waiting') as tui:
        await tui.highlight('Paint fence')
        await tui.press('A')
        await tui.told('→ Current Project')
        await tui.settle()

    assert notion.entries['p1'].status == 'Current Project'


# ── A recurring item is rescheduled, not finished ───────────────────────────


async def test_done_on_a_recurring_item_offers_the_next_date(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].header = 'Weekly: water plants'
    async with open_tui('projects') as tui:
        await tui.highlight('water plants')
        await tui.press('D')
        await tui.choose('Reschedule')
        await tui.confirm()
        await tui.row_gone('water plants')

    assert notion.entries['p1'].follow_up_date == _days_from_now(7)


async def test_declining_the_offered_date_asks_for_another(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].header = 'Weekly: water plants'
    async with open_tui('projects') as tui:
        await tui.highlight('water plants')
        await tui.press('D')
        await tui.choose('Reschedule')
        await tui.confirm(yes=False)
        await tui.fill('2030-05-06')
        await tui.row_gone('water plants')

    assert notion.entries['p1'].follow_up_date == '2030-05-06'


@pytest.mark.parametrize('typed', ['', 'zzzz'])
async def test_no_usable_date_leaves_a_recurring_item_alone(
    notion: FakeNotion, typed: str
) -> None:
    notion.entries['p1'].header = 'Weekly: water plants'
    async with open_tui('projects') as tui:
        await tui.highlight('water plants')
        await tui.press('D')
        await tui.choose('Reschedule')
        await tui.confirm(yes=False)
        await tui.fill(typed)
        await tui.settle()
        assert any('water plants' in row for row in tui.rows())

    assert notion.write_count == 0


async def test_a_recurring_item_can_still_be_finished_for_good(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].header = 'Weekly: water plants'
    async with open_tui('projects') as tui:
        await tui.highlight('water plants')
        await tui.press('D')
        await tui.choose('Permanently complete')
        await tui.confirm()
        await tui.celebrate()
        await tui.settle()

    assert list(notion.entries) == ['p2']


async def test_backing_out_of_the_recurring_choice_keeps_it(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].header = 'Weekly: water plants'
    async with open_tui('projects') as tui:
        await tui.highlight('water plants')
        await tui.press('D')
        await tui.cancel()
        await tui.settle()

    assert notion.write_count == 0


# ── Steps ───────────────────────────────────────────────────────────────────


async def test_completing_a_step_promotes_the_next_one(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'].next_step = '1. Buy paint\n2. Paint\n3. Admire'
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('X')
        await tui.told('2 remaining')
        await tui.settle()
        assert '→ Paint' in tui.detail()

    assert notion.entries['p1'].next_step == '1. Paint\n2. Admire'


@pytest.mark.parametrize(('yes', 'left'), [(True, ''), (False, 'Buy paint')])
async def test_completing_the_final_step_asks_first(
    notion: FakeNotion, left: str, *, yes: bool
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('X')
        await tui.confirm(yes=yes)
        await tui.settle()
        assert ('✓ All steps complete!' in tui.toasts()) is yes

    assert notion.entries['p1'].next_step == left


async def test_edit_steps_replaces_the_queue(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_editor(monkeypatch, lambda _text: 'Borrow a brush\nPaint')
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('S')
        await tui.told('Steps updated')
        await tui.settle()
        assert 'Borrow a brush' in tui.detail()

    assert notion.entries['p1'].next_step == '1. Borrow a brush\n2. Paint'


# ── Notes ───────────────────────────────────────────────────────────────────


async def test_notes_open_in_the_external_editor_by_default(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    notion.notes['p1'] = 'Blue.'
    fake_editor(monkeypatch, lambda text: text + ' Two coats.')
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('N')
        await tui.told('Notes saved')
        assert 'Two coats.' in tui.detail()

    assert notion.notes['p1'] == 'Blue. Two coats.'


async def test_notes_left_unchanged_are_not_written(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_editor(monkeypatch, lambda text: text)
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('N')
        await tui.settle()

    assert notion.write_count == 0


@pytest.mark.parametrize(
    ('save', 'stored'), [(True, 'Two coats.'), (False, 'Blue.')]
)
async def test_notes_can_be_edited_inside_the_tui(
    notion: FakeNotion, stored: str, *, save: bool
) -> None:
    notion.notes['p1'] = 'Blue.'
    config.save_config({'notes_editor': 'inline'})
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('N')
        await tui.modal(EditNotesModal)
        await tui.edit_notes('Two coats.', save=save)
        await tui.settle()

    assert notion.notes['p1'] == stored


# ── Copy and capture ────────────────────────────────────────────────────────


async def test_copy_falls_back_to_the_terminal_clipboard(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    notion.notes['p1'] = 'Blue.'
    monkeypatch.setattr(clipboard, 'copy_text', lambda _text: False)
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.settle()
        await tui.press('Y')
        await tui.told('Copied "Paint fence"')
        assert tui.app.clipboard == 'Paint fence\n\nBlue.\n'


@pytest.mark.parametrize('typed', ['Call the vet', ''])
async def test_capture_adds_a_triage_item(
    notion: FakeNotion, typed: str
) -> None:
    async with open_tui('projects') as tui:
        await tui.press('C')
        await tui.fill(typed)
        await tui.settle()

    captured = [e.header for e in notion.all() if e.status == 'Triage']
    assert captured == ([typed] if typed else [])


# ── Next Steps: snooze, filter, waiting for ─────────────────────────────────


@pytest.mark.parametrize(
    ('typed', 'expected'),
    [('Tomorrow', 1), ('In 7 days', 7)],
)
async def test_snooze_to_an_offered_day(
    notion: FakeNotion, typed: str, expected: int
) -> None:
    async with open_tui() as tui:
        await tui.highlight('Paint fence')
        await tui.press('S')
        await tui.choose(typed)
        await tui.settle()
        assert not any('Paint fence' in row for row in tui.rows())

    assert notion.entries['p1'].follow_up_date == _days_from_now(expected)


@pytest.mark.parametrize(
    ('typed', 'expected', 'toast'),
    [
        ('2030-05-06', '2030-05-06', '→ 2030-05-06'),
        ('zzzz', None, 'Could not parse date'),
    ],
)
async def test_snooze_to_a_typed_day(
    notion: FakeNotion, typed: str, expected: str | None, toast: str
) -> None:
    async with open_tui() as tui:
        await tui.highlight('Paint fence')
        await tui.press('S')
        await tui.choose_new(typed)
        await tui.told(toast)
        await tui.settle()

    assert notion.entries['p1'].follow_up_date == expected


async def test_backing_out_of_snooze_writes_nothing(
    notion: FakeNotion,
) -> None:
    async with open_tui() as tui:
        await tui.highlight('Paint fence')
        await tui.press('S')
        await tui.cancel()
        await tui.settle()

    assert notion.write_count == 0


async def test_context_filter_narrows_then_resets(
    notion: FakeNotion,
) -> None:
    notion.entries['p2'].context = 'Errand'
    async with open_tui() as tui:
        await tui.press('F')
        await tui.choose('Errand')
        await tui.row_gone('Paint fence')
        assert '(1/2)' in tui.header()

        await tui.press('F')
        await tui.choose('(All)')
        await tui.highlight('Paint fence')
        assert '(2)' in tui.header()


async def test_filter_on_a_context_that_empties_says_so(
    notion: FakeNotion,
) -> None:
    notion.entries['p2'].context = 'Errand'
    async with open_tui() as tui:
        await tui.press('F')
        await tui.choose('Errand')
        await tui.row_gone('Paint fence')
        notion.entries['p2'].context = 'Home'
        await tui.press('R')
        await tui.until(lambda: 'empty' in tui.header(), 'the empty header')


@pytest.mark.parametrize(
    ('follow_up', 'expected'),
    [
        ('2030-05-06', '2030-05-06'),
        ('', default_waiting_for_follow_up()),
    ],
)
async def test_waiting_for_always_gets_a_follow_up_date(
    notion: FakeNotion, follow_up: str, expected: str
) -> None:
    async with open_tui() as tui:
        await tui.highlight('Paint fence')
        tui.app.query_one(NextStepsContent).action_waiting_for()
        form = await tui.modal(TwoFieldModal)
        form.query_one('#input1', Input).value = 'Sam to lend a ladder'
        form.query_one('#input2', Input).value = follow_up
        await tui.pilot.click('#ok')
        await tui.settle()

    entry = notion.entries['p1']
    assert (entry.status, entry.next_step) == (
        'Waiting For',
        'Sam to lend a ladder',
    )
    assert entry.follow_up_date == expected


async def test_cancelling_waiting_for_writes_nothing(
    notion: FakeNotion,
) -> None:
    async with open_tui() as tui:
        await tui.highlight('Paint fence')
        tui.app.query_one(NextStepsContent).action_waiting_for()
        await tui.modal(TwoFieldModal)
        await tui.pilot.click('#cancel')
        await tui.settle()

    assert notion.write_count == 0


# ── When Notion can't be read ───────────────────────────────────────────────


async def test_a_failed_fetch_reports_and_shows_an_empty_tab(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    from gtd.notion import views

    def broken(*_a: object, **_kw: object) -> None:
        msg = 'no such database'
        raise RuntimeError(msg)

    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        monkeypatch.setattr(views, 'entries_for_status', broken)
        await tui.press('R')
        await tui.told('Notion error: no such database')
        await tui.until(
            lambda: tui.header() == 'Projects — empty', 'the empty header'
        )
    assert notion.write_count == 0
