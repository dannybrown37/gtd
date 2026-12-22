"""The demo seeder rebuilds a throwaway database and never the real one.

It archives every row it finds before reseeding, so the property that matters
most is *which* database it does that to. `NotionServer` answers the real
HTTP requests, below `httpx`, and keeps what each database holds.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import pytest

from gtd.notion.schema import STATUSES

if TYPE_CHECKING:
    from types import ModuleType

_SCRIPT = Path(__file__).resolve().parent.parent / 'scripts/seed_demo_data.py'
REAL = 'fake-test-db-id'


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location('seed_demo_data', _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


seed = _load()


class NotionServer:
    def __init__(self) -> None:
        self.parent = {'type': 'page_id', 'page_id': 'workspace-page'}
        self.schemas: dict[str, dict] = {}
        self.pages: dict[str, dict[str, dict]] = {REAL: {'real-1': {}}}
        self.requests: list[httpx.Request] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        body = json.loads(request.content) if request.content else {}
        match request.method, request.url.path.split('/')[2:]:
            case 'GET', ['databases', db_id] if db_id in self.pages:
                return httpx.Response(200, json={'parent': self.parent})
            case 'POST', ['databases']:
                db_id = f'demo-{len(self.pages)}'
                self.pages[db_id] = {}
                self.schemas[db_id] = body
                return httpx.Response(200, json={'id': db_id})
            case 'POST', ['databases', db_id, 'query']:
                rows = [{'id': page_id} for page_id in self.pages[db_id]]
                return httpx.Response(200, json={'results': rows})
            case 'POST', ['pages']:
                rows = self.pages[body['parent']['database_id']]
                rows[f'page-{len(self.requests)}'] = body['properties']
                return httpx.Response(200, json={})
            case 'PATCH', ['pages', page_id]:
                assert body == {'in_trash': True}
                for rows in self.pages.values():
                    rows.pop(page_id, None)
                return httpx.Response(200, json={})
        return httpx.Response(404, json={'message': 'not found'})

    def headers_of(self, db_id: str) -> list[str]:
        return [
            props['Header']['title'][0]['text']['content']
            for props in self.pages[db_id].values()
        ]


@pytest.fixture
def server(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> NotionServer:
    fake = NotionServer()
    monkeypatch.setattr(
        httpx.HTTPTransport,
        'handle_request',
        lambda _self, request: fake.handle(request),
    )
    monkeypatch.setattr(seed, '_CACHE_PATH', tmp_path / 'demo.json')
    return fake


def test_first_run_creates_a_sibling_database_and_fills_it(server, capsys):
    seed.main()

    assert server.schemas['demo-1']['parent'] == server.parent | {
        'type': 'page_id'
    }
    assert len(server.pages['demo-1']) == len(seed._demo_entries())  # noqa: SLF001
    assert 'Renew passport' in server.headers_of('demo-1')
    assert 'NOTION_PROJECTS_DB_ID=demo-1' in capsys.readouterr().out


def test_a_second_run_replaces_the_rows_in_the_same_database(server):
    seed.main()
    before = set(server.pages['demo-1'])
    seed.main()

    assert set(server.pages) == {REAL, 'demo-1'}
    assert before.isdisjoint(server.pages['demo-1'])
    assert len(server.pages['demo-1']) == len(before)


def test_a_deleted_demo_database_is_recreated(server):
    seed.main()
    del server.pages['demo-1']
    server.pages['other'] = {}
    seed.main()

    assert server.headers_of('demo-2')
    cached = json.loads(seed._CACHE_PATH.read_text())  # noqa: SLF001
    assert cached == {'database_id': 'demo-2'}


def test_the_real_database_is_only_ever_read(server):
    seed.main()
    seed.main()

    touching_real = [r for r in server.requests if REAL in str(r.url)]
    assert {r.method for r in touching_real} == {'GET'}
    assert server.pages[REAL] == {'real-1': {}}


def test_a_database_outside_a_page_is_refused(server):
    server.parent = {'type': 'workspace', 'workspace': True}
    with pytest.raises(RuntimeError, match='unsupported parent type'):
        seed.main()
    assert set(server.pages) == {REAL}


@pytest.mark.parametrize(
    'missing', ['NOTION_NOTES_TOKEN', 'NOTION_PROJECTS_DB_ID']
)
def test_missing_credentials_stop_before_any_request(
    server, monkeypatch, capsys, missing
):
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit) as stopped:
        seed.main()
    assert stopped.value.code == 1
    assert 'Set NOTION_NOTES_TOKEN' in capsys.readouterr().out
    assert server.requests == []


def test_demo_rows_cover_every_status_with_options_that_exist(server):
    seed.main()
    rows = server.pages['demo-1'].values()
    schema = server.schemas['demo-1']['properties']

    def used(prop: str) -> set[str]:
        return {r[prop]['select']['name'] for r in rows if prop in r}

    assert used('Status') == set(STATUSES)
    for prop in ('Context', 'Area', 'List Category'):
        options = {o['name'] for o in schema[prop]['select']['options']}
        assert used(prop) <= options
