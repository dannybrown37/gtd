"""The interactive CLI flows: triage, today, and the weekly review.

Each flow is a chain of fzf picks and typed answers ending in Notion writes.
`Script` stands in for both the terminal and Notion: it answers prompts in
order (checking every pick was actually offered), and records the writes, so
a test reads as "the user did this, and that is what reached Notion".
"""

import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from gtd.notion import (
    client,
    commands,
    display,
    entries,
    log,
    review,
    today,
    triage,
    views,
)
from gtd.notion.client import build_property_update
from gtd.notion.entries import (
    _edit_entry_fields,
    _edit_notes,
    _entry_preview_text,
    _parse_date_input,
)
from gtd.notion.review import (
    _review_get_clear,
    _review_get_creative,
    _review_get_current,
)
from gtd.notion.triage import _process_single_entry
from gtd.notion.models import ProjectEntry
from gtd.notion.schema import default_waiting_for_follow_up
from gtd.ui import CancelAction


def _entry(**overrides: object) -> ProjectEntry:
    defaults: dict = {
        'page_id': 'page-1',
        'header': 'Ship the thing',
        'status': 'Triage',
        'context': '',
        'next_step': '',
        'success_condition': '',
        'due_date': None,
        'follow_up_date': None,
        'created_date': '2026-06-01',
    }
    return ProjectEntry(**{**defaults, **overrides})


class Script:
    def __init__(
        self,
        picks: list[str | list[str] | None],
        inputs: list[str | None],
    ) -> None:
        self.picks = list(picks)
        self.inputs = list(inputs)
        self.writes: list[tuple] = []

    def pick(self, items: list[str], **_kw: object) -> str | list[str] | None:
        assert self.picks, f'unexpected pick from {items}'
        answer = self.picks.pop(0)
        offered = answer if isinstance(answer, list) else [answer]
        for choice in offered:
            assert choice is None or choice in items, (choice, items)
        return answer

    def type(self, label: str) -> str | None:
        assert self.inputs, f'unexpected prompt {label!r}'
        answer = self.inputs.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def update(self, page_id: str, props: dict) -> None:
        self.writes.append(('update', page_id, props))

    def archive(self, page_id: str) -> None:
        self.writes.append(('archive', page_id))

    def assert_finished(self) -> None:
        assert self.picks == [], f'picks never asked for: {self.picks}'
        assert self.inputs == [], f'answers never asked for: {self.inputs}'


@pytest.fixture
def script(monkeypatch: pytest.MonkeyPatch):
    made: list[Script] = []

    def install(
        *modules: ModuleType,
        picks: list | None = None,
        inputs: list | None = None,
    ) -> Script:
        s = Script(picks or [], inputs or [])
        replacements = {
            'fzf_on_a_list': s.pick,
            'prompt_input': s.type,
            'update_page': s.update,
            'archive_page': s.archive,
            'get_page_body': lambda _pid: '',
        }
        for module in (client, entries, *modules):
            for name, fake in replacements.items():
                if hasattr(module, name):
                    monkeypatch.setattr(module, name, fake)
        made.append(s)
        return s

    yield install
    for s in made:
        s.assert_finished()


def _update(page_id: str = 'page-1', **kwargs: object) -> tuple:
    return ('update', page_id, build_property_update(**kwargs))


