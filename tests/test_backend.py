"""Which backend is in use, and what each one refuses."""

from __future__ import annotations

import importlib
import inspect
import json
import stat
import sys
from typing import TYPE_CHECKING

import httpx
import pytest
from click.testing import CliRunner

import gtd.gtd_tui
import gtd.notion.commands
import gtd.notion.init
import gtd.notion.review
import gtd.notion.today
from gtd import backend, storage
from gtd.cli import cli
from gtd.notion import capture, client, config, views
from gtd.tarn import link

from tests.fake_tarn import item

if TYPE_CHECKING:
    from pathlib import Path

    from tests.fake_tarn import FakeTarn


@pytest.fixture
def config_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    path = tmp_path / 'gtd' / 'config.json'
    monkeypatch.setattr(config, 'CONFIG_PATH', path)
    monkeypatch.delenv('GTD_BACKEND', raising=False)
    monkeypatch.delenv('GTD_TARN_HOST', raising=False)
    monkeypatch.setattr(link.link, 'host', None)
    return path


@pytest.mark.parametrize(
    ('stored', 'env', 'expected'),
    [
        (None, None, 'notion'),
        ('notion', None, 'notion'),
        ('tarn', None, 'tarn'),
        ('tarn', 'notion', 'notion'),
        ('notion', 'tarn', 'tarn'),
        ('tarn', '', 'tarn'),
    ],
)
@pytest.mark.usefixtures('config_file')
def test_env_wins_over_the_file(monkeypatch, stored, env, expected):
    if stored is not None:
        config.save_config({'backend': stored})
    if env is not None:
        monkeypatch.setenv('GTD_BACKEND', env)
    assert backend.current() == expected


@pytest.mark.parametrize('stored', ['trello', 'Tarn', '', 5, False, ['tarn']])
@pytest.mark.usefixtures('config_file')
def test_an_unknown_backend_is_an_error_not_notion(stored):
    config.save_config({'backend': stored})
    with pytest.raises(backend.BackendError, match='Unknown backend'):
        views.next_steps_entries()


@pytest.mark.parametrize('text', ['{nope', '[]'])
def test_an_unreadable_file_is_an_error_not_notion(config_file, text):
    config_file.parent.mkdir()
    config_file.write_text(text)
    with pytest.raises(backend.BackendError, match='not valid JSON'):
        backend.current()


@pytest.mark.usefixtures('config_file')
def test_tarn_without_a_host_says_how_to_set_one(monkeypatch):
    monkeypatch.setenv('GTD_BACKEND', 'tarn')
    result = CliRunner().invoke(cli, [])
    assert result.exit_code == 1
    assert 'gtd config backend tarn --host my-server' in result.output


def test_saving_tightens_an_old_file_and_folder(config_file):
    config_file.parent.mkdir(mode=0o755)
    config_file.write_text('{"a": "a much longer value than the new one"}')
    config_file.chmod(0o644)
    config.save_config({'a': 1})
    assert json.loads(config_file.read_text()) == {'a': 1}
    assert stat.S_IMODE(config_file.stat().st_mode) == 0o600
    assert stat.S_IMODE(config_file.parent.stat().st_mode) == 0o700


def _pairs() -> list:
    return [
        pytest.param(*pair, id=f'{pair[1]}.{pair[2]}')
        for pair in backend.SWITCHED
    ]


@pytest.mark.parametrize(('notion', 'module', 'name'), _pairs())
def test_every_switched_function_has_a_twin(notion, module, name):
    twin = getattr(importlib.import_module(f'gtd.tarn.{module}'), name)
    theirs = inspect.signature(twin).parameters.values()
    if any(p.kind is p.VAR_KEYWORD for p in theirs):
        return
    ours = inspect.signature(notion).parameters.values()
    assert [(p.name, p.kind, p.default) for p in ours] == [
        (p.name, p.kind, p.default) for p in theirs
    ]


# --- In tarn mode nothing contacts Notion ---


@pytest.mark.parametrize(
    'call',
    [
        client.get_token,
        client.get_projects_db_id,
        client.query_database,
        client.get_database_schema,
        lambda: client.get_page('p'),
        lambda: client.append_page_note('p', 'x'),
        gtd.notion.init.init_database,
    ],
)
@pytest.mark.usefixtures('tarn')
def test_notion_is_refused_before_any_request(monkeypatch, call):
    asked: list[object] = []
    for method in ('get', 'post', 'patch', 'delete'):
        monkeypatch.setattr(httpx, method, lambda *a, **_k: asked.append(a))
    with pytest.raises(backend.BackendError, match='Notion only'):
        call()
    assert asked == []


