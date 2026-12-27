"""The TUI by its keys, in tarn mode. Assertions are on what tarn holds."""

from __future__ import annotations

from datetime import date, timedelta
from typing import TYPE_CHECKING

import pytest

from gtd import clipboard
from gtd.gtd_tui import (
    ProjectsBrowseScreen,
    WeeklyReviewScreen,
)
from gtd.notion import config
from gtd.tui import SelectModal

from tests.fake_tarn import Note, item
from tests.tui_driver import fake_editor, open_tui

if TYPE_CHECKING:
    from tests.fake_tarn import FakeTarn


pytestmark = pytest.mark.anyio

FENCE = 'GTD/Paint fence.md'


def _day(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


async def test_every_tab_shows_its_items(tarn: FakeTarn):
    tarn.notes = {
        'GTD/Next.md': item(),
        'GTD/New.md': Note({'status': 'Triage'}),
        'GTD/Waiting.md': item(status='Waiting For', follow_up=_day(3)),
        'GTD/Later.md': item(follow_up=_day(3)),
        'GTD/Habit.md': item(status='Recurring'),
        'GTD/Idea.md': Note({'status': 'Someday/Maybe', 'area': 'Health'}),
        'GTD/Dune.md': Note({'status': 'List', 'list_category': 'Books'}),
    }
    shown = {
        'next-steps': 'Next',
        'inbox': 'New',
        'projects': 'Next',
        'waiting': 'Waiting',
        'snoozed': 'Later',
        'recurring': 'Habit',
        'someday': 'Idea',
        'lists': 'Dune',
    }
    async with open_tui(every_tab=True) as tui:
        for tab, header in shown.items():
            await tui.open_tab(tab)
            await tui.highlight(header)


async def test_capture(tarn: FakeTarn):
    async with open_tui('inbox') as tui:
        await tui.press('C')
        await tui.fill('Call Ana @Phone')
        await tui.settle()
    assert tarn['Call Ana @Phone'] == {'status': 'Triage'}


async def test_triage_with_a_context_tarn_has_not_seen(
    tarn: FakeTarn, monkeypatch
):
    tarn.notes['GTD/Fix gate.md'] = Note({'status': 'Triage'})
    fake_editor(monkeypatch, lambda _text: 'Buy hinges\nFit them')
    async with open_tui('inbox') as tui:
        await tui.highlight('Fix gate')
        await tui.press('T')
        await tui.choose('Current Project')
        screen = await tui.modal(SelectModal)
        assert '[- Remove context]' not in tui.offered(screen)
        await tui.choose_new('Shed')
        await tui.fill('It shuts')
        await tui.fill('')
        await tui.fill('')
        await tui.row_gone('Fix gate')
        await tui.settle()
    assert tarn['Fix gate'] == {
        'status': 'Current Project',
        'context': 'Shed',
        'next_step': '1. Buy hinges\n2. Fit them',
        'success': 'It shuts',
    }


async def test_triage_an_agenda_item(tarn: FakeTarn):
    tarn.notes['GTD/@Sam: budget.md'] = Note({'status': 'Triage'})
    async with open_tui('inbox') as tui:
        await tui.highlight('@Sam: budget')
        await tui.press('T')
        await tui.fill('')
        await tui.fill('')
        await tui.row_gone('@Sam')
        await tui.settle()
    assert tarn['@Sam: budget'] == {
        'status': 'Current Project',
        'context': '@Sam',
    }


@pytest.mark.parametrize(
    ('status', 'choice', 'expected'),
    [
        (
            'Someday/Maybe',
            'Health',
            {'status': 'Someday/Maybe', 'area': 'Health'},
        ),
        ('List', 'Books', {'status': 'List', 'list_category': 'Books'}),
    ],
)
async def test_triage_to_someday_or_a_list(
    tarn: FakeTarn, status, choice, expected
):
    tarn.notes |= {
        'GTD/New.md': Note({'status': 'Triage'}),
        'GTD/Idea.md': Note({'status': 'Someday/Maybe', 'area': 'Health'}),
        'GTD/Dune.md': Note({'status': 'List', 'list_category': 'Books'}),
    }
    async with open_tui('inbox') as tui:
        await tui.highlight('New')
        await tui.press('T')
        await tui.choose(status)
        await tui.choose(choice)
        await tui.row_gone('New')
        await tui.settle()
    assert tarn['New'] == expected


async def test_edit_a_field_and_the_name(tarn: FakeTarn):
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Success condition')
        await tui.fill('Fence is green')
        await tui.told('updated')
        await tui.settle()
        assert tarn['Paint fence']['success'] == 'Fence is green'
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Name')
        await tui.fill('Stain fence')
        await tui.highlight('Stain fence')
    assert FENCE not in tarn.notes


async def test_done_steps_and_drop(tarn: FakeTarn):
    tarn['Mow lawn']['next_step'] = '1. Fuel\n2. Mow'
    tarn.notes['GTD/Habit.md'] = item(status='Recurring')
    async with open_tui('next-steps') as tui:
        await tui.highlight('Fuel')
        await tui.press('X')
        await tui.told('Step done')
        await tui.settle()
        assert tarn['Mow lawn']['next_step'] == '1. Mow'
        await tui.highlight('Paint fence')
        await tui.press('D')
        await tui.confirm()
        await tui.celebrate()
        await tui.settle()
    assert tarn['Paint fence']['status'] == 'Done'
    async with open_tui('recurring') as tui:
        await tui.highlight('Habit')
        await tui.press('D')
        await tui.confirm()
        await tui.row_gone('Habit')
        await tui.settle()
    assert list(tarn.trash) == ['GTD/Habit.md']


async def test_reschedule_and_snooze(tarn: FakeTarn):
    tarn.notes['GTD/Weekly: bins.md'] = item(
        status='Recurring', due=_day(-1), next_step='Bins out'
    )
    async with open_tui('next-steps') as tui:
        await tui.highlight('Bins out')
        await tui.press('D')
        await tui.choose('Reschedule')
        await tui.confirm()
        await tui.row_gone('Bins out')
        await tui.highlight('Paint fence')
        await tui.press('S')
        await tui.choose('Tomorrow')
        await tui.row_gone('Paint fence')
        await tui.settle()
    assert tarn['Weekly: bins']['last_done'] == _day(0)
    assert tarn['Weekly: bins']['due'] == _day(7)
    assert tarn['Paint fence']['follow_up'] == _day(1)


async def test_notes(tarn: FakeTarn, monkeypatch):
    tarn.notes[FENCE].body = 'one coat'
    fake_editor(monkeypatch, lambda text: text.replace('one', 'two'))
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.until(lambda: 'one coat' in tui.detail(), 'the notes')
        await tui.press('N')
        await tui.told('Notes saved')
    assert tarn.notes[FENCE].body == 'two coat'


async def test_notes_that_cannot_be_saved_go_to_the_clipboard(
    tarn: FakeTarn, monkeypatch
):
    copied: list[str] = []
    monkeypatch.setattr(
        clipboard, 'copy_text', lambda text: bool(copied.append(text) or True)
    )
    config.save_config({'notes_editor': 'inline'})
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.press('N')
        await tui.until(lambda: len(tui.app.screen_stack) > 1, 'the editor')
        tarn.fail_with = 500
        await tui.edit_notes('my words')
        await tui.told('Notes not saved')
    assert copied == ['my words']


async def test_add_to_a_list_and_hidden_list_edits(tarn: FakeTarn):
    tarn.notes['GTD/Dune.md'] = Note(
        {'status': 'List', 'list_category': 'Books'}
    )
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.press('A')
        await tui.choose('Books')
        await tui.fill('Emma')
        await tui.fill('')
        await tui.highlight('Emma')
        for key in ('+', '-', ')'):
            await tui.press(key)
            assert len(tui.app.screen_stack) == 1
        actions = {b.action for _, b in _active(tui.app)}
        assert 'move_item' in actions
        assert 'add_category' not in actions
    assert tarn['Emma']['list_category'] == 'Books'


def _active(app) -> list:
    return [(b.node, b.binding) for b in app.screen.active_bindings.values()]


async def test_a_failed_write_says_so_in_plain_words(tarn: FakeTarn):
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        tarn.fail_with = 500
        await tui.press('M')
        await tui.told('Tarn could not do that')
        assert not any('secret' in toast for toast in tui.toasts())


async def test_a_failed_load_names_tarn(tarn: FakeTarn):
    tarn.fail_with = 500
    async with open_tui('projects') as tui:
        await tui.told('Tarn error')


async def test_the_review_ticks_tarns_steps(tarn: FakeTarn):
    tarn.notes['GTD/Later.md'] = item(follow_up=_day(3))
    async with open_tui('next-steps') as tui:
        await tui.highlight('Weekly Review')
        await tui.press('W')
        await tui.modal(WeeklyReviewScreen)
        await tui.press('enter')
        browse = await tui.modal(ProjectsBrowseScreen)
        names = {e.header for e in browse._entries}  # noqa: SLF001
        assert names == {'Paint fence', 'Mow lawn'}
        await tui.press('escape')
        await tui.celebrate()
        await tui.press('j', 'enter')
        browse = await tui.modal(ProjectsBrowseScreen)
        assert [e.header for e in browse._entries] == ['Later']  # noqa: SLF001
        await tui.press('escape')
        await tui.celebrate()
    assert tarn.review['done'] == [0, 1, 3]


async def test_the_review_does_not_open_over_unread_ticks(tarn: FakeTarn):
    async with open_tui('next-steps') as tui:
        await tui.highlight('Weekly Review')
        tarn.fail_with = 500
        await tui.press('W')
        await tui.told('Review not opened')
        assert len(tui.app.screen_stack) == 1


@pytest.mark.usefixtures('tarn')
async def test_search_finds_a_tarn_item():
    from textual.widgets import Input

    async with open_tui('projects') as tui:
        await tui.press('/')
        await tui.until(lambda: len(tui.app.screen_stack) > 1, 'the palette')
        tui.app.screen.query_one(Input).value = 'Mow'
        await tui.until(
            lambda: any(
                'Mow' in str(option.prompt)
                for option in tui.app.screen.query_one('CommandList')._options  # noqa: SLF001
            ),
            'a hit',
        )


@pytest.mark.parametrize(
    'text',
    ['- [x] Measure it', '[/', '[[Home|house]]', 'ends in \\', '[red]a'],
)
async def test_brackets_in_an_item_are_shown_as_typed(tarn: FakeTarn, text):
    tarn.notes[FENCE].body = f'first\n{text}\nlast'
    tarn['Paint fence'].update(success=text, next_step=text, title=text)
    async with open_tui('projects') as tui:
        await tui.highlight(text)
        await tui.until(lambda: 'last' in tui.detail(), 'the notes')
        assert tui.detail().count(text) == 4
    async with open_tui('next-steps') as tui:
        await tui.highlight(text)


async def test_triage_to_a_list_asks_which_despite_a_context(tarn: FakeTarn):
    tarn.notes['GTD/Buy milk.md'] = item(status='Triage', context='Store')
    async with open_tui('inbox') as tui:
        await tui.highlight('Buy milk')
        await tui.press('T')
        await tui.choose('List')
        await tui.choose_new('Groceries')
        await tui.row_gone('Buy milk')
        await tui.settle()
    assert tarn['Buy milk']['status'] == 'List'
    assert tarn['Buy milk']['list_category'] == 'Groceries'


async def test_the_first_list_and_area_can_be_typed(tarn: FakeTarn):
    tarn.notes['GTD/Idea.md'] = Note({'status': 'Someday/Maybe'})
    async with open_tui('lists') as tui:
        await tui.press('A')
        await tui.choose_new('Books')
        await tui.fill('Emma')
        await tui.fill('')
        await tui.highlight('Emma')
    assert tarn['Emma']['list_category'] == 'Books'
    async with open_tui('someday') as tui:
        await tui.highlight('Idea')
        await tui.press('(')
        await tui.choose_new('Health')
        await tui.told('Health')
        await tui.settle()
    assert tarn['Idea']['area'] == 'Health'


async def test_a_review_tick_that_is_not_saved_is_taken_back(tarn: FakeTarn):
    tarn.review['done'] = [0, 1, 2, 3, 4, 5, 6]
    async with open_tui('next-steps') as tui:
        await tui.highlight('Weekly Review')
        await tui.press('W')
        await tui.modal(WeeklyReviewScreen)
        await tui.press(*'j' * 8)
        save = tarn._put_review  # noqa: SLF001
        tarn._put_review = lambda _b: None  # noqa: SLF001
        await tui.press('enter')
        await tui.told('Step not saved')
        await tui.modal(WeeklyReviewScreen)
        tarn._put_review = save  # noqa: SLF001
        await tui.press('enter')
        await tui.celebrate()
        await tui.settle()
    assert tarn.review['lastCompleted'] == _day(0)
