"""Reads that leave the machine: calendar feeds and the review API server.

conftest blocks httpx at its transport; these put a canned answer there, so
the real request code runs right up to the wire.
"""

from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest

from gtd import ics, storage
from gtd.notion import config
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from pathlib import Path


FEED = 'https://example.com/a.ics'
STEPS = len(storage.REVIEW_STEPS)

Answer = Callable[[httpx.Request], httpx.Response]


def _answer_with(monkeypatch: pytest.MonkeyPatch, answer: Answer) -> None:
    monkeypatch.setattr(
        httpx.HTTPTransport,
        'handle_request',
        lambda _self, request: answer(request),
    )


@pytest.fixture
def local(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv('GTD_API_URL', raising=False)
    monkeypatch.delenv('GTD_API_KEY', raising=False)
    monkeypatch.setattr(config, 'CONFIG_PATH', tmp_path / 'config.json')
    monkeypatch.setattr(storage, 'OUTPUT_PATH', tmp_path)
    monkeypatch.setattr(storage, 'HABITS_PATH', tmp_path / 'habits.json')


def test_a_feed_is_decoded_even_with_bad_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _answer_with(
        monkeypatch,
        lambda _r: httpx.Response(200, content=b'caf\xc3\xa9 \xff'),
    )
    assert ics._get(FEED) == 'café \ufffd'  # noqa: SLF001


def test_an_oversized_feed_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ics, '_MAX_BYTES', 10)
    _answer_with(
        monkeypatch, lambda _r: httpx.Response(200, content=b'x' * 11)
    )
    with pytest.raises(ics.FeedUnavailableError, match='implausibly large'):
        ics._get(FEED)  # noqa: SLF001


def _timeout(request: httpx.Request) -> httpx.Response:
    msg = 'slow'
    raise httpx.ReadTimeout(msg, request=request)


@pytest.mark.parametrize(
    'answer', [lambda _r: httpx.Response(403), _timeout], ids=['403', 'slow']
)
def test_an_unreachable_feed_is_one_kind_of_error(
    monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    _answer_with(monkeypatch, answer)
    with pytest.raises(ics.FeedUnavailableError, match='Could not read'):
        ics._get(FEED)  # noqa: SLF001


@pytest.mark.usefixtures('local')
def test_review_state_comes_from_the_configured_server(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.save_config({'api_url': 'https://gtd.test/', 'api_key': 'k'})
    seen: list[httpx.Request] = []
    done = [True] + [False] * (STEPS - 1)

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={'steps': [{'done': d} for d in done]})

    _answer_with(monkeypatch, answer)

    assert storage.load_review_state(STEPS) == done
    assert str(seen[0].url) == 'https://gtd.test/review'
    assert seen[0].headers['Authorization'] == 'Bearer k'


@pytest.mark.usefixtures('local')
@pytest.mark.parametrize(
    'answer',
    [
        lambda _r: httpx.Response(500),
        lambda _r: httpx.Response(200, json=['not', 'a', 'review']),
        _timeout,
    ],
    ids=['error', 'wrong shape', 'slow'],
)
def test_review_state_falls_back_to_this_machine(
    monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    saved = [True, True] + [False] * (STEPS - 2)
    storage.local_save_review_state(saved)
    config.save_config({'api_url': 'https://gtd.test', 'api_key': 'k'})
    _answer_with(monkeypatch, answer)

    assert storage.load_review_state(STEPS) == saved


@pytest.mark.usefixtures('local')
def test_a_broken_config_file_means_no_server(tmp_path: Path) -> None:
    saved = [True] * STEPS
    storage.local_save_review_state(saved)
    (tmp_path / 'config.json').write_text('{not json')

    assert storage.load_review_state(STEPS) == saved
