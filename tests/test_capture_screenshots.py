"""The docs screenshot capture script must not fall behind the TUI.

`_TABS` used to be a hardcoded list, and it silently missed the Calendar
tab for a whole release: nothing failed, the README just showed an app
that no longer existed. The tab list is now derived from the running app,
and these tests are what keep it that way — plus a guard that every
screenshot the README links to is still one the script produces.
"""

from __future__ import annotations

import asyncio
import importlib.util
import re
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Never

import pytest

from gtd.gtd_tui import GTDApp
from textual.widgets import TabPane, TabbedContent

from tests.tui_driver import make_entry


if TYPE_CHECKING:
    from types import ModuleType

    from tests.tui_driver import FakeNotion

_ROOT = Path(__file__).resolve().parent.parent
_README = _ROOT / 'README.md'


def _load_capture() -> ModuleType:
    """Import scripts/capture_screenshots.py, which is outside the package."""
    path = _ROOT / 'scripts' / 'capture_screenshots.py'
    spec = importlib.util.spec_from_file_location('capture_screenshots', path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


capture = _load_capture()


def _stub_loaders(patch: pytest.MonkeyPatch) -> None:
    """Give the booted app nothing to load.

    `conftest.py`'s network and calendar guards are function-scoped, so
    they are not in force here. Without this the tabs' background workers
    reach real Notion, and the error path they take on a 401 queries
    `#entry-list` before the tab has mounted it — a `WorkerFailed` that
    fails whichever test happened to trigger the fixture.
    """
    from gtd import gcal
    from gtd.notion import views

    for name in (
        'next_steps_entries',
        'inbox_entries',
        'entries_for_status',
        'searchable_entries',
    ):
        patch.setattr(views, name, lambda *_a, **_kw: [])

    def _no_calendar(*_a: object, **_kw: object) -> Never:
        msg = 'no calendar in tests'
        raise gcal.CalendarUnavailableError(msg)

    patch.setattr(gcal, 'merged_events', _no_calendar)


async def _app_tab_ids() -> list[str]:
    app = GTDApp()
    async with app.run_test(size=(130, 45)):
        tabs = app.query_one('#tabs', TabbedContent)
        return [pane.id for pane in tabs.query(TabPane) if pane.id]


@pytest.fixture(scope='module')
def tab_ids() -> list[str]:
    """Boot the real app once and read its tab ids.

    The env fixtures in `conftest.py` are function-scoped, so they have not
    run yet at module scope: without setting the ids here, `GTDApp()` calls
    `get_projects_db_id`, finds nothing, and `sys.exit(1)`s on any machine
    with no real config — which is every CI runner.
    """
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv('NOTION_PROJECTS_DB_ID', 'fake-test-db-id')
        patch.setenv('NOTION_NOTES_TOKEN', 'fake-test-token')
        _stub_loaders(patch)
        return asyncio.run(_app_tab_ids())


@pytest.fixture(scope='module')
def discovered(tab_ids: list[str]) -> list[tuple[str, str]]:
    return capture.discover_tabs(tab_ids)


def test_every_tab_in_the_app_is_discovered(
    tab_ids: list[str],
    discovered: list[tuple[str, str]],
) -> None:
    """The whole point: a new TabPane needs no edit to the script."""
    assert [tab_id for tab_id, _ in discovered] == tab_ids


def test_calendar_is_discovered(discovered: list[tuple[str, str]]) -> None:
    """The tab the old hardcoded list missed."""
    assert 'tab-calendar' in {tab_id for tab_id, _ in discovered}


def test_slugs_are_unique(discovered: list[tuple[str, str]]) -> None:
    """Two tabs sharing a slug would silently overwrite one screenshot."""
    slugs = [slug for _, slug in discovered]
    assert len(slugs) == len(set(slugs))


def test_no_stale_slug_override(tab_ids: list[str]) -> None:
    """An override for a tab that no longer exists is dead weight."""
    assert set(capture.SLUG_OVERRIDES) <= set(tab_ids)


@pytest.mark.parametrize(
    'tab_id',
    ['tab-next-steps', 'tab-waiting', 'tab-snoozed', 'tab-lists'],
)
def test_readme_slugs_still_produced(
    tab_id: str,
    discovered: list[tuple[str, str]],
) -> None:
    """README <img> paths must keep resolving after the refactor."""
    slugs = dict(discovered)
    referenced = set(
        re.findall(r'docs/screenshots/([a-z0-9-]+)\.svg', _README.read_text()),
    )
    assert slugs[tab_id] in referenced


def test_private_tabs_skipped_by_default(
    discovered: list[tuple[str, str]],
) -> None:
    """Calendar renders the user's real meetings; opt in, never default."""
    default = capture.select_tabs(discovered, with_private=False)
    assert 'tab-calendar' not in {tab_id for tab_id, _ in default}

    opted_in = capture.select_tabs(discovered, with_private=True)
    assert 'tab-calendar' in {tab_id for tab_id, _ in opted_in}


# Screenshot name -> the fields that put an entry on that tab.
_ON_TAB: dict[str, dict[str, str]] = {
    'next-steps': {},
    'inbox': {'status': 'Triage'},
    'projects': {'context': 'Errand'},
    'waiting-for': {'status': 'Waiting For'},
    'incubation': {'follow_up_date': '2999-01-01'},
    'recurring': {'status': 'Recurring'},
    'someday': {'status': 'Someday/Maybe', 'area': 'Family'},
    'lists': {'status': 'List', 'list_category': 'Books'},
}


@pytest.mark.parametrize(
    ('argv', 'calendar'),
    [([], False), (['--with-private'], True)],
    ids=['default', 'with-private'],
)
def test_a_run_writes_one_svg_per_tab(
    notion: FakeNotion,
    tab_ids: list[str],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    calendar: bool,
) -> None:
    """Only `--with-private` may write the user's real meetings to disk."""
    for tab, fields in _ON_TAB.items():
        notion.entries[tab] = make_entry(tab, header=f'only-{tab}', **fields)
    out = tmp_path / 'docs' / 'screenshots'
    monkeypatch.setattr(capture, '_OUT_DIR', out)
    monkeypatch.setattr(sys, 'argv', ['capture_screenshots.py', *argv])

    capture.main()

    written = {path.stem for path in out.iterdir()}
    everything = {slug for _, slug in capture.discover_tabs(tab_ids)}
    assert written == everything - (set() if calendar else {'calendar'})
    for tab in _ON_TAB:
        assert f'only-{tab}' in (out / f'{tab}.svg').read_text(), tab
    assert ('Skipped tab-calendar' in capsys.readouterr().out) is not calendar


@pytest.mark.parametrize(
    'missing', ['NOTION_NOTES_TOKEN', 'NOTION_PROJECTS_DB_ID']
)
def test_missing_credentials_stop_the_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    missing: str,
) -> None:
    monkeypatch.setattr(capture, '_OUT_DIR', tmp_path / 'screenshots')
    monkeypatch.setattr(sys, 'argv', ['capture_screenshots.py'])
    monkeypatch.delenv(missing)
    with pytest.raises(SystemExit) as stopped:
        capture.main()
    assert stopped.value.code == 1
    assert not (tmp_path / 'screenshots').exists()
