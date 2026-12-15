"""`gtd <command>` reaches the right flow, and Ctrl+C never crashes it."""

from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from gtd import cli as cli_module
from gtd.cli import _interactive_menu, cli
from gtd.ui import CancelAction


COMMANDS = [
    (['init'], 'gtd.notion.init.init_database', {'upgrade': False}),
    (
        ['init', '--upgrade'],
        'gtd.notion.init.init_database',
        {'upgrade': True},
    ),
    (['triage'], 'gtd.notion.triage.process_triage', {}),
    (['snooze'], 'gtd.notion.today.snooze_today', {}),
    (['done'], 'gtd.notion.commands.mark_done', {}),
    (['review'], 'gtd.notion.review.weekly_review', {}),
    (['update'], 'gtd.notion.entries.update_entry', {}),
    (['defer'], 'gtd.notion.commands.defer_entry', {}),
    (['someday'], 'gtd.notion.review.review_someday', {}),
    (['dump'], 'gtd.notion.review.brain_dump', {}),
    (['capture'], 'gtd.notion.capture.capture_item', {'header': None}),
    (
        ['capture', 'Buy', 'milk'],
        'gtd.notion.capture.capture_item',
        {'header': 'Buy milk'},
    ),
]


@pytest.mark.parametrize(('args', 'target', 'kwargs'), COMMANDS)
def test_command_calls_its_flow(monkeypatch, args, target, kwargs):
    flow = MagicMock()
    monkeypatch.setattr(target, flow)
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0, result.output
    flow.assert_called_once_with(**kwargs)


@pytest.mark.parametrize(
    ('args', 'target'), [(args, target) for args, target, _ in COMMANDS]
)
def test_ctrl_c_returns_cleanly(monkeypatch, args, target):
    monkeypatch.setattr(target, MagicMock(side_effect=CancelAction))
    result = CliRunner().invoke(cli, args)
    assert result.exit_code == 0
    assert result.exception is None


@pytest.mark.parametrize(
    ('args', 'target', 'kwargs'),
    [
        (['today'], 'gtd.notion.today.list_today', {}),
        (
            ['filter', 'Deep', 'work'],
            'gtd.notion.entries.list_entries',
            {'context': 'Deep work', 'verbose': False},
        ),
        (
            ['-v', 'filter', 'Phone'],
            'gtd.notion.entries.list_entries',
            {'context': 'Phone', 'verbose': True},
        ),
        ([], 'gtd.gtd_tui.run_gtd_tui', {}),
        (['tui'], 'gtd.gtd_tui.run_gtd_tui', {}),
    ],
)
def test_view_commands(monkeypatch, args, target, kwargs):
    flow = MagicMock()
    monkeypatch.setattr(target, flow)
    assert CliRunner().invoke(cli, args).exit_code == 0
    flow.assert_called_once_with(**kwargs)


class TestContexts:
    @pytest.fixture
    def notion(self, monkeypatch):
        fake = MagicMock()
        fake.get_contexts.return_value = ['Phone', 'Home']
        fake.query_database.return_value = [{}, {}]
        for name in (
            'get_contexts',
            'add_context',
            'remove_context',
            'rename_context',
            'query_database',
        ):
            monkeypatch.setattr(
                f'gtd.notion.client.{name}', getattr(fake, name)
            )
        return fake

    @pytest.mark.parametrize(
        ('args', 'output', 'write'),
        [
            ([], '1. Home\n2. Phone\n', None),
            (['add', 'Car'], 'Added: Car', ('add_context', 'Car')),
            (['add', 'Home'], 'already exists', None),
            (['remove', 'Home'], 'Removed: Home', ('remove_context', 'Home')),
            (['remove', 'Car'], 'not found', None),
            (
                ['rename', 'Home', 'House'],
                'Home → House (2 items updated)',
                ('rename_context', 'Home', 'House'),
            ),
            (['rename', 'Car', 'Van'], '"Car" not found', None),
            (['rename', 'Home', 'Phone'], '"Phone" already exists', None),
        ],
    )
    def test_contexts(self, notion, args, output, write):
        result = CliRunner().invoke(cli, ['contexts', *args])
        assert output in result.output
        writes = [
            (name, *call.args)
            for name in ('add_context', 'remove_context', 'rename_context')
            for call in getattr(notion, name).call_args_list
        ]
        assert writes == ([write] if write else [])

    def test_rename_with_no_items(self, notion):
        notion.query_database.return_value = []
        result = CliRunner().invoke(cli, ['contexts', 'rename', 'Home', 'X'])
        assert result.output.strip() == 'Renamed: Home → X'

    def test_empty(self, notion):
        notion.get_contexts.return_value = []
        result = CliRunner().invoke(cli, ['contexts'])
        assert 'No contexts defined' in result.output


