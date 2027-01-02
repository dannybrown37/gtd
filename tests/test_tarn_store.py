"""Reading and changing items: what tarn holds afterwards."""

from __future__ import annotations

import subprocess
import tempfile
from datetime import date, timedelta

from typing import TYPE_CHECKING

import pytest

from gtd import storage
from gtd.notion import client, entries, views
from gtd.tarn import review
from gtd.tarn.api import TarnConflictError, TarnGoneError
from gtd.tarn.link import TarnError

from tests.fake_tarn import Note, item

if TYPE_CHECKING:
    from pathlib import Path

    from gtd.notion.models import ProjectEntry
    from tests.fake_tarn import FakeTarn


FENCE = 'GTD/Paint fence.md'


def _day(offset: int) -> str:
    return (date.today() + timedelta(days=offset)).isoformat()


def _entry(name: str = 'Paint fence') -> ProjectEntry:
    return next(e for e in views.fetch_entries() if e.header == name)


def test_an_item_becomes_an_entry(tarn: FakeTarn):
    tarn['Paint fence'].update(
        due='2026-08-01',
        follow_up='2026-07-20',
        snooze_until='2026-07-20T18:00',
        last_done='2026-07-13',
        area='House',
        list_category='Jobs',
    )
    entry = _entry()
    assert entry.page_id == FENCE
    assert entry.status == 'Current Project'
    assert (entry.context, entry.area) == ('Home', 'House')
    assert entry.next_step == 'Buy paint'
    assert entry.success_condition == 'Fence is blue'
    assert (entry.due_date, entry.follow_up_date) == (
        '2026-08-01',
        '2026-07-20',
    )
    assert entry.snooze_until == '2026-07-20T18:00'
    assert entry.last_done == '2026-07-13'
    assert entry.list_category == 'Jobs'


def test_update_sends_only_what_changed_and_blank_clears(tarn: FakeTarn):
    tarn['Paint fence']['due'] = '2026-08-01'
    client.update_page(
        FENCE, client.build_property_update(context='Shed', due_date='')
    )
    [sent] = tarn.sent('POST', '/api/gtd/update')
    assert sent['patch'] == {'context': 'Shed', 'due': None}
    assert 'due' not in tarn['Paint fence']


def test_a_renamed_item_can_still_be_changed_by_its_old_row(tarn: FakeTarn):
    client.update_page(FENCE, client.build_property_update(name='Stain fence'))
    client.update_page(
        FENCE, client.build_property_update(name='Oil fence', context='Shed')
    )
    client.complete_page(FENCE)
    assert FENCE not in tarn.notes
    assert tarn['Oil fence']['status'] == 'Done'
    assert tarn['Oil fence']['context'] == 'Shed'


def test_every_other_action_follows_a_rename_too(tarn: FakeTarn):
    tarn['Paint fence']['status'] = 'Triage'
    entry = _entry()
    client.update_page(FENCE, client.build_property_update(name='Stain fence'))
    body = client.get_page_body(FENCE)
    client.replace_page_body(FENCE, 'two coats', was=body)
    client.triage_entry(entry, status='Waiting For', context='Phone')
    assert set(tarn.notes) == {'GTD/Stain fence.md', 'GTD/Mow lawn.md'}
    assert tarn.notes['GTD/Stain fence.md'].body == 'two coats'
    assert tarn['Stain fence']['status'] == 'Waiting For'
    client.archive_page(FENCE)
    assert list(tarn.trash) == ['GTD/Stain fence.md']


def test_an_old_name_used_again_means_the_new_item(tarn: FakeTarn):
    client.update_page(FENCE, client.build_property_update(name='Stain fence'))
    tarn.notes[FENCE] = item()
    views.fetch_entries()
    client.complete_page(FENCE)
    assert tarn['Paint fence']['status'] == 'Done'
    assert tarn['Stain fence']['status'] == 'Current Project'


def test_a_list_sent_before_a_rename_does_not_undo_it(
    tarn: FakeTarn, monkeypatch
):
    answer = tarn._items  # noqa: SLF001

    def rename_meanwhile(body: dict) -> dict:
        reply = answer(body)
        monkeypatch.setattr(tarn, '_items', answer)
        client.update_page(
            FENCE, client.build_property_update(name='Stain fence')
        )
        return reply

    monkeypatch.setattr(tarn, '_items', rename_meanwhile)
    views.fetch_entries()
    client.complete_page(FENCE)
    assert tarn['Stain fence']['status'] == 'Done'


@pytest.mark.usefixtures('tarn')
def test_a_name_cannot_be_blank():
    with pytest.raises(TarnError, match='needs a name'):
        client.update_page(FENCE, client.build_property_update(name=''))


