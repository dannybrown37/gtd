"""scripts/update_readme.py regenerates README sections on every commit.

If an extractor silently returns less (a renamed variable, a new decorator
shape), pre-commit rewrites the README with a shorter table and nobody
notices. These tests pin what each extractor finds against the live source.
"""

import importlib.util
import shutil
from pathlib import Path
from types import ModuleType

import pytest

from gtd.cli import cli


SCRIPT = (
    Path(__file__).resolve().parent.parent / 'scripts' / 'update_readme.py'
)


@pytest.fixture(scope='module')
def readme_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location('update_readme', SCRIPT)
    assert spec
    assert spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_menu_items_match_the_fzf_menu(readme_script):
    items = readme_script.extract_menu_items()
    assert len(items) == 13
    assert items[0] == ('Do', 'Today')
    assert ('View', 'Filter by context') in items


def test_api_routes_cover_every_endpoint(readme_script):
    routes = readme_script.extract_api_routes()
    assert ('POST', '/triage/<page_id>') in [(m, p) for m, p, _ in routes]
    assert all(desc for _m, _p, desc in routes)


def test_cli_commands_walk_nested_groups(readme_script):
    commands = dict(readme_script.extract_cli_commands())
    assert 'gtd contexts rename' in commands
    assert set(cli.commands) <= {c.split()[1] for c in commands}


@pytest.mark.parametrize(
    ('formatter', 'rows', 'expected'),
    [
        ('format_cli_table', [('gtd x', 'Do x')], '| `gtd x` | Do x |'),
        ('format_menu_table', [('Do', 'Today')], '| Do | Today |'),
        ('format_api_table', [('GET', '/a', 'A')], '| `GET` | `/a` | A |'),
    ],
)
def test_tables(readme_script, formatter, rows, expected):
    table = getattr(readme_script, formatter)(rows).split('\n')
    assert table[1].startswith('| ---')
    assert table[2] == expected


def test_patch_section_replaces_only_between_markers(readme_script):
    content = 'top\n<!-- A -->\nold\nlines\n<!-- /A -->\nbottom'
    patched = readme_script.patch_section(
        content, '<!-- A -->', '<!-- /A -->', 'new'
    )
    assert patched == 'top\n<!-- A -->\nnew\n<!-- /A -->\nbottom'


def test_patch_section_refuses_missing_markers(readme_script):
    with pytest.raises(RuntimeError, match='not found'):
        readme_script.patch_section(
            'no markers', '<!-- A -->', '<!-- /A -->', 'x'
        )


def test_tree_lists_modules_with_their_docstrings(readme_script):
    tree = readme_script.format_project_tree()
    assert tree.startswith('src/gtd/\n')
    assert '__init__.py' not in tree
    assert '# GTD CLI' in tree


def test_main_writes_once_then_is_a_no_op(
    readme_script, monkeypatch, tmp_path, capsys
):
    readme = tmp_path / 'README.md'
    shutil.copy(readme_script.README, readme)
    monkeypatch.setattr(readme_script, 'README', readme)
    readme_script.main()
    capsys.readouterr()
    readme_script.main()
    assert 'already up to date' in capsys.readouterr().out