class TestTriageSingleEntry:
    def test_delete_confirmed_archives(self, script):
        s = script(triage, picks=['Delete'], inputs=['y'])
        assert _process_single_entry(_entry()) is True
        assert s.writes == [('archive', 'page-1')]

    @pytest.mark.parametrize('answer', ['n', '', None])
    def test_delete_declined_writes_nothing(self, script, answer):
        s = script(triage, picks=['Delete'], inputs=[answer])
        assert _process_single_entry(_entry()) is False
        assert s.writes == []

    def test_no_status_skips(self, script):
        s = script(triage, picks=[None])
        assert _process_single_entry(_entry()) is False
        assert s.writes == []

    def test_someday_keeps_the_entrys_area(self, script):
        s = script(triage, picks=['Someday/Maybe'])
        assert _process_single_entry(_entry(area='Home')) is True
        assert s.writes == [_update(status='Someday/Maybe', area='Home')]

    def test_someday_asks_for_an_area_when_missing(self, script, monkeypatch):
        monkeypatch.setattr(
            'gtd.notion.client.get_areas', lambda: ['Work', 'Home']
        )
        s = script(triage, picks=['Someday/Maybe', 'Work'])
        assert _process_single_entry(_entry()) is True
        assert s.writes == [_update(status='Someday/Maybe', area='Work')]

    def test_current_project_with_dates(self, script, monkeypatch):
        monkeypatch.setattr(triage, 'get_select_options', lambda _p: ['work'])
        s = script(
            triage,
            picks=['Current Project', 'work'],
            inputs=['Draft it', 'Shipped', '2026-08-01', 'Aug 3 2026'],
        )
        assert _process_single_entry(_entry()) is True
        assert s.writes == [
            _update(
                status='Current Project',
                context='work',
                next_step='Draft it',
                success_condition='Shipped',
                due_date='2026-08-01',
                follow_up_date='2026-08-03',
            ),
        ]

    def test_unparseable_dates_are_skipped(self, script, monkeypatch, capsys):
        monkeypatch.setattr(triage, 'get_select_options', lambda _p: ['work'])
        s = script(
            triage,
            picks=['Current Project', 'work'],
            inputs=['Step', 'Done', 'zzz', 'qqq'],
        )
        assert _process_single_entry(_entry()) is True
        assert 'Could not parse "zzz"' in capsys.readouterr().out
        assert s.writes == [
            _update(
                status='Current Project',
                context='work',
                next_step='Step',
                success_condition='Done',
            ),
        ]

    def test_waiting_for_defaults_its_follow_up(self, script, monkeypatch):
        monkeypatch.setattr(triage, 'get_select_options', lambda _p: ['work'])
        s = script(
            triage,
            picks=['Waiting For', 'work'],
            inputs=['Sam to reply', 'Reply in hand', '', ''],
        )
        assert _process_single_entry(_entry()) is True
        assert s.writes == [
            _update(
                status='Waiting For',
                context='work',
                next_step='Sam to reply',
                success_condition='Reply in hand',
                follow_up_date=default_waiting_for_follow_up(),
            ),
        ]

    def test_contexts_can_be_added_and_removed_mid_pick(
        self, script, monkeypatch
    ):
        contexts = ['work']
        monkeypatch.setattr(
            triage, 'get_select_options', lambda _p: list(contexts)
        )
        monkeypatch.setattr('gtd.notion.client.add_context', contexts.append)
        monkeypatch.setattr(
            'gtd.notion.client.remove_context', contexts.remove
        )
        s = script(
            triage,
            picks=[
                'Current Project',
                '[+ Add new]',
                '[- Remove]',
                'work',
                'home',
            ],
            inputs=['home', 'Step', 'Done', '', ''],
        )
        assert _process_single_entry(_entry()) is True
        assert contexts == ['home']
        assert s.writes[0][2] == build_property_update(
            status='Current Project',
            context='home',
            next_step='Step',
            success_condition='Done',
        )

    def test_list_items_ask_for_a_category_not_a_context(
        self, script, monkeypatch
    ):
        monkeypatch.setattr(
            triage, 'get_list_categories', lambda: ['Books', 'Films']
        )
        s = script(triage, picks=['List', 'Books'], inputs=['', ''])
        assert _process_single_entry(_entry()) is True
        assert s.writes == [_update(status='List', list_category='Books')]

    def test_agenda_header_skips_status_and_context(self, script, monkeypatch):
        added: list[str] = []
        monkeypatch.setattr('gtd.notion.client.add_context', added.append)
        s = script(triage, inputs=['', ''])
        entry = _entry(header='@Sam: raise the budget')
        assert _process_single_entry(entry) is True
        assert added == ['@Sam']
        assert s.writes == [_update(status='Current Project', context='@Sam')]

    @pytest.mark.parametrize(
        ('picks', 'inputs'),
        [
            (['Current Project', None], []),
            (['List', None], []),
            (['Current Project', 'work'], [None]),
            (['Current Project', 'work'], ['Step', None]),
        ],
        ids=['no-context', 'no-category', 'no-step', 'no-success'],
    )
    def test_backing_out_of_any_prompt_writes_nothing(
        self, script, monkeypatch, picks, inputs
    ):
        monkeypatch.setattr(triage, 'get_select_options', lambda _p: ['work'])
        monkeypatch.setattr(triage, 'get_list_categories', lambda: ['Books'])
        s = script(triage, picks=picks, inputs=inputs)
        assert _process_single_entry(_entry()) is False
        assert s.writes == []


