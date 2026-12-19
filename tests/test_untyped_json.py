"""Wrong-shaped values from JSON stop where the JSON is read."""

import json
from pathlib import Path

import pytest

from gtd import storage
from gtd.notion import config
from gtd.notion.models import ProjectEntry


@pytest.mark.parametrize(
    ('stored', 'expected'),
    [
        ({'calendar_day_start': '09:00'}, '09:00'),
        ({'calendar_day_start': 9}, None),
        ({'calendar_day_start': None}, None),
        ({}, None),
    ],
)
def test_config_value_is_text_or_none(
    stored: dict[str, object],
    expected: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / 'config.json'
    path.write_text(json.dumps(stored))
    monkeypatch.setattr(config, 'CONFIG_PATH', path)

    assert config.get_config_value('calendar_day_start') == expected


@pytest.mark.parametrize(
    ('stored', 'expected'),
    [('2026-08-19', '2026-08-19'), (20260819, None), (None, None)],
)
def test_habit_date_is_text_or_none(
    stored: object,
    expected: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / 'habits.json'
    path.write_text(json.dumps({'stretch': stored}))
    monkeypatch.setattr(storage, 'HABITS_PATH', path)

    assert storage.get_weekly_habit_date('stretch') == expected


def test_null_text_in_a_page_reads_as_empty() -> None:
    page = {
        'id': 'p1',
        'properties': {
            'Header': {'title': [{'plain_text': None}]},
            'Status': {'select': {'name': None}},
            'Next Actionable Step': {
                'rich_text': [{'plain_text': None}, {'plain_text': 'Call'}],
            },
            'Due Date': {'date': {'start': None}},
        },
    }

    entry = ProjectEntry.from_page(page)

    assert (entry.header, entry.status) == ('', '')
    assert entry.next_step == 'Call'
    assert entry.due_date is None
