"""The shell around the tabs: moving between them, search, failures."""

from __future__ import annotations


import httpx
import pytest
from textual.command import CommandPalette
from textual.widgets import Input, TabbedContent, Tabs

from gtd.gtd_tui import GTDApp
from gtd.notion import client

from tests.tui_driver import (
    FakeNotion,
    Tui,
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


def _active(tui: Tui) -> str:
    return tui.app.query_one('#tabs', TabbedContent).active


async def test_h_and_l_walk_the_tabs_and_wrap_around() -> None:
    async with open_tui(every_tab=True) as tui:
        await tui.press('l')
        assert _active(tui) == 'tab-calendar'
        await tui.press('h', 'h')
        assert _active(tui) == 'tab-lists'
        await tui.press('l')
        assert _active(tui) == 'tab-next-steps'


async def test_k_at_the_top_reaches_the_tabs_and_j_comes_back() -> None:
    async with open_tui('projects') as tui:
        await tui.highlight('Mow lawn')
        await tui.press('k')
        await tui.highlight('Paint fence')
        await tui.press('k')
        await tui.until(
            lambda: tui.app.query_one(Tabs).has_focus, 'the tab bar'
        )
        await tui.press('j')
        await tui.until(lambda: tui.list.has_focus, 'the list')


@pytest.mark.parametrize(
    ('fields', 'tab'),
    [
        ({}, 'tab-next-steps'),
        ({'follow_up_date': '2999-01-01'}, 'tab-snoozed'),
        ({'status': 'Waiting For'}, 'tab-waiting'),
        ({'status': 'Recurring'}, 'tab-recurring'),
        ({'status': 'Someday/Maybe', 'area': 'Family'}, 'tab-someday'),
        ({'status': 'Triage'}, 'tab-inbox'),
    ],
)
async def test_search_jumps_to_the_entry_on_its_own_tab(
    notion: FakeNotion, fields: dict[str, str], tab: str
) -> None:
    notion.entries['x1'] = make_entry('x1', header='Zebra crossing', **fields)
    async with open_tui(every_tab=True) as tui:
        await tui.press('/')
        palette = await tui.modal(CommandPalette)
        palette.query_one(Input).value = 'zebra'
        await tui.until(
            lambda: bool(palette.query('OptionList').first().option_count),  # type: ignore[attr-defined]
            'a search hit',
        )
        await tui.press('down', 'enter')
        await tui.until(lambda: _active(tui) == tab, tab)
        await tui.until(
            lambda: 'Zebra crossing' in tui.detail(), 'the entry itself'
        )


@pytest.mark.parametrize(
    ('error', 'toast'),
    [
        (httpx.ReadTimeout('slow'), 'Notion timed out — try again'),
        (httpx.ConnectError('no route'), 'Network error: no route'),
    ],
)
async def test_a_network_failure_is_a_toast_not_a_crash(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    toast: str,
) -> None:
    def fail(*_a: object) -> None:
        raise error

    async with open_tui('projects') as tui:
        monkeypatch.setattr(client, 'update_page', fail)
        await tui.highlight('Paint fence')
        await tui.press('U')
        await tui.choose('Name')
        await tui.fill('Stain fence')
        await tui.told(toast)
        assert tui.app.is_running


async def test_q_quits() -> None:
    app = GTDApp()
    async with app.run_test() as pilot:
        await pilot.press('q')
        await pilot.pause()
        assert not app.is_running