class TestProcessTriage:
    def test_inbox_zero(self, script, monkeypatch, capsys):
        monkeypatch.setattr(triage, 'inbox_entries', list)
        script(triage)
        triage.process_triage()
        assert 'Inbox zero' in capsys.readouterr().out

    def test_processes_all_in_order_until_cancelled(
        self, script, monkeypatch, capsys
    ):
        entries = [_entry(page_id=f'p{i}') for i in range(3)]
        monkeypatch.setattr(triage, 'inbox_entries', lambda: entries)
        s = script(
            triage,
            picks=['▶ Process all in order', 'Delete', 'Delete'],
            inputs=['y', CancelAction()],
        )
        triage.process_triage()
        assert s.writes == [('archive', 'p0')]
        assert 'Processed 1 item\n' in capsys.readouterr().out

    def test_pick_one(self, script, monkeypatch):
        entries = [_entry(page_id='p0'), _entry(page_id='p1')]
        monkeypatch.setattr(triage, 'inbox_entries', lambda: entries)
        monkeypatch.setattr(triage, 'select_entry', lambda es, **_kw: es[1])
        s = script(triage, picks=['Pick one', 'Delete'], inputs=['y'])
        triage.process_triage()
        assert s.writes == [('archive', 'p1')]

    @pytest.mark.parametrize('choice', [None, 'Pick one'])
    def test_backing_out_of_the_menu(self, script, monkeypatch, choice):
        monkeypatch.setattr(
            triage, 'inbox_entries', lambda: [_entry(), _entry()]
        )
        monkeypatch.setattr(triage, 'select_entry', lambda _es, **_kw: None)
        s = script(triage, picks=[choice])
        triage.process_triage()
        assert s.writes == []


