"""An in-memory tarn, answering the calls gtd may make as tarn does.

The rules are the ones in tarn's `shared/gtd.ts` and `server/routes`. Anything
gtd should never ask for fails the test.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, TYPE_CHECKING

import httpx

from gtd.notion.models import advance_steps, parse_steps
from gtd.tarn import api, link, review, store

if TYPE_CHECKING:
    import pytest


@dataclass
class Note:
    props: dict[str, Any] = field(default_factory=dict)
    body: str = ''

    @property
    def hash(self) -> str:
        text = json.dumps([self.props, self.body])
        return hashlib.sha1(text.encode()).hexdigest()  # noqa: S324


def item(**props: str) -> Note:
    """A plain live project, with any property overridden."""
    return Note(
        {
            'status': 'Current Project',
            'context': 'Home',
            'next_step': 'Buy paint',
            'success': 'Fence is blue',
            'created': '2026-07-01',
            **props,
        }
    )


class StubTunnel:
    def ended(self, within: float = 0) -> bool:
        return False


class FakeTarn:
    def __init__(self, **notes: Note) -> None:
        self.notes = {f'GTD/{name}.md': n for name, n in notes.items()}
        self.trash: dict[str, Note] = {}
        self.review: dict[str, Any] = {
            'done': [],
            'lastCompleted': None,
            'startedAt': None,
        }
        self.requests: list[httpx.Request] = []
        self.reconnects = 0
        # Fail the next requests this way, after or before tarn did the work.
        self.lose_replies = 0
        self.unreachable = 0
        self.fail_with: int | None = None
        self._answers: dict[str, httpx.Response] = {}

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv('GTD_BACKEND', 'tarn')
        monkeypatch.setenv('GTD_TARN_HOST', 'my-server')
        monkeypatch.setattr(link.link, 'tunnel', StubTunnel)
        monkeypatch.setattr(link.link, 'drop', self._drop)
        monkeypatch.setattr(api, '_client', self._client)
        monkeypatch.setattr(store, '_renamed', {})
        monkeypatch.setattr(review, '_shown', None)

    def _drop(self, _tunnel: object) -> None:
        self.reconnects += 1

    def _client(self, _tunnel: object) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self._receive),
            base_url='http://localhost',
        )

    def __getitem__(self, name: str) -> dict[str, Any]:
        return self.notes[f'GTD/{name}.md'].props

    def sent(self, method: str, path: str) -> list[dict[str, Any]]:
        return [
            json.loads(r.content)
            for r in self.requests
            if (r.method, r.url.path) == (method, path)
        ]

    # ── the server ───────────────────────────────────────────────────────

    def _receive(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            self.unreachable -= 1
            msg = 'refused'
            raise httpx.ConnectError(msg)
        if self.fail_with is not None:
            error = {'error': 'secret task text'}
            return httpx.Response(self.fail_with, json=error)
        response = self._once(request)
        if self.lose_replies:
            self.lose_replies -= 1
            msg = 'hung up'
            raise httpx.ReadError(msg)
        return response

    def _once(self, request: httpx.Request) -> httpx.Response:
        op = request.headers.get('x-tarn-op')
        runs_once = (request.method, request.url.path) not in {
            ('DELETE', '/api/note'),
            ('POST', '/api/retitle'),
            ('PUT', '/api/gtd/review'),
        }
        if op and runs_once and op in self._answers:
            return self._answers[op]
        response = self._answer(request)
        if op:
            self._answers[op] = response
        return response

    def _answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        path = body.get('path') or request.url.params.get('path')
        routes = {
            ('GET', '/api/gtd/items'): self._items,
            ('POST', '/api/gtd/capture'): self._capture,
            ('POST', '/api/gtd/triage'): self._triage,
            ('POST', '/api/gtd/update'): self._update,
            ('POST', '/api/gtd/done'): self._done,
            ('GET', '/api/gtd/review'): lambda _b: self.review,
            ('PUT', '/api/gtd/review'): self._put_review,
            ('GET', '/api/note'): lambda _b: self._read(path),
            ('PUT', '/api/note'): self._save,
            ('POST', '/api/note'): self._create,
            ('DELETE', '/api/note'): lambda _b: self._delete(path),
            ('POST', '/api/retitle'): self._retitle,
        }
        handler = routes[(request.method, request.url.path)]
        creates = request.method in {'POST', 'PUT'}
        may_be_missing = (request.method, request.url.path) == (
            'PUT',
            '/api/note',
        )
        if path and path not in self.notes and not may_be_missing:
            assert creates or request.method in {'GET', 'DELETE'}
            return httpx.Response(404, json={'error': 'not found'})
        reply = handler(body)
        if reply is None:
            return httpx.Response(409, json={'error': 'changed'})
        return httpx.Response(200, json=reply)

    def _items(self, _body: dict[str, Any]) -> dict[str, Any]:
        open_notes = {
            path: note
            for path, note in self.notes.items()
            if note.props.get('status') != 'Done'
        }

        def options(key: str) -> list[str]:
            used = {n.props.get(key) for n in self.notes.values()}
            return sorted(name for name in used if name)

        return {
            'today': date.today().isoformat(),
            'items': [
                {
                    'path': path,
                    'header': note.props.get('title')
                    or path.removeprefix('GTD/').removesuffix('.md'),
                    'status': note.props.get('status', ''),
                    'context': note.props.get('context', ''),
                    'area': note.props.get('area', ''),
                    'nextStep': note.props.get('next_step', ''),
                    'success': note.props.get('success', ''),
                    'due': note.props.get('due'),
                    'followUp': note.props.get('follow_up'),
                    'snoozeUntil': note.props.get('snooze_until'),
                    'listCategory': note.props.get('list_category', ''),
                    'created': note.props.get('created', ''),
                    'lastDone': note.props.get('last_done'),
                    'updated': '2026-07-02T10:00:00.000Z',
                }
                for path, note in open_notes.items()
            ],
            'contexts': options('context'),
            'areas': options('area'),
            'listCategories': options('list_category'),
        }

    def _patch(self, path: str, patch: dict[str, Any]) -> dict[str, Any]:
        props = self.notes[path].props
        for key, value in patch.items():
            if value in (None, ''):
                props.pop(key, None)
            else:
                props[key] = value
        return {'path': path, 'patch': patch}

    def _capture(self, body: dict[str, Any]) -> dict[str, Any]:
        paths = []
        for line in body['text'].split('\n'):
            path = f'GTD/{line}.md'
            self.notes[path] = Note({'status': 'Triage'})
            paths.append(path)
        return {'paths': paths}

    @staticmethod
    def _with_follow_up(
        patch: dict[str, Any], props: dict[str, Any]
    ) -> dict[str, Any]:
        status = patch.get('status', props.get('status'))
        follow_up = patch.get('follow_up', props.get('follow_up'))
        if status == 'Waiting For' and not follow_up:
            week = date.today() + timedelta(days=7)
            return {**patch, 'follow_up': week.isoformat()}
        return patch

    def _update(self, body: dict[str, Any]) -> dict[str, Any]:
        props = self.notes[body['path']].props
        return self._patch(
            body['path'], self._with_follow_up(body['patch'], props)
        )

    def _triage(self, body: dict[str, Any]) -> dict[str, Any]:
        path, answers = body['path'], body['answers']
        props = self.notes[path].props
        name = path.removeprefix('GTD/').split()[0].rstrip(':')
        person = name if name.startswith('@') else None
        status = (
            'Current Project'
            if person
            else answers.get('status', props.get('status'))
        )
        dates = {
            'due': answers.get('due'),
            'follow_up': answers.get('followUp'),
        }
        if status == 'Someday/Maybe':
            patch = {'status': status, 'area': answers.get('area')}
        elif status == 'List':
            category = answers.get('listCategory')
            patch = {'status': status, 'list_category': category, **dates}
        elif person:
            patch = {'status': status, 'context': person, **dates}
        else:
            patch = {
                'status': status,
                'context': answers.get('context'),
                'next_step': answers.get('nextStep') or 'Do it',
                'success': answers.get('success'),
                **dates,
            }
        patch = {k: v for k, v in patch.items() if v is not None}
        return self._patch(path, self._with_follow_up(patch, props))

    def _done(self, body: dict[str, Any]) -> dict[str, Any]:
        path, action = body['path'], body['action']
        props = self.notes[path].props
        today = date.today().isoformat()
        if action == 'advance':
            steps = props.get('next_step', '')
            if parse_steps(steps)[:1] != [body['step']]:
                return {'path': path, 'next_step': steps}
            return self._patch(path, {'next_step': advance_steps(steps)})
        if action == 'reschedule':
            patch = {'follow_up': body['date'], 'last_done': today}
            if props.get('due', '9') < body['date']:
                patch['due'] = body['date']
            return self._patch(path, patch)
        assert action == 'complete'
        return self._patch(path, {'status': 'Done', 'completed': today})

    def _put_review(self, body: dict[str, Any]) -> dict[str, Any]:
        self.review = body
        return body

    def _read(self, path: str) -> dict[str, Any]:
        note = self.notes[path]
        return {
            'path': path,
            'props': note.props,
            'body': note.body,
            'hash': note.hash,
        }

    def _save(self, body: dict[str, Any]) -> dict[str, Any] | None:
        # Like tarn: a save to a path with no note makes one.
        note = self.notes.setdefault(body['path'], Note())
        if note.props and body['baseHash'] != note.hash:
            return None
        note.body = body['body']
        return {'hash': note.hash}

    def _create(self, body: dict[str, Any]) -> dict[str, Any]:
        path = f'{body["folder"]}/{body["title"]}.md'
        self.notes[path] = Note(dict(body['props']), body['body'])
        return {'path': path}

    def _delete(self, path: str) -> dict[str, Any]:
        self.trash[path] = self.notes.pop(path)
        return {'ok': True}

    def _retitle(self, body: dict[str, Any]) -> dict[str, Any] | None:
        new = f'GTD/{body["title"]}.md'
        if new in self.notes:
            return None
        self.notes[new] = self.notes.pop(body['path'])
        return {'path': new, 'updated': []}
