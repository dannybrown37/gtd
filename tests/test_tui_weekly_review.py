"""The guided weekly review, from the habit row to the fireworks."""

from __future__ import annotations


import pytest
from textual.widgets import Static

from gtd import storage
from gtd.gtd_tui import (
    ProjectsBrowseScreen,
    SomedayBrowseScreen,
    WaitingForBrowseScreen,
    WeeklyReviewScreen,
)
from gtd.storage import REVIEW_STEPS
from gtd.tui import SelectModal

from tests.tui_driver import (
    FakeNotion,
    Tui,
    fake_editor,
    isolate_local_state,
    make_entry,
    open_tui,
)
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures('notion')]

TOTAL = len(REVIEW_STEPS)


@pytest.fixture
def notion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeNotion:
    isolate_local_state(monkeypatch, tmp_path)
    fake = FakeNotion(
        make_entry('p1'),
        make_entry('p2', header='Mow lawn'),
    )
    fake.install(monkeypatch)
    return fake


def _step(action: str) -> int:
    return [a for _, a in REVIEW_STEPS].index(action)


def _finish_all_but(*open_steps: int) -> None:
    storage.local_save_review_state(
        [i not in open_steps for i in range(TOTAL)]
    )


async def _open_review(tui: Tui) -> WeeklyReviewScreen:
    await tui.highlight('Weekly Review')
    await tui.press('W')
    return await tui.modal(WeeklyReviewScreen)


async def _launch(tui: Tui) -> WeeklyReviewScreen:
    review = await _open_review(tui)
    await tui.press('space')
    return review


def _line(review: WeeklyReviewScreen, step: int) -> str:
    return str(review.query_one(f'#review-step-{step}', Static).render())


async def test_the_review_resumes_at_the_first_open_step() -> None:
    _finish_all_but(3, 5)
    async with open_tui() as tui:
        review = await _open_review(tui)
        assert '►' in _line(review, 3)
        await tui.press('j', 'j')
        assert '►' in _line(review, 5)
        await tui.press('k')
        assert '►' in _line(review, 4)


async def test_finishing_the_last_step_marks_the_week_done() -> None:
    last = _step('manual')
    _finish_all_but(last)
    async with open_tui() as tui:
        await _launch(tui)
        assert f'{TOTAL}/{TOTAL} steps' in await tui.celebrate()
        await tui.told('done for this week')
        await tui.until(
            lambda: any('last: ' in row for row in tui.rows()),
            'the habit row to turn green',
        )

    assert storage.habit_done_this_week('weekly_review')


async def test_closing_early_keeps_progress_but_not_the_habit() -> None:
    first, second = [
        i for i, (_, action) in enumerate(REVIEW_STEPS) if action == 'manual'
    ]
    _finish_all_but(first, second)
    async with open_tui() as tui:
        await _launch(tui)
        assert f'{TOTAL - 1}/{TOTAL} steps' in await tui.celebrate()
        await tui.cancel(WeeklyReviewScreen)
        await tui.settle()

    done = storage.load_review_state(TOTAL)
    assert (done[first], done[second]) == (True, False)
    assert not storage.habit_done_this_week('weekly_review')


async def test_a_done_step_can_be_reopened() -> None:
    storage.local_save_review_state([True] * TOTAL)
    async with open_tui() as tui:
        review = await _launch(tui)
        await tui.until(lambda: '[ ]' in _line(review, 0), 'an open step')

    assert storage.load_review_state(TOTAL) == [False] + [True] * (TOTAL - 1)


@pytest.mark.parametrize('yes', [True, False])
async def test_reset_asks_first(*, yes: bool) -> None:
    _finish_all_but(3)
    before = storage.load_review_state(TOTAL)
    async with open_tui() as tui:
        await _open_review(tui)
        await tui.press('X')
        await tui.confirm(yes=yes)
        if yes:
            await tui.told('Review progress reset')
        await tui.settle_screen()

    after = storage.load_review_state(TOTAL)
    assert after == ([False] * TOTAL if yes else before)


async def test_the_inbox_step_triages_what_is_waiting(
    notion: FakeNotion,
) -> None:
    notion.entries['t1'] = make_entry(
        't1', header='Read Dune', status='Triage', context=''
    )
    _finish_all_but(_step('triage'))
    async with open_tui() as tui:
        await _launch(tui)
        await tui.choose('List')
        await tui.choose('Books')
        await tui.celebrate()

    entry = notion.entries['t1']
    assert (entry.status, entry.list_category) == ('List', 'Books')