class TestToday:
    def _setup(self, monkeypatch, entries: list[ProjectEntry]) -> None:
        monkeypatch.setattr(today, 'next_steps_entries', lambda: entries)
        remaining = list(entries)
        monkeypatch.setattr(
            today,
            'select_entry',
            lambda _es, **_kw: remaining.pop(0) if remaining else None,
        )

    def test_nothing_actionable(self, script, monkeypatch, capsys):
        self._setup(monkeypatch, [])
        script(today)
        today.list_today()
        assert 'Nothing actionable' in capsys.readouterr().out

    def test_snooze_and_waiting_for(self, script, monkeypatch):
        self._setup(monkeypatch, [_entry(page_id='a'), _entry(page_id='b')])
        s = script(
            today,
            picks=['Snooze until tomorrow', 'Waiting For'],
            inputs=['Sam', 'tomorrow'],
        )
        today.list_today()
        tomorrow = _parse_date_input('tomorrow')
        assert s.writes == [
            _update('a', follow_up_date=tomorrow),
            _update(
                'b',
                status='Waiting For',
                next_step='Sam',
                follow_up_date=tomorrow,
            ),
        ]

    @pytest.mark.parametrize(
        ('answer', 'writes'),
        [('y', [('archive', 'a')]), ('n', [])],
    )
    def test_mark_done_asks_first(self, script, monkeypatch, answer, writes):
        self._setup(monkeypatch, [_entry(page_id='a')])
        s = script(
            today,
            log,
            picks=['Mark done (moves to trash)'],
            inputs=[answer],
        )
        today.list_today()
        assert s.writes == writes

    def test_back_and_reschedule(self, script, monkeypatch):
        self._setup(monkeypatch, [_entry(page_id='a'), _entry(page_id='b')])
        rescheduled: list[str] = []
        monkeypatch.setattr(
            today,
            'reschedule_only',
            lambda e: rescheduled.append(e.page_id) or '2026-09-01',
        )
        s = script(today, picks=['Back to list', 'Reschedule'])
        today.list_today()
        assert rescheduled == ['b']
        assert s.writes == []

    def test_snooze_today_selected_only(self, script, monkeypatch, capsys):
        entries = [_entry(page_id='a', header='A'), _entry(page_id='b')]
        monkeypatch.setattr(today, 'next_steps_entries', lambda: entries)
        s = script(today, picks=[['A']])
        today.snooze_today()
        assert [w[1] for w in s.writes] == ['a']
        assert 'Snoozed 1 item until' in capsys.readouterr().out

    @pytest.mark.parametrize('entries', [[], [_entry()]])
    def test_snooze_today_nothing_chosen(self, script, monkeypatch, entries):
        monkeypatch.setattr(today, 'next_steps_entries', lambda: entries)
        s = script(today, picks=[None] if entries else [])
        today.snooze_today()
        assert s.writes == []


