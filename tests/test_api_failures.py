"""API edges: Notion down, a bad request, and what each view lets through.

Every write endpoint turns a Notion failure into a JSON 500 the webapp can
show as a toast. An exception escaping one would reach the phone as an HTML
error page it can't parse.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from gtd import api
from gtd.notion.client import build_property_update
from gtd.notion.models import ProjectEntry

if TYPE_CHECKING:
    from collections.abc import Iterator

    from flask.testing import FlaskClient

AUTH = {'Authorization': 'Bearer test-key'}

PAGE = {
    'id': 'p1',
    'created_time': '2026-08-01',
    'last_edited_time': '2026-08-01',
    'properties': {
        'Header': {'title': [{'plain_text': 'Ship it'}]},
        'Status': {'select': {'name': 'Current Project'}},
        'Next Actionable Step': {'rich_text': [{'plain_text': '1. Draft'}]},
    },
}


@pytest.fixture
def client(monkeypatch: pytest.MonkeyPatch) -> Iterator[FlaskClient]:
    monkeypatch.setenv('GTD_API_KEY', 'test-key')
    api.app.config['TESTING'] = True
    with api.app.test_client() as c:
        yield c


@pytest.fixture
def notion(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    fake.get_page.return_value = PAGE
    fake.get_page_body.return_value = 'Some notes'
    fake.get_areas.return_value = ['Health']
    fake.get_contexts.return_value = ['Work', 'Home']
    fake.get_list_categories.return_value = ['Movies', 'Books']
    fake.query_database.return_value = []
    for name in (
        'get_page',
        'get_page_body',
        'replace_page_body',
        'update_page',
        'archive_page',
        'query_database',
        'get_contexts',
        'get_areas',
        'add_area',
        'remove_area',
        'rename_area',
        'get_list_categories',
        'add_list_category',
        'remove_list_category',
        'rename_list_category',
        '_create_page',
    ):
        monkeypatch.setattr(api, name, getattr(fake, name.lstrip('_')))
    return fake


@pytest.mark.parametrize(
    ('failing', 'method', 'path', 'body', 'message'),
    [
        ('add_area', 'post', '/areas', {'name': 'New'}, 'add area'),
        ('remove_area', 'delete', '/areas/Health', None, 'remove area'),
        (
            'rename_area',
            'patch',
            '/areas/Health',
            {'new_name': 'Body'},
            'rename area',
        ),
        (
            'add_list_category',
            'post',
            '/list-categories',
            {'name': 'New'},
            'add list category',
        ),
        (
            'remove_list_category',
            'delete',
            '/list-categories/Movies',
            None,
            'remove list category',
        ),
        (
            'rename_list_category',
            'patch',
            '/list-categories/Movies',
            {'new_name': 'Films'},
            'rename list category',
        ),
        (
            'get_list_categories',
            'post',
            '/list/Movies',
            {'header': 'Arrival'},
            'retrieve list categories',
        ),
        (
            'create_page',
            'post',
            '/list/Movies',
            {'header': 'Arrival'},
            'add list item',
        ),
        (
            'get_contexts',
            'get',
            '/triage-schema',
            None,
            'fetch schema from Notion',
        ),
        (
            'update_page',
            'patch',
            '/entry/p1',
            {'header': 'X'},
            'Update failed: boom',
        ),
        (
            'get_page_body',
            'get',
            '/entry/p1/notes',
            None,
            'Could not read notes: boom',
        ),
        (
            'replace_page_body',
            'put',
            '/entry/p1/notes',
            {'notes': 'x'},
            'Could not save notes: boom',
        ),
        (
            'update_page',
            'post',
            '/entry/p1/complete-step',
            None,
            'Could not complete step: boom',
        ),
        (
            'update_page',
            'post',
            '/entry/p1/snooze',
            {'days': 1},
            'Snooze failed: boom',
        ),
        (
            'update_page',
            'post',
            '/done/p1',
            {'reschedule': '2026-09-01'},
            'Reschedule failed: boom',
        ),
    ],
)
def test_a_notion_failure_is_a_json_500(
    client, notion, *, failing, method, path, body, message
):
    getattr(notion, failing).side_effect = RuntimeError('boom')
    response = getattr(client, method)(path, headers=AUTH, json=body)
    assert response.status_code == 500
    assert message in response.get_json()['error']


@pytest.mark.parametrize(
    ('method', 'path', 'body', 'code', 'message'),
    [
        ('patch', '/areas/Health', {}, 400, 'new_name is required'),
        ('patch', '/areas/Nope', {'new_name': 'X'}, 404, 'Unknown area'),
        (
            'patch',
            '/list-categories/Movies',
            {},
            400,
            'new_name is required',
        ),
        (
            'patch',
            '/list-categories/Nope',
            {'new_name': 'X'},
            404,
            'Unknown category',
        ),
        (
            'post',
            '/entry/p1/snooze',
            {'days': 'soon'},
            400,
            'days must be an integer',
        ),
        (
            'post',
            '/done/p1',
            {'reschedule': 'whenever'},
            400,
            'Unparseable date: whenever',
        ),
    ],
)
def test_a_bad_request_writes_nothing(
    client, notion, *, method, path, body, code, message
):
    response = getattr(client, method)(path, headers=AUTH, json=body)
    assert response.status_code == code
    assert message in response.get_json()['error']
    notion.update_page.assert_not_called()
    notion.rename_area.assert_not_called()
    notion.rename_list_category.assert_not_called()
    notion.archive_page.assert_not_called()


def test_an_entry_gone_after_its_update_is_a_404(client, notion):
    notion.get_page.return_value = None
    response = client.patch('/entry/p1', headers=AUTH, json={'header': 'X'})
    assert response.status_code == 404
    notion.update_page.assert_called_once_with(
        'p1', build_property_update(name='X')
    )


class TestEntryContext:
    def test_is_the_entry_and_its_notes_as_text(self, client, notion):
        text = client.get('/entry/p1/context', headers=AUTH).get_json()['text']
        assert 'Ship it' in text
        assert 'Some notes' in text
        notion.get_page_body.assert_called_once_with('p1')

    def test_unreadable_notes_still_give_the_entry(self, client, notion):
        notion.get_page_body.side_effect = OSError('boom')
        response = client.get('/entry/p1/context', headers=AUTH)
        assert response.status_code == 200
        assert 'Ship it' in response.get_json()['text']

    def test_unknown_entry_is_a_404(self, client, notion):
        notion.get_page.return_value = None
        response = client.get('/entry/p1/context', headers=AUTH)
        assert response.status_code == 404


def test_triage_schema_offers_live_options(client, notion):
    schema = client.get('/triage-schema', headers=AUTH).get_json()
    assert schema['statuses'] == api.TRIAGE_STATUSES
    assert schema['contexts_by_status']['Waiting For'] == ['Home', 'Work']
    assert schema['contexts_by_status']['List'] == ['Books', 'Movies']
    assert schema['list_categories'] == ['Books', 'Movies']
    notion.get_contexts.assert_called_once_with()


def _next_step(page_id: str, context: str) -> ProjectEntry:
    return ProjectEntry(
        page_id=page_id,
        header=page_id,
        status='Current Project',
        context=context,
        next_step='1. First\n2. Second',
        success_condition='',
        due_date=None,
        follow_up_date=None,
        created_date='2026-08-01',
    )


@pytest.fixture
def next_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        api,
        'next_steps_entries',
        lambda _today: [_next_step('a', 'Work'), _next_step('b', 'At Home')],
    )


@pytest.mark.usefixtures('next_steps')
@pytest.mark.parametrize(
    ('query', 'expected'),
    [('', ['b', 'a']), ('?context=At+Home', ['b']), ('?context=Gym', [])],
)
def test_next_steps_filters_by_context(client, query, expected):
    found = client.get(f'/next-steps{query}', headers=AUTH).get_json()
    assert [e['page_id'] for e in found] == expected
    assert all(e['next_step'] == 'First' for e in found)


@pytest.mark.usefixtures('next_steps')
@pytest.mark.parametrize(
    ('now', 'offered'),
    [
        ('2026-08-24T06:59', False),
        ('2026-08-24T07:00', True),
        ('2026-08-24T17:29', True),
        ('2026-08-24T17:30', False),
        ('2026-08-29T12:00', False),
    ],
    ids=['early', 'opening', 'closing', 'evening', 'saturday'],
)
def test_the_work_context_keeps_office_hours(
    client, monkeypatch, now, offered
):
    class Clock(datetime):
        @classmethod
        def now(cls, tz: object = None) -> datetime:
            del tz
            return datetime.fromisoformat(now)

    monkeypatch.setattr(api, 'datetime', Clock)
    contexts = client.get('/contexts', headers=AUTH).get_json()['contexts']
    assert ('Work' in contexts) is offered
    assert 'At Home' in contexts


@pytest.mark.usefixtures('notion')
def test_debug_logging_never_records_the_api_key(client, monkeypatch, caplog):
    monkeypatch.setattr(api, 'GTD_DEBUG', True)
    with caplog.at_level(logging.DEBUG, logger=api.logger.name):
        client.post(
            '/triage/p1',
            headers=AUTH,
            json={'status': 'Current Project', 'context': 'Work'},
        )
    assert 'POST /triage/p1' in caplog.text
    assert '<redacted>' in caplog.text
    assert 'test-key' not in caplog.text


def test_serves_the_pwa_icons(client):
    icon = next((api.WEBAPP_DIR / 'icons').iterdir())
    response = client.get(f'/icons/{icon.name}')
    assert response.data == icon.read_bytes()
    response.close()
    escaped = client.get('/icons/../app.js')
    assert escaped.status_code == 404
