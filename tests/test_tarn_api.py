"""What gtd may ask tarn, and what happens when the line breaks."""

from __future__ import annotations

import logging
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from typing import TYPE_CHECKING

import httpx
import pytest

from gtd.tarn import api, link

if TYPE_CHECKING:
    from pathlib import Path

    from tests.fake_tarn import FakeTarn


NOTE = 'GTD/Paint fence.md'


@pytest.mark.parametrize(
    'path',
    [
        'Daily/2026-01-01.md',
        'GTD',
        'GTD/',
        'GTD/x',
        'GTD/x.txt',
        '/GTD/x.md',
        'GTD/../Daily/x.md',
        'GTD/./x.md',
        'GTD//x.md',
        'GTD/..\\x.md',
        'GTD\\x.md',
        'gtd/x.md',
        'GTD/x\x00.md',
        'GTD/x\n.md',
        '../GTD/x.md',
        '',
        None,
        5,
    ],
)
def test_paths_outside_the_gtd_folder_are_refused(tarn: FakeTarn, path):
    calls = [
        ('GET', '/api/note', {'path': path}, None),
        ('DELETE', '/api/note', {'path': path}, None),
        (
            'PUT',
            '/api/note',
            None,
            {'path': path, 'body': '', 'baseHash': 'x'},
        ),
        ('POST', '/api/gtd/done', None, {'path': path, 'action': 'complete'}),
        ('POST', '/api/gtd/update', None, {'path': path, 'patch': {}}),
        ('POST', '/api/gtd/triage', None, {'path': path, 'answers': {}}),
        ('POST', '/api/retitle', None, {'path': path, 'title': 'x'}),
    ]
    for method, route, query, body in calls:
        with pytest.raises(api.RefusedError):
            api.call(method, route, query=query, body=body)
    assert tarn.requests == []


@pytest.mark.parametrize(
    'path', ['GTD/a.md', 'GTD/sub/a b.md', 'GTD/👩\u200d🍳\u00a0é.md']
)
def test_ordinary_paths_are_fine(path):
    assert api.is_gtd_note(path)


@pytest.mark.parametrize(
    ('method', 'route', 'query', 'body'),
    [
        ('GET', '/api/gmail/threads', None, None),
        ('GET', '/api/finance/items', None, None),
        ('GET', '/api/health/day', None, None),
        ('GET', '/api/search', {'q': 'x'}, None),
        ('DELETE', '/api/trash', None, None),
        ('DELETE', '/api/folder', {'path': 'GTD'}, None),
        ('POST', '/api/gtd/items', None, {}),
        ('GET', '/api/gtd/items?x=1', None, None),
        ('GET', '/api/gtd/../note', None, None),
        ('GET', 'http://elsewhere.example/api/gtd/items', None, None),
        # Fields that would make tarn read or write some other note.
        ('POST', '/api/gtd/capture', None, {'text': 'x', 'source': 'a.md'}),
        ('PUT', '/api/note', None, {'path': NOTE, 'src': 'x'}),
        ('POST', '/api/note', None, {'folder': 'GTD', 'template': 'a.md'}),
        ('POST', '/api/note', None, {'folder': 'Daily', 'title': 'x'}),
        ('POST', '/api/note', None, {'title': 'x'}),
        ('GET', '/api/note', {'path': NOTE, 'all': '1'}, None),
        ('GET', '/api/note', None, None),
    ],
)
def test_anything_off_the_list_is_refused(
    tarn: FakeTarn, method, route, query, body
):
    with pytest.raises(api.RefusedError):
        api.call(method, route, query=query, body=body)
    assert tarn.requests == []


def _capture() -> None:
    api.call('POST', '/api/gtd/capture', body={'text': 'Call Ana'})


def test_a_write_carries_an_id_and_the_users_day(tarn: FakeTarn):
    _capture()
    _capture()
    first, second = (r.headers for r in tarn.requests)
    assert first['x-tarn-day'] == date.today().isoformat()
    assert first['x-tarn-op'] != second['x-tarn-op']


def test_a_lost_reply_is_asked_for_again_under_the_same_id(tarn: FakeTarn):
    tarn.lose_replies = 1
    _capture()
    assert len(tarn.requests) == 2
    assert len({r.headers['x-tarn-op'] for r in tarn.requests}) == 1