class TestReview:
    def test_someday_keep_activate_drop(self, script, monkeypatch, capsys):
        entries = [_entry(page_id=p) for p in ('k', 'a', 'd')]
        monkeypatch.setattr(review, 'entries_for_status', lambda _s: entries)
        monkeypatch.setattr(review, '_confirm_delete', lambda *_a: True)
        s = script(
            review,
            picks=['Keep', 'Activate (→ Current Project)', 'Drop (archive)'],
        )
        review.review_someday()
        assert s.writes == [
            _update('a', status='Current Project'),
            ('archive', 'd'),
        ]
        out = capsys.readouterr().out
        assert '1 activated' in out
        assert '1 kept' in out

    def test_get_current_walks_projects(self, script, monkeypatch):
        projects = [_entry(page_id=p, next_step='x') for p in ('g', 's')]
        by_status = {'Current Project': projects, 'Someday/Maybe': []}
        monkeypatch.setattr(review, 'entries_for_status', by_status.get)
        s = script(review, picks=['Looks good', 'Move to Someday/Maybe'])
        _review_get_current()
        assert s.writes == [_update('s', status='Someday/Maybe')]

    def test_get_clear_offers_triage(self, script, monkeypatch):
        monkeypatch.setattr(review, 'inbox_entries', lambda: [_entry()])
        ran: list[bool] = []
        monkeypatch.setattr(review, 'process_triage', lambda: ran.append(True))
        script(review, picks=['Process triage now'])
        _review_get_clear()
        assert ran == [True]

    def test_brain_dump_counts_captures(self, script, monkeypatch, capsys):
        captured: list[bool] = []
        monkeypatch.setattr(
            review, 'capture_item', lambda: captured.append(True)
        )
        script(
            review,
            picks=['Capture an idea', 'Capture an idea', 'Done brainstorming'],
        )
        review.brain_dump()
        assert len(captured) == 2
        assert 'Captured 2 new item(s)' in capsys.readouterr().out

    @pytest.mark.parametrize(
        ('picks', 'confirmed'),
        [
            (['Drop (archive)'], False),
            ([None], True),
        ],
        ids=['drop-declined', 'backed-out'],
    )
    def test_someday_left_alone(
        self, script, monkeypatch, capsys, *, picks, confirmed
    ):
        monkeypatch.setattr(
            review, 'entries_for_status', lambda _s: [_entry()]
        )
        monkeypatch.setattr(review, '_confirm_delete', lambda *_a: confirmed)
        s = script(review, picks=picks)
        review.review_someday()
        assert s.writes == []
        assert '1 kept' in capsys.readouterr().out

    def test_someday_update_edits_that_entry(self, script, monkeypatch):
        entries = [_entry(page_id='a'), _entry(page_id='b')]
        edited: list[ProjectEntry] = []
        monkeypatch.setattr(review, 'entries_for_status', lambda _s: entries)
        monkeypatch.setattr(review, 'update_entry_by_ref', edited.append)
        script(review, picks=['Keep', 'Update'])
        review.review_someday()
        assert edited == [entries[1]]

    def test_someday_with_nothing_in_it(self, script, monkeypatch, capsys):
        monkeypatch.setattr(review, 'entries_for_status', lambda _s: [])
        script(review)
        review.review_someday()
        assert 'No Someday/Maybe items' in capsys.readouterr().out

    @pytest.mark.parametrize(
        ('confirmed', 'writes'), [(True, [('archive', 'd')]), (False, [])]
    )
    def test_get_current_updates_and_finishes_projects(
        self, script, monkeypatch, capsys, confirmed, writes
    ):
        projects = [
            _entry(page_id='u', header='No plan yet'),
            _entry(page_id='d', next_step='x'),
            _entry(page_id='never-reached', next_step='x'),
        ]
        by_status = {'Current Project': projects, 'Someday/Maybe': []}
        edited: list[ProjectEntry] = []
        monkeypatch.setattr(review, 'entries_for_status', by_status.get)
        monkeypatch.setattr(review, '_edit_entry_fields', edited.append)
        monkeypatch.setattr(review, '_confirm_delete', lambda *_a: confirmed)
        s = script(review, picks=['Update fields', 'Mark done', None])
        _review_get_current()

        assert edited == [projects[0]]
        assert s.writes == writes
        out = capsys.readouterr().out
        assert '1 missing a next action: No plan yet' in out
        assert '1 project(s) updated' in out

    @pytest.mark.parametrize(
        ('pick', 'reviewed'), [('Review now', 1), ('Skip for now', 0)]
    )
    def test_get_current_offers_the_someday_review(
        self, script, monkeypatch, pick, reviewed
    ):
        someday = [_entry(header='Learn cello', context='Home')]
        by_status = {'Current Project': [], 'Someday/Maybe': someday}
        ran: list[bool] = []
        monkeypatch.setattr(review, 'entries_for_status', by_status.get)
        monkeypatch.setattr(review, 'review_someday', lambda: ran.append(True))
        script(review, picks=[pick])
        _review_get_current()
        assert len(ran) == reviewed

    @pytest.mark.parametrize('flow', [review.brain_dump, _review_get_creative])
    @pytest.mark.parametrize(
        ('picks', 'said'),
        [
            (['Capture an idea', None], 'Captured 1 new item(s)'),
            ([None], 'No new items captured'),
        ],
    )
    def test_capture_loops_report_what_was_added(
        self, script, monkeypatch, capsys, *, flow, picks, said
    ):
        monkeypatch.setattr(review, 'capture_item', lambda: None)
        script(review, picks=picks)
        flow()
        assert said in capsys.readouterr().out

    def test_weekly_review_runs_all_three_phases(self, script, monkeypatch):
        monkeypatch.setattr(review, 'inbox_entries', list)
        monkeypatch.setattr(review, 'entries_for_status', lambda _s: [])
        monkeypatch.setattr(review, 'pause', lambda _label: None)
        script(review, picks=['Done brainstorming'])
        review.weekly_review()