def test_done_keeps_the_note_and_delete_moves_it_to_trash(tarn: FakeTarn):
    client.complete_page(FENCE)
    client.archive_page('GTD/Mow lawn.md')
    assert tarn['Paint fence']['status'] == 'Done'
    assert tarn['Paint fence']['completed'] == _day(0)
    assert list(tarn.trash) == ['GTD/Mow lawn.md']
    assert views.fetch_entries() == []


def test_the_same_step_ticked_twice_moves_on_once(tarn: FakeTarn):
    steps = '1. Buy paint\n2. Sand\n3. Paint'
    tarn['Paint fence']['next_step'] = steps
    client.advance_step(FENCE, steps)
    client.advance_step(FENCE, steps)
    assert tarn['Paint fence']['next_step'] == '1. Sand\n2. Paint'


def test_a_tick_on_an_old_row_keeps_steps_changed_in_tarn(tarn: FakeTarn):
    tarn['Paint fence']['next_step'] = '1. Scrape\n2. Paint'
    client.advance_step(FENCE, '1. Buy paint\n2. Paint')
    assert tarn['Paint fence']['next_step'] == '1. Scrape\n2. Paint'


def test_reschedule_is_tarns(tarn: FakeTarn):
    tarn['Paint fence'].update(status='Recurring', due=_day(-3))
    client.reschedule_page(FENCE, _day(7))
    assert tarn['Paint fence']['due'] == _day(7)
    assert tarn['Paint fence']['last_done'] == _day(0)


@pytest.mark.parametrize(
    ('status', 'due', 'expected_due'),
    [
        ('Recurring', _day(-1), _day(3)),
        ('Recurring', _day(5), _day(5)),
        ('Current Project', _day(-1), _day(-1)),
    ],
)
def test_snooze_moves_only_a_recurring_items_old_due_date(
    tarn: FakeTarn, status, due, expected_due
):
    tarn['Paint fence'].update(
        status=status, due=due, snooze_until=f'{_day(0)}T18:00'
    )
    client.snooze_entry(_entry(), _day(3))
    assert tarn['Paint fence']['follow_up'] == _day(3)
    assert tarn['Paint fence']['due'] == expected_due
    assert 'snooze_until' not in tarn['Paint fence']


def test_triage_does_not_overwrite_a_step_with_do_it(tarn: FakeTarn):
    entry = _entry()
    tarn['Paint fence']['next_step'] = 'Changed in tarn'
    client.triage_entry(entry, status='Waiting For', context='Phone')
    assert tarn['Paint fence']['next_step'] == 'Changed in tarn'
    assert tarn['Paint fence']['follow_up'] == _day(7)


def test_triage_without_a_step_takes_tarns_default(tarn: FakeTarn):
    del tarn['Paint fence']['next_step']
    client.triage_entry(_entry(), status='Current Project', context='Phone')
    assert tarn['Paint fence']['next_step'] == 'Do it'


def test_a_list_item_is_made_whole(tarn: FakeTarn):
    client.create_list_item('Dune', 'Books', 'Paperback')
    assert tarn['Dune'] == {
        'status': 'List',
        'list_category': 'Books',
        'success': 'Paperback',
        'created': _day(0),
    }


def test_an_unreadable_list_is_an_error_not_an_empty_one(
    tarn: FakeTarn, monkeypatch
):
    monkeypatch.setattr(tarn, '_items', lambda _b: {'items': None})
    with pytest.raises(TarnError, match='cannot read'):
        views.inbox_entries()


# --- Notes ---


@pytest.mark.parametrize('missing', ['body', 'hash'])
def test_an_unreadable_note_is_an_error_not_text(
    tarn: FakeTarn, monkeypatch, missing
):
    reply = {'body': 'one coat', 'hash': 'x', missing: None}
    monkeypatch.setattr(tarn, '_read', lambda _path: reply)
    with pytest.raises(TarnError, match='cannot read'):
        client.get_page_body(FENCE)


def test_saving_notes_leaves_the_properties_alone(tarn: FakeTarn):
    tarn.notes[FENCE].body = 'old'
    before = dict(tarn['Paint fence'])
    body = client.get_page_body(FENCE)
    assert client.replace_page_body(FENCE, 'new', was=body) == 'new'
    assert tarn.notes[FENCE] == Note(before, 'new')


def test_saving_over_a_change_keeps_both(tarn: FakeTarn):
    body = client.get_page_body(FENCE)
    tarn.notes[FENCE].body = 'typed in tarn'
    # A later read of the same note must not make the old text look current.
    client.get_page_body(FENCE)
    with pytest.raises(TarnConflictError, match='new Inbox item'):
        client.replace_page_body(FENCE, 'typed in gtd', was=body)
    assert tarn.notes[FENCE].body == 'typed in tarn'
    [copy] = [n for p, n in tarn.notes.items() if '(unsaved' in p]
    assert copy.body == 'typed in gtd'
    assert copy.props['status'] == 'Triage'


