"""Areas on the Someday tab and categories on the Lists tab.

The two tabs manage their groups with the same keys and the same rules, so
the shared rules are parametrized over both.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

import httpx
import pytest

from gtd.notion.client import NOTION_API_URL
from gtd.tui import InputModal, SelectModal

from tests.tui_driver import (
    FakeNotion,
    isolate_local_state,
    make_entry,
    open_tui,
)

if TYPE_CHECKING:
    from pathlib import Path


pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures('notion')]


@dataclass(frozen=True)
class Group:
    """One tab's kind of group, and where Notion keeps it."""

    tab: str
    noun: str
    options: str
    attribute: str
    used: str
    unused: str


AREAS = Group('someday', 'area', 'areas', 'area', 'Family', 'Health')
CATEGORIES = Group(
    'lists', 'category', 'categories', 'list_category', 'Books', 'Movies'
)
both = pytest.mark.parametrize(
    'group', [AREAS, CATEGORIES], ids=lambda g: g.noun
)


@pytest.fixture
def notion(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> FakeNotion:
    isolate_local_state(monkeypatch, tmp_path)
    fake = FakeNotion(
        make_entry('s1', header='Sail', status='Someday/Maybe', area='Family'),
        make_entry(
            'l1',
            header='Dune',
            status='List',
            list_category='Books',
            success_condition='Library',
            context='',
        ),
    )
    fake.install(monkeypatch)
    return fake


def _in_use(notion: FakeNotion, group: Group) -> list[str]:
    return [
        getattr(e, group.attribute)
        for e in notion.all()
        if getattr(e, group.attribute)
    ]


# ── Rules both tabs share ───────────────────────────────────────────────────


@both
async def test_an_empty_group_is_still_listed(group: Group) -> None:
    async with open_tui(group.tab) as tui:
        await tui.settle()
        rows = tui.rows()

    assert f'── {group.used}  (1) ──' in rows
    assert f'── {group.unused}  (empty) ──' in rows


@both
async def test_adding_a_group(notion: FakeNotion, group: Group) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press('+')
        await tui.fill('  Garden ')
        await tui.told(f'Added {group.noun} "Garden"')
        await tui.until(
            lambda: '── Garden  (empty) ──' in tui.rows(), 'the new group'
        )

    assert 'Garden' in getattr(notion, group.options)


@both
async def test_an_empty_name_adds_nothing(
    notion: FakeNotion, group: Group
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press('+')
        await tui.fill('')
        await tui.settle()

    assert notion.write_count == 0


@both
async def test_a_duplicate_group_is_refused(
    notion: FakeNotion, group: Group
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press('+')
        await tui.fill(group.used)
        await tui.told(f'"{group.used}" already exists')

    assert notion.write_count == 0


@both
async def test_removing_an_empty_group(
    notion: FakeNotion, group: Group
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press('-')
        await tui.choose(group.unused)
        await tui.told(f'Removed {group.noun} "{group.unused}"')
        await tui.row_gone(group.unused)

    assert getattr(notion, group.options) == [group.used]


@both
async def test_a_group_in_use_cannot_be_removed(
    notion: FakeNotion, group: Group
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press('-')
        await tui.choose(group.used)
        await tui.told(f'"{group.used}" still has 1 item(s)')

    assert notion.write_count == 0


@both
async def test_renaming_a_group_carries_its_items_along(
    notion: FakeNotion, group: Group
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press(')')
        await tui.choose(group.used)
        await tui.fill('Garden')
        await tui.told(f'Renamed "{group.used}" → "Garden" (1 items updated)')
        await tui.until(
            lambda: '── Garden  (1) ──' in tui.rows(), 'the renamed group'
        )

    assert getattr(notion, group.options) == ['Garden', group.unused]
    assert _in_use(notion, group) == ['Garden']


@both
async def test_renaming_onto_another_group_is_refused(
    notion: FakeNotion, group: Group
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press(')')
        await tui.choose(group.used)
        await tui.fill(group.unused)
        await tui.told(f'"{group.unused}" already exists')

    assert notion.write_count == 0


@both
@pytest.mark.parametrize('backs_out_at', ['which', 'name', 'same name'])
async def test_backing_out_of_a_rename_changes_nothing(
    notion: FakeNotion, group: Group, backs_out_at: str
) -> None:
    async with open_tui(group.tab) as tui:
        await tui.press(')')
        if backs_out_at == 'which':
            await tui.cancel()
        else:
            await tui.choose(group.used)
            if backs_out_at == 'name':
                await tui.cancel(InputModal)
            else:
                await tui.fill(group.used)
        await tui.settle()

    assert notion.write_count == 0


@both
@pytest.mark.parametrize(('key', 'verb'), [('-', 'remove'), (')', 'rename')])
async def test_with_no_groups_there_is_nothing_to_pick(
    notion: FakeNotion, group: Group, key: str, verb: str
) -> None:
    getattr(notion, group.options).clear()
    async with open_tui(group.tab) as tui:
        await tui.press(key)
        await tui.told(f'to {verb}')
        assert not isinstance(tui.app.screen, SelectModal)


@both
@pytest.mark.parametrize('action', ['add', 'remove', 'rename'])
async def test_a_failed_group_change_is_reported_and_not_shown(
    notion: FakeNotion, group: Group, action: str
) -> None:
    notion.write_error = RuntimeError('read only')
    async with open_tui(group.tab) as tui:
        before = tui.rows()
        if action == 'add':
            await tui.press('+')
        else:
            await tui.press('-' if action == 'remove' else ')')
            await tui.choose(group.unused)
        if action != 'remove':
            await tui.fill('Garden')
        await tui.told(f'Failed to {action} {group.noun}: read only')
        assert tui.rows() == before


# ── Someday only ────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ('choice', 'area'), [('Health', 'Health'), ('(no area)', '')]
)
async def test_assigning_an_area_regroups_the_row(
    notion: FakeNotion, choice: str, area: str
) -> None:
    async with open_tui('someday') as tui:
        await tui.highlight('Sail')
        await tui.press('(')
        await tui.choose(choice)
        await tui.until(
            lambda: any(f'── {choice}  (1)' in row for row in tui.rows()),
            'the row to move',
        )

    assert notion.entries['s1'].area == area


async def test_a_someday_item_can_move_to_a_list(notion: FakeNotion) -> None:
    async with open_tui('someday') as tui:
        await tui.highlight('Sail')
        await tui.press('L')
        await tui.choose('Movies')
        await tui.settle()
        assert not any('Sail' in row for row in tui.rows())

    entry = notion.entries['s1']
    assert (entry.status, entry.list_category) == ('List', 'Movies')


@pytest.mark.parametrize('key', ['L', '('])
async def test_backing_out_leaves_a_someday_item_alone(
    notion: FakeNotion, key: str
) -> None:
    async with open_tui('someday') as tui:
        await tui.highlight('Sail')
        await tui.press(key)
        await tui.cancel()
        await tui.settle()

    assert notion.write_count == 0


# ── Lists only ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ('extra', 'stored'), [('Cinema', ['Cinema']), ('', [])]
)
async def test_adding_an_item_creates_a_list_page(
    monkeypatch: pytest.MonkeyPatch,
    extra: str,
    stored: list[str],
) -> None:
    posts: list[tuple[str, dict[str, Any]]] = []

    def post(
        url: str, *, json: dict[str, Any], **_kw: object
    ) -> httpx.Response:
        posts.append((url, json))
        return httpx.Response(200, json={}, request=httpx.Request('POST', url))

    monkeypatch.setattr(httpx, 'post', post)
    async with open_tui('lists') as tui:
        await tui.press('A')
        await tui.choose('Movies')
        await tui.fill('Alien')
        await tui.fill(extra)
        await tui.told('Added "Alien" to Movies')

    [(url, payload)] = posts
    props = payload['properties']
    assert url == f'{NOTION_API_URL}/pages'
    assert payload['parent'] == {'database_id': 'fake-test-db-id'}
    assert props['Header']['title'][0]['text']['content'] == 'Alien'
    assert props['Status'] == {'select': {'name': 'List'}}
    assert props['List Category'] == {'select': {'name': 'Movies'}}
    extras = props.get('Success Condition', {}).get('rich_text', [])
    assert [part['text']['content'] for part in extras] == stored


@pytest.mark.parametrize('backs_out_at', ['list', 'name'])
async def test_backing_out_of_adding_an_item_posts_nothing(
    backs_out_at: str,
) -> None:
    # conftest blocks the network, so a stray POST would raise here.
    async with open_tui('lists') as tui:
        await tui.press('A')
        if backs_out_at == 'list':
            await tui.cancel()
        else:
            await tui.choose('Movies')
            await tui.cancel(InputModal)
        await tui.settle()
        assert tui.toasts() == []


@pytest.mark.parametrize(
    ('field', 'typed', 'attribute'),
    [
        ('Name', 'Dune Messiah', 'header'),
        ('Extra info', 'Kindle', 'success_condition'),
        ('Extra info', '', 'success_condition'),
    ],
)
async def test_updating_a_list_item(
    notion: FakeNotion, field: str, typed: str, attribute: str
) -> None:
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.press('U')
        await tui.choose(field)
        await tui.fill(typed)
        await tui.told('Updated')

    assert getattr(notion.entries['l1'], attribute) == typed


async def test_updating_a_list_items_context(notion: FakeNotion) -> None:
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.press('U')
        await tui.choose('Context')
        await tui.choose('Errand')
        await tui.told('Updated')

    assert notion.entries['l1'].context == 'Errand'


@pytest.mark.parametrize('field', ['', 'Name', 'Extra info', 'Context'])
async def test_backing_out_of_a_list_update_writes_nothing(
    notion: FakeNotion, field: str
) -> None:
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.press('U')
        if field:
            await tui.choose(field)
        typed = field in ('Name', 'Extra info')
        await tui.cancel(InputModal if typed else SelectModal)
        await tui.settle()

    assert notion.write_count == 0


@pytest.mark.parametrize(
    ('destination', 'status', 'category'),
    [
        ('Movies', 'List', 'Movies'),
        ('Someday/Maybe', 'Someday/Maybe', 'Books'),
    ],
)
async def test_moving_a_list_item(
    notion: FakeNotion, destination: str, status: str, category: str
) -> None:
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.press('(')
        await tui.choose(destination)
        await tui.told(f'→ {destination}')

    entry = notion.entries['l1']
    assert (entry.status, entry.list_category) == (status, category)


async def test_the_move_heading_is_not_a_destination(
    notion: FakeNotion,
) -> None:
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.press('(')
        await tui.choose('── Status ──')
        await tui.settle()

    assert notion.write_count == 0


async def test_filtering_to_one_list_then_refreshing_shows_all() -> None:
    async with open_tui('lists') as tui:
        await tui.press('F')
        await tui.choose('Movies')
        await tui.row_gone('Books')
        assert '(0/1)' in tui.header()

        await tui.press('F')
        await tui.choose('(All)')
        await tui.highlight('Dune')

        await tui.press('F')
        await tui.choose('Movies')
        await tui.row_gone('Books')
        await tui.press('R')
        await tui.highlight('Dune')
        assert '(1)' in tui.header()


@pytest.mark.parametrize(
    ('notes', 'shown'),
    [('Worms.\n\nSand.', 'Worms.'), ('', 'No notes.')],
)
async def test_list_item_detail_shows_its_notes(
    notion: FakeNotion, notes: str, shown: str
) -> None:
    notion.notes['l1'] = notes
    async with open_tui('lists') as tui:
        await tui.highlight('Dune')
        await tui.until(lambda: shown in tui.detail(), 'the notes')
        assert tui.detail().startswith('Dune\nBooks')
