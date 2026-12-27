"""The views in tarn mode follow tarn's rules (its `shared/gtd.ts`)."""

from __future__ import annotations

from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from gtd.notion import views
from gtd.notion.log import _infer_reschedule_days

from tests.fake_tarn import Note, item
from tests.tui_driver import make_entry

if TYPE_CHECKING:
    from gtd.notion.models import ProjectEntry
    from tests.fake_tarn import FakeTarn

TODAY = '2026-07-20'
NOON = f'{TODAY}T12:00'


def _headers(entries: list[ProjectEntry]) -> set[str]:
    return {e.header for e in entries}


@pytest.mark.parametrize(
    ('until', 'hidden'),
    [
        (f'{TODAY}T18:00', True),
        (f'{TODAY}T12:00', False),
        (f'{TODAY}T09:00', False),
        # Only counts on its own day.
        ('2026-07-21T18:00', False),
        (None, False),
    ],
)
def test_a_later_today_snooze_hides_even_an_overdue_item(until, hidden):
    entry = make_entry(due_date='2026-07-01', snooze_until=until)
    assert views.is_due_today(entry, TODAY, NOON) is not hidden
    assert views.is_deferred(entry, TODAY, NOON) is hidden


@pytest.mark.parametrize(
    ('fields', 'due'),
    [
        ({'status': 'Recurring', 'last_done': '2026-07-15'}, False),
        ({'status': 'Recurring', 'last_done': '2026-07-09'}, True),
        ({'status': 'Recurring', 'last_done': None}, True),
        ({'header': 'Weekly: mow', 'last_done': '2026-07-15'}, False),
        ({'last_done': '2026-07-15'}, True),
    ],
)
def test_an_old_due_date_covered_by_the_last_done_day(fields, due):
    entry = make_entry(
        due_date='2026-07-10', follow_up_date='2026-07-25', **fields
    )
    assert views.is_due_today(entry, TODAY, NOON) is due


INBOX = {
    'new': (Note({'status': 'Triage'}), True),
    'no status': (Note(), True),
    'no context': (item(context=''), True),
    'no step': (item(next_step=''), True),
    'waiting, no date': (item(status='Waiting For'), True),
    'list, no category': (Note({'status': 'List'}), True),
    'no success': (item(success=''), False),
    'recurring': (Note({'status': 'Recurring'}), False),
    'someday': (Note({'status': 'Someday/Maybe'}), False),
    'odd': (Note({'status': 'Parked'}), False),
    '@Sam: talk': (Note({'status': 'Current Project'}), False),
    'done': (Note({'status': 'Done'}), False),
}


def test_the_inbox_is_tarns(tarn: FakeTarn):
    tarn.notes = {f'GTD/{name}.md': note for name, (note, _) in INBOX.items()}
    expected = {name for name, (_, shown) in INBOX.items() if shown}
    assert _headers(views.inbox_entries()) == expected


@pytest.mark.parametrize(
    'status', ['Someday/Maybe', 'List', 'Triage', '', 'Parked']
)
@pytest.mark.parametrize('name', ['Whole', '@Sam: budget'])
def test_next_steps_holds_only_live_statuses(tarn: FakeTarn, status, name):
    tarn.notes[f'GTD/{name}.md'] = item(status=status, list_category='x')
    assert _headers(views.next_steps_entries()) == {'Paint fence', 'Mow lawn'}


def test_status_views_and_search_filter_the_full_list(tarn: FakeTarn):
    today = date.today()
    tomorrow = (today + timedelta(days=1)).isoformat()
    tonight = f'{today}T23:59'
    tarn.notes |= {
        'GTD/Later.md': item(follow_up=tomorrow),
        'GTD/Tonight.md': item(snooze_until=tonight),
        'GTD/Dune.md': Note({'status': 'List', 'list_category': 'Books'}),
        'GTD/Old.md': item(status='Done'),
    }
    if datetime.now().strftime('%H:%M') == '23:59':
        pytest.skip('tonight is over')
    live = {'Paint fence', 'Mow lawn'}
    assert _headers(views.next_steps_entries()) == live
    assert _headers(
        views.entries_for_status('Current Project', follow_up='future')
    ) == {'Later', 'Tonight'}
    assert _headers(views.entries_for_status('List')) == {'Dune'}
    assert _headers(views.searchable_entries()) == {
        *live,
        'Later',
        'Tonight',
    }


def test_notes_outside_the_folder_never_become_entries(tarn: FakeTarn):
    tarn.notes['Health/Weight.md'] = item()
    assert _headers(views.fetch_entries()) == {'Paint fence', 'Mow lawn'}


@pytest.mark.parametrize(
    ('header', 'days'), [('Monthly: rent', 30), ('Yearly: MOT', 365)]
)
@pytest.mark.usefixtures('tarn')
def test_tarn_knows_longer_cadences(header, days):
    assert _infer_reschedule_days(header) == days


@pytest.mark.usefixtures('notion')
def test_notion_does_not():
    assert _infer_reschedule_days('Monthly: rent') is None
