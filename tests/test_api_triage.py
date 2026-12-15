"""POST /triage/<page_id>: one request files an inbox item completely."""

from __future__ import annotations

from typing import TYPE_CHECKING
from unittest.mock import MagicMock

import pytest

from gtd import api
from gtd.notion.client import build_property_update


if TYPE_CHECKING:
    from collections.abc import Iterator

    from flask.testing import FlaskClient


PAGE = {
    'id': 'page-1',
    'created_time': '2026-08-01',
    'last_edited_time': '2026-08-01',
    'properties': {
        'Header': {'title': [{'plain_text': 'Ship it'}]},
        'Status': {'select': {'name': 'Triage'}},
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
    fake.get_contexts.return_value = ['Work', 'Home']
    fake.get_list_categories.return_value = ['Books to Read']
    monkeypatch.setattr(api, '_get_page_by_id', fake.get_page)
    for name in (
        'get_contexts',
        'get_list_categories',
        'update_page',
        'archive_page',
    ):
        monkeypatch.setattr(api, name, getattr(fake, name))
    return fake


def _post(client: FlaskClient, body: dict | str) -> tuple[int, dict]:
    kwargs: dict = {'headers': {'Authorization': 'Bearer test-key'}}
    if isinstance(body, str):
        kwargs['data'] = body
    else:
        kwargs['json'] = body
    response = client.post('/triage/page-1', **kwargs)
    return response.status_code, response.get_json()


@pytest.mark.parametrize(
    ('body', 'props'),
    [
        (
            {
                'status': 'Current Project',
                'context': ' work ',
                'next_step': 'X',
            },
            {'status': 'Current Project', 'context': 'Work', 'next_step': 'X'},
        ),
        (
            {'status': 'List', 'list_category': 'books TO read'},
            {'status': 'List', 'list_category': 'Books to Read'},
        ),
        (
            {
                'status': 'Waiting For',
                'context': 'Home',
                'success_condition': 'Reply',
                'due_date': '2026-09-01',
                'follow_up_date': 'Sep 3 2026',
            },
            {
                'status': 'Waiting For',
                'context': 'Home',
                'success_condition': 'Reply',
                'due_date': '2026-09-01',
                'follow_up_date': '2026-09-03',
            },
        ),
    ],
    ids=['context-case-insensitive', 'list-category', 'dates'],
)
def test_files_the_entry(client, notion, body, props):
    status, data = _post(client, body)
    assert status == 200, data
    notion.update_page.assert_called_once_with(
        'page-1', build_property_update(**props)
    )
    assert data['header'] == 'Ship it'


def test_delete_archives(client, notion):
    assert _post(client, {'status': 'Delete'}) == (200, {'deleted': True})
    notion.archive_page.assert_called_once_with('page-1')


@pytest.mark.parametrize(
    ('body', 'code', 'message'),
    [
        ({'status': 'Done'}, 400, 'Invalid status "Done"'),
        ({'status': 'Current Project'}, 400, 'context is required'),
        (
            {'status': 'Current Project', 'context': 'Gym'},
            400,
            'Valid contexts',
        ),
        ({'status': 'List'}, 400, 'list_category is required'),
        (
            {'status': 'List', 'list_category': 'Films'},
            400,
            'Valid categories: Books to Read',
        ),
        (
            {'status': 'Current Project', 'context': 'Work', 'due_date': 'zz'},
            400,
            'Could not parse due_date',
        ),
        (
            {
                'status': 'Current Project',
                'context': 'Work',
                'follow_up_date': 'qq',
            },
            400,
            'Could not parse follow_up_date',
        ),
    ],
)
def test_rejects_bad_requests_without_writing(
    client, notion, body, code, message
):
    status, data = _post(client, body)
    assert status == code
    assert message in data['error']
    notion.update_page.assert_not_called()
    notion.archive_page.assert_not_called()


def test_unknown_entry_is_404(client, notion):
    notion.get_page.return_value = None
    status, data = _post(client, {'status': 'Current Project'})
    assert status == 404
    assert 'not found' in data['error']


@pytest.mark.usefixtures('notion')
def test_body_must_be_json(client):
    status, data = _post(client, '{not json')
    assert status == 400
    assert 'valid JSON' in data['error']


@pytest.mark.parametrize(
    ('failing', 'body', 'message'),
    [
        (
            'get_contexts',
            {'status': 'Current Project', 'context': 'W'},
            'contexts',
        ),
        (
            'get_list_categories',
            {'status': 'List', 'list_category': 'B'},
            'list',
        ),
        (
            'update_page',
            {'status': 'Current Project', 'context': 'Work'},
            'Update failed',
        ),
        ('archive_page', {'status': 'Delete'}, 'Delete failed'),
    ],
)
def test_notion_failures_are_500s(client, notion, failing, body, message):
    getattr(notion, failing).side_effect = RuntimeError('boom')
    status, data = _post(client, body)
    assert status == 500
    assert message in data['error']


def test_updated_entry_unreadable_is_500(client, notion):
    notion.get_page.side_effect = [PAGE, None]
    status, data = _post(
        client, {'status': 'Current Project', 'context': 'Work'}
    )
    assert status == 500
    assert 'Could not retrieve updated entry' in data['error']


@pytest.mark.parametrize(
    'path', ['/', '/manifest.json', '/app.js', '/styles.css']
)
def test_serves_the_web_app_shell(client, path):
    response = client.get(path)
    assert response.status_code == 200
    response.close()
