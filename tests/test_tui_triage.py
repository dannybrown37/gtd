"""Triage from the Inbox tab: what is asked, and what Notion ends up with."""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest

from gtd.notion import client
from gtd.notion.schema import default_waiting_for_follow_up
from gtd.tui import InputModal, SelectModal

from tests.tui_driver import (
    FakeNotion,
    Tui,
    fake_editor,
    isolate_local_state,
    make_entry,
    open_tui,
)

if TYPE_CHECKING:
    from gtd.notion.models import ProjectEntry
    from pathlib import Path


pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures('notion')]


def _untriaged(page_id: str = 'p1', **fields: str) -> ProjectEntry:
    blank = {
        'status': 'Triage',
        'context': '',
        'next_step': '',
        'success_condition': '',
    }
    return make_entry(page_id, **{**blank, **fields})


@pytest.fixture
def notion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeNotion:
    isolate_local_state(monkeypatch, tmp_path)
    fake = FakeNotion(_untriaged())
    fake.install(monkeypatch)
    return fake


async def _triage(tui: Tui, status: str) -> None:
    await tui.highlight('Paint fence')
    await tui.press('T')
    await tui.choose(status)


async def test_a_project_is_asked_for_every_missing_field(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_editor(monkeypatch, lambda _text: 'Buy paint')
    async with open_tui('inbox') as tui:
        await _triage(tui, 'Current Project')
        await tui.choose('Home')
        await tui.fill('Fence is blue')
        await tui.fill('2030-01-02')
        await tui.fill('')
        await tui.row_gone('Paint fence')

    assert notion.entries['p1'] == _untriaged(
        status='Current Project',
        context='Home',
        next_step='1. Buy paint',
        success_condition='Fence is blue',
        due_date='2030-01-02',
    )


async def test_waiting_for_asks_who_and_offers_a_follow_up(
    notion: FakeNotion,
) -> None:
    async with open_tui('inbox') as tui:
        await _triage(tui, 'Waiting For')
        await tui.choose('Home')
        await tui.fill('Sam')
        await tui.fill('')
        await tui.fill('')
        offered = await tui.modal(InputModal)
        assert 'required' in str(
            offered.query('.modal-title').first().render()
        )
        await tui.press('enter')
        await tui.row_gone('Paint fence')

    entry = notion.entries['p1']
    assert (entry.status, entry.next_step) == ('Waiting For', 'Sam')
    assert entry.follow_up_date == default_waiting_for_follow_up()


async def test_a_list_item_only_needs_its_list(notion: FakeNotion) -> None:
    async with open_tui('inbox') as tui:
        await _triage(tui, 'List')
        await tui.choose('Books')
        await tui.row_gone('Paint fence')

    assert notion.entries['p1'] == _untriaged(
        status='List', list_category='Books'
    )


async def test_an_agenda_item_only_needs_dates(notion: FakeNotion) -> None:
    notion.entries['p1'].header = '@Sam: raise the budget'
    async with open_tui('inbox') as tui:
        await tui.highlight('raise the budget')
        await tui.press('T')
        await tui.fill('')
        await tui.fill('2030-05-06')
        await tui.row_gone('raise the budget')

    entry = notion.entries['p1']
    assert (entry.status, entry.context) == ('Current Project', '@Sam')
    assert entry.follow_up_date == '2030-05-06'


async def test_unreadable_dates_are_skipped_not_fatal(
    notion: FakeNotion,
) -> None:
    notion.entries['p1'] = _untriaged(
        context='Home', next_step='Buy paint', success_condition='Blue'
    )
    async with open_tui('inbox') as tui:
        await _triage(tui, 'Current Project')
        await tui.fill('zzzz')
        await tui.fill('qqqq')
        await tui.told('skipping due date')
        await tui.told('skipping follow-up')
        await tui.row_gone('Paint fence')

    entry = notion.entries['p1']
    assert entry.status == 'Current Project'
    assert (entry.due_date, entry.follow_up_date) == (None, None)


async def test_contexts_can_be_added_and_removed_while_choosing(
    notion: FakeNotion,
) -> None:
    async with open_tui('inbox') as tui:
        await _triage(tui, 'Recurring')
        await tui.choose('[+ Add new context]')
        await tui.fill('Garden')
        await tui.choose('[- Remove context]')
        await tui.choose('Errand')
        picker = await tui.modal(SelectModal)
        assert tui.offered(picker)[:2] == ['Garden', 'Home']
        await tui.cancel()
        await tui.settle()

    assert notion.contexts == ['Home', '@Sam', 'Garden']
    assert notion.entries['p1'] == _untriaged()


@pytest.mark.parametrize(
    ('status', 'answers'),
    [
        ('Current Project', []),
        ('List', []),
        ('Someday/Maybe', []),
        ('Waiting For', ['Home']),
    ],
)
async def test_backing_out_midway_writes_nothing(
    notion: FakeNotion, status: str, answers: list[str]
) -> None:
    async with open_tui('inbox') as tui:
        await _triage(tui, status)
        for answer in answers:
            await tui.choose(answer)
        await tui.cancel(InputModal if answers else SelectModal)
        await tui.settle()
        assert any('Paint fence' in row for row in tui.rows())

    assert notion.write_count == 0


async def test_backing_out_of_the_success_condition_writes_nothing(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_editor(monkeypatch, lambda _text: 'Buy paint')
    async with open_tui('inbox') as tui:
        await _triage(tui, 'Current Project')
        await tui.choose('Home')
        await tui.cancel(InputModal)
        await tui.settle()

    assert notion.write_count == 0


@pytest.mark.parametrize('yes', [True, False])
async def test_delete_asks_first(notion: FakeNotion, *, yes: bool) -> None:
    async with open_tui('inbox') as tui:
        await _triage(tui, 'Delete')
        await tui.confirm(yes=yes)
        await tui.settle()

    assert ('p1' in notion.entries) is not yes


@pytest.mark.parametrize('status', ['Someday/Maybe', 'Recurring'])
async def test_a_failed_save_keeps_the_item_in_the_inbox(
    notion: FakeNotion, status: str
) -> None:
    notion.entries['p1'] = _untriaged(
        context='Home',
        next_step='Buy paint',
        success_condition='Blue',
        area='Family',
    )
    notion.write_error = RuntimeError('read only')
    async with open_tui('inbox') as tui:
        await _triage(tui, status)
        if status == 'Recurring':
            await tui.fill('')
        await tui.told('Save failed: read only')
        await tui.settle()
        assert any('Paint fence' in row for row in tui.rows())


async def test_triage_all_walks_the_whole_inbox(notion: FakeNotion) -> None:
    for n, name in enumerate(['Read Dune', 'Read Emma', 'Read Ulysses']):
        notion.entries[f'b{n}'] = _untriaged(f'b{n}', header=name)
    del notion.entries['p1']
    async with open_tui('inbox') as tui:
        await tui.highlight('Read Dune')
        await tui.press('A')
        for _ in range(3):
            await tui.choose('List')
            await tui.choose('Books')
        await tui.told('Triaged 3 items')
        assert tui.header() == 'Inbox — empty'

    assert {e.status for e in notion.all()} == {'List'}


async def test_triage_all_stops_where_you_back_out(
    notion: FakeNotion,
) -> None:
    notion.entries['p2'] = _untriaged('p2', header='Read Dune')
    async with open_tui('inbox') as tui:
        await tui.press('A')
        await tui.choose('List')
        await tui.choose('Books')
        await tui.cancel()
        await tui.settle()

    assert [e.status for e in notion.all()] == ['List', 'Triage']


# ── An item that already has a status (the review can hand one over) ────────


@pytest.mark.parametrize(
    ('answer', 'expected'), [(True, True), (False, False), (None, None)]
)
async def test_a_triaged_item_can_be_dropped_instead(
    notion: FakeNotion, *, answer: bool | None, expected: bool | None
) -> None:
    from gtd.gtd_tui import InboxContent

    notion.entries['p1'] = make_entry('p1')
    async with open_tui('inbox') as tui:
        inbox = tui.app.query_one(InboxContent)
        worker = inbox.run_worker(inbox._triage_one(make_entry('p1')))  # noqa: SLF001
        if answer is None:
            await tui.cancel()
        else:
            await tui.choose('Drop this item')
            await tui.confirm(yes=answer)
        assert await worker.wait() is expected

    assert ('p1' in notion.entries) is (answer is not True)


async def test_a_triaged_item_only_fills_its_gaps(notion: FakeNotion) -> None:
    from gtd.gtd_tui import InboxContent

    notion.entries['p1'] = make_entry('p1')
    async with open_tui('inbox') as tui:
        inbox = tui.app.query_one(InboxContent)
        worker = inbox.run_worker(inbox._triage_one(make_entry('p1')))  # noqa: SLF001
        await tui.choose('Continue — fill in missing fields')
        await tui.fill('2030-01-02')
        await tui.fill('')
        assert await worker.wait() is True

    assert notion.entries['p1'] == make_entry('p1', due_date='2030-01-02')


@pytest.mark.parametrize('status', ['Triage', 'Current Project'])
async def test_a_failed_delete_is_reported(
    monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    from gtd.gtd_tui import InboxContent

    def refuse(_page_id: str) -> None:
        msg = 'read only'
        raise RuntimeError(msg)

    monkeypatch.setattr(client, 'archive_page', refuse)
    async with open_tui('inbox') as tui:
        inbox = tui.app.query_one(InboxContent)
        entry = make_entry('p1', status=status)
        worker = inbox.run_worker(inbox._triage_one(entry))  # noqa: SLF001
        await tui.choose('Delete' if status == 'Triage' else 'Drop this item')
        await tui.confirm()
        assert await worker.wait() is False
        await tui.told('Delete failed: read only')