def test_the_review_never_goes_to_the_gtd_api_server(
    tarn: FakeTarn, monkeypatch
):
    monkeypatch.setenv('GTD_API_URL', 'https://gtd.example')
    monkeypatch.setenv('GTD_API_KEY', 'key')
    # Any `httpx.request` would be that server; the fake uses a client.
    monkeypatch.setattr(httpx, 'request', pytest.fail)
    storage.set_review_step(1, done=True)
    storage.set_weekly_habit_date('weekly_review')
    assert storage.habit_done_this_week('weekly_review')
    assert tarn.review['lastCompleted'] is not None


# --- The HTTP API stays Notion only ---


@pytest.mark.usefixtures('tarn')
def test_the_api_command_refuses_tarn():
    result = CliRunner().invoke(cli, ['api'])
    assert result.exit_code == 1
    assert 'works with Notion only' in result.output


@pytest.mark.usefixtures('tarn')
def test_the_api_module_refuses_to_load(monkeypatch):
    monkeypatch.delitem(sys.modules, 'gtd.api', raising=False)
    with pytest.raises(backend.BackendError):
        importlib.import_module('gtd.api')


def test_a_running_api_stops_answering_once_tarn_is_set(monkeypatch):
    from gtd.api import app

    monkeypatch.setenv('GTD_API_KEY', 'key')
    web = app.test_client()
    assert web.get('/').status_code == 200
    monkeypatch.setenv('GTD_BACKEND', 'tarn')
    for path in ('/', '/next-steps', '/review'):
        response = web.get(path, headers={'Authorization': 'Bearer key'})
        assert response.status_code == 503


# --- gtd config backend ---


@pytest.mark.usefixtures('tarn', 'config_file')
def test_setting_tarn_tests_the_link_then_saves():
    result = CliRunner().invoke(
        cli, ['config', 'backend', 'tarn', '--host', 'my-server']
    )
    assert result.exit_code == 0
    assert 'Connected to tarn: 2 open items' in result.output
    assert config.load_config() == {
        'backend': 'tarn',
        'tarn_host': 'my-server',
    }


def test_a_failed_test_saves_nothing(tarn: FakeTarn, config_file):
    tarn.unreachable = 2
    result = CliRunner().invoke(
        cli, ['config', 'backend', 'tarn', '--host', 'my-server']
    )
    assert result.exit_code == 1
    assert 'did not answer' in result.output
    assert not config_file.exists()


@pytest.mark.usefixtures('config_file')
def test_an_unknown_backend_can_be_fixed_by_the_command():
    config.save_config({'backend': 'trello', 'token': 't'})
    result = CliRunner().invoke(cli, ['config', 'backend', 'notion'])
    assert result.exit_code == 0
    assert config.load_config() == {'backend': 'notion', 'token': 't'}


@pytest.mark.usefixtures('config_file')
def test_the_command_says_when_env_wins(monkeypatch):
    monkeypatch.setenv('GTD_BACKEND', 'notion')
    result = CliRunner().invoke(cli, ['config', 'backend', 'notion'])
    assert 'GTD_BACKEND is set' in result.output


@pytest.mark.parametrize(
    ('args', 'says'),
    [
        ([], 'Now: notion'),
        (['tarn'], 'pass --host my-server'),
        (['tarn', '--host', '-oProxyCommand=x'], 'not a usable SSH host'),
        (['trello'], 'Invalid value'),
    ],
)
def test_incomplete_or_bad_arguments(config_file, args, says):
    result = CliRunner().invoke(cli, ['config', 'backend', *args])
    assert says in result.output
    assert not config_file.exists()


@pytest.mark.usefixtures('tarn', 'config_file')
def test_the_host_is_asked_for_at_a_terminal(monkeypatch):
    from gtd import cli as cli_module

    monkeypatch.setattr(cli_module, '_ask_for_host', lambda: 'my-server')
    result = CliRunner().invoke(cli, ['config', 'backend', 'tarn'])
    assert 'gtd config backend tarn --host my-server' in result.output
    assert config.load_config()['tarn_host'] == 'my-server'


# --- Contexts, areas and list categories ---


@pytest.mark.parametrize(
    'args',
    [
        ['contexts', 'add', 'Shed'],
        ['contexts', 'remove', 'Home'],
        ['contexts', 'rename', 'Home', 'House'],
        ['areas', 'add', 'Health'],
        ['areas', 'remove', 'Health'],
    ],
)
def test_editing_options_is_refused_plainly(tarn: FakeTarn, args):
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 1
    assert 'set it on an item instead' in result.output
    assert tarn.requests == []


@pytest.mark.parametrize(
    'edit',
    [
        client.add_context,
        client.add_area,
        client.add_list_category,
        client.remove_list_category,
        lambda name: client.rename_list_category(name, 'x'),
    ],
)
@pytest.mark.usefixtures('tarn')
def test_editing_options_is_refused_below_the_cli_too(edit):
    with pytest.raises(backend.BackendError):
        edit('Books')