class TestCommands:
    @pytest.fixture(autouse=True)
    def _projects(self, monkeypatch) -> None:
        self.projects = [_entry(page_id='a', status='Current Project')]
        monkeypatch.setattr(
            commands, 'entries_for_status', lambda _s: self.projects
        )
        monkeypatch.setattr(
            commands, 'select_entry', lambda es, **_kw: es[0] if es else None
        )
        self.notes: list[str] = []
        monkeypatch.setattr(
            commands, '_edit_notes', lambda e: self.notes.append(e.page_id)
        )

    @pytest.mark.parametrize(
        ('answer', 'writes'), [('y', [('archive', 'a')]), ('', [])]
    )
    def test_mark_done(self, script, answer, writes):
        s = script(commands, log, inputs=[answer])
        commands.mark_done()
        assert s.writes == writes

    @pytest.mark.parametrize(
        ('answer', 'writes'),
        [
            ('2026-09-01', [_update('a', follow_up_date='2026-09-01')]),
            ('', []),
            ('zzz', []),
        ],
    )
    def test_defer(self, script, answer, writes):
        s = script(commands, inputs=[answer])
        commands.defer_entry()
        assert s.writes == writes

    def test_waiting_for_defaults_the_follow_up_and_opens_notes(self, script):
        s = script(commands, inputs=['Sam', ''])
        commands.set_waiting_for()
        assert s.writes == [
            _update(
                'a',
                status='Waiting For',
                next_step='Sam',
                follow_up_date=default_waiting_for_follow_up(),
            ),
        ]
        assert self.notes == ['a']

    def test_waiting_for_backed_out(self, script):
        s = script(commands, inputs=[None])
        commands.set_waiting_for()
        assert s.writes == []
        assert self.notes == []

    @pytest.mark.parametrize(
        'flow', ['mark_done', 'defer_entry', 'set_waiting_for']
    )
    def test_no_current_projects(self, script, flow, capsys):
        self.projects.clear()
        script(commands)
        getattr(commands, flow)()
        assert 'No current projects' in capsys.readouterr().out

    @pytest.mark.parametrize(
        ('args', 'call'),
        [
            ([], ('list', {'verbose': False})),
            (['-v'], ('list', {'verbose': True})),
            (['triage'], ('triage', {'verbose': False})),
            (['process'], ('process', {})),
            (
                ['Deep', 'work'],
                ('list', {'context': 'Deep work', 'verbose': False}),
            ),
        ],
    )
    def test_notion_command_dispatch(self, monkeypatch, args, call):
        calls: list[tuple] = []
        monkeypatch.setattr(
            commands, 'list_entries', lambda **kw: calls.append(('list', kw))
        )
        monkeypatch.setattr(
            commands, 'show_triage', lambda **kw: calls.append(('triage', kw))
        )

        def process() -> None:
            calls.append(('process', {}))
            raise CancelAction

        monkeypatch.setattr(commands, 'process_triage', process)
        commands.notion_command(args)
        assert calls == [call]