@pytest.mark.parametrize(
    ('method', 'route', 'query', 'body'),
    [
        ('DELETE', '/api/note', {'path': NOTE}, None),
        ('POST', '/api/retitle', None, {'path': NOTE, 'title': 'New'}),
    ],
)
def test_a_write_tarn_would_repeat_is_never_sent_twice(
    tarn: FakeTarn, method, route, query, body
):
    tarn.lose_replies = 1
    with pytest.raises(link.TarnError, match='may or may not be saved'):
        api.call(method, route, query=query, body=body)
    assert len(tarn.requests) == 1


def test_a_write_that_never_left_is_sent_over_a_new_link(tarn: FakeTarn):
    tarn.unreachable = 1
    api.call('DELETE', '/api/note', query={'path': NOTE})
    assert tarn.reconnects == 1
    assert NOTE in tarn.trash


def test_a_link_that_hangs_is_replaced(tarn: FakeTarn, monkeypatch):
    answer = tarn._answer  # noqa: SLF001

    def hang_once(_request: httpx.Request) -> httpx.Response:
        monkeypatch.setattr(tarn, '_answer', answer)
        msg = 'too slow'
        raise httpx.ReadTimeout(msg)

    monkeypatch.setattr(tarn, '_answer', hang_once)
    assert api.call('GET', '/api/gtd/items')['items']
    assert tarn.reconnects == 1


def test_one_write_ends_before_the_next_is_sent(tarn: FakeTarn, monkeypatch):
    answer = tarn._answer  # noqa: SLF001
    both_inside = threading.Barrier(2)
    overlapped: list[bool] = []

    def wait_for_the_other(request: httpx.Request) -> httpx.Response:
        try:
            both_inside.wait(0.3)
            overlapped.append(True)
        except threading.BrokenBarrierError:
            pass
        return answer(request)

    monkeypatch.setattr(tarn, '_answer', wait_for_the_other)
    with ThreadPoolExecutor(2) as pool:
        for write in [pool.submit(_capture) for _ in range(2)]:
            write.result()
    assert len(tarn.requests) == 2
    assert overlapped == []


def test_it_gives_up_after_one_new_link(tarn: FakeTarn):
    tarn.unreachable = 5
    with pytest.raises(link.TarnError, match='did not answer'):
        api.call('GET', '/api/gtd/items')
    assert len(tarn.requests) == 2


@pytest.mark.parametrize('status', [302, 400, 404, 409, 422, 500])
def test_errors_never_show_the_reply(tarn: FakeTarn, status):
    tarn.fail_with = status
    with pytest.raises(link.TarnError) as caught:
        api.call('GET', '/api/note', query={'path': NOTE})
    assert 'secret' not in str(caught.value)
    assert 'Paint' not in str(caught.value)
    assert caught.value.__cause__ is None


@pytest.mark.parametrize('content', [b'not json', b'[]', b'null'])
def test_an_unreadable_reply_is_an_error(tarn: FakeTarn, monkeypatch, content):
    monkeypatch.setattr(
        tarn, '_answer', lambda _r: httpx.Response(200, content=content)
    )
    with pytest.raises(link.TarnError, match='cannot read'):
        api.call('GET', '/api/gtd/items')


def test_the_client_uses_only_the_socket_and_logs_no_urls(
    monkeypatch, tmp_path: Path
):
    monkeypatch.setenv('HTTP_PROXY', 'http://proxy.example:1')
    monkeypatch.setenv('ALL_PROXY', 'http://proxy.example:1')
    logging.getLogger('httpx').setLevel(logging.NOTSET)

    class Tunnel:
        socket_path = tmp_path / 's'

    with api._client(Tunnel()) as client:  # noqa: SLF001
        assert client.trust_env is False
        assert client.follow_redirects is False
        assert not client._mounts  # noqa: SLF001
        # The network guard blocks a real request, so look at the transport.
        assert client._transport._pool._uds == str(tmp_path / 's')  # noqa: SLF001
    assert not logging.getLogger('httpx').isEnabledFor(logging.INFO)