def test_options_are_listed(tarn: FakeTarn):
    tarn.notes['GTD/Read.md'] = item(area='Health', list_category='Books')
    assert client.get_contexts() == ['Home']
    assert client.get_areas() == ['Health']
    assert client.get_list_categories() == ['Books']
    assert 'Recurring' in client.get_select_options('Status')


# --- The terminal commands ---


def test_capture_makes_one_item_and_says_where(tarn: FakeTarn, capsys):
    capture.capture_item('@Sam: raise\nthe budget')
    assert tarn['@Sam: raise the budget'] == {'status': 'Triage'}
    assert '→ Triage' in capsys.readouterr().out


def test_done_is_done_not_deleted(tarn: FakeTarn, monkeypatch, capsys):
    from gtd.notion import commands, log

    asked: list[str] = []
    monkeypatch.setattr(commands, 'select_entry', lambda e, **_k: e[0])
    monkeypatch.setattr(log, 'prompt_input', lambda q: asked.append(q) or 'y')
    commands.mark_done()
    assert tarn['Paint fence']['status'] == 'Done'
    assert tarn.trash == {}
    assert asked == ['  Mark done "Paint fence"? (y/N): ']
    assert '→ done' in capsys.readouterr().out


def test_list_entries_filters_what_tarn_sends(tarn: FakeTarn, capsys):
    from gtd.notion.entries import list_entries

    tarn['Mow lawn']['context'] = 'Garden'
    list_entries(context='Garden')
    out = capsys.readouterr().out
    assert 'Mow lawn' in out
    assert 'Paint fence' not in out


def test_triage_in_the_terminal_takes_a_new_context(
    tarn: FakeTarn, monkeypatch
):
    from gtd.notion import triage

    tarn.notes['GTD/Fix gate.md'] = item(
        status='Triage', context='', next_step=''
    )
    offered: list[list[str]] = []
    picks = iter(['Current Project', '[+ Add new]'])

    def pick(options: list[str], **_kw: object) -> str:
        offered.append(options)
        return next(picks)

    answers = iter(
        ['Shed', 'Buy hinges', 'It shuts', '2026-08-01', '2026-07-20']
    )
    monkeypatch.setattr(triage, 'fzf_on_a_list', pick)
    monkeypatch.setattr(triage, 'prompt_input', lambda _q: next(answers))
    triage.process_triage()
    assert '[- Remove]' not in offered[1]
    assert tarn['Fix gate'] == {
        'status': 'Current Project',
        'context': 'Shed',
        'next_step': 'Buy hinges',
        'success': 'It shuts',
        'due': '2026-08-01',
        'follow_up': '2026-07-20',
        'created': '2026-07-01',
    }


@pytest.mark.parametrize(
    ('status', 'key'), [('Someday/Maybe', 'area'), ('List', 'list_category')]
)
def test_triage_in_the_terminal_takes_a_new_area_or_category(
    tarn: FakeTarn, monkeypatch, status, key
):
    from gtd.notion import entries, triage

    tarn.notes = {'GTD/New.md': item(status='Triage')}
    monkeypatch.setattr(triage, 'fzf_on_a_list', lambda *_a, **_k: status)
    monkeypatch.setattr(entries, 'fzf_on_a_list', lambda o, **_k: o[-1])
    monkeypatch.setattr(entries, 'prompt_input', lambda _q: 'Books')
    monkeypatch.setattr(triage, 'prompt_input', lambda _q: '')
    triage._process_single_entry(views.fetch_entries()[0])  # noqa: SLF001
    assert tarn['New'][key] == 'Books'
    assert tarn['New']['status'] == status


@pytest.mark.parametrize('copied', [True, False])
def test_terminal_notes_that_cannot_be_saved_are_not_lost(
    tarn: FakeTarn, monkeypatch, capsys, copied
):
    from gtd.notion import entries

    taken: list[str] = []

    def edit(_text: str) -> str:
        tarn.fail_with = 500
        return 'my words'

    monkeypatch.setattr(entries, 'edit_text', edit)
    monkeypatch.setattr(
        entries, 'copy_text', lambda t: taken.append(t) or copied
    )
    entry = views.fetch_entries()[0]
    with pytest.raises(link.TarnError):
        entries._edit_notes(entry)  # noqa: SLF001
    assert taken == ['my words']
    assert ('my words' in capsys.readouterr().out) is not copied


def test_the_terminal_review_splits_projects_as_tarn_does(
    tarn: FakeTarn, monkeypatch, capsys
):
    from gtd.notion import review

    tarn['Mow lawn']['follow_up'] = '2999-01-01'
    asked: list[str] = []
    monkeypatch.setattr(
        review,
        'fzf_on_a_list',
        lambda _o, *, prompt, **_k: asked.append(prompt) or 'Looks good',
    )
    review._review_get_current()  # noqa: SLF001
    assert asked == ['[1/1] Paint fence', '[1/1] Mow lawn']
    assert '1 incubating project(s)' in capsys.readouterr().out