class TestEntries:
    def test_select_entry_returns_the_pick_and_cleans_up(self, monkeypatch):
        seen: dict = {}

        def pick(headers: list[str], **kw: object) -> str:
            seen['preview'] = kw['preview']
            return headers[1]

        monkeypatch.setattr(entries, 'fzf_on_a_list', pick)
        chosen = entries.select_entry(
            [_entry(page_id='a', header='A'), _entry(page_id='b', header='B ')]
        )
        assert chosen is not None
        assert chosen.page_id == 'b'
        script_path = str(seen['preview']).split()[1]
        assert not Path(script_path).exists()

    def test_select_entry_preview_script_prints_the_fields(self, monkeypatch):
        out: dict = {}

        def pick(headers: list[str], **kw: object) -> None:
            python, script_path, _ = str(kw['preview']).split()
            out['text'] = subprocess.run(  # noqa: S603
                [python, script_path, headers[0]],
                capture_output=True,
                text=True,
                check=True,
            ).stdout

        monkeypatch.setattr(entries, 'fzf_on_a_list', pick)
        entry = _entry(header='Plan', next_step='Draft it')
        assert entries.select_entry([entry], include_body=False) is None
        assert out['text'].strip() == _entry_preview_text(entry)

    def test_select_entry_with_nothing_to_pick(self):
        assert entries.select_entry([]) is None

    @pytest.mark.parametrize(
        ('editor_writes', 'replaced'),
        [('new notes', 'new notes'), (None, None)],
    )
    def test_edit_notes(self, monkeypatch, tmp_path, editor_writes, replaced):
        editor = tmp_path / 'editor.sh'
        body = f'printf "{editor_writes}" > "$1"\n' if editor_writes else ''
        editor.write_text(f'#!/bin/sh\n{body}')
        editor.chmod(0o755)
        monkeypatch.setenv('EDITOR', str(editor))
        monkeypatch.setattr(entries, 'get_page_body', lambda _pid: 'old')
        written: list[str] = []
        monkeypatch.setattr(
            entries,
            'replace_page_body',
            lambda _pid, b, **_kw: written.append(b),
        )
        _edit_notes(_entry())
        assert written == ([replaced] if replaced else [])

    def test_edit_fields_sends_only_what_changed(self, script, monkeypatch):
        monkeypatch.setattr(
            entries, 'get_select_options', lambda _p: ['Phone', 'Home']
        )
        s = script(
            entries,
            picks=[['Context', 'Status', 'Due date'], 'Home', 'Waiting For'],
            inputs=['Sam', '2026-09-02', ''],
        )
        _edit_entry_fields(_entry())
        assert s.writes == [
            _update(
                context='Home',
                status='Waiting For',
                next_step='Sam',
                follow_up_date='2026-09-02',
                due_date='',
            ),
        ]

    @pytest.mark.parametrize('picked', [None, ['Name']])
    def test_edit_fields_nothing_to_send(self, script, picked):
        s = script(entries, picks=[picked], inputs=[None] if picked else [])
        _edit_entry_fields(_entry())
        assert s.writes == []

    def test_update_entry_offers_every_active_status(self, monkeypatch):
        filters: list[dict] = []
        monkeypatch.setattr(
            entries,
            'get_select_options',
            lambda _p: ['Triage', 'Current Project', 'List'],
        )

        def query(filter_obj: dict) -> list:
            filters.append(filter_obj)
            return []

        monkeypatch.setattr(views, 'query_database', query)
        entries.update_entry()
        statuses = [f['select']['equals'] for f in filters[0]['or']]
        assert statuses == ['Current Project', 'List']

    @pytest.mark.parametrize(
        ('kwargs', 'expected_filter'),
        [
            ({}, None),
            (
                {'status': 'List'},
                {'property': 'Status', 'select': {'equals': 'List'}},
            ),
            (
                {'status': 'List', 'context': 'Home'},
                {
                    'and': [
                        {'property': 'Status', 'select': {'equals': 'List'}},
                        {'property': 'Context', 'select': {'equals': 'Home'}},
                    ],
                },
            ),
        ],
    )
    def test_list_entries_filters(self, monkeypatch, kwargs, expected_filter):
        filters: list = []

        def query(filter_obj: dict | None) -> list:
            filters.append(filter_obj)
            return []

        monkeypatch.setattr(views, 'query_database', query)
        entries.list_entries(**kwargs)
        assert filters == [expected_filter]


class TestDisplay:
    @pytest.mark.parametrize(
        ('entry', 'verbose', 'expected'),
        [
            (
                _entry(status='Current Project', context='Home'),
                False,
                '🟢 Ship the thing  [Home]',
            ),
            (
                _entry(next_step='Draft', due_date='2026-07-01'),
                False,
                '🟣 Ship the thing  \n    Next: Draft\n    Due: 2026-07-01',
            ),
            (
                _entry(status='Odd', follow_up_date='2026-07-05'),
                True,
                '· Ship the thing  \n    Follow-up: 2026-07-05',
            ),
            (
                _entry(follow_up_date='2026-07-05'),
                False,
                '🟣 Ship the thing  ',
            ),
        ],
    )
    def test_format_entry(self, entry, verbose, expected):
        assert display.format_entry(entry, verbose=verbose) == expected

    def test_empty_list(self):
        assert display.format_entry_list([]) == '  (none)'