class TestConfig:
    def test_show_and_set(self, monkeypatch):
        store: dict = {}
        monkeypatch.setattr(
            'gtd.notion.config.load_config', lambda: dict(store)
        )
        monkeypatch.setattr('gtd.notion.config.save_config', store.update)
        runner = CliRunner()
        assert 'No configuration set' in runner.invoke(cli, ['config']).output
        set_result = runner.invoke(cli, ['config', 'notes-editor', 'inline'])
        assert 'notes_editor → inline' in set_result.output
        assert (
            runner.invoke(cli, ['config']).output == 'notes_editor: inline\n'
        )

    def test_rejects_unknown_editor_mode(self):
        result = CliRunner().invoke(cli, ['config', 'notes-editor', 'vim'])
        assert result.exit_code != 0


MENU_FLOWS = {
    'Today': 'gtd.notion.today.list_today',
    'Snooze until tomorrow': 'gtd.notion.today.snooze_today',
    'Capture new item': 'gtd.notion.capture.capture_item',
    'Brain dump': 'gtd.notion.review.brain_dump',
    'Triage inbox': 'gtd.notion.triage.process_triage',
    'Update project': 'gtd.notion.entries.update_entry',
    'Defer project until date': 'gtd.notion.commands.defer_entry',
    'Waiting For': 'gtd.notion.commands.set_waiting_for',
    'Mark done (delete)': 'gtd.notion.commands.mark_done',
    'Weekly Review': 'gtd.notion.review.weekly_review',
    'Review Someday/Maybe': 'gtd.notion.review.review_someday',
    'View all projects': 'gtd.notion.entries.list_entries',
}


class TestInteractiveMenu:
    def _run(self, monkeypatch, picks: list) -> None:
        monkeypatch.setattr(cli_module.shutil, 'which', lambda _n: '/fzf')
        monkeypatch.setattr('gtd.ui.pause', lambda *_a: None)

        def pick(items: list[str], **_kw: object) -> str | None:
            answer = picks.pop(0)
            if isinstance(answer, BaseException):
                raise answer
            if answer is None:
                return None
            return next(i.strip() for i in items if i.endswith(answer))

        monkeypatch.setattr('gtd.ui.fzf_on_a_list', pick)
        _interactive_menu(verbose=False)

    @pytest.mark.parametrize('action', list(MENU_FLOWS))
    def test_each_entry_runs_its_flow(self, monkeypatch, action):
        flow = MagicMock()
        monkeypatch.setattr(MENU_FLOWS[action], flow)
        self._run(monkeypatch, [action, None])
        flow.assert_called_once()

    def test_a_cancelled_flow_returns_to_the_menu(self, monkeypatch):
        flow = MagicMock(side_effect=[CancelAction, None])
        monkeypatch.setattr(MENU_FLOWS['Today'], flow)
        self._run(monkeypatch, ['Today', 'Today', CancelAction()])
        assert flow.call_count == 2

    def test_filter_by_context(self, monkeypatch):
        listed = MagicMock()
        monkeypatch.setattr('gtd.notion.entries.list_entries', listed)
        monkeypatch.setattr(
            'gtd.notion.client.get_select_options', lambda _p: ['Phone']
        )
        self._run(monkeypatch, ['Filter by context', 'Phone', None])
        listed.assert_called_once_with(context='Phone', verbose=False)

    def test_needs_fzf(self, monkeypatch):
        monkeypatch.setattr(cli_module.shutil, 'which', lambda _n: None)
        with pytest.raises(SystemExit):
            _interactive_menu(verbose=False)