async def test_leaving_triage_early_leaves_the_step_open(
    notion: FakeNotion,
) -> None:
    notion.entries['t1'] = make_entry('t1', status='Triage', context='')
    _finish_all_but(_step('triage'))
    async with open_tui() as tui:
        review = await _launch(tui)
        await tui.cancel()
        await tui.until(lambda: tui.app.screen is review, 'the review')

    assert storage.load_review_state(TOTAL)[_step('triage')] is False


async def test_projects_are_parked_dropped_and_resequenced_on_exit(
    notion: FakeNotion, monkeypatch: pytest.MonkeyPatch
) -> None:
    notion.entries['p3'] = make_entry('p3', header='Fix tap')
    fake_editor(monkeypatch, lambda _text: 'Call plumber')
    _finish_all_but(_step('projects'))
    async with open_tui() as tui:
        await _launch(tui)
        browse = await tui.modal(ProjectsBrowseScreen)
        await tui.press('S')
        await tui.confirm()
        await tui.modal(ProjectsBrowseScreen)
        await tui.press('D')
        await tui.confirm()
        await tui.modal(ProjectsBrowseScreen)
        await tui.press('E')
        await tui.told('Steps updated: Fix tap')
        assert notion.write_count == 0
        title = str(browse.query_one('.sb-title', Static).render())
        assert title == 'Current Projects  (1 item)'
        await tui.cancel(ProjectsBrowseScreen)
        await tui.celebrate()

    assert notion.entries['p1'].status == 'Someday/Maybe'
    assert 'p2' not in notion.entries
    assert notion.entries['p3'].next_step == '1. Call plumber'


async def test_dealing_with_every_project_ends_the_step(
    notion: FakeNotion,
) -> None:
    del notion.entries['p2']
    _finish_all_but(_step('projects'))
    async with open_tui() as tui:
        await _launch(tui)
        await tui.modal(ProjectsBrowseScreen)
        await tui.press('D')
        await tui.confirm()
        await tui.celebrate()

    assert notion.entries == {}


async def test_waiting_items_change_status_on_exit(
    notion: FakeNotion,
) -> None:
    for entry in notion.entries.values():
        entry.status = 'Waiting For'
    _finish_all_but(_step('waiting'))
    async with open_tui() as tui:
        await _launch(tui)
        await tui.modal(WaitingForBrowseScreen)
        await tui.press('j', 'k', 'S')
        picker = await tui.modal(SelectModal)
        assert 'Waiting For' not in tui.offered(picker)
        await tui.choose('Current Project')
        await tui.cancel(WaitingForBrowseScreen)
        await tui.celebrate()

    assert notion.entries['p1'].status == 'Current Project'
    assert notion.entries['p2'].status == 'Waiting For'


async def test_someday_items_are_activated_or_dropped_on_exit(
    notion: FakeNotion,
) -> None:
    for entry in notion.entries.values():
        entry.status = 'Someday/Maybe'
    _finish_all_but(_step('someday'))
    async with open_tui() as tui:
        await _launch(tui)
        await tui.modal(SomedayBrowseScreen)
        await tui.press('j', 'D')
        await tui.confirm()
        await tui.modal(SomedayBrowseScreen)
        await tui.press('A')
        await tui.confirm()
        await tui.celebrate()

    assert [e.page_id for e in notion.all()] == ['p1']
    assert notion.entries['p1'].status == 'Current Project'


@pytest.mark.parametrize(
    ('action', 'toast'),
    [
        ('projects', 'No current projects.'),
        ('waiting', 'No Waiting For items.'),
        ('someday', 'Someday/Maybe is empty.'),
        ('areas', 'No horizons defined.'),
    ],
)
async def test_a_step_with_nothing_to_review_completes_itself(
    notion: FakeNotion, action: str, toast: str
) -> None:
    notion.entries.clear()
    notion.areas.clear()
    _finish_all_but(_step(action))
    async with open_tui() as tui:
        await _launch(tui)
        await tui.told(toast)
        await tui.celebrate()

    assert all(storage.load_review_state(TOTAL))


async def test_each_area_is_checked_and_can_capture(
    notion: FakeNotion,
) -> None:
    all_good = 'All good — nothing falling through the cracks'
    _finish_all_but(_step('areas'), _step('manual'))
    async with open_tui() as tui:
        review = await _launch(tui)
        await tui.choose('Capture something to inbox')
        await tui.fill('Call Mum')
        await tui.choose(all_good)
        await tui.choose(all_good)
        await tui.celebrate()
        assert '(2 reviewed)' in _line(review, _step('areas'))

    captured = [e.header for e in notion.all() if e.status == 'Triage']
    assert captured == ['Call Mum']
