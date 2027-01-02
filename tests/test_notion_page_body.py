"""Page notes: reading blocks as text, and writing back only what changed.

`replace_page_body` runs on every notes edit. Each block it touches is a
Notion API call, so it updates changed blocks in place, deletes the extras,
and appends new lines in batches of at most 100 (Notion's limit).
"""

from unittest.mock import MagicMock

import pytest

from gtd.notion import client


def _block(block_id: str, text: str, btype: str = 'paragraph') -> dict:
    rich = [{'plain_text': text}] if text else []
    return {'id': block_id, 'type': btype, btype: {'rich_text': rich}}


@pytest.fixture
def api(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple] = []
    state: dict = {'blocks': []}

    def get(url: str) -> MagicMock:
        calls.append(('get', url))
        resp = MagicMock(is_success=True, status_code=200)
        resp.json.return_value = {'results': state['blocks']}
        return resp

    def patch(url: str, json: dict) -> MagicMock:
        calls.append(('patch', url.rsplit('/', 2)[-2:], json))
        return MagicMock(is_success=True, status_code=200)

    def delete(url: str) -> MagicMock:
        calls.append(('delete', url.rsplit('/', 1)[-1]))
        return MagicMock(is_success=True, status_code=200)

    monkeypatch.setattr(client, '_get', get)
    monkeypatch.setattr(client, '_patch', patch)
    monkeypatch.setattr(client, '_delete', delete)
    return state, calls


def test_get_page_body_keeps_supported_text_blocks(api):
    state, _ = api
    state['blocks'] = [
        _block('a', 'Intro'),
        _block('b', 'milk', 'bulleted_list_item'),
        _block('c', 'step', 'numbered_list_item'),
        _block('d', 'call', 'to_do'),
        _block('e', ''),
        {'id': 'f', 'type': 'image', 'image': {}},
    ]
    assert client.get_page_body('p') == 'Intro\n• milk\n· step\n☐ call'


def _writes(calls: list[tuple]) -> list[tuple]:
    return [c for c in calls if c[0] != 'get']


def _paragraph(text: str) -> dict:
    return {'paragraph': {'rich_text': [{'text': {'content': text}}]}}


def test_unchanged_text_makes_no_writes(api):
    state, calls = api
    state['blocks'] = [_block('a', 'one'), _block('b', 'two')]
    client.replace_page_body('p', 'one\ntwo')
    assert _writes(calls) == []


def test_changed_lines_update_in_place_and_extras_are_deleted(api):
    state, calls = api
    state['blocks'] = [
        _block('a', 'one'),
        _block('b', 'two'),
        _block('c', 'x'),
    ]
    client.replace_page_body('p', 'one\nTWO')
    assert _writes(calls) == [
        ('patch', ['blocks', 'b'], _paragraph('TWO')),
        ('delete', 'c'),
    ]


@pytest.mark.parametrize(
    ('text', 'writes'),
    [
        ('one\ntwo', []),
        ('ONE\ntwo', [('patch', ['blocks', 'a'], _paragraph('ONE'))]),
        ('one', [('delete', 'c')]),
        ('', [('delete', 'a'), ('delete', 'c')]),
    ],
)
def test_blocks_the_notes_cannot_show_are_left_alone(api, text, writes):
    state, calls = api
    state['blocks'] = [
        _block('a', 'one'),
        {'id': 'b', 'type': 'image', 'image': {}},
        _block('c', 'two'),
        _block('d', 'A title', 'heading_1'),
    ]
    client.replace_page_body('p', text)
    assert _writes(calls) == writes


def test_clearing_the_notes_deletes_every_block(api):
    state, calls = api
    state['blocks'] = [_block('a', 'one'), _block('b', 'two')]
    client.replace_page_body('p', '   ')
    assert _writes(calls) == [('delete', 'a'), ('delete', 'b')]


def test_new_lines_are_appended_in_batches_of_100(api):
    state, calls = api
    state['blocks'] = [_block('a', 'line 0')]
    client.replace_page_body(
        'p', '\n'.join(f'line {i}' for i in range(251)), was=''
    )
    batches = [len(c[2]['children']) for c in _writes(calls)]
    assert batches == [100, 100, 50]
    first = _writes(calls)[0][2]['children'][0]
    assert first['paragraph']['rich_text'][0]['text']['content'] == 'line 1'


def test_append_page_note(api):
    _, calls = api
    client.append_page_note('p', 'hello')
    assert _writes(calls) == [
        (
            'patch',
            ['p', 'children'],
            {
                'children': [
                    {
                        'object': 'block',
                        'type': 'paragraph',
                        **_paragraph('hello'),
                    }
                ]
            },
        ),
    ]
