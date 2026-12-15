"""`gtd init`: the setup walk-through and its calls to Notion.

The fresh-init flow writes the token and database id to the user's config,
so every early exit here is asserted to leave the config untouched.
"""

from unittest.mock import MagicMock

import pytest

from gtd.notion import init
from gtd.notion.init import (
    _create_database,
    _get_existing_schema,
    _run_fresh_init,
    _run_upgrade,
    _validate_parent_page,
    _validate_token,
)


RAW_ID = '87461ba78e4149c7b6a1295e8bbc298d'


def _response(code: int = 200, payload: dict | None = None) -> MagicMock:
    resp = MagicMock()
    resp.status_code = code
    resp.is_success = code == 200
    resp.json.return_value = payload or {}
    resp.text = 'body'
    return resp


@pytest.fixture
def setup(monkeypatch: pytest.MonkeyPatch):
    """Answers prompts in order and stubs the three Notion checks."""
    state: dict = {'answers': [], 'saved': None}
    monkeypatch.setattr(
        init, 'prompt_input', lambda _label: state['answers'].pop(0)
    )
    monkeypatch.setattr(init, '_validate_token', lambda _t: True)
    monkeypatch.setattr(init, '_validate_parent_page', lambda _t, _p: True)
    monkeypatch.setattr(init, '_create_database', lambda _t, _p: 'new-db')
    monkeypatch.setattr(
        init, 'save_config', lambda cfg: state.update(saved=dict(cfg))
    )
    yield state
    assert state['answers'] == []


class TestFreshInit:
    def test_creates_and_saves(self, setup, capsys):
        setup['answers'] = ['tok', f'https://notion.so/Home-{RAW_ID}']
        _run_fresh_init({})
        assert setup['saved'] == {'token': 'tok', 'database_id': 'new-db'}
        assert 'Setup complete' in capsys.readouterr().out

    def test_reuses_a_saved_token(self, setup):
        setup['answers'] = ['y', RAW_ID]
        _run_fresh_init({'token': 'saved', 'database_id': 'old'})
        assert setup['saved'] == {'token': 'saved', 'database_id': 'new-db'}

    @pytest.mark.parametrize(
        ('config', 'answers'),
        [
            ({'database_id': 'old'}, ['n']),
            ({}, ['']),
            ({}, ['tok', '']),
            ({}, ['tok', 'not a notion link']),
        ],
        ids=['overwrite-declined', 'no-token', 'no-page', 'bad-page-id'],
    )
    def test_early_exits_save_nothing(self, setup, config, answers):
        setup['answers'] = answers
        _run_fresh_init(config)
        assert setup['saved'] is None

    @pytest.mark.parametrize(
        'check', ['_validate_token', '_validate_parent_page']
    )
    def test_failed_checks_save_nothing(self, setup, monkeypatch, check):
        monkeypatch.setattr(init, check, lambda *_a: False)
        setup['answers'] = ['tok'] + ([RAW_ID] if 'parent' in check else [])
        _run_fresh_init({})
        assert setup['saved'] is None


class TestRunUpgrade:
    def test_reports_changes(self, monkeypatch, capsys):
        monkeypatch.setattr(
            init, '_upgrade_schema', lambda _t, _d: ['Added property: Area']
        )
        _run_upgrade({'database_id': 'db', 'token': 'tok'})
        out = capsys.readouterr().out
        assert '✓ Added property: Area' in out
        assert 'Schema upgraded (1 change(s))' in out

    def test_already_up_to_date(self, monkeypatch, capsys):
        monkeypatch.setattr(init, '_upgrade_schema', lambda _t, _d: [])
        _run_upgrade({'database_id': 'db', 'token': 'tok'})
        assert 'already up to date' in capsys.readouterr().out

    def test_needs_a_database(self, monkeypatch, capsys):
        monkeypatch.delenv('NOTION_PROJECTS_DB_ID')
        _run_upgrade({})
        assert 'Run `gtd init` first' in capsys.readouterr().out

    def test_needs_a_token(self, monkeypatch):
        monkeypatch.delenv('NOTION_NOTES_TOKEN')
        monkeypatch.setattr(init, 'prompt_input', lambda _l: '')
        upgrade = MagicMock()
        monkeypatch.setattr(init, '_upgrade_schema', upgrade)
        _run_upgrade({'database_id': 'db'})
        upgrade.assert_not_called()


@pytest.mark.parametrize(
    ('upgrade', 'runner'), [(True, '_run_upgrade'), (False, '_run_fresh_init')]
)
def test_init_database_routes(monkeypatch, upgrade, runner):
    monkeypatch.setattr(init, 'load_config', lambda: {'k': 'v'})
    called = MagicMock()
    monkeypatch.setattr(init, runner, called)
    init.init_database(upgrade=upgrade)
    called.assert_called_once_with({'k': 'v'})


class TestNotionCalls:
    @pytest.mark.parametrize(('code', 'valid'), [(200, True), (401, False)])
    def test_validate_token(self, monkeypatch, code, valid):
        get = MagicMock(return_value=_response(code))
        monkeypatch.setattr(init.httpx, 'get', get)
        assert _validate_token('tok') is valid
        assert get.call_args.kwargs['headers']['Authorization'] == 'Bearer tok'

    @pytest.mark.parametrize(
        ('codes', 'valid'),
        [([200], True), ([404, 200], True), ([404, 404], False)],
        ids=['page', 'block', 'neither'],
    )
    def test_validate_parent_page_tries_pages_then_blocks(
        self, monkeypatch, codes, valid
    ):
        get = MagicMock(
            side_effect=[_response(c, {'message': 'nope'}) for c in codes]
        )
        monkeypatch.setattr(init.httpx, 'get', get)
        assert _validate_parent_page('tok', RAW_ID) is valid
        assert get.call_count == len(codes)

    def test_create_database_sends_the_schema(self, monkeypatch):
        post = MagicMock(return_value=_response(200, {'id': 'db-1'}))
        monkeypatch.setattr(init.httpx, 'post', post)
        assert _create_database('tok', RAW_ID) == 'db-1'
        payload = post.call_args.kwargs['json']
        assert payload['parent'] == {'type': 'page_id', 'page_id': RAW_ID}
        assert payload['properties'] == init.DB_SCHEMA

    def test_get_existing_schema(self, monkeypatch):
        monkeypatch.setattr(
            init.httpx,
            'get',
            MagicMock(return_value=_response(200, {'properties': {}})),
        )
        assert _get_existing_schema('tok', 'db') == {'properties': {}}