def test_a_note_moved_meanwhile_is_not_made_again(tarn: FakeTarn):
    body = client.get_page_body(FENCE)
    tarn.notes['GTD/Moved.md'] = tarn.notes.pop(FENCE)
    with pytest.raises(TarnGoneError, match='moved or deleted'):
        client.replace_page_body(FENCE, 'typed in gtd', was=body)
    assert FENCE not in tarn.notes
    assert any(n.body == 'typed in gtd' for n in tarn.notes.values())


def test_tarns_merge_is_what_is_shown(tarn: FakeTarn, monkeypatch):
    body = client.get_page_body(FENCE)
    monkeypatch.setattr(
        tarn, '_save', lambda _b: {'hash': 'x', 'merged': True, 'body': 'both'}
    )
    assert client.replace_page_body(FENCE, 'mine', was=body) == 'both'


@pytest.mark.usefixtures('tarn')
def test_notes_that_were_never_read_are_not_saved():
    with pytest.raises(TarnError, match='not read from tarn'):
        client.replace_page_body(FENCE, 'mine', was='')


# --- The fzf preview ---


def test_the_preview_uses_no_file_and_no_notion(
    tarn: FakeTarn, monkeypatch, tmp_path: Path
):
    monkeypatch.setattr(tempfile, 'tempdir', str(tmp_path))
    tarn.notes[FENCE].body = 'Two coats'
    shown: list[str] = []
    files: list[Path] = []

    def pick(headers: list[str], *, preview: str, **_kw: object) -> str:
        for header in (headers[0], headers[0], 'no such row'):
            command = preview.replace('{}', f"'{header}'")
            done = subprocess.run(  # noqa: S602
                command, shell=True, capture_output=True, text=True, check=True
            )
            shown.append(done.stdout)
        files.extend(p for p in tmp_path.rglob('*') if p.is_file())
        return headers[0]

    monkeypatch.setattr(entries, 'fzf_on_a_list', pick)
    chosen = entries.select_entry(views.fetch_entries())
    assert chosen is not None
    assert chosen.page_id == FENCE
    assert 'Next step: Buy paint' in shown[0]
    assert 'Two coats' in shown[0]
    assert shown[1] == shown[0]
    assert not shown[2].strip()
    assert files == []
    assert list(tmp_path.iterdir()) == []


def test_a_preview_without_its_notes_still_shows_the_fields(
    tarn: FakeTarn,
):
    from gtd.tarn import store

    found = views.fetch_entries()
    tarn.fail_with = 500
    with store.entry_preview(found, include_body=True) as command:
        out = subprocess.run(  # noqa: S602
            command.replace('{}', "'Mow lawn'"),
            shell=True,
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    assert 'Fuel the mower' in out


# --- The weekly review ---


def test_review_steps_are_tarns():
    assert len(review.REVIEW_STEPS) == 8
    assert review.REVIEW_STEPS[3] == ('Review Incubation', 'incubation')


def test_ticks_and_completion_are_shared_with_tarn(tarn: FakeTarn):
    tarn.review = {
        'done': [2],
        'lastCompleted': '2026-01-05',
        'startedAt': None,
    }
    storage.set_review_step(3, done=True)
    assert tarn.review == {
        'done': [2, 3],
        'lastCompleted': '2026-01-05',
        'startedAt': _day(0),
    }
    tarn.review['startedAt'] = _day(-2)
    storage.set_review_step(3, done=False)
    assert tarn.review['startedAt'] == _day(-2)
    assert not storage.habit_done_this_week('weekly_review')
    storage.set_weekly_habit_date('weekly_review')
    assert tarn.review == {
        'done': [],
        'lastCompleted': _day(0),
        'startedAt': None,
    }
    assert storage.habit_done_this_week('weekly_review')


def test_reset_keeps_the_last_completed_day(tarn: FakeTarn):
    tarn.review = {
        'done': [1],
        'lastCompleted': '2026-01-05',
        'startedAt': '2026-01-12',
    }
    storage.reset_review_state()
    assert tarn.review == {
        'done': [],
        'lastCompleted': '2026-01-05',
        'startedAt': None,
    }


@pytest.mark.usefixtures('tarn')
def test_a_step_out_of_range_is_refused():
    with pytest.raises(IndexError):
        storage.set_review_step(8, done=True)


def test_an_unreadable_review_never_reads_as_blank_ticks(tarn: FakeTarn):
    tarn.fail_with = 500
    with pytest.raises(TarnError):
        storage.save_review_state([False] * 8)
    # The reminder row is only a display, so it stays quiet.
    assert storage.get_weekly_habit_date('weekly_review') is None
