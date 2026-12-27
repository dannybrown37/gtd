"""Every call gtd makes to tarn. Nothing else may talk to it.

Tarn's local API also reaches mail, bank and health data, and the SSH login
opens all of it. So this module holds a fixed list of what gtd may ask, with
the top-level fields of each body, and refuses the rest before a byte is sent.
"""

from __future__ import annotations

import contextlib
import logging
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import date
from http import HTTPStatus
from typing import TYPE_CHECKING, Any

import httpx

from gtd.tarn.link import TarnError, link

if TYPE_CHECKING:
    from collections.abc import Mapping

    from gtd.tarn.link import Tunnel


GTD_FOLDER = 'GTD'

# tarn's shared/outbox.ts: a write sent twice under one id is done once, and
# "today" is the user's day rather than the server's.
OP_HEADER = 'x-tarn-op'
DAY_HEADER = 'x-tarn-day'

_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
_DROP_GRACE_S = 0.5
_CONTROL = re.compile(r'[\x00-\x1f\x7f]')


class TarnGoneError(TarnError):
    """The item was deleted, moved or renamed in tarn."""


class TarnConflictError(TarnError):
    """Tarn has something newer, or that name is taken."""


class RefusedError(TarnError):
    """Not on the list, so not sent."""


@dataclass(frozen=True)
class Route:
    fields: frozenset[str] = frozenset()
    query: frozenset[str] = frozenset()
    # Safe to send again when the reply is lost: a read, a write tarn does
    # once per id (its `runsOnce`), or one that sets the whole state.
    repeatable: bool = True


def _route(
    *fields: str, query: tuple[str, ...] = (), repeatable: bool = True
) -> Route:
    return Route(frozenset(fields), frozenset(query), repeatable)


ROUTES: Mapping[tuple[str, str], Route] = {
    ('GET', '/api/gtd/items'): _route(),
    ('POST', '/api/gtd/capture'): _route('text'),
    ('POST', '/api/gtd/triage'): _route('path', 'answers'),
    ('POST', '/api/gtd/update'): _route('path', 'patch'),
    ('POST', '/api/gtd/done'): _route('path', 'action', 'date', 'step'),
    ('GET', '/api/gtd/review'): _route(),
    ('PUT', '/api/gtd/review'): _route('done', 'lastCompleted', 'startedAt'),
    ('GET', '/api/note'): _route(query=('path',)),
    ('PUT', '/api/note'): _route('path', 'body', 'baseHash'),
    ('POST', '/api/note'): _route('folder', 'title', 'body', 'props'),
    ('DELETE', '/api/note'): _route(query=('path',), repeatable=False),
    ('POST', '/api/retitle'): _route('path', 'title', repeatable=False),
}

_write_lock = threading.Lock()


def is_gtd_note(path: object) -> bool:
    """A Markdown note inside `GTD/`, written the one plain way."""
    if not isinstance(path, str) or not path.endswith('.md'):
        return False
    if '\\' in path or _CONTROL.search(path):
        return False
    folder, *rest = path.split('/')
    return (
        folder == GTD_FOLDER
        and bool(rest)
        and all(part not in {'', '.', '..'} for part in rest)
    )


def _check(
    method: str,
    path: str,
    query: Mapping[str, str],
    body: Mapping[str, Any] | None,
) -> Route:
    route = ROUTES.get((method, path))
    sent = body or {}
    if (
        route is None
        or set(query) != route.query
        or not set(sent) <= route.fields
    ):
        msg = 'gtd refused to send tarn a request that is not on its list.'
        raise RefusedError(msg)
    named = {**query, **sent}
    if 'path' in route.fields | route.query and not is_gtd_note(
        named.get('path')
    ):
        msg = 'gtd only opens notes in the GTD folder of tarn.'
        raise RefusedError(msg)
    if 'folder' in route.fields and sent.get('folder') != GTD_FOLDER:
        msg = 'gtd only makes notes in the GTD folder of tarn.'
        raise RefusedError(msg)
    return route


def _client(tunnel: Tunnel) -> httpx.Client:
    """`trust_env` off: a proxy variable must not carry this elsewhere."""
    # httpx logs each URL, and a URL here can hold a note's path.
    for name in ('httpx', 'httpcore'):
        logging.getLogger(name).setLevel(logging.WARNING)
    return httpx.Client(
        transport=httpx.HTTPTransport(uds=str(tunnel.socket_path)),
        base_url='http://localhost',
        trust_env=False,
        follow_redirects=False,
        timeout=_TIMEOUT,
    )


def _send(
    route: Route,
    method: str,
    path: str,
    query: Mapping[str, str],
    body: Mapping[str, Any] | None,
) -> httpx.Response:
    headers: dict[str, str] = {}
    if method != 'GET':
        headers = {
            OP_HEADER: uuid.uuid4().hex,
            DAY_HEADER: date.today().isoformat(),
        }
    last_try = 2
    for attempt in range(1, last_try + 1):
        tunnel = link.tunnel()
        try:
            with _client(tunnel) as client:
                return client.request(
                    method,
                    path,
                    params=dict(query),
                    json=body,
                    headers=headers,
                )
        except httpx.RequestError as error:
            never_sent = isinstance(
                error, httpx.ConnectError | httpx.ConnectTimeout
            )
            if (
                never_sent
                or isinstance(error, httpx.TimeoutException)
                or tunnel.ended(within=_DROP_GRACE_S)
            ):
                link.drop(tunnel)
            if attempt == last_try or not (never_sent or route.repeatable):
                raise _no_reply(method, never_sent=never_sent) from None
    raise AssertionError


def _no_reply(method: str, *, never_sent: bool) -> TarnError:
    if method == 'GET' or never_sent:
        return TarnError('Tarn did not answer. Is it running on the server?')
    return TarnError(
        'Tarn did not answer, so this change may or may not be saved. '
        'Refresh to see.'
    )


def _raise_for(status: int) -> None:
    if status == HTTPStatus.NOT_FOUND:
        msg = 'That item is gone from tarn, or was renamed there. Refresh.'
        raise TarnGoneError(msg)
    if status == HTTPStatus.CONFLICT:
        msg = 'Tarn has a newer version of that, or the name is taken.'
        raise TarnConflictError(msg)
    if status != HTTPStatus.OK:
        msg = f'Tarn could not do that (error {status}).'
        raise TarnError(msg)


def call(
    method: str,
    path: str,
    *,
    query: Mapping[str, str] | None = None,
    body: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Ask tarn for one thing on the list, and return its JSON object."""
    params = dict(query or {})
    route = _check(method, path, params, body)
    if method == 'GET':
        response = _send(route, method, path, params, body)
    else:
        # In the order they were made: two ticked steps must not swap.
        with _write_lock:
            response = _send(route, method, path, params, body)
    _raise_for(response.status_code)
    reply: object = None
    with contextlib.suppress(ValueError):
        reply = response.json()
    if not isinstance(reply, dict):
        msg = 'Tarn sent a reply that gtd cannot read.'
        raise TarnError(msg)
    return reply
