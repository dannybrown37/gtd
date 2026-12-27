"""The shared dialogs and the detail pane, by keyboard and by button."""

from __future__ import annotations

from datetime import datetime, timedelta

import pytest
from textual.app import App
from textual.widgets import Button, Input, ListView, Static, Tabs

from gtd import storage
from gtd.gtd_tui import DetailPane, _habit_last_done_str
from gtd.tui import ConfirmModal, InputModal, SelectModal

from tests.tui_driver import FakeNotion, Tui, make_entry, open_tui


pytestmark = pytest.mark.anyio

FRUIT = ['Apple', 'Banana', 'Cherry']


async def _select(*keys: str, allow_new: bool = False) -> list[str | None]:
    """Press `keys` in a picker over FRUIT; what it returned, if it closed."""
    answers: list[str | None] = []
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(
            SelectModal('Fruit', FRUIT, allow_new=allow_new), answers.append
        )
        for key in keys:
            await pilot.press(key)
            await pilot.pause()
    return answers


@pytest.mark.parametrize(
    ('keys', 'picked'),
    [
        (['enter'], 'Apple'),
        (['j', 'j', 'enter'], 'Cherry'),
        (['j', 'j', 'k', 'enter'], 'Banana'),
        (['tab', 'down', 'down', 'up', 'enter'], 'Banana'),
        (['b', 'enter'], 'Banana'),
        (['tab', 'c', 'h', 'enter'], 'Cherry'),
        (['tab', 'tab', 'j', 'enter'], 'Banana'),
        (['escape'], None),
    ],
    ids=[
        'first',
        'j',
        'k',
        'arrows-while-filtering',
        'typing-in-the-list-filters',
        'filter',
        'tab-back-to-the-list',
        'escape',
    ],
)
async def test_select_modal_by_keyboard(
    keys: list[str], picked: str | None
) -> None:
    assert await _select(*keys) == [picked]


@pytest.mark.parametrize(
    ('allow_new', 'answers'), [(True, ['fig']), (False, [])]
)
async def test_only_a_picker_that_allows_it_creates_an_option(
    answers: list[str], *, allow_new: bool
) -> None:
    keys = ['tab', 'f', 'i', 'g', 'enter']
    assert await _select(*keys, allow_new=allow_new) == answers


@pytest.mark.parametrize(
    ('keys', 'answers'),
    [
        (['tab', 'a', 'p', 'p', 'enter'], ['Apple']),
        (['tab', 'a', 'p', 'p', 'down', 'enter'], ['app']),
        # A whole name is that option, not a new one.
        (['tab', *'apple', 'down', 'enter'], ['Apple']),
    ],
)
async def test_a_new_name_can_be_part_of_an_old_one(
    keys: list[str], answers: list[str]
) -> None:
    assert await _select(*keys, allow_new=True) == answers


async def test_the_create_hint_goes_when_something_matches() -> None:
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(SelectModal('Fruit', FRUIT, allow_new=True))
        hint = app.screen.query_one('#new-hint', Static)
        options = app.screen.query_one('#select-list', ListView)
        field = app.screen.query_one(Input)

        field.value = 'Fig'
        await pilot.pause()
        assert (hint.display, options.display) == (True, False)
        assert '"Fig"' in str(hint.render())

        field.value = 'App'
        await pilot.pause()
        assert (hint.display, options.display) == (False, True)


@pytest.mark.parametrize(
    ('button', 'answer'), [('#yes', True), ('#no', False)]
)
async def test_confirm_modal_buttons(button: str, *, answer: bool) -> None:
    answers: list[bool | None] = []
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(ConfirmModal('Drop it?'), answers.append)
        await pilot.pause()
        assert app.screen.query_one('#no', Button).has_focus
        await pilot.click(button)
        await pilot.pause()
    assert answers == [answer]


@pytest.mark.parametrize(
    ('keys', 'answer'),
    [(['space', 'h', 'i', 'space', 'enter'], 'hi'), (['escape'], None)],
)
async def test_input_modal_strips_or_cancels(
    keys: list[str], answer: str | None
) -> None:
    answers: list[str | None] = []
    app: App[None] = App()
    async with app.run_test() as pilot:
        await app.push_screen(InputModal('Name'), answers.append)
        await pilot.press(*keys)
        await pilot.pause()
    assert answers == [answer]


async def test_vim_keys_scroll_the_detail_pane(notion: FakeNotion) -> None:
    notion.notes['p1'] = '\n'.join(f'line {i}' for i in range(200))
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.until(lambda: 'line 199' in tui.detail(), 'the notes')
        pane = tui.pane.query_one(DetailPane)
        pane.focus()

        async def after(key: str) -> float:
            await tui.press(key)
            await tui.pilot.pause()
            return pane.scroll_y

        assert await after('j') == 3
        assert await after('j') == 6
        assert await after('k') == 3
        assert await after('G') == pane.max_scroll_y > 100
        assert await after('g') == 0


@pytest.mark.parametrize(
    ('key', 'row'),
    [('j', 'Mow lawn'), ('k', 'Paint fence'), ('G', 'Clean gutters')],
)
async def test_leaving_the_tab_bar_moves_the_cursor(
    notion: FakeNotion, key: str, row: str
) -> None:
    notion.entries['p3'] = make_entry('p3', header='Clean gutters')
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        tui.app.query_one(Tabs).focus()
        await tui.press(key)
        await tui.until(lambda: tui.list.has_focus, 'the list')
        await tui.until(lambda: row in tui.detail(), row)


async def test_refresh_shows_what_changed_elsewhere(
    notion: FakeNotion,
) -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        notion.entries['p3'] = make_entry('p3', header='Added on the phone')
        await tui.press('R')
        await tui.highlight('Added on the phone')
        assert len(tui.rows()) >= 3


def _updated(tui: Tui) -> bool:
    return 'Updated' in tui.detail()


@pytest.mark.parametrize(
    ('updated', 'shown'),
    [
        ('2026-07-09T00:00:00Z', True),
        ('2026-07-01T09:00:00Z', False),
        ('garbage', False),
    ],
    ids=['later-day', 'same-day', 'unparseable'],
)
async def test_updated_shows_only_when_it_says_something(
    notion: FakeNotion, updated: str, *, shown: bool
) -> None:
    notion.entries['p1'].updated_date = updated
    async with open_tui('projects') as tui:
        await tui.highlight('Paint fence')
        await tui.until(lambda: 'Paint fence' in tui.detail(), 'the detail')
        assert _updated(tui) is shown


@pytest.mark.usefixtures('notion')
@pytest.mark.parametrize(
    ('days_ago', 'expected'),
    [(None, 'never'), (0, 'today'), (2, '(2d ago)')],
)
def test_habit_last_done(
    monkeypatch: pytest.MonkeyPatch, days_ago: int | None, expected: str
) -> None:
    last = (
        None
        if days_ago is None
        else (datetime.now() - timedelta(days=days_ago)).date().isoformat()
    )
    monkeypatch.setattr(storage, 'get_weekly_habit_date', lambda _key: last)
    assert expected in _habit_last_done_str('weekly_review')
