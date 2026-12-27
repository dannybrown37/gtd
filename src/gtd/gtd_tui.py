"""Unified GTD TUI."""

from __future__ import annotations

import asyncio
import contextlib
import functools
import random
import re
from datetime import date, datetime, time, timedelta
from functools import partial
from typing import (
    Any,
    ClassVar,
    Literal,
    Protocol,
    TYPE_CHECKING,
    TypeVar,
    override,
)

if TYPE_CHECKING:
    from textual.events import Key
    from collections.abc import Callable, Iterable

    from gtd.gcal import CalDay

from textual import on, work
from textual.app import App, ComposeResult
from textual.binding import Binding, BindingType
from textual.command import Hit, Hits, Provider
from textual.containers import ScrollableContainer, Vertical
from textual.screen import ModalScreen
from textual.widget import Widget
from textual.widgets import (
    Footer,
    Header,
    Label,
    ListItem,
    ListView,
    LoadingIndicator,
    Static,
    TabbedContent,
    TabPane,
    Tabs,
    TextArea,
)
from textual.widgets._footer import FooterKey, FooterLabel

from gtd.notion.models import ProjectEntry
from gtd.notion.schema import (
    AGENDA_CONTEXT_PREFIX,
    AGENDA_STATUS,
    STATUSES,
    STATUS_ICONS,
    WAITING_FOR_STATUS,
    agenda_person_from_header,
    default_waiting_for_follow_up,
    is_agenda_context,
    is_agenda_entry,
    strip_agenda_person,
)
from gtd.storage import review_steps
from gtd.tui import (
    ConfirmModal,
    InputModal,
    SelectModal,
    TwoFieldModal,
    VimListView,
    remove_list_item,
    repopulate,
)
from gtd import backend, clipboard, gcal
from gtd.ui import edit_text
from gtd.version import get_version


class SplitFooter(Footer):
    """Footer with a separator between contextual and global bindings."""

    @override
    def compose(self) -> ComposeResult:
        if not self._bindings_ready:
            return

        # Contextual: active bindings NOT owned by the app
        contextual = [
            (a.binding, a.enabled, a.tooltip)
            for a in self.screen.active_bindings.values()
            if a.binding.show and a.node is not self.app
        ]

        # Global: always sourced directly from app BINDINGS (never overridden)
        global_b = [
            (b, True, '')
            for b in self.app.BINDINGS
            if isinstance(b, Binding) and b.show
        ]

        seen: set[str] = set()
        for binding, enabled, tooltip in contextual:
            if binding.action in seen:
                continue
            seen.add(binding.action)
            yield FooterKey(
                binding.key,
                self.app.get_key_display(binding),
                binding.description,
                binding.action,
                disabled=not enabled,
                tooltip=tooltip or binding.description,
            ).data_bind(compact=Footer.compact)

        if contextual and global_b:
            yield FooterLabel(' ─── ')

        for binding, enabled, tooltip in global_b:
            yield FooterKey(
                binding.key,
                self.app.get_key_display(binding),
                binding.description,
                binding.action,
                disabled=not enabled,
                tooltip=tooltip or binding.description,
            ).data_bind(compact=Footer.compact)


# ── Entry renderers ──────────────────────────────────────────────────────────


def _literal(text: str) -> str:
    """Item text for a markup string: `[x]` is a ticked box, not a style."""
    escaped = text.replace('[', '\\[')
    # A last backslash would escape the tag that follows it.
    return f'{escaped} ' if escaped.endswith('\\') else escaped


def _render_steps_block(steps: list[str]) -> list[str]:
    lines = [f'  [dim]{"Steps:".ljust(12)}[/dim]']
    for i, step in enumerate(steps):
        if i == 0:
            lines.append(f'    [cyan]→[/cyan] {_literal(step)}')
        else:
            lines.append(f'    [dim]  {i + 1}. {_literal(step)}[/dim]')
    return lines


def _render_entry_detail(entry: ProjectEntry, notes: str | None = None) -> str:  # noqa: C901, PLR0912
    from gtd.notion.views import is_snoozed

    icon = STATUS_ICONS.get(entry.status, '·')
    lines = [
        f'{icon} [bold cyan]{_literal(entry.header.strip())}[/bold cyan]',
        '',
    ]

    def row(label: str, value: str, color: str = '') -> str:
        padded = f'{label}:'.ljust(12)
        if not value:
            return f'  [dim]{padded} (none)[/dim]'
        value = _literal(value)
        val = f'[{color}]{value}[/{color}]' if color else value
        return f'  [dim]{padded}[/dim] {val}'

    lines.append(row('Status', entry.status))
    lines.append(row('Context', entry.context))
    steps = entry.steps
    if len(steps) > 1:
        lines.extend(_render_steps_block(steps))
    else:
        lines.append(row('Next Step', entry.current_step))
    lines.append(row('Success', entry.success_condition))
    if bool(entry.due_date):
        lines.append(row('Due', entry.due_date, _due_colour(entry.due_date)))
    if bool(entry.follow_up_date):
        lines.append(row('Follow-up', entry.follow_up_date, 'cyan'))
    if is_snoozed(entry):
        until = (entry.snooze_until or '')[11:]
        lines.append(row('Snoozed', f'until {until} today', 'cyan'))
    if entry.created_date:
        try:
            created = datetime.fromisoformat(
                entry.created_date.replace('Z', '+00:00')
            )
            lines.append(row('Created', created.strftime('%Y-%m-%d'), 'dim'))
        except ValueError:
            pass
    if entry.updated_date:
        try:
            updated = datetime.fromisoformat(
                entry.updated_date.replace('Z', '+00:00')
            )
            updated_str = updated.strftime('%Y-%m-%d')
            created_str = (
                datetime.fromisoformat(
                    entry.created_date.replace('Z', '+00:00')
                ).strftime('%Y-%m-%d')
                if entry.created_date
                else None
            )
            if updated_str != created_str:
                lines.append(row('Updated', updated_str, 'dim'))
        except ValueError:
            pass

    lines.append('')
    if notes is None:
        lines.append('[dim]Loading notes...[/dim]')
    elif notes.strip():
        lines.append('[dim]── Notes ──[/dim]')
        for line in notes.split('\n'):
            lines.append(f'  {_literal(line)}' if line.strip() else '')
    else:
        lines.append('[dim]No notes.[/dim]')

    return '\n'.join(lines)


def _due_colour(due_date: str | None, *, today: str | None = None) -> str:
    today = today or datetime.now().strftime('%Y-%m-%d')
    return 'red' if bool(due_date) and due_date < today else 'yellow'


def _due_markup(due_date: str | None, *, today: str | None = None) -> str:
    """Render a due date, reddened once it has passed.

    A due date is a promise to someone else, and an overdue one surfaces on
    Next Steps even through a snooze -- painting both states yellow hides
    exactly what that escape hatch exists to show.
    """
    if not bool(due_date):
        return ''
    colour = _due_colour(due_date, today=today)
    try:
        label = f'{datetime.fromisoformat(due_date):%b %-d}'
    except ValueError:
        label = due_date
    return f'[{colour}]{label}[/{colour}]'


def _render_entry_summary(entry: ProjectEntry) -> str:
    icon = STATUS_ICONS.get(entry.status, '·')
    ctx = (
        f'  [dim]{_literal(f"[{entry.context}]")}[/dim]'
        if entry.context
        else ''
    )
    marked = _due_markup(entry.due_date)
    due = f'  {marked}' if marked else ''
    next_step = (
        f'\n  [dim]→ {_literal(entry.current_step)}[/dim]'
        if entry.current_step
        else ''
    )
    return f'{icon} {_literal(entry.header.strip())}{ctx}{due}{next_step}'


# ── Weekly habit helpers ─────────────────────────────────────────────────────

WEEKLY_HABITS: list[tuple[str, str]] = [
    ('weekly_review', 'Weekly Review'),
]


def _review_checklist() -> str:
    return '\n'.join(f'  □ {label}' for label, _ in review_steps())


def _week_start_iso() -> str:
    today = datetime.now().date()
    return (today - timedelta(days=today.weekday())).isoformat()


def _habit_done_this_week(key: str) -> bool:
    from gtd.storage import get_weekly_habit_date

    last = get_weekly_habit_date(key)
    if not bool(last):
        return False
    return last >= _week_start_iso()


def _habit_last_done_str(key: str) -> str:
    """When it was last completed: 'today', 'Jul 26 (2d ago)' or 'never'."""
    from gtd.storage import get_weekly_habit_date

    last = get_weekly_habit_date(key)
    if not bool(last):
        return 'never'
    try:
        d = datetime.fromisoformat(last)
    except ValueError:
        return last
    days_ago = (datetime.now().date() - d.date()).days
    if days_ago == 0:
        return 'today'
    return f'{d:%b %-d} ({days_ago}d ago)'


def _render_habit_detail(key: str, label: str) -> str:
    last_str = _habit_last_done_str(key)
    done = _habit_done_this_week(key)
    if done:
        status = '[green]✓ Done this week[/green]'
    else:
        status = '[bold red]⚠ Not done this week[/bold red]'

    lines = [
        f'[bold red]● {label}[/bold red]'
        if not done
        else f'[green]● {label}[/green]',
        '',
        f'{status}   [dim]last: {last_str}[/dim]',
        '',
    ]

    if key == 'weekly_review':
        lines += [
            '[dim]── GTD Weekly Review checklist ──[/dim]',
            _review_checklist(),
        ]

    lines += [
        '',
        '[dim]Press W to plan your week and mark done.[/dim]'
        if not done
        else '[dim]Press W to run through it again.[/dim]',
    ]

    return '\n'.join(lines)


# ── Celebration ─────────────────────────────────────────────────────────────

_CELEBRATION_FRAMES = [
    '🎉  ✨  🏆  ✨  🎉',
    '✨  🎊  🥳  🎊  ✨',
    '🏆  🎉  ✨  🎉  🏆',
    '🎊  🥳  🎉  🥳  🎊',
]

_CELEBRATION_MESSAGES = [
    'CRUSHED IT',
    'DONE AND DONE',
    'NAILED IT',
    'GET IN',
    'SHIPPED',
    'BOOM',
    'KILLED IT',
    'OBLITERATED',
]

_STEP_MESSAGES = [
    'STEP CLEARED',
    'ONE DOWN',
    'MOMENTUM',
    'KEEP ROLLING',
    'CLEAN SWEEP',
    'LOCKED IN',
    'THAT IS PROGRESS',
    'SYSTEM TRUSTED',
]

_REVIEW_FINALE_FRAMES = [
    '🧠  💧  🏆  💧  🧠',
    '💧  🎊  🥳  🎊  💧',
    '🏆  🎉  🧠  🎉  🏆',
    '🎊  🥳  💧  🥳  🎊',
]

_REVIEW_FINALE_MESSAGES = [
    'WEEKLY REVIEW COMPLETE',
    'MIND LIKE WATER',
    'FULLY CURRENT',
    'EVERY LOOP CLOSED',
    'NOTHING FALLING THROUGH',
]


def _plain(text: str) -> str:
    """Strip console markup so a step label can render markup-free."""
    return re.sub(r'\[/?[^\[\]]*\]', '', text).strip()


class CelebrationScreen(ModalScreen[None]):
    DEFAULT_CSS = """
    CelebrationScreen { align: center middle; }
    CelebrationScreen .cel-box {
        border: double $success;
        padding: 1 4;
        width: 52;
        height: auto;
        background: $surface;
    }
    CelebrationScreen .cel-emoji {
        text-align: center;
        width: 1fr;
        margin-bottom: 1;
    }
    CelebrationScreen .cel-title {
        text-align: center;
        text-style: bold;
        color: $success;
        width: 1fr;
    }
    CelebrationScreen .cel-header {
        text-align: center;
        color: $text-muted;
        width: 1fr;
        margin-top: 1;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape,enter,space', 'dismiss_cel', show=False),
    ]

    def __init__(
        self,
        header: str,
        *,
        messages: list[str] | None = None,
        frames: list[str] | None = None,
        duration: float = 2.0,
        quoted: bool = True,
    ) -> None:
        super().__init__()
        self._header = f'"{header}"' if quoted else header
        self._frames = frames or _CELEBRATION_FRAMES
        self._duration = duration
        self._frame = 0
        self._msg = random.choice(messages or _CELEBRATION_MESSAGES)

    @override
    def compose(self) -> ComposeResult:
        with Vertical(classes='cel-box'):
            yield Static('', classes='cel-emoji', id='cel-emoji', markup=True)
            yield Static(self._msg, classes='cel-title', markup=False)
            yield Static(self._header, classes='cel-header', markup=False)

    def on_mount(self) -> None:
        self._tick()
        self.set_interval(0.35, self._tick)
        self.set_timer(self._duration, self.action_dismiss_cel)

    def _tick(self) -> None:
        frame = self._frames[self._frame % len(self._frames)]
        self.query_one('#cel-emoji', Static).update(frame)
        self._frame += 1

    def action_dismiss_cel(self) -> None:
        self.dismiss()


# ── List item widgets ────────────────────────────────────────────────────────


class EntryListItem(ListItem):
    def __init__(self, entry: ProjectEntry) -> None:
        super().__init__()
        self.page_id = entry.page_id
        self._text = self._format(entry)

    @staticmethod
    def _format(entry: ProjectEntry) -> str:
        icon = STATUS_ICONS.get(entry.status, '·')
        return f'{icon} {_literal(entry.header.strip())}'

    @override
    def compose(self) -> ComposeResult:
        yield Label(self._text, markup=True)

    def refresh_label(self, entry: ProjectEntry) -> None:
        """Re-render after the entry changed underneath us."""
        self._text = self._format(entry)
        self.query_one(Label).update(self._text)


class ListEntryListItem(ListItem):
    """List item showing success_condition (streaming service) inline."""

    def __init__(self, entry: ProjectEntry) -> None:
        super().__init__()
        self.page_id = entry.page_id
        svc = (
            f'  [dim]{_literal(entry.success_condition)}[/dim]'
            if entry.success_condition
            else ''
        )
        self._text = f'📋 {_literal(entry.header.strip())}{svc}'

    @override
    def compose(self) -> ComposeResult:
        yield Label(self._text, markup=True)


class WeeklyHabitItem(ListItem):
    """A weekly habit reminder — stays on the list once done, marked green."""

    def __init__(self, key: str, label: str) -> None:
        super().__init__()
        self.habit_key = key
        self.habit_label = label

    def _label_markup(self) -> str:
        # Not `_render` — that name is Textual's own Widget internal.
        if _habit_done_this_week(self.habit_key):
            note = f'last: {_habit_last_done_str(self.habit_key)}'
            return f'[green]●[/green] {self.habit_label}  [dim]{note}[/dim]'
        return (
            f'[bold red]●[/bold red] {self.habit_label}'
            f'  [dim]not done this week[/dim]'
        )

    @override
    def compose(self) -> ComposeResult:
        yield Label(self._label_markup(), markup=True)

    def refresh_label(self) -> None:
        self.query_one(Label).update(self._label_markup())


class SeparatorListItem(ListItem):
    def __init__(self, label: str) -> None:
        super().__init__(disabled=True)
        self._label = label

    @property
    def raw_label(self) -> str:
        return self._label

    @override
    def compose(self) -> ComposeResult:
        yield Label(f'[dim]── {self._label} ──[/dim]', markup=True)


class LoadRibbonItem(ListItem):
    """Today's calendar load, sitting above the next steps.

    Disabled, so it never takes the highlight and no action can fire on
    it — it is a readout, not a row. It only appears when a calendar is
    actually reachable; a machine without `gfunk` simply never sees it.
    """

    def __init__(self, text: str) -> None:
        super().__init__(disabled=True)
        self._text = text

    @property
    def raw_text(self) -> str:
        return self._text

    @override
    def compose(self) -> ComposeResult:
        yield Label(self._text, markup=True)

    def update_text(self, text: str) -> None:
        self._text = text
        self.query_one(Label).update(text)


class NextStepListItem(EntryListItem):
    """List item showing next step as primary, project name as secondary."""

    @staticmethod
    @override
    def _format(entry: ProjectEntry) -> str:
        step = _literal(entry.current_step)
        project = _literal(entry.header.strip())
        marked = _due_markup(entry.due_date)
        due = f'  {marked}' if marked else ''
        if step:
            return f'[cyan]→[/cyan] {step}\n  [dim]{project}{due}[/dim]'
        if is_agenda_entry(entry):
            # An agenda item's header IS its next step -- rendering the
            # "(no step)" placeholder above it demotes the only real content
            # to a dim second line. The `@Person` is already the group
            # heading, so drop it here.
            return f'[cyan]→[/cyan] {strip_agenda_person(project)}{due}'
        return f'[dim](no step)[/dim]\n  [dim]{project}{due}[/dim]'


def _context_grouped_items(
    entries: Iterable[ProjectEntry],
    item_cls: type[EntryListItem],
) -> list[ListItem]:
    items: list[ListItem] = []
    current_ctx: str | None = None
    for entry in entries:
        ctx = entry.context or ''
        if ctx != current_ctx:
            current_ctx = ctx
            items.append(SeparatorListItem(_literal(ctx) or '(no context)'))
        items.append(item_cls(entry))
    return items


class DetailPane(ScrollableContainer):
    """Scrollable detail pane — focusable for keyboard scrolling."""

    can_focus = True

    def on_key(self, event: Key) -> None:
        if event.key == 'j':
            event.stop()
            self.scroll_relative(y=3, animate=False)
        elif event.key == 'k':
            event.stop()
            self.scroll_relative(y=-3, animate=False)
        elif event.key == 'G':
            event.stop()
            self.scroll_end(animate=False)
        elif event.key == 'g':
            event.stop()
            self.scroll_home(animate=False)


async def _prompt_and_get_props(
    app: App[Any],
    entry: ProjectEntry,
    choice: str,
) -> dict[str, Any] | None:
    """Prompt for a field value; return kwargs for build_property_update."""
    from gtd.notion.client import get_select_options
    from gtd.notion.entries import _parse_date_input

    loop = asyncio.get_running_loop()
    props: dict[str, Any] | None = None

    if choice == 'Name':
        value = await app.push_screen_wait(
            InputModal('Update Name', initial=entry.header.strip())
        )
        props = {'name': value} if bool(value) else None
    elif choice == 'Status':
        value = await app.push_screen_wait(SelectModal('Status', STATUSES))
        props = {'status': value} if bool(value) else None
    elif choice == 'Context':
        contexts = await loop.run_in_executor(
            None, get_select_options, 'Context'
        )
        value = await app.push_screen_wait(
            SelectModal(
                'Context',
                sorted(contexts),
                allow_new=True,
                hidden_prefix=AGENDA_CONTEXT_PREFIX,
            )
        )
        props = {'context': value} if bool(value) else None
    elif choice == 'Steps':
        value = await _open_steps_editor(app, initial_text=entry.next_step)
        props = {'next_step': value}
    elif choice == 'Success condition':
        value = await app.push_screen_wait(
            InputModal(
                'Success Condition',
                initial=entry.success_condition,
            )
        )
        props = {'success_condition': value} if value is not None else None
    elif choice in ('Follow-up date', 'Due date'):
        value = await app.push_screen_wait(
            InputModal(choice, 'e.g. Monday, Jul 15, blank to clear')
        )
        if value is not None:
            date = _parse_date_input(value) if value else ''
            key = (
                'follow_up_date' if choice == 'Follow-up date' else 'due_date'
            )
            props = {key: date}

    return props


async def _shared_update_entry(
    app: App[Any],
    entry: ProjectEntry,
    refresh_cb: Callable[[], object],
) -> dict[str, Any] | None:
    """Update entry fields — shared across tab widgets.

    Returns the props that were written (see `_prompt_and_get_props`), so
    callers holding a local `ProjectEntry` can apply the same change without
    re-fetching. None when the user backed out.
    """
    from gtd.notion.client import build_property_update, update_page

    fields = [
        'Name',
        'Status',
        'Context',
        'Steps',
        'Success condition',
        'Follow-up date',
        'Due date',
    ]
    choice = await app.push_screen_wait(
        SelectModal('Update which field?', fields)
    )
    if not bool(choice):
        return None

    props = await _prompt_and_get_props(app, entry, choice)
    if props is None:
        return None

    loop = asyncio.get_running_loop()
    await loop.run_in_executor(
        None, update_page, entry.page_id, build_property_update(**props)
    )
    refresh_cb()
    app.notify(f'✓ "{entry.header.strip()}" updated')
    return props


# `_prompt_and_get_props` keys → ProjectEntry attributes.
_PROP_TO_FIELD = {
    'name': 'header',
    'status': 'status',
    'context': 'context',
    'next_step': 'next_step',
    'success_condition': 'success_condition',
    'follow_up_date': 'follow_up_date',
    'due_date': 'due_date',
}


def _apply_props(entry: ProjectEntry, props: dict[str, Any]) -> None:
    """Mirror a Notion write onto the local entry."""
    for key, value in props.items():
        field = _PROP_TO_FIELD.get(key)
        if bool(field):
            setattr(entry, field, value)


_WidgetT = TypeVar('_WidgetT', bound=Widget)


class _BrowseScreen(Protocol):
    """What `_browse_update_entry` needs of a review browse screen.

    The browse screens share no base beyond ModalScreen, so this names
    the two members the helper reaches for rather than widening them.
    """

    @property
    def app(self) -> App[Any]: ...

    def _current_entry(self) -> ProjectEntry | None: ...

    def query_one(
        self,
        selector: str,
        expect_type: type[_WidgetT],
    ) -> _WidgetT: ...


async def _browse_update_entry(
    screen: _BrowseScreen,
    list_id: str,
) -> None:
    """Update the highlighted entry from a Weekly Review browse screen.

    Writes straight to Notion (the review screens' other actions queue their
    changes for dismissal, but an update has no deferred counterpart), then
    keeps the row and the local entry in step with what was written so the
    item can be updated again without leaving the review.
    """
    entry = screen._current_entry()  # noqa: SLF001
    if not entry:
        return
    props = await _shared_update_entry(screen.app, entry, lambda: None)
    if not bool(props):
        return
    _apply_props(entry, props)
    lv = screen.query_one(list_id, VimListView)
    child = lv.highlighted_child
    if isinstance(child, EntryListItem):
        child.refresh_label(entry)


async def _open_steps_editor(app: App[Any], initial_text: str = '') -> str:
    """Suspend the TUI and open $EDITOR to edit the steps queue.

    Returns the cleaned text (empty string if cleared). No cancel detection
    — quitting the editor without saving preserves the original content.
    """
    instructions = (
        '# Enter steps, one per line. Numbering is optional.\n'
        '# Example:\n'
        '#   1. Call the vendor about contract\n'
        '#   2. Send signed agreement\n'
        '#   3. Follow up in two weeks\n'
        '# Lines starting with # are ignored.\n\n'
    )
    with app.suspend():
        content = edit_text(instructions + initial_text, '+')
    lines = [ln for ln in content.split('\n') if not ln.startswith('#')]
    from gtd.notion.models import format_steps, parse_steps

    steps = parse_steps('\n'.join(lines))
    return format_steps(steps)


class EditNotesModal(ModalScreen[str | None]):
    """In-TUI notes editor — no terminal takeover."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('ctrl+s', 'save', 'Save'),
        Binding('escape', 'cancel', 'Cancel'),
    ]

    DEFAULT_CSS = """
    EditNotesModal { align: center middle; }
    EditNotesModal .enm-box {
        width: 90%;
        height: 90%;
        border: solid $accent;
        background: $surface;
    }
    EditNotesModal .enm-title {
        background: $panel;
        padding: 0 1;
        height: 1;
        text-style: bold;
    }
    EditNotesModal TextArea { height: 1fr; }
    EditNotesModal .enm-footer {
        background: $panel;
        padding: 0 1;
        height: 1;
    }
    """

    def __init__(self, title: str, initial: str = '') -> None:
        super().__init__()
        self._title = title
        self._initial = initial

    @override
    def compose(self) -> ComposeResult:
        with Vertical(classes='enm-box'):
            yield Static(self._title, classes='enm-title')
            yield TextArea(
                self._initial,
                language='markdown',
                id='enm-editor',
            )
            yield Static(
                '[dim]ctrl+s  save · esc  cancel[/dim]',
                classes='enm-footer',
                markup=True,
            )

    def on_mount(self) -> None:
        self.query_one('#enm-editor', TextArea).focus()

    def action_save(self) -> None:
        self.dismiss(self.query_one('#enm-editor', TextArea).text)

    def action_cancel(self) -> None:
        self.dismiss(None)


def _use_inline_editor() -> bool:
    from gtd.notion.config import get_config_value

    return get_config_value('notes_editor') == 'inline'


async def _get_edited_body(app: App[Any], title: str, body: str) -> str | None:
    """Return edited body via inline modal or external $EDITOR per config."""
    if _use_inline_editor():
        return await app.push_screen_wait(EditNotesModal(title, initial=body))
    with app.suspend():
        return edit_text(body)


async def _shared_edit_notes(
    app: App[Any],
    entry: ProjectEntry,
    notes_cache: dict[str, str],
    refresh_cb: Callable[[], None],
) -> None:
    """Edit notes via inline modal or external $EDITOR per config."""
    from gtd.notion.client import get_page_body, replace_page_body

    loop = asyncio.get_running_loop()
    body = await loop.run_in_executor(None, get_page_body, entry.page_id)

    new_body = await _get_edited_body(app, entry.header.strip(), body)
    if new_body is None or new_body == body:
        return
    try:
        saved = await loop.run_in_executor(
            None,
            partial(replace_page_body, entry.page_id, new_body, was=body),
        )
    except Exception as e:
        # The editor's file is gone, so this is the last copy of the text.
        if not clipboard.copy_text(new_body):
            app.copy_to_clipboard(new_body)
        app.notify(
            f'⚠ Notes not saved: {e} (Your text is on the clipboard.)',
            severity='error',
            timeout=15,
        )
        notes_cache.pop(entry.page_id, None)
        return
    notes_cache[entry.page_id] = saved
    app.notify('Notes saved')
    refresh_cb()


async def _shared_reschedule_only(
    app: App[Any],
    entry: ProjectEntry,
) -> str | None:
    """Set a recurring entry's next follow-up date, and nothing else.

    Rescheduling is one decision, so this asks one question. When the
    header carries a cadence ('Daily:', 'Weekly:', ...) the date is
    inferred and only confirmed; declining the inferred date falls
    through to the manual prompt rather than cancelling.

    Returns the new follow-up date string, or None if cancelled.
    """
    from gtd.notion.log import _infer_reschedule_days

    next_date = None
    inferred = _infer_reschedule_days(entry.header)
    if bool(inferred):
        candidate = (datetime.now() + timedelta(days=inferred)).strftime(
            '%Y-%m-%d'
        )
        question = f'Reschedule "{entry.header.strip()}" to {candidate}?'
        if await app.push_screen_wait(ConfirmModal(question)):
            next_date = candidate

    if next_date is None:
        date_str = await app.push_screen_wait(
            InputModal('Reschedule to', 'e.g. tomorrow, Monday, Jul 15')
        )
        if not bool(date_str):
            return None
        from gtd.notion.entries import _parse_date_input

        next_date = _parse_date_input(date_str)
        if not bool(next_date):
            app.notify('Could not parse date', severity='warning')
            return None

    from gtd.notion.client import reschedule_page

    loop = asyncio.get_running_loop()
    await loop.run_in_executor(None, reschedule_page, entry.page_id, next_date)
    return next_date


def _load_error_text(error: Exception) -> str:
    return f'{backend.rules().title} error: {error}'


# ── Base entry content ───────────────────────────────────────────────────────


class BaseEntryContent(Vertical):
    """Shared two-pane infrastructure for all entry tab widgets."""

    TITLE: ClassVar[str] = ''
    EMPTY_MSG: ClassVar[str] = 'Nothing here.'

    # What this tab shows, as an argument to `views.entries_for_status`.
    VIEW_STATUS: ClassVar[str | list[str]] = ''
    VIEW_FOLLOW_UP: ClassVar[str | None] = None

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('X', 'complete_step', 'Complete Step', show=True),
        Binding('Y', 'copy_context', 'Copy', show=True),
    ]

    DEFAULT_CSS = """
    BaseEntryContent { layout: horizontal; height: 1fr; }
    BaseEntryContent #entry-list-pane {
        width: 40%;
        border-right: solid $panel;
    }
    BaseEntryContent #entry-list-header {
        background: $panel;
        padding: 0 1;
        height: 1;
        text-style: bold;
    }
    BaseEntryContent #entry-list { height: 1fr; }
    BaseEntryContent #entry-detail-pane {
        width: 1fr;
        padding: 1 2;
        border: solid transparent;
    }
    BaseEntryContent #entry-detail-pane:focus { border: solid $accent; }
    BaseEntryContent LoadingIndicator { height: 3; }
    """

    # Edits to the stored list of areas or categories, which tarn lacks.
    _OPTION_ACTIONS: ClassVar[set[str]] = {
        'add_area',
        'remove_area',
        'rename_area',
        'add_category',
        'remove_category',
        'rename_category',
    }

    def __init__(self) -> None:
        super().__init__()
        self._entries: list[ProjectEntry] = []
        self._notes: dict[str, str] = {}

    @override
    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        if action in self._OPTION_ACTIONS:
            return backend.rules().options_editable
        return super().check_action(action, parameters)

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id='entry-list-pane'):
            yield Static(self.TITLE, id='entry-list-header')
            yield LoadingIndicator(id='entry-loading')
            yield VimListView(id='entry-list')
        with DetailPane(id='entry-detail-pane'):
            yield Static('', id='entry-detail', markup=True)

    def on_mount(self) -> None:
        self._load_entries()

    def _fetch(self) -> list[ProjectEntry]:
        """The entries this tab shows.

        Declare `VIEW_STATUS`/`VIEW_FOLLOW_UP` rather than overriding this;
        override only when the view isn't a status query at all (Inbox,
        Next Steps). Either way the definition itself lives in
        `gtd.notion.views` -- never build a Notion filter here, or the tab
        and the webapp start disagreeing about what the view contains.
        """
        from gtd.notion.views import entries_for_status

        return entries_for_status(
            self.VIEW_STATUS,
            follow_up=self.VIEW_FOLLOW_UP,
        )

    @work(thread=True)
    def _load_entries(self) -> None:
        try:
            entries = self._fetch()
            self.app.call_from_thread(self._set_entries, entries)
        except Exception as e:
            msg = _load_error_text(e)
            self.app.call_from_thread(
                lambda: self.app.notify(msg, severity='error')
            )
            self.app.call_from_thread(self._set_entries, [])

    async def _set_entries(self, entries: list[ProjectEntry]) -> None:
        self._entries = entries
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = False
        lv = self.query_one('#entry-list', VimListView)
        await repopulate(lv, (EntryListItem(entry) for entry in entries))
        header = self.query_one('#entry-list-header', Static)
        detail = self.query_one('#entry-detail', Static)
        if not entries:
            header.update(f'{self.TITLE} — empty')
            detail.update(f'[dim]{self.EMPTY_MSG}[/dim]')
        else:
            header.update(f'{self.TITLE}  [dim]({len(entries)})[/dim]')
            self._update_detail()

    @on(ListView.Highlighted, '#entry-list')
    def on_list_highlighted(self) -> None:
        self._update_detail()

    def _current_entry(self) -> ProjectEntry | None:
        idx = self.query_one('#entry-list', VimListView).index
        if idx is None or idx >= len(self._entries):
            return None
        return self._entries[idx]

    def _update_detail(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        notes = self._notes.get(entry.page_id)
        self.query_one('#entry-detail', Static).update(
            _render_entry_detail(entry, notes)
        )
        if entry.page_id not in self._notes:
            self._load_notes(entry.page_id)

    # Its own group: `exclusive` cancels the rest of the group, and in the
    # default one that is whichever action is still running on this tab.
    @work(thread=True, exclusive=True, group='notes')
    def _load_notes(self, page_id: str) -> None:
        from gtd.notion.client import get_page_body

        try:
            body = get_page_body(page_id)
        except Exception:
            body = ''
        self._notes[page_id] = body
        self.app.call_from_thread(self._maybe_refresh_detail, page_id)

    def _maybe_refresh_detail(self, page_id: str) -> None:
        entry = self._current_entry()
        if entry and entry.page_id == page_id:
            self._update_detail()

    def select_entry(self, page_id: str) -> bool:
        """Highlight and focus the entry. Returns True if found."""
        lv = self.query_one('#entry-list', VimListView)
        for idx, child in enumerate(lv.children):
            if isinstance(child, EntryListItem) and child.page_id == page_id:
                lv.index = idx
                lv.focus()
                return True
        return False

    def _remove_entry(self, page_id: str) -> None:
        self._entries = [e for e in self._entries if e.page_id != page_id]
        lv = self.query_one('#entry-list', VimListView)
        for child in lv.query(EntryListItem):
            if child.page_id == page_id:
                remove_list_item(lv, child)
                break
        header = self.query_one('#entry-list-header', Static)
        detail = self.query_one('#entry-detail', Static)
        if not self._entries:
            header.update(f'{self.TITLE} — empty')
            detail.update(f'[dim]{self.EMPTY_MSG}[/dim]')
        else:
            header.update(f'{self.TITLE}  [dim]({len(self._entries)})[/dim]')
        self._update_detail()

    def _remove_entry_and_refocus(self, page_id: str) -> None:
        """Remove entry and refocus list. Use from actions, not triage."""
        self._remove_entry(page_id)
        self.query_one('#entry-list', VimListView).focus()

    def action_copy_context(self) -> None:
        from gtd.notion.models import entry_context_text

        entry = self._current_entry()
        if not entry:
            return
        notes = self._notes.get(entry.page_id, '')
        text = entry_context_text(entry, notes)
        if not clipboard.copy_text(text):
            self.app.copy_to_clipboard(text)
        self.app.notify(f'✓ Copied "{entry.header.strip()}"')

    def action_refresh(self) -> None:
        self._entries = []
        self._notes = {}
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = True
        self.query_one('#entry-list', VimListView).clear()
        self.query_one('#entry-detail', Static).update('')
        self._load_entries()

    @work()
    async def action_update_entry(self) -> None:
        entry = self._current_entry()
        if entry:
            await _shared_update_entry(self.app, entry, self._load_entries)

    @work()
    async def action_edit_notes(self) -> None:
        entry = self._current_entry()
        if entry:
            await _shared_edit_notes(
                self.app, entry, self._notes, self._update_detail
            )

    @work()
    async def action_mark_done(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        from gtd.notion.log import _is_recurring

        if _is_recurring(entry):
            choice = await self.app.push_screen_wait(
                SelectModal(
                    f'⚠ "{entry.header.strip()}" is recurring',
                    ['Reschedule', 'Permanently complete'],
                )
            )
            if choice == 'Reschedule':
                next_date = await _shared_reschedule_only(self.app, entry)
                if bool(next_date):
                    self._remove_entry_and_refocus(entry.page_id)
                    self.app.notify(
                        f'✓ "{entry.header.strip()}" → {next_date}'
                    )
                return
            if choice != 'Permanently complete':
                return
            confirmed = await self.app.push_screen_wait(
                ConfirmModal(
                    f'⚠ Permanently complete "{entry.header.strip()}"?'
                )
            )
        else:
            confirmed = await self.app.push_screen_wait(
                ConfirmModal(f'Mark done: "{entry.header.strip()}"?')
            )
        if not confirmed:
            return
        self._done_worker(entry.page_id)
        self._remove_entry_and_refocus(entry.page_id)
        await self.app.push_screen_wait(
            CelebrationScreen(entry.header.strip())
        )

    @work(thread=True)
    def _done_worker(self, page_id: str) -> None:
        from gtd.notion.client import NotionAPIError, complete_page

        with contextlib.suppress(NotionAPIError):
            complete_page(page_id)

    @work(thread=True)
    def _update_worker(self, page_id: str, props: dict[str, Any]) -> None:
        from gtd.notion.client import (
            NotionAPIError,
            build_property_update,
            update_page,
        )

        with contextlib.suppress(NotionAPIError):
            update_page(page_id, build_property_update(**props))

    @work()
    async def action_drop_entry(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        confirmed = await self.app.push_screen_wait(
            ConfirmModal(f'Drop: "{entry.header.strip()}"?')
        )
        if not confirmed:
            return
        self._drop_worker(entry.page_id)
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ Dropped "{entry.header.strip()}"')

    @work(thread=True)
    def _drop_worker(self, page_id: str) -> None:
        from gtd.notion.client import NotionAPIError, archive_page

        with contextlib.suppress(NotionAPIError):
            archive_page(page_id)

    @work()
    async def action_complete_step(self) -> None:
        from gtd.notion.models import advance_steps

        entry = self._current_entry()
        if not entry or not entry.next_step:
            return
        steps = entry.steps
        if len(steps) <= 1:
            confirmed = await self.app.push_screen_wait(
                ConfirmModal(f'Complete final step: "{entry.current_step}"?')
            )
            if not confirmed:
                return
        new_text = advance_steps(entry.next_step)
        self._advance_step_worker(entry.page_id, entry.next_step)
        entry.next_step = new_text
        self._update_detail()
        remaining = len(entry.steps)
        if remaining:
            self.app.notify(f'✓ Step done — {remaining} remaining')
        else:
            self.app.notify('✓ All steps complete!')

    @work(thread=True)
    def _advance_step_worker(self, page_id: str, next_step: str) -> None:
        from gtd.notion.client import advance_step

        advance_step(page_id, next_step)

    async def action_activate(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        self._activate_worker(entry.page_id)
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ "{entry.header.strip()}" → Current Project')

    @work(thread=True)
    def _activate_worker(self, page_id: str) -> None:
        from gtd.notion.client import build_property_update, update_page

        update_page(page_id, build_property_update(status='Current Project'))

    async def action_move_someday(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        self._someday_worker(entry.page_id)
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ "{entry.header.strip()}" → Someday/Maybe')

    @work(thread=True)
    def _someday_worker(self, page_id: str) -> None:
        from gtd.notion.client import build_property_update, update_page

        update_page(page_id, build_property_update(status='Someday/Maybe'))

    @work()
    async def action_capture(self) -> None:
        header = await self.app.push_screen_wait(
            InputModal('Capture to Inbox', 'What needs capturing?')
        )
        if not bool(header):
            return
        self._capture_worker(header)
        self.app.notify(f'✓ Captured: "{header}" → Triage')

    @work(thread=True)
    def _capture_worker(self, header: str) -> None:
        from gtd.notion.capture import _create_page

        _create_page(header)

    @work()
    async def action_triage_entry(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        triaged = await self._triage_one(entry)
        if bool(triaged):
            self._remove_entry(entry.page_id)

    @work()
    async def action_triage_all(self) -> None:
        await self.triage_entries(self._entries)

    async def triage_entries(self, entries: list[ProjectEntry]) -> bool:
        """Returns True if completed, False if cancelled."""
        processed = 0
        for entry in list(entries):
            triaged = await self._triage_one(entry)
            if triaged is None:
                return False
            if triaged:
                processed += 1
                self._remove_entry(entry.page_id)
        if processed:
            s = 's' if processed != 1 else ''
            self.app.notify(f'✓ Triaged {processed} item{s}')
        return True

    async def _triage_one(self, entry: ProjectEntry) -> bool | None:  # noqa: PLR0911, PLR0912, C901, PLR0915
        """Triage a single entry — only prompts for missing fields.

        Returns True if saved, False if skipped/deleted, None if cancelled.
        """
        from dateutil import parser as dateparser
        from gtd.notion.client import (
            archive_page,
            get_select_options,
            triage_entry,
        )
        from gtd.notion.triage import TRIAGE_STATUSES

        title = entry.header.strip()
        kwargs: dict[str, Any] = {}

        status: str | None
        needs_status = not entry.status or entry.status == 'Triage'
        agenda_person = agenda_person_from_header(entry.header)

        if entry.status == 'List' and entry.list_category:
            return True
        if needs_status and bool(agenda_person):
            # Agenda items are always Current Project -- don't ask. `D` on the
            # Inbox tab drops one you don't want.
            status = AGENDA_STATUS
            kwargs['status'] = status
        elif needs_status:
            status = await self.app.push_screen_wait(
                SelectModal(f'Triage: {title}', TRIAGE_STATUSES)
            )
            if status is None:
                return None
            if status == 'Delete':
                confirmed = await self.app.push_screen_wait(
                    ConfirmModal(f'Delete "{title}"?')
                )
                if confirmed:
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, archive_page, entry.page_id
                        )
                    except Exception as e:
                        self.app.notify(
                            f'⚠ Delete failed: {e}',
                            severity='error',
                        )
                        return False
                    self.app.notify(f'✓ Deleted "{title}"')
                    return True
                return False
            kwargs['status'] = status
        else:
            status = entry.status
            action = await self.app.push_screen_wait(
                SelectModal(
                    f'{title}',
                    ['Continue — fill in missing fields', 'Drop this item'],
                )
            )
            if action is None:
                return None
            if action and action.startswith('Drop'):
                confirmed = await self.app.push_screen_wait(
                    ConfirmModal(f'Delete "{title}"?')
                )
                if confirmed:
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, archive_page, entry.page_id
                        )
                    except Exception as e:
                        self.app.notify(
                            f'⚠ Delete failed: {e}',
                            severity='error',
                        )
                        return False
                    self.app.notify(f'✓ Deleted "{title}"')
                    return True
                return False

        subtitle = title

        if status == 'Someday/Maybe':
            # Someday items are parked, not actionable. Context answers "what
            # tool do I need to act on this", which is meaningless here -- the
            # Someday tab groups by Area, so that's what we ask for, and
            # nothing else (no next step, no dates) applies to a parked idea.
            from gtd.notion.client import get_areas

            loop = asyncio.get_running_loop()
            if not entry.area:
                areas = await loop.run_in_executor(None, get_areas)
                area = await self.app.push_screen_wait(
                    SelectModal(
                        f'Area: {title}',
                        sorted(areas),
                        allow_new=True,
                    )
                )
                if area is None:
                    return None
                if area:
                    kwargs['area'] = area
            if kwargs:
                try:
                    await loop.run_in_executor(
                        None, partial(triage_entry, entry, **kwargs)
                    )
                except Exception as e:
                    self.app.notify(f'⚠ Save failed: {e}', severity='error')
                    return False
            area_name = kwargs.get('area', entry.area)
            suffix = f' [{area_name}]' if area_name else ''
            self.app.notify(f'✓ "{title}" → Someday/Maybe{suffix}')
            return True

        if status == 'List':
            if not entry.list_category:
                from gtd.notion.client import get_list_categories

                list_categories = (
                    await asyncio.get_running_loop().run_in_executor(
                        None, get_list_categories
                    )
                )
                list_category = await self.app.push_screen_wait(
                    SelectModal(
                        f'Which list? {title}',
                        sorted(list_categories),
                        allow_new=True,
                    )
                )
                if list_category is None:
                    return None
                kwargs['list_category'] = list_category
        elif not entry.context and bool(agenda_person):
            # "@Sam: raise the budget" already names its context -- don't ask
            # for one. ensure_context is idempotent, so a known person
            # is a no-op.
            from gtd.notion.client import ensure_context

            await asyncio.get_running_loop().run_in_executor(
                None, ensure_context, agenda_person
            )
            kwargs['context'] = agenda_person
        elif not entry.context:
            from gtd.notion.client import (
                add_context,
                remove_context,
            )

            loop = asyncio.get_running_loop()
            stored = backend.rules().options_editable
            edit_rows = [
                '──────────',
                '[+ Add new context]',
                '[- Remove context]',
            ]
            context = None
            while True:
                contexts = await loop.run_in_executor(
                    None, get_select_options, 'Context'
                )
                context = await self.app.push_screen_wait(
                    SelectModal(
                        f'Context: {title}',
                        [
                            *sorted(contexts),
                            *(edit_rows if stored else []),
                        ],
                        allow_new=not stored,
                        hidden_prefix=AGENDA_CONTEXT_PREFIX,
                    )
                )
                if context is None:
                    return None
                if context == '[+ Add new context]':
                    new_name = await self.app.push_screen_wait(
                        InputModal('New context name')
                    )
                    if bool(new_name):
                        await loop.run_in_executor(None, add_context, new_name)
                        self.app.notify(f'✓ Added context: {new_name}')
                    continue
                if context == '[- Remove context]':
                    contexts_to_remove = await loop.run_in_executor(
                        None, get_select_options, 'Context'
                    )
                    remove_name = await self.app.push_screen_wait(
                        SelectModal(
                            'Remove context',
                            sorted(contexts_to_remove),
                            allow_new=False,
                        )
                    )
                    if bool(remove_name):
                        await loop.run_in_executor(
                            None, remove_context, remove_name
                        )
                        msg = f'✓ Removed context: {remove_name}'
                        self.app.notify(msg)
                    continue
                if context != '──────────':
                    break
            kwargs['context'] = context

        if status == 'List':
            await asyncio.get_running_loop().run_in_executor(
                None, partial(triage_entry, entry, **kwargs)
            )
            cat = kwargs.get('list_category', entry.list_category)
            self.app.notify(f'✓ "{title}" → List [{cat}]')
            return True

        # Agenda items (@Person) are complete with a context and a date --
        # the header is the whole action, so skip both prompts.
        is_agenda = agenda_person is not None or is_agenda_context(
            kwargs.get('context', entry.context)
        )
        if not is_agenda:
            if not entry.next_step:
                if status == 'Waiting For':
                    next_step = await self.app.push_screen_wait(
                        InputModal(
                            'Who/what are you waiting on?',
                            title,
                            subtitle=subtitle,
                        )
                    )
                    if next_step is None:
                        return None
                    if next_step:
                        kwargs['next_step'] = next_step
                else:
                    val = await _open_steps_editor(self.app)
                    if val:
                        kwargs['next_step'] = val

            if not entry.success_condition:
                success_condition = await self.app.push_screen_wait(
                    InputModal(
                        'Success condition',
                        'What does done look like?',
                        subtitle=subtitle,
                    )
                )
                if success_condition is None:
                    return None
                if success_condition:
                    kwargs['success_condition'] = success_condition

        if not bool(entry.due_date) and status != 'Recurring':
            due_str = await self.app.push_screen_wait(
                InputModal(
                    'Due date (blank to skip)',
                    'e.g. Jul 15, 2026-08-01',
                    subtitle=subtitle,
                )
            )
            if bool(due_str):
                try:
                    parsed = dateparser.parse(due_str, fuzzy=True)
                    kwargs['due_date'] = parsed.strftime('%Y-%m-%d')
                except Exception:
                    self.app.notify(
                        f'Could not parse "{due_str}", skipping due date.',
                        severity='warning',
                    )

        if not bool(entry.follow_up_date):
            waiting = status == WAITING_FOR_STATUS
            follow_up_prompt = (
                'Follow-up date (required)'
                if waiting
                else 'Follow-up date (blank to skip)'
            )
            follow_str = await self.app.push_screen_wait(
                InputModal(
                    follow_up_prompt,
                    'e.g. Friday, in 3 days',
                    initial=(
                        default_waiting_for_follow_up() if waiting else ''
                    ),
                    subtitle=subtitle,
                )
            )
            if bool(follow_str):
                try:
                    parsed = dateparser.parse(follow_str, fuzzy=True)
                    kwargs['follow_up_date'] = parsed.strftime('%Y-%m-%d')
                except Exception:
                    self.app.notify(
                        f'Could not parse "{follow_str}", skipping follow-up.',
                        severity='warning',
                    )

        if not kwargs:
            return True

        try:
            await asyncio.get_running_loop().run_in_executor(
                None, partial(triage_entry, entry, **kwargs)
            )
        except Exception as e:
            self.app.notify(f'⚠ Save failed: {e}', severity='error')
            return False
        final_status = kwargs.get('status', entry.status)
        final_context = kwargs.get('context', entry.context)
        self.app.notify(f'✓ "{title}" → {final_status} [{final_context}]')
        return True


# ── Weekly Review Screen ─────────────────────────────────────────────────────


class ProjectsBrowseScreen(
    ModalScreen[tuple[list[ProjectEntry], dict[str, str], list[ProjectEntry]]],
):
    """Browse Current Projects — peruse, optionally act."""

    DEFAULT_CSS = """
    ProjectsBrowseScreen { align: center middle; }
    ProjectsBrowseScreen .modal-box {
        border: solid $accent;
        padding: 1 2;
        width: 72;
        height: auto;
        max-height: 36;
    }
    ProjectsBrowseScreen .sb-title {
        text-style: bold;
        margin-bottom: 1;
        width: 1fr;
    }
    ProjectsBrowseScreen VimListView { height: auto; max-height: 24; }
    ProjectsBrowseScreen .sb-footer { margin-top: 1; color: $text-muted; }
    ProjectsBrowseScreen .sb-footer-exit { margin-top: 0; }
    """

    # Item keys are capitals, mirroring the main app: lowercase keys are
    # navigation/global (h/j/k/l/q), so an accidental one never fires an
    # action here.
    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'finish_step', 'Finish step', show=True),
        Binding('q', 'finish_step', show=False),
        Binding('U', 'update_entry', 'Update project', show=True),
        Binding('S', 'someday', 'Someday', show=True),
        Binding('E', 'edit_steps', 'Edit Steps', show=True),
        Binding('D', 'drop', 'Drop project', show=True),
        Binding('j', 'cursor_down', show=False),
        Binding('k', 'cursor_up', show=False),
    ]

    def __init__(
        self, entries: list[ProjectEntry], title: str = 'Current Projects'
    ) -> None:
        super().__init__()
        self._title = title
        self._entries = list(entries)
        self._to_someday: list[ProjectEntry] = []
        self._to_drop: list[ProjectEntry] = []
        self._step_updates: dict[str, str] = {}

    @override
    def compose(self) -> ComposeResult:
        n = len(self._entries)
        s = 's' if n != 1 else ''
        with Vertical(classes='modal-box'):
            yield Static(
                f'{self._title}  [dim]({n} item{s})[/dim]',
                classes='sb-title',
                markup=True,
            )
            yield VimListView(id='sb-list')
            # Item actions and the step exit are labelled by what they act
            # on — both used to just say "done".
            yield Static(
                '[dim]this item —[/dim] U: update project  ·  '
                'S: → someday  ·  E: edit steps  ·  D: drop',
                classes='sb-footer',
                markup=True,
            )
            yield Static(
                '[dim]this step —[/dim] esc: done reviewing projects'
                '  [dim]· j/k: browse[/dim]',
                classes='sb-footer sb-footer-exit',
                markup=True,
            )

    async def on_mount(self) -> None:
        lv = self.query_one('#sb-list', VimListView)
        # repopulate, not append: ListView only picks an initial index at its
        # own mount, so appending afterwards leaves nothing highlighted and
        # every item action a silent no-op until j/k is pressed.
        await repopulate(lv, [EntryListItem(e) for e in self._entries])
        lv.focus()

    def _current_entry(self) -> ProjectEntry | None:
        lv = self.query_one('#sb-list', VimListView)
        idx = lv.index
        if idx is None or idx >= len(self._entries):
            return None
        return self._entries[idx]

    def _remove_current(self) -> None:
        lv = self.query_one('#sb-list', VimListView)
        idx = lv.index
        if idx is None:
            return
        self._entries.pop(idx)
        child = lv.highlighted_child
        if child:
            remove_list_item(lv, child)
        n = len(self._entries)
        s = 's' if n != 1 else ''
        self.query_one('.sb-title', Static).update(
            f'{self._title}  [dim]({n} item{s})[/dim]'
        )
        if not self._entries:
            self.dismiss(self._result())

    def _result(
        self,
    ) -> tuple[list[ProjectEntry], dict[str, str], list[ProjectEntry]]:
        return (self._to_someday, self._step_updates, self._to_drop)

    @work()
    async def action_update_entry(self) -> None:
        await _browse_update_entry(self, '#sb-list')

    @work()
    async def action_someday(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        confirmed = await self.app.push_screen_wait(
            ConfirmModal(f'Move to Someday: "{entry.header.strip()}"?')
        )
        if confirmed:
            self._to_someday.append(entry)
            self._remove_current()

    @work()
    async def action_drop(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        confirmed = await self.app.push_screen_wait(
            ConfirmModal(f'Drop "{entry.header.strip()}"?')
        )
        if confirmed:
            self._to_drop.append(entry)
            self._remove_current()

    @work()
    async def action_edit_steps(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        val = await _open_steps_editor(
            self.app, initial_text=entry.next_step or ''
        )
        self._step_updates[entry.page_id] = val
        self.app.notify(f'Steps updated: {entry.header.strip()[:40]}')

    def action_finish_step(self) -> None:
        self.dismiss(self._result())

    def action_cursor_down(self) -> None:
        self.query_one('#sb-list', VimListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one('#sb-list', VimListView).action_cursor_up()


async def _review_projects(app: App[Any], step: str = 'projects') -> int:
    """Browse Current Projects, or the incubating ones. Returns count."""
    from gtd.notion.client import (
        archive_page,
        build_property_update,
        update_page,
    )
    from gtd.notion.views import entries_for_status

    title, follow_up = 'Current Projects', None
    if backend.rules().review_splits_projects:
        follow_up = 'due'
    if step == 'incubation':
        title, follow_up = 'Incubation', 'future'
    loop = asyncio.get_running_loop()
    entries = await loop.run_in_executor(
        None,
        partial(entries_for_status, 'Current Project', follow_up=follow_up),
    )
    if not entries:
        app.notify(f'No {title.lower()}.')
        return 0

    result = await app.push_screen_wait(ProjectsBrowseScreen(entries, title))
    to_someday, step_updates, to_drop = result
    for entry in to_someday:
        await loop.run_in_executor(
            None,
            update_page,
            entry.page_id,
            build_property_update(status='Someday/Maybe'),
        )
    for entry in to_drop:
        await loop.run_in_executor(None, archive_page, entry.page_id)
    for page_id, steps in step_updates.items():
        await loop.run_in_executor(
            None,
            update_page,
            page_id,
            build_property_update(next_step=steps),
        )
    return len(entries)


class WaitingForBrowseScreen(ModalScreen[dict[str, str]]):
    """Browse Waiting For items — peruse, optionally act."""

    DEFAULT_CSS = """
    WaitingForBrowseScreen { align: center middle; }
    WaitingForBrowseScreen .modal-box {
        border: solid $accent;
        padding: 1 2;
        width: 72;
        height: auto;
        max-height: 36;
    }
    WaitingForBrowseScreen .sb-title {
        text-style: bold;
        margin-bottom: 1;
        width: 1fr;
    }
    WaitingForBrowseScreen VimListView { height: auto; max-height: 24; }
    WaitingForBrowseScreen .sb-footer { margin-top: 1; color: $text-muted; }
    WaitingForBrowseScreen .sb-footer-exit { margin-top: 0; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'finish_step', 'Finish step', show=True),
        Binding('q', 'finish_step', show=False),
        Binding('U', 'update_entry', 'Update project', show=True),
        Binding('S', 'change_status', 'Change Status', show=True),
        Binding('j', 'cursor_down', show=False),
        Binding('k', 'cursor_up', show=False),
    ]

    def __init__(self, entries: list[ProjectEntry]) -> None:
        super().__init__()
        self._entries = list(entries)
        self._status_changes: dict[str, str] = {}

    @override
    def compose(self) -> ComposeResult:
        n = len(self._entries)
        s = 's' if n != 1 else ''
        with Vertical(classes='modal-box'):
            yield Static(
                f'Waiting For  [dim]({n} item{s})[/dim]',
                classes='sb-title',
                markup=True,
            )
            yield VimListView(id='sb-list')
            yield Static(
                '[dim]this item —[/dim] U: update project  ·  '
                'S: change status',
                classes='sb-footer',
                markup=True,
            )
            yield Static(
                '[dim]this step —[/dim] esc: done reviewing waiting for'
                '  [dim]· j/k: browse[/dim]',
                classes='sb-footer sb-footer-exit',
                markup=True,
            )

    async def on_mount(self) -> None:
        lv = self.query_one('#sb-list', VimListView)
        # repopulate, not append: ListView only picks an initial index at its
        # own mount, so appending afterwards leaves nothing highlighted and
        # every item action a silent no-op until j/k is pressed.
        await repopulate(lv, [EntryListItem(e) for e in self._entries])
        lv.focus()

    def _current_entry(self) -> ProjectEntry | None:
        lv = self.query_one('#sb-list', VimListView)
        idx = lv.index
        if idx is None or idx >= len(self._entries):
            return None
        return self._entries[idx]

    def _remove_current(self) -> None:
        lv = self.query_one('#sb-list', VimListView)
        idx = lv.index
        if idx is None:
            return
        self._entries.pop(idx)
        child = lv.highlighted_child
        if child:
            remove_list_item(lv, child)
        n = len(self._entries)
        s = 's' if n != 1 else ''
        self.query_one('.sb-title', Static).update(
            f'Waiting For  [dim]({n} item{s})[/dim]'
        )
        if not self._entries:
            self.dismiss(self._status_changes)

    @work()
    async def action_update_entry(self) -> None:
        await _browse_update_entry(self, '#sb-list')

    @work()
    async def action_change_status(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        options = [s for s in STATUSES if s != 'Waiting For']
        new_status = await self.app.push_screen_wait(
            SelectModal(f'Move to status: {entry.header.strip()}', options)
        )
        if bool(new_status):
            self._status_changes[entry.page_id] = new_status
            self._remove_current()

    @work()
    async def action_activate(self) -> None:
        pass  # replaced by action_change_status

    @work()
    async def action_follow_up(self) -> None:
        pass  # replaced by action_change_status

    def action_finish_step(self) -> None:
        self.dismiss(self._status_changes)

    def action_cursor_down(self) -> None:
        self.query_one('#sb-list', VimListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one('#sb-list', VimListView).action_cursor_up()


async def _review_waiting_for(app: App[Any]) -> int:
    """Browse Waiting For items. Returns count."""
    from gtd.notion.client import (
        build_property_update,
        update_page,
    )
    from gtd.notion.views import entries_for_status

    loop = asyncio.get_running_loop()
    entries = await loop.run_in_executor(
        None,
        lambda: entries_for_status('Waiting For'),
    )
    if not entries:
        app.notify('No Waiting For items.')
        return 0

    result = await app.push_screen_wait(WaitingForBrowseScreen(entries))
    if not result:
        return len(entries)

    status_changes = result
    for page_id, new_status in status_changes.items():
        await loop.run_in_executor(
            None,
            update_page,
            page_id,
            build_property_update(status=new_status),
        )
    return len(entries)


async def _review_someday(app: App[Any]) -> int:
    """Browse Someday/Maybe items — perusal, not per-item triage."""
    from gtd.notion.client import (
        archive_page,
        build_property_update,
        update_page,
    )
    from gtd.notion.views import entries_for_status

    loop = asyncio.get_running_loop()
    entries = await loop.run_in_executor(
        None,
        lambda: entries_for_status('Someday/Maybe'),
    )
    if not entries:
        app.notify('Someday/Maybe is empty.')
        return 0

    result = await app.push_screen_wait(SomedayBrowseScreen(entries))
    to_activate, to_drop = result
    for entry in to_activate:
        await loop.run_in_executor(
            None,
            update_page,
            entry.page_id,
            build_property_update(status='Current Project'),
        )
    for entry in to_drop:
        await loop.run_in_executor(None, archive_page, entry.page_id)
    return len(entries)


class SomedayBrowseScreen(
    ModalScreen[tuple[list[ProjectEntry], list[ProjectEntry]]],
):
    """Browsable Someday/Maybe list — peruse, optionally act."""

    DEFAULT_CSS = """
    SomedayBrowseScreen { align: center middle; }
    SomedayBrowseScreen .modal-box {
        border: solid $accent;
        padding: 1 2;
        width: 72;
        height: auto;
        max-height: 36;
    }
    SomedayBrowseScreen .sb-title {
        text-style: bold;
        margin-bottom: 1;
    }
    SomedayBrowseScreen VimListView { height: auto; max-height: 24; }
    SomedayBrowseScreen .sb-footer {
        margin-top: 1;
        color: $text-muted;
    }
    SomedayBrowseScreen .sb-footer-exit { margin-top: 0; }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'finish_step', 'Finish step', show=True),
        Binding('q', 'finish_step', show=False),
        Binding('A', 'activate', 'Activate', show=True),
        Binding('D', 'drop', 'Drop item', show=True),
        Binding('j', 'cursor_down', show=False),
        Binding('k', 'cursor_up', show=False),
    ]

    def __init__(self, entries: list[ProjectEntry]) -> None:
        super().__init__()
        self._entries = list(entries)
        self._to_activate: list[ProjectEntry] = []
        self._to_drop: list[ProjectEntry] = []

    @override
    def compose(self) -> ComposeResult:
        n = len(self._entries)
        s = 's' if n != 1 else ''
        with Vertical(classes='modal-box'):
            yield Static(
                f'Someday/Maybe  [dim]({n} item{s})[/dim]',
                classes='sb-title',
                markup=True,
            )
            yield VimListView(id='sb-list')
            yield Static(
                '[dim]this item —[/dim] A: activate  ·  D: drop',
                classes='sb-footer',
                markup=True,
            )
            yield Static(
                '[dim]this step —[/dim] esc: done reviewing someday/maybe'
                '  [dim]· j/k: browse[/dim]',
                classes='sb-footer sb-footer-exit',
                markup=True,
            )

    async def on_mount(self) -> None:
        lv = self.query_one('#sb-list', VimListView)
        # repopulate, not append: ListView only picks an initial index at its
        # own mount, so appending afterwards leaves nothing highlighted and
        # every item action a silent no-op until j/k is pressed.
        await repopulate(lv, [EntryListItem(e) for e in self._entries])
        lv.focus()

    def _current_entry(self) -> ProjectEntry | None:
        lv = self.query_one('#sb-list', VimListView)
        idx = lv.index
        if idx is None or idx >= len(self._entries):
            return None
        return self._entries[idx]

    def _remove_current(self) -> None:
        lv = self.query_one('#sb-list', VimListView)
        idx = lv.index
        if idx is None:
            return
        self._entries.pop(idx)
        child = lv.highlighted_child
        if child:
            remove_list_item(lv, child)
        header = self.query_one('.sb-title', Static)
        n = len(self._entries)
        s = 's' if n != 1 else ''
        header.update(f'Someday/Maybe  [dim]({n} item{s})[/dim]')
        if not self._entries:
            self.dismiss((self._to_activate, self._to_drop))

    @work()
    async def action_activate(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        confirmed = await self.app.push_screen_wait(
            ConfirmModal(f'Activate "{entry.header.strip()}"?')
        )
        if confirmed:
            self._to_activate.append(entry)
            self._remove_current()
            self.app.notify(f'Will activate: {entry.header.strip()}')

    @work()
    async def action_drop(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        confirmed = await self.app.push_screen_wait(
            ConfirmModal(f'Drop "{entry.header.strip()}"?')
        )
        if confirmed:
            self._to_drop.append(entry)
            self._remove_current()

    def action_finish_step(self) -> None:
        self.dismiss((self._to_activate, self._to_drop))

    def action_cursor_down(self) -> None:
        self.query_one('#sb-list', VimListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one('#sb-list', VimListView).action_cursor_up()


async def _review_areas(app: App[Any]) -> int:
    """Walk through Areas of Focus, prompt for inbox captures."""
    from gtd.notion.capture import _create_page
    from gtd.notion.client import get_areas

    loop = asyncio.get_running_loop()
    areas = await loop.run_in_executor(None, get_areas)
    if not areas:
        app.notify(
            'No horizons defined. Run: gtd areas add "Health"',
            severity='warning',
        )
        return 0

    reviewed = 0
    for name in areas:
        title = f'Area: {name}'
        while True:
            action = await app.push_screen_wait(
                SelectModal(
                    title,
                    [
                        'All good — nothing falling through the cracks',
                        'Capture something to inbox',
                    ],
                )
            )
            if action is None:
                return reviewed
            if action.startswith('All good'):
                reviewed += 1
                break
            capture_text = await app.push_screen_wait(
                InputModal(
                    f'Capture for [{name}]',
                    subtitle=name,
                    placeholder='What needs attention?',
                )
            )
            if bool(capture_text):
                await loop.run_in_executor(
                    None, _create_page, capture_text.strip()
                )
                app.notify('Captured → Inbox')
    return reviewed


class WeeklyReviewScreen(ModalScreen[bool]):
    """Step-by-step guided GTD weekly review."""

    DEFAULT_CSS = """
    WeeklyReviewScreen { align: center middle; }
    WeeklyReviewScreen .modal-box {
        background: $surface;
        border: solid $accent;
        padding: 1 2;
        width: 70;
        height: auto;
        max-height: 30;
    }
    WeeklyReviewScreen .review-title {
        text-style: bold;
        margin-bottom: 1;
    }
    WeeklyReviewScreen .review-item { padding: 0 1; height: 1; }
    WeeklyReviewScreen .review-item:focus { background: $accent 30%; }
    WeeklyReviewScreen .review-footer {
        margin-top: 1;
        color: $text-muted;
    }
    """

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Close review'),
        # q mirrors escape here rather than quitting the app — muscle memory
        # from the main app used to kill the whole session mid-review.
        Binding('q', 'cancel', show=False),
        Binding('enter,space', 'toggle_step', 'Check/Launch', show=True),
        Binding('X', 'reset', 'Reset', show=True),
        Binding('j', 'cursor_down', show=False),
        Binding('k', 'cursor_up', show=False),
        Binding('down', 'cursor_down', show=False),
        Binding('up', 'cursor_up', show=False),
    ]

    def __init__(
        self,
        inbox_entries: list[ProjectEntry],
        inbox_count: int,
        saved: list[bool] | None = None,
    ) -> None:
        super().__init__()
        self._inbox_entries = inbox_entries
        self._inbox_count = inbox_count
        self._steps: list[dict[str, Any]] = self._build_steps()
        self._focused = 0
        self._restore_state(saved)

    def _build_steps(self) -> list[dict[str, Any]]:
        steps = []
        for label, action in review_steps():
            if action == 'triage':
                if self._inbox_count == 0:
                    display = 'Process Inbox  [dim](empty ✓)[/dim]'
                    done = True
                else:
                    n = self._inbox_count
                    c = 's' if n != 1 else ''
                    display = f'Triage Inbox  [dim]({n} item{c})[/dim]'
                    done = False
                steps.append(
                    {'label': display, 'done': done, 'action': action}
                )
            else:
                steps.append({'label': label, 'done': False, 'action': action})
        return steps

    def _restore_state(self, saved: list[bool] | None) -> None:
        from gtd.storage import load_review_state

        if saved is None:
            saved = load_review_state(len(self._steps))
        for i, done in enumerate(saved):
            if done and not self._steps[i]['done']:
                self._steps[i]['done'] = True

    async def _save_state(self) -> bool:
        from gtd.storage import save_review_state

        try:
            await asyncio.to_thread(
                save_review_state, [s['done'] for s in self._steps]
            )
        except Exception as e:
            self.app.notify(f'⚠ Step not saved: {e}', severity='error')
            return False
        return True

    @override
    def compose(self) -> ComposeResult:
        with Vertical(classes='modal-box'):
            yield Static('── Weekly Review ──', classes='review-title')
            for i, step in enumerate(self._steps):
                mark = '[green]✓[/green]' if step['done'] else '[ ]'
                yield Static(
                    f'{mark}  {step["label"]}',
                    id=f'review-step-{i}',
                    classes='review-item',
                )
            yield Static(
                '[dim]j/k · space: launch step · X: reset · '
                'esc/q: close (progress saved)[/dim]',
                classes='review-footer',
            )

    def on_mount(self) -> None:
        self._refresh_steps()
        # Resume at first undone step
        for i, step in enumerate(self._steps):
            if not step['done']:
                self._focus_step(i)
                return
        self._focus_step(0)

    def _focus_step(self, idx: int) -> None:
        self._focused = max(0, min(idx, len(self._steps) - 1))
        self._refresh_steps()

    def _refresh_steps(self) -> None:
        for i, step in enumerate(self._steps):
            mark = '[green]✓[/green]' if step['done'] else '[ ]'
            cursor = (
                '[bold cyan]►[/bold cyan] ' if i == self._focused else '  '
            )
            with contextlib.suppress(Exception):
                self.query_one(f'#review-step-{i}', Static).update(
                    f'{cursor}{mark}  {step["label"]}'
                )

    def _advance(self) -> None:
        for i in range(self._focused + 1, len(self._steps)):
            if not self._steps[i]['done']:
                self._focus_step(i)
                return

    def action_cursor_down(self) -> None:
        self._focus_step(self._focused + 1)

    def action_cursor_up(self) -> None:
        self._focus_step(self._focused - 1)

    async def _run_step(self, step: dict[str, Any]) -> bool:
        action = step['action']
        if action == 'triage' and self._inbox_entries:
            inbox_content = self.app.query_one(InboxContent)
            inbox_content.seed_entries(self._inbox_entries)
            return await inbox_content.triage_entries(self._inbox_entries)
        if action in ('projects', 'incubation'):
            n = await _review_projects(self.app, action)
            if n > 0:
                what = 'Projects' if action == 'projects' else 'Incubation'
                step['label'] = f'Review {what}  [dim]({n} reviewed)[/dim]'
        elif action == 'waiting':
            n = await _review_waiting_for(self.app)
            if n > 0:
                step['label'] = (
                    f'Review Waiting For  [dim]({n} reviewed)[/dim]'
                )
        elif action == 'someday':
            n = await _review_someday(self.app)
            if n > 0:
                step['label'] = (
                    f'Review Someday/Maybe  [dim]({n} reviewed)[/dim]'
                )
        elif action == 'areas':
            n = await _review_areas(self.app)
            if n > 0:
                step['label'] = (
                    f'Review Horizons of Focus  [dim]({n} reviewed)[/dim]'
                )
        return True

    async def _celebrate_step(self, step: dict[str, Any]) -> None:
        """Hype the user up: fanfare per step, a bigger one for the finale."""
        total = len(self._steps)
        done = sum(1 for s in self._steps if s['done'])
        if done == total:
            await self.app.push_screen_wait(
                CelebrationScreen(
                    f'{total}/{total} steps · see you next week',
                    messages=_REVIEW_FINALE_MESSAGES,
                    frames=_REVIEW_FINALE_FRAMES,
                    duration=3.0,
                    quoted=False,
                )
            )
            return
        await self.app.push_screen_wait(
            CelebrationScreen(
                f'{_plain(step["label"])}  ·  {done}/{total} steps',
                messages=_STEP_MESSAGES,
                duration=1.5,
                quoted=False,
            )
        )

    @work()
    async def action_toggle_step(self) -> None:
        step = self._steps[self._focused]
        if step['done']:
            step['done'] = False
            if not await self._save_state():
                step['done'] = True
            self._refresh_steps()
            return

        completed = await self._run_step(step)
        if completed:
            step['done'] = True
            if await self._save_state():
                self._advance()
            else:
                completed = step['done'] = False
        self._refresh_steps()
        if completed:
            await self._celebrate_step(step)
        if all(s['done'] for s in self._steps):
            self.dismiss(result=True)

    @work()
    async def action_reset(self) -> None:
        confirmed = await self.app.push_screen_wait(
            ConfirmModal('Reset weekly review progress?')
        )
        if not confirmed:
            return
        from gtd.storage import reset_review_state

        await asyncio.to_thread(reset_review_state)
        for step in self._steps:
            step['done'] = False
        self._refresh_steps()
        self._focus_step(0)
        self.app.notify('Review progress reset')

    def action_cancel(self) -> None:
        self.dismiss(result=False)


# ── Next Steps content ───────────────────────────────────────────────────────


def _snooze_choices(today: datetime | None = None) -> dict[str, str]:
    """Label → YYYY-MM-DD, mirroring the webapp snooze modal."""
    now = today or datetime.now()

    def plus(days: int) -> str:
        return (now + timedelta(days=days)).strftime('%Y-%m-%d')

    to_monday = (7 - now.weekday()) or 7
    return {
        'Tomorrow': plus(1),
        'Next Monday': plus(to_monday),
        'In 3 days': plus(3),
        'In 7 days': plus(7),
    }


class NextStepsContent(BaseEntryContent):
    """Today's actionable items — the GTD daily driver."""

    TITLE: ClassVar[str] = 'Next Steps'
    EMPTY_MSG: ClassVar[str] = 'All clear. Nice work.'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('W', 'complete_habit', 'Complete'),
        Binding('S', 'snooze_entry', 'Snooze'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'mark_done', 'Done'),
        Binding('U', 'update_entry', 'Update'),
        Binding('F', 'filter_context', 'Filter ctx'),
    ]

    _GTD_ACTIONS: ClassVar[set[str]] = {
        'snooze_entry',
        'update_entry',
        'edit_notes',
        'mark_done',
        'complete_step',
        'copy_context',
    }
    _HABIT_ACTIONS: ClassVar[set[str]] = {'complete_habit'}

    def __init__(self) -> None:
        super().__init__()
        self._habit_items: list[WeeklyHabitItem] = []
        self._ctx_filter: str | None = None
        self._load_text: str | None = None

    @override
    def on_mount(self) -> None:
        super().on_mount()
        self._load_today_ribbon()

    @override
    def _fetch(self) -> list[ProjectEntry]:
        from gtd.notion.views import next_steps_entries
        from gtd.storage import refresh_review_state

        refresh_review_state()
        return next_steps_entries()

    @work(thread=True)
    def _load_today_ribbon(self) -> None:
        """Read today's calendar load on its own thread.

        Separate from `_load_entries` on purpose: this shells out to
        `gfunk` and Notion shouldn't wait on that, nor the reverse. Any
        failure is silent — no calendar means no ribbon, which is the
        normal state on a machine that never opted in.
        """
        try:
            events, _ = gcal.merged_events(days=1)
            day = gcal.group_days(events, start=date.today(), num_days=1)[0]
            text = _today_load_text(day)
        except Exception:
            return
        self.app.call_from_thread(self._show_load_ribbon, text)

    @override
    def action_refresh(self) -> None:
        """Re-read the calendar too — the day fills up as it goes."""
        super().action_refresh()
        self._load_today_ribbon()

    def _show_load_ribbon(self, text: str) -> None:
        self._load_text = text
        with contextlib.suppress(Exception):
            lv = self.query_one('#entry-list', VimListView)
            existing = lv.query(LoadRibbonItem)
            if existing:
                existing.first(LoadRibbonItem).update_text(text)
            else:
                lv.insert(0, [LoadRibbonItem(text)])
                # insert() shifts every row down but leaves index alone,
                # which would leave it pointing at the disabled ribbon.
                if lv.index is not None:
                    lv.index += 1

    def _filtered_entries(self) -> list[ProjectEntry]:
        if bool(self._ctx_filter):
            return [e for e in self._entries if e.context == self._ctx_filter]
        return self._entries

    async def _populate_list(
        self,
        lv: VimListView,
        entries: list[ProjectEntry],
    ) -> None:
        items: list[ListItem] = []
        if bool(self._load_text):
            items.append(LoadRibbonItem(self._load_text))
        items.extend(self._habit_items)
        items.extend(_context_grouped_items(entries, NextStepListItem))
        await repopulate(lv, items)

    @override
    async def _set_entries(self, entries: list[ProjectEntry]) -> None:
        entries.sort(key=lambda e: (e.context or '\xff', e.header.lower()))
        self._entries = entries
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = False

        self._habit_items = [
            WeeklyHabitItem(key, label) for key, label in WEEKLY_HABITS
        ]

        await self._rebuild_list()

    async def _rebuild_list(self) -> None:
        filtered = self._filtered_entries()
        lv = self.query_one('#entry-list', VimListView)
        await self._populate_list(lv, filtered)

        header = self.query_one('#entry-list-header', Static)
        detail = self.query_one('#entry-detail', Static)
        ctx_badge = (
            f'  [yellow][{self._ctx_filter}][/yellow]'
            if bool(self._ctx_filter)
            else ''
        )
        # Habit reminders are always listed, so the count and the empty state
        # both speak only to the GTD entries.
        if not filtered:
            if bool(self._ctx_filter):
                header.update(f'Next Steps — empty{ctx_badge}')
                detail.update(
                    f'[dim]No items in context "{self._ctx_filter}".[/dim]'
                )
            else:
                header.update('Next Steps — nothing actionable 🎉')
                detail.update('[dim]All clear. Nice work.[/dim]')
        else:
            total = len(self._entries)
            shown = len(filtered)
            count = (
                f'({shown}/{total})'
                if bool(self._ctx_filter)
                else f'({total})'
            )
            header.update(f'Next Steps  [dim]{count}[/dim]{ctx_badge}')
        self._update_detail()

    @on(ListView.Highlighted, '#entry-list')
    @override
    def on_list_highlighted(self) -> None:
        self._update_detail()
        self.app.refresh_bindings()

    @override
    def _current_entry(self) -> ProjectEntry | None:
        item = self.query_one('#entry-list', VimListView).highlighted_child
        if not isinstance(item, EntryListItem):
            return None
        pid = item.page_id
        return next((e for e in self._entries if e.page_id == pid), None)

    def _current_habit_item(self) -> WeeklyHabitItem | None:
        item = self.query_one('#entry-list', VimListView).highlighted_child
        return item if isinstance(item, WeeklyHabitItem) else None

    @override
    def _update_detail(self) -> None:
        habit_item = self._current_habit_item()
        if habit_item is not None:
            detail = _render_habit_detail(
                habit_item.habit_key, habit_item.habit_label
            )
            self.query_one('#entry-detail', Static).update(detail)
            return
        entry = self._current_entry()
        if not entry:
            return
        notes = self._notes.get(entry.page_id)
        self.query_one('#entry-detail', Static).update(
            _render_entry_detail(entry, notes)
        )
        if entry.page_id not in self._notes:
            self._load_notes(entry.page_id)

    @override
    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        habit_focused = self._current_habit_item() is not None
        if action in self._HABIT_ACTIONS:
            return habit_focused
        if action in self._GTD_ACTIONS:
            return not habit_focused
        if action == 'filter_context':
            return True
        return None

    @work()
    async def action_filter_context(self) -> None:
        contexts = sorted({e.context for e in self._entries if e.context})
        options = ['(All)', *contexts]
        choice = await self.app.push_screen_wait(
            SelectModal('Filter by context', options)
        )
        if choice is None:
            return
        self._ctx_filter = None if choice == '(All)' else choice
        await self._rebuild_list()

    @work()
    async def action_complete_habit(self) -> None:
        item = self._current_habit_item()
        if not item:
            return

        if item.habit_key == 'weekly_review':
            confirmed = await self._run_weekly_review_flow()
        else:
            confirmed = await self.app.push_screen_wait(
                ConfirmModal(f'Mark "{item.habit_label}" done for this week?')
            )

        if confirmed:
            await self._mark_habit_done(item)

    async def _run_weekly_review_flow(self) -> bool:
        from gtd.notion.views import inbox_entries
        from gtd.storage import load_review_state

        loop = asyncio.get_running_loop()

        # The local used to be named `inbox_entries` too, so the import below
        # rebound it to the *function* and that was what reached the review —
        # the triage step then seeded a function object instead of the entries.
        found: list[ProjectEntry] = []
        try:
            found = await loop.run_in_executor(None, inbox_entries)
        except Exception:
            found = []

        try:
            saved = await loop.run_in_executor(
                None, load_review_state, len(review_steps())
            )
        except Exception as e:
            # Opening with blank ticks would save the blanks over real ones.
            self.app.notify(f'⚠ Review not opened: {e}', severity='error')
            return False

        return (
            await self.app.push_screen_wait(
                WeeklyReviewScreen(found, len(found), saved)
            )
            or False
        )

    async def _mark_habit_done(self, item: WeeklyHabitItem) -> None:
        from gtd.storage import set_weekly_habit_date

        await asyncio.to_thread(set_weekly_habit_date, item.habit_key)
        item.refresh_label()
        self._update_detail()
        self.app.refresh_bindings()
        self.app.notify(f'✓ {item.habit_label} done for this week')

    @work()
    async def action_snooze_entry(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        choices = _snooze_choices()
        picked = await self.app.push_screen_wait(
            SelectModal(
                'Snooze until',
                list(choices),
                allow_new=True,
            )
        )
        if not bool(picked):
            return
        date = choices.get(picked)
        if not bool(date):
            from gtd.notion.entries import _parse_date_input

            date = _parse_date_input(picked)
        if not bool(date):
            self.app.notify('Could not parse date', severity='warning')
            return
        self._snooze_worker(entry, date)
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ "{entry.header.strip()}" → {date}')

    @work(thread=True)
    def _snooze_worker(self, entry: ProjectEntry, date: str) -> None:
        from gtd.notion.client import snooze_entry

        snooze_entry(entry, date)

    @work()
    async def action_waiting_for(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        result = await self.app.push_screen_wait(
            TwoFieldModal(
                'Waiting For',
                'Who/what are you waiting on?',
                initial1=entry.next_step or '',
                label2='Follow-up date (required)',
                initial2=default_waiting_for_follow_up(),
                placeholder2='e.g. Friday, in 3 days',
            )
        )
        if not result:
            return
        waiting_on, followup_str = result
        from gtd.notion.entries import _parse_date_input

        follow_date = _parse_date_input(followup_str) if followup_str else None
        self._waiting_for_worker(entry.page_id, waiting_on, follow_date)
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ "{entry.header.strip()}" → Waiting For')

    @work(thread=True)
    def _waiting_for_worker(
        self, page_id: str, waiting_on: str, follow_date: str | None
    ) -> None:
        from gtd.notion.client import build_property_update, update_page

        kwargs: dict[str, Any] = {'status': 'Waiting For'}
        if waiting_on:
            kwargs['next_step'] = waiting_on
        if bool(follow_date):
            kwargs['follow_up_date'] = follow_date
        update_page(page_id, build_property_update(**kwargs))

    @work()
    @override
    async def action_update_entry(self) -> None:  # noqa: PLR0911
        from gtd.notion.client import (
            build_property_update,
            get_select_options,
            update_page,
        )

        entry = self._current_entry()
        if not entry:
            return

        fields = [
            'Name',
            'Status',
            'Context',
            'Steps',
            'Follow-up date',
            'Due date',
        ]
        choice = await self.app.push_screen_wait(
            SelectModal('Update which field?', fields)
        )
        if not bool(choice):
            return

        if choice != 'Status':
            props = await _prompt_and_get_props(self.app, entry, choice)
            if props is None:
                return
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                update_page,
                entry.page_id,
                build_property_update(**props),
            )
            self._load_entries()
            self.app.notify(f'✓ "{entry.header.strip()}" updated')
            return

        # Setting Status requires Context + Next Actionable Step
        status = await self.app.push_screen_wait(
            SelectModal('Status', STATUSES)
        )
        if not bool(status):
            return

        loop = asyncio.get_running_loop()
        context: str | None = entry.context
        if not context:
            contexts = await loop.run_in_executor(
                None, get_select_options, 'Context'
            )
            context = await self.app.push_screen_wait(
                SelectModal(
                    'Context (required to move out)',
                    sorted(contexts),
                    allow_new=True,
                )
            )
            if not bool(context):
                self.app.notify(
                    'Context required to move out of Inbox',
                    severity='warning',
                )
                return

        next_step = entry.next_step
        if not next_step:
            next_step = await _open_steps_editor(self.app)
            if not next_step:
                self.app.notify(
                    'Steps required to move out of Inbox',
                    severity='warning',
                )
                return

        await loop.run_in_executor(
            None,
            update_page,
            entry.page_id,
            build_property_update(
                status=status, context=context, next_step=next_step
            ),
        )
        self._load_entries()
        self.app.notify(f'✓ "{entry.header.strip()}" → {status}')


# ── Inbox content ────────────────────────────────────────────────────────────


class InboxContent(BaseEntryContent):
    """Triage inbox — items waiting to be processed."""

    TITLE: ClassVar[str] = 'Inbox'
    EMPTY_MSG: ClassVar[str] = 'Inbox zero! 🎉'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('T', 'triage_entry', 'Triage'),
        Binding('A', 'triage_all', 'Triage All'),
        Binding('U', 'update_entry', 'Update'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'drop_entry', 'Drop'),
    ]

    _ENTRY_ACTIONS: ClassVar[set[str]] = {
        'triage_entry',
        'update_entry',
        'edit_notes',
        'drop_entry',
        'copy_context',
    }

    @override
    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        if action == 'triage_all':
            return True
        if action in self._ENTRY_ACTIONS:
            return self._current_entry() is not None
        return None

    @override
    def _fetch(self) -> list[ProjectEntry]:
        from gtd.notion.views import inbox_entries

        return inbox_entries()

    def seed_entries(self, entries: list[ProjectEntry]) -> None:
        """Pre-populate entries (e.g. from weekly review flow)."""
        self._entries = entries

    @work()
    @override
    async def action_update_entry(self) -> None:  # noqa: PLR0911
        from gtd.notion.client import (
            build_property_update,
            get_select_options,
            update_page,
        )

        entry = self._current_entry()
        if not entry:
            return

        fields = [
            'Name',
            'Status',
            'Context',
            'Steps',
            'Follow-up date',
            'Due date',
        ]
        choice = await self.app.push_screen_wait(
            SelectModal('Update which field?', fields)
        )
        if not bool(choice):
            return

        if choice != 'Status':
            props = await _prompt_and_get_props(self.app, entry, choice)
            if props is None:
                return
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(
                None,
                update_page,
                entry.page_id,
                build_property_update(**props),
            )
            self._load_entries()
            self.app.notify(f'✓ "{entry.header.strip()}" updated')
            return

        # Setting Status requires Context + Next Actionable Step
        status = await self.app.push_screen_wait(
            SelectModal('Status', STATUSES)
        )
        if not bool(status):
            return

        loop = asyncio.get_running_loop()
        context: str | None = entry.context
        if not context:
            contexts = await loop.run_in_executor(
                None, get_select_options, 'Context'
            )
            context = await self.app.push_screen_wait(
                SelectModal(
                    'Context (required to move out)',
                    sorted(contexts),
                    allow_new=True,
                )
            )
            if not bool(context):
                self.app.notify(
                    'Context required to move out of Inbox',
                    severity='warning',
                )
                return

        next_step = entry.next_step
        if not next_step:
            next_step = await _open_steps_editor(self.app)
            if not next_step:
                self.app.notify(
                    'Steps required to move out of Inbox',
                    severity='warning',
                )
                return

        await loop.run_in_executor(
            None,
            update_page,
            entry.page_id,
            build_property_update(
                status=status, context=context, next_step=next_step
            ),
        )
        self._load_entries()
        self.app.notify(f'✓ "{entry.header.strip()}" → {status}')


# ── Projects content ─────────────────────────────────────────────────────────


class ProjectsContent(BaseEntryContent):
    """All active projects — Current Project and Waiting For."""

    TITLE: ClassVar[str] = 'Projects'
    VIEW_STATUS: ClassVar[str | list[str]] = [
        'Current Project',
        'Waiting For',
    ]
    EMPTY_MSG: ClassVar[str] = 'No active projects.'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('U', 'update_entry', 'Update'),
        Binding('S', 'edit_steps', 'Steps'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'mark_done', 'Done'),
        Binding('M', 'move_someday', 'Someday'),
    ]

    @override
    async def _set_entries(self, entries: list[ProjectEntry]) -> None:
        entries.sort(
            key=lambda e: (
                e.context or '\xff',
                e.due_date or '\xff',
            )
        )
        self._entries = entries
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = False
        lv = self.query_one('#entry-list', VimListView)
        await repopulate(lv, _context_grouped_items(entries, EntryListItem))
        header = self.query_one('#entry-list-header', Static)
        detail = self.query_one('#entry-detail', Static)
        if not entries:
            header.update(f'{self.TITLE} — empty')
            detail.update(f'[dim]{self.EMPTY_MSG}[/dim]')
        else:
            header.update(f'{self.TITLE}  [dim]({len(entries)})[/dim]')
            self._update_detail()

    @override
    def _current_entry(self) -> ProjectEntry | None:
        item = self.query_one('#entry-list', VimListView).highlighted_child
        if not isinstance(item, EntryListItem):
            return None
        return next(
            (e for e in self._entries if e.page_id == item.page_id), None
        )

    @work()
    async def action_edit_steps(self) -> None:
        entry = self._current_entry()
        if not entry:
            return
        val = await _open_steps_editor(
            self.app, initial_text=entry.next_step or ''
        )
        self._update_worker(entry.page_id, {'next_step': val})
        entry.next_step = val
        self._update_detail()
        self.app.notify('✓ Steps updated')


# ── Recurring content ────────────────────────────────────────────────────────


class RecurringContent(BaseEntryContent):
    """All recurring tasks — habits and repeating actions."""

    TITLE: ClassVar[str] = 'Recurring'
    VIEW_STATUS: ClassVar[str | list[str]] = 'Recurring'
    EMPTY_MSG: ClassVar[str] = 'No recurring tasks.'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('U', 'update_entry', 'Update'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'drop_entry', 'Drop'),
    ]

    @override
    async def _set_entries(self, entries: list[ProjectEntry]) -> None:
        entries = sorted(entries, key=lambda e: e.follow_up_date or '\xff')
        await super()._set_entries(entries)


# ── Waiting For content ──────────────────────────────────────────────────────


class WaitingForContent(BaseEntryContent):
    """Items delegated and waiting on someone else."""

    TITLE: ClassVar[str] = 'Waiting For'
    EMPTY_MSG: ClassVar[str] = 'Nothing delegated.'
    VIEW_STATUS: ClassVar[str | list[str]] = 'Waiting For'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('U', 'update_entry', 'Update'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'mark_done', 'Done'),
        Binding('A', 'activate', 'Activate'),
    ]


# ── Someday content ──────────────────────────────────────────────────────────


class SomedayContent(BaseEntryContent):
    """Someday/Maybe — ideas parked for later review, grouped by Area."""

    TITLE: ClassVar[str] = 'Someday'
    VIEW_STATUS: ClassVar[str | list[str]] = 'Someday/Maybe'
    EMPTY_MSG: ClassVar[str] = 'No someday items.'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('A', 'activate', 'Activate'),
        Binding('L', 'move_to_list', '→ List'),
        Binding('U', 'update_entry', 'Update'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'drop_entry', 'Drop'),
        Binding('(', 'set_area', 'Assign Area'),
        Binding('+', 'add_area', 'New Area'),
        Binding('-', 'remove_area', 'Remove Area'),
        Binding(')', 'rename_area', 'Rename Area'),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._notion_areas: list[str] = []

    @override
    def on_mount(self) -> None:
        self._load_notion_areas()
        super().on_mount()

    @work(thread=True)
    def _load_notion_areas(self) -> None:
        """Load areas of focus from Notion."""
        from gtd.notion.client import get_areas

        try:
            self._notion_areas = get_areas()
        except Exception:
            self._notion_areas = []

    def _all_areas(self) -> list[str]:
        """Return all areas from Notion + any extras found on entries."""
        seen = set(self._notion_areas)
        extras = sorted(
            e.area for e in self._entries if e.area and e.area not in seen
        )
        return sorted(self._notion_areas) + list(dict.fromkeys(extras))

    @override
    async def _set_entries(self, entries: list[ProjectEntry]) -> None:
        entries.sort(
            key=lambda e: (
                e.area or '\xff',
                e.due_date or '\xff',
            )
        )
        self._entries = entries
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = False
        await self._rebuild_list()
        header = self.query_one('#entry-list-header', Static)
        detail = self.query_one('#entry-detail', Static)
        if not entries:
            header.update(f'{self.TITLE} — empty')
            detail.update(f'[dim]{self.EMPTY_MSG}[/dim]')
        else:
            header.update(f'{self.TITLE}  [dim]({len(entries)})[/dim]')
            self._update_detail()

    async def _rebuild_list(self) -> None:
        by_area: dict[str, list[ProjectEntry]] = {}
        for e in self._entries:
            by_area.setdefault(e.area or '', []).append(e)

        rows: list[ListItem] = []
        for area in sorted(self._all_areas()):
            items = by_area.get(area, [])
            items.sort(key=lambda e: (e.due_date or '\xff', e.header))
            n = len(items)
            label = (
                f'{_literal(area)}  ({n})'
                if n
                else f'{_literal(area)}  [dim](empty)[/dim]'
            )
            rows.append(SeparatorListItem(label))
            rows.extend(EntryListItem(entry) for entry in items)

        unassigned = by_area.get('', [])
        if unassigned:
            unassigned.sort(key=lambda e: (e.due_date or '\xff', e.header))
            rows.append(SeparatorListItem(f'(no area)  ({len(unassigned)})'))
            rows.extend(EntryListItem(entry) for entry in unassigned)

        lv = self.query_one('#entry-list', VimListView)
        await repopulate(lv, rows)

    @override
    def _current_entry(self) -> ProjectEntry | None:
        item = self.query_one('#entry-list', VimListView).highlighted_child
        if not isinstance(item, EntryListItem):
            return None
        return next(
            (e for e in self._entries if e.page_id == item.page_id), None
        )

    @work()
    async def action_move_to_list(self) -> None:
        from gtd.notion.client import get_list_categories

        entry = self._current_entry()
        if not entry:
            return
        loop = asyncio.get_running_loop()
        categories = await loop.run_in_executor(None, get_list_categories)
        cat = await self.app.push_screen_wait(
            SelectModal(
                'Add to which list?',
                sorted(categories),
                allow_new=not backend.rules().options_editable,
            )
        )
        if not bool(cat):
            return
        self._move_to_list_worker(entry.page_id, cat)
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ "{entry.header.strip()}" → {cat}')

    @work(thread=True)
    def _move_to_list_worker(self, page_id: str, category: str) -> None:
        from gtd.notion.client import build_property_update, update_page

        update_page(
            page_id,
            build_property_update(status='List', list_category=category),
        )

    @work()
    async def action_set_area(self) -> None:
        from gtd.notion.client import build_property_update, update_page

        entry = self._current_entry()
        if not entry:
            return
        options = ['(no area)', *sorted(self._all_areas())]
        choice = await self.app.push_screen_wait(
            SelectModal(
                'Assign area',
                options,
                allow_new=not backend.rules().options_editable,
            )
        )
        if not bool(choice):
            return
        area = '' if choice == '(no area)' else choice
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(
            None,
            lambda: update_page(
                entry.page_id, build_property_update(area=area)
            ),
        )
        self._load_entries()
        self.app.notify(f'✓ "{entry.header.strip()}" → {choice}')

    @work()
    async def action_add_area(self) -> None:
        from gtd.notion.client import add_area

        name = await self.app.push_screen_wait(
            InputModal('New area of focus', 'Area name')
        )
        if not bool(name) or not name.strip():
            return
        name = name.strip()
        if name in self._notion_areas:
            self.app.notify(f'"{name}" already exists', severity='warning')
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, add_area, name)
            self._notion_areas = sorted([*self._notion_areas, name])
            await self._rebuild_list()
            self.app.notify(f'✓ Added area "{name}"')
        except Exception as e:
            self.app.notify(f'Failed to add area: {e}', severity='error')

    @work()
    async def action_remove_area(self) -> None:
        from gtd.notion.client import remove_area

        if not self._notion_areas:
            self.app.notify('No areas to remove', severity='warning')
            return
        area = await self.app.push_screen_wait(
            SelectModal('Remove area', sorted(self._notion_areas))
        )
        if not bool(area):
            return
        # Removing the option would orphan its entries, so refuse outright.
        items = [e for e in self._entries if e.area == area]
        if items:
            self.app.notify(
                f'"{area}" still has {len(items)} item(s) — '
                f'move or drop them first',
                severity='warning',
            )
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, remove_area, area)
            self._notion_areas = [a for a in self._notion_areas if a != area]
            await self._rebuild_list()
            self.app.notify(f'✓ Removed area "{area}"')
        except Exception as e:
            self.app.notify(f'Failed to remove area: {e}', severity='error')

    @work()
    async def action_rename_area(self) -> None:
        from gtd.notion.client import rename_area, update_page

        if not self._notion_areas:
            self.app.notify('No areas to rename', severity='warning')
            return
        old = await self.app.push_screen_wait(
            SelectModal('Rename which area?', sorted(self._notion_areas))
        )
        if not bool(old):
            return
        new = await self.app.push_screen_wait(
            InputModal('Rename area', 'New name', initial=old)
        )
        if not bool(new) or not new.strip() or new.strip() == old:
            return
        new = new.strip()
        if new in self._notion_areas:
            self.app.notify(f'"{new}" already exists', severity='warning')
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, rename_area, old, new)
            affected = [e for e in self._entries if e.area == old]
            for entry in affected:
                await loop.run_in_executor(
                    None,
                    functools.partial(
                        update_page,
                        entry.page_id,
                        {'Area': {'select': {'name': new}}},
                    ),
                )
            self._notion_areas = [
                new if a == old else a for a in self._notion_areas
            ]
            self._load_entries()
            self.app.notify(
                f'✓ Renamed "{old}" → "{new}"'
                + (f' ({len(affected)} items updated)' if affected else '')
            )
        except Exception as e:
            self.app.notify(f'Failed to rename area: {e}', severity='error')


# ── Snoozed content ──────────────────────────────────────────────────────────


class SnoozedContent(BaseEntryContent):
    """Items with a future follow-up date."""

    TITLE: ClassVar[str] = 'Incubation'
    VIEW_STATUS: ClassVar[str | list[str]] = 'Current Project'
    VIEW_FOLLOW_UP: ClassVar[str | None] = 'future'
    EMPTY_MSG: ClassVar[str] = 'Nothing in the future.'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('U', 'update_entry', 'Update'),
        Binding('N', 'edit_notes', 'Notes'),
        Binding('D', 'mark_done', 'Done'),
    ]


# ── Lists content ────────────────────────────────────────────────────────────


def _render_list_item_detail(entry: ProjectEntry, notes: str | None) -> str:
    lines = [
        f'[bold cyan]{_literal(entry.header.strip())}[/bold cyan]',
        f'[dim]{_literal(entry.list_category)}[/dim]'
        if entry.list_category
        else '',
        '',
    ]
    if notes is None:
        lines.append('[dim]Loading notes...[/dim]')
    elif notes.strip():
        lines.append('[dim]── Notes ──[/dim]')
        for line in notes.split('\n'):
            lines.append(f'  {_literal(line)}' if line.strip() else '')
    else:
        lines.append('[dim]No notes. Press E to add.[/dim]')
    return '\n'.join(lines)


class ListsContent(BaseEntryContent):
    """Curated reference lists backed by Notion (Status=List)."""

    TITLE: ClassVar[str] = 'Lists'
    VIEW_STATUS: ClassVar[str | list[str]] = 'List'
    EMPTY_MSG: ClassVar[str] = 'No list items.'

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('A', 'add_item', 'Add'),
        Binding('U', 'update_item', 'Update'),
        Binding('E', 'edit_notes', 'Notes'),
        Binding('D', 'drop_entry', 'Drop'),
        Binding('F', 'filter_list', 'Filter list'),
        Binding('+', 'add_category', 'New Area'),
        Binding('-', 'remove_category', 'Remove Area'),
        Binding(')', 'rename_category', 'Rename Area'),
        Binding('(', 'move_item', 'Move Item'),
    ]

    def __init__(self) -> None:
        super().__init__()
        self._list_filter: str | None = None
        self._notion_categories: list[str] = []

    @override
    def on_mount(self) -> None:
        self._load_notion_categories()
        super().on_mount()

    @work(thread=True)
    def _load_notion_categories(self) -> None:
        """Load list categories from Notion."""
        from gtd.notion.client import get_list_categories

        try:
            self._notion_categories = get_list_categories()
        except Exception:
            self._notion_categories = []

    @override
    async def _set_entries(self, entries: list[ProjectEntry]) -> None:
        entries.sort(
            key=lambda e: (e.list_category or '\xff', e.header.lower())
        )
        self._entries = entries
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = False
        await self._rebuild_list()

    def _all_categories(self) -> list[str]:
        """Return all list categories from Notion + any extras from entries."""
        seen = set(self._notion_categories)
        extras = sorted(
            e.list_category
            for e in self._entries
            if e.list_category and e.list_category not in seen
        )
        return sorted(self._notion_categories) + list(dict.fromkeys(extras))

    async def _rebuild_list(self) -> None:
        categories = (
            [self._list_filter]
            if bool(self._list_filter)
            else self._all_categories()
        )
        by_cat: dict[str, list[ProjectEntry]] = {}
        for e in self._entries:
            by_cat.setdefault(e.list_category or '', []).append(e)

        rows: list[ListItem] = []
        for cat in categories:
            items = by_cat.get(cat, [])
            items.sort(key=lambda e: (e.success_condition or '\xff', e.header))
            n = len(items)
            label = (
                f'{_literal(cat)}  ({n})'
                if n
                else f'{_literal(cat)}  [dim](empty)[/dim]'
            )
            rows.append(SeparatorListItem(label))
            rows.extend(ListEntryListItem(entry) for entry in items)

        lv = self.query_one('#entry-list', VimListView)
        await repopulate(lv, rows)

        total = len(self._entries)
        shown = sum(len(by_cat.get(c, [])) for c in categories)
        header = self.query_one('#entry-list-header', Static)
        ctx_badge = (
            f'  [yellow][{self._list_filter}][/yellow]'
            if bool(self._list_filter)
            else ''
        )
        count = (
            f'({shown}/{total})' if bool(self._list_filter) else f'({total})'
        )
        header.update(f'{self.TITLE}  [dim]{count}[/dim]{ctx_badge}')
        if lv.children:
            self._update_detail()

    @override
    def _current_entry(self) -> ProjectEntry | None:
        item = self.query_one('#entry-list', VimListView).highlighted_child
        if not isinstance(item, EntryListItem | ListEntryListItem):
            return None
        return next(
            (e for e in self._entries if e.page_id == item.page_id), None
        )

    def _current_category(self) -> str | None:
        """Return category name for the nearest separator at/above cursor."""
        lv = self.query_one('#entry-list', VimListView)
        idx = lv.index
        if idx is None:
            return None
        for child in reversed(list(lv.children)[: idx + 1]):
            if isinstance(child, SeparatorListItem):
                return child.raw_label.split('  ')[0]
        return None

    @override
    def _update_detail(self) -> None:
        entry = self._current_entry()
        detail = self.query_one('#entry-detail', Static)
        if not entry:
            cat = self._current_category()
            if bool(cat):
                detail.update(
                    f'[bold]{cat}[/bold]\n\n'
                    '[dim]Press N to add an item to this list.[/dim]'
                )
            else:
                detail.update('')
            return
        notes = self._notes.get(entry.page_id)
        detail.update(_render_list_item_detail(entry, notes))
        if entry.page_id not in self._notes:
            self._load_notes(entry.page_id)

    @override
    def action_refresh(self) -> None:
        self._list_filter = None
        super().action_refresh()

    @override
    def check_action(
        self,
        action: str,
        parameters: tuple[object, ...],
    ) -> bool | None:
        if action in ('complete_step', 'update_entry'):
            return False
        if action == 'update_item':
            return self._current_entry() is not None
        return super().check_action(action, parameters)

    @work()
    async def action_add_item(self) -> None:
        from gtd.notion.client import create_list_item

        target = await self.app.push_screen_wait(
            SelectModal(
                'Add to which list?',
                self._all_categories(),
                allow_new=not backend.rules().options_editable,
            )
        )
        if not bool(target):
            return

        name = await self.app.push_screen_wait(
            InputModal(f'Add to {target}', 'Item name')
        )
        if not bool(name):
            return

        service = await self.app.push_screen_wait(
            InputModal(
                f'Add to {target}',
                'Extra info (optional)',
            )
        )

        await asyncio.get_running_loop().run_in_executor(
            None,
            create_list_item,
            name.strip(),
            target,
            (service or '').strip(),
        )
        self._load_entries()
        self.app.notify(f'✓ Added "{name.strip()}" to {target}')

    @work()
    async def action_update_item(self) -> None:
        from gtd.notion.client import build_property_update, update_page

        entry = self._current_entry()
        if not entry:
            return
        fields = ['Name', 'Extra info', 'Context']
        choice = await self.app.push_screen_wait(
            SelectModal('Update which field?', fields)
        )
        if not bool(choice):
            return
        if choice == 'Name':
            value = await self.app.push_screen_wait(
                InputModal('Name', initial=entry.header.strip())
            )
            if not bool(value):
                return
            props = build_property_update(name=value.strip())
        elif choice == 'Extra info':
            value = await self.app.push_screen_wait(
                InputModal(
                    'Extra info',
                    'blank to clear',
                    initial=entry.success_condition or '',
                )
            )
            if value is None:
                return
            props = build_property_update(
                success_condition=value.strip() or ''
            )
        elif choice == 'Context':
            from gtd.notion.client import get_select_options

            loop = asyncio.get_running_loop()
            contexts = await loop.run_in_executor(
                None, get_select_options, 'Context'
            )
            value = await self.app.push_screen_wait(
                SelectModal(
                    'Context',
                    sorted(contexts),
                    allow_new=True,
                    hidden_prefix=AGENDA_CONTEXT_PREFIX,
                )
            )
            if not bool(value):
                return
            props = build_property_update(context=value)
        else:
            return
        loop = asyncio.get_running_loop()
        await loop.run_in_executor(None, update_page, entry.page_id, props)
        self._load_entries()
        self.app.notify('✓ Updated')

    @work()
    async def action_move_item(self) -> None:
        from gtd.notion.client import build_property_update, update_page

        entry = self._current_entry()
        if not entry:
            return
        destinations = [
            *sorted(self._all_categories()),
            '── Status ──',
            'Someday/Maybe',
            'Current Project',
        ]
        dest = await self.app.push_screen_wait(
            SelectModal(
                'Move to…',
                destinations,
                allow_new=not backend.rules().options_editable,
            )
        )
        if not bool(dest) or dest == '── Status ──':
            return
        loop = asyncio.get_running_loop()
        if dest in ('Someday/Maybe', 'Current Project'):
            props = build_property_update(status=dest)
        else:
            props = {
                **build_property_update(status='List', list_category=dest),
            }
        await loop.run_in_executor(
            None, lambda: update_page(entry.page_id, props)
        )
        self._remove_entry_and_refocus(entry.page_id)
        self.app.notify(f'✓ "{entry.header.strip()}" → {dest}')

    @work()
    async def action_add_category(self) -> None:
        from gtd.notion.client import add_list_category

        name = await self.app.push_screen_wait(
            InputModal('New list category', 'Category name')
        )
        if not bool(name) or not name.strip():
            return
        name = name.strip()
        if name in self._notion_categories:
            self.app.notify(f'"{name}" already exists', severity='warning')
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, add_list_category, name)
            self._notion_categories = sorted([*self._notion_categories, name])
            await self._rebuild_list()
            self.app.notify(f'✓ Added category "{name}"')
        except Exception as e:
            self.app.notify(f'Failed to add category: {e}', severity='error')

    @work()
    async def action_remove_category(self) -> None:
        from gtd.notion.client import remove_list_category

        if not self._notion_categories:
            self.app.notify('No categories to remove', severity='warning')
            return
        cat = await self.app.push_screen_wait(
            SelectModal('Remove Area', sorted(self._notion_categories))
        )
        if not bool(cat):
            return
        # Removing the option would orphan its items, so refuse outright.
        items = [e for e in self._entries if e.list_category == cat]
        if items:
            self.app.notify(
                f'"{cat}" still has {len(items)} item(s) — '
                f'move or drop them first',
                severity='warning',
            )
            return
        try:
            loop = asyncio.get_running_loop()
            await loop.run_in_executor(None, remove_list_category, cat)
            self._notion_categories = [
                c for c in self._notion_categories if c != cat
            ]
            await self._rebuild_list()
            self.app.notify(f'✓ Removed category "{cat}"')
        except Exception as e:
            self.app.notify(
                f'Failed to remove category: {e}', severity='error'
            )

    @work()
    async def action_rename_category(self) -> None:
        from gtd.notion.client import rename_list_category, update_page

        if not self._notion_categories:
            self.app.notify('No categories to rename', severity='warning')
            return
        old = await self.app.push_screen_wait(
            SelectModal('Rename which area?', sorted(self._notion_categories))
        )
        if not bool(old):
            return
        new = await self.app.push_screen_wait(
            InputModal('Rename area', 'New name', initial=old)
        )
        if not bool(new) or not new.strip() or new.strip() == old:
            return
        new = new.strip()
        if new in self._notion_categories:
            self.app.notify(f'"{new}" already exists', severity='warning')
            return
        try:
            loop = asyncio.get_running_loop()
            # Update schema
            await loop.run_in_executor(None, rename_list_category, old, new)
            # Update entries
            affected = [e for e in self._entries if e.list_category == old]
            for entry in affected:
                await loop.run_in_executor(
                    None,
                    functools.partial(
                        update_page,
                        entry.page_id,
                        {'List Category': {'select': {'name': new}}},
                    ),
                )
            self._notion_categories = [
                new if c == old else c for c in self._notion_categories
            ]
            self._load_entries()
            self.app.notify(
                f'✓ Renamed "{old}" → "{new}"'
                + (f' ({len(affected)} items updated)' if affected else '')
            )
        except Exception as e:
            self.app.notify(
                f'Failed to rename category: {e}', severity='error'
            )

    @work()
    async def action_filter_list(self) -> None:
        options = ['(All)', *self._all_categories()]
        choice = await self.app.push_screen_wait(
            SelectModal('Show which list?', options)
        )
        if choice is None:
            return
        self._list_filter = None if choice == '(All)' else choice
        await self._rebuild_list()


# Which calendar a block came from. Deliberately quiet -- it answers
# "can I move this?" without competing with the event itself.
_CAL_SOURCE_MARK = {
    '': '[dim]▫[/dim]',
    'work': '[blue]▪[/blue]',
}

_CAL_LOAD_COLOUR = {
    'light': 'green',
    'moderate': 'yellow',
    'heavy': 'red',
}

# A week is the horizon a weekly review works on; the past half exists so
# the "Review Calendar (Past & Upcoming)" step has a past to review.
CAL_DAYS_AHEAD = 7
CAL_DAYS_BEHIND = 7


def _fmt_time(moment: time) -> str:
    text = moment.strftime('%I:%M%p').lower().lstrip('0')
    return text.replace(':00', '')


def _cal_day_row(day: CalDay, *, today: date) -> str:
    """One line per day: how full it is, and the shape of the fullness."""
    name = day.date.strftime('%a %b %d')
    if day.date == today:
        name = f'[bold]{name}[/bold]'
    elif day.date < today:
        name = f'[dim]{name}[/dim]'

    count = len(day.events)
    colour = _CAL_LOAD_COLOUR[day.load]
    hours = f'[{colour}]{day.total_hours:.1f}h[/{colour}]'
    stats = f'{count}x {hours}' if count else '[dim]clear[/dim]'
    bar = gcal.busy_bar(day)
    return f'{name}  [dim]{bar}[/dim]  {stats}'


def _today_load_text(day: CalDay) -> str:
    """One line answering "is there room today?".

    Booked hours alone don't answer it — 4h booked as one block and 4h
    booked as eight scattered meetings are different days. So the gap
    comes along too.
    """
    colour = _CAL_LOAD_COLOUR[day.load]
    free = gcal.free_hours(day)
    head = (
        f'[{colour}]{day.total_hours:.1f}h booked[/{colour}], {free:.1f}h free'
    )
    gap = gcal.largest_gap(day)
    if gap is None:
        tail = '[red]no open time[/red]'
    else:
        span = f'{_fmt_time(gap[0])}-{_fmt_time(gap[1])}'
        tail = f'largest gap [green]{span}[/green]'
    return f'[bold]Today[/bold]  {head} — {tail}'


def _cal_entry_line(entry: ProjectEntry) -> str:
    icon = STATUS_ICONS.get(entry.status, '·')
    ctx = f'  [dim]{_literal(entry.context)}[/dim]' if entry.context else ''
    return f'  {icon} {_literal(entry.header.strip())}{ctx}'


def _entries_on(entries: list[ProjectEntry], day: date) -> list[ProjectEntry]:
    """Next steps whose due or follow-up date lands on this day."""
    stamp = day.isoformat()
    return [
        e
        for e in entries
        if stamp in {(e.due_date or '')[:10], (e.follow_up_date or '')[:10]}
    ]


def _render_cal_day_detail(
    day: CalDay,
    entries: list[ProjectEntry],
) -> str:
    """The day itself, then the holes in it, then what could fill them."""
    lines = [f'[bold]{day.date.strftime("%A, %B %d")}[/bold]', '']

    for title in day.all_day:
        lines.append(f'  [magenta]▪[/magenta] {title}')
    if day.all_day:
        lines.append('')

    if day.events:
        for event in day.events:
            start = _fmt_time(event.start.time())
            end = _fmt_time(event.end.time())
            when = f'{start}-{end}'
            place = event.location.split(',')[0]
            where = f'  [dim]{place}[/dim]' if place else ''
            mark = _CAL_SOURCE_MARK.get(event.source, _CAL_SOURCE_MARK[''])
            lines.append(
                f'  [cyan]{when:>13}[/cyan] {mark} {event.summary}{where}'
            )
        booked = f'{day.total_hours:.1f}h booked'
        colour = _CAL_LOAD_COLOUR[day.load]
        conflicts = (
            f', [red]{day.conflicts} overlap[/red]' if day.conflicts else ''
        )
        lines.append('')
        lines.append(f'  [{colour}]{booked}[/{colour}]{conflicts}')
        if any(e.source for e in day.events):
            work = _CAL_SOURCE_MARK['work']
            own = _CAL_SOURCE_MARK['']
            lines.append(f'  [dim]{work} work   {own} personal[/dim]')
    elif not day.all_day:
        lines.append('  [dim]Nothing scheduled.[/dim]')

    gaps = gcal.usable_gaps(day)
    lines.append('')
    lines.append('[bold]Open time[/bold]')
    if gaps:
        for gap_start, gap_end in gaps:
            span = f'{_fmt_time(gap_start)}-{_fmt_time(gap_end)}'
            lines.append(f'  [green]{span}[/green]')
    else:
        lines.append('  [dim]No usable gaps.[/dim]')

    lines.append('')
    lines.append('[bold]Due this day[/bold]')
    due = _entries_on(entries, day.date)
    if due:
        lines.extend(_cal_entry_line(e) for e in due)
    else:
        lines.append('  [dim]Nothing due.[/dim]')

    return '\n'.join(lines)


class CalDayListItem(ListItem):
    """One day in the calendar list."""

    def __init__(self, day: CalDay, *, today: date) -> None:
        super().__init__()
        self.day_date = day.date
        self._text = _cal_day_row(day, today=today)

    @override
    def compose(self) -> ComposeResult:
        yield Label(self._text, markup=True)


class CalendarContent(Vertical):
    """The week, and where the gaps in it are.

    Deliberately not a `BaseEntryContent` subclass: that base is built
    around a list of `ProjectEntry` and a Notion page id per row — notes
    loading, `complete_step`, `copy_context`. A calendar row is a day, so
    inheriting would mean overriding almost all of it and leaving actions
    that fire on nothing. It borrows the base's layout and element ids
    instead, which is what the app-level focus helpers actually query.
    """

    TITLE: ClassVar[str] = 'Calendar'

    DEFAULT_CSS = BaseEntryContent.DEFAULT_CSS.replace(
        'BaseEntryContent', 'CalendarContent'
    )

    def __init__(self) -> None:
        super().__init__()
        self._days: list[CalDay] = []
        self._entries: list[ProjectEntry] = []
        # Set when one source was readable and the other wasn't.
        self._partial_hint: str | None = None

    @override
    def compose(self) -> ComposeResult:
        with Vertical(id='entry-list-pane'):
            yield Static(self.TITLE, id='entry-list-header')
            yield LoadingIndicator(id='entry-loading')
            yield VimListView(id='entry-list')
        with DetailPane(id='entry-detail-pane'):
            yield Static('', id='entry-detail', markup=True)

    def on_mount(self) -> None:
        self._load_days()

    def _fetch(self) -> tuple[list[CalDay], list[ProjectEntry]]:
        """The window, plus the next steps that might fill its gaps.

        Raises `CalendarUnavailableError` when there is no calendar to
        read; the caller turns that into an empty state, never an error.
        """
        from gtd.notion.views import next_steps_entries

        events, hint = gcal.merged_events(
            days=CAL_DAYS_AHEAD, since_days=CAL_DAYS_BEHIND
        )
        self._partial_hint = hint
        start = date.today() - timedelta(days=CAL_DAYS_BEHIND)
        days = gcal.group_days(
            events, start=start, num_days=CAL_DAYS_BEHIND + CAL_DAYS_AHEAD
        )
        try:
            entries = next_steps_entries()
        except Exception:
            # A Notion outage should still leave the calendar readable.
            entries = []
        return days, entries

    @work(thread=True)
    def _load_days(self) -> None:
        try:
            days, entries = self._fetch()
        except gcal.CalendarUnavailableError as e:
            hint = e.hint
            self.app.call_from_thread(self._set_unavailable, hint)
            return
        except Exception as e:
            self.app.call_from_thread(self._set_unavailable, str(e))
            return
        self.app.call_from_thread(self._set_days, days, entries)

    def _hide_loading(self) -> None:
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = False

    def _set_unavailable(self, hint: str) -> None:
        """No calendar is a normal state, so it renders as advice."""
        self._days = []
        self._hide_loading()
        self.query_one('#entry-list-header', Static).update(
            f'{self.TITLE} — off'
        )
        self.query_one('#entry-detail', Static).update(f'[dim]{hint}[/dim]')

    async def _set_days(
        self,
        days: list[CalDay],
        entries: list[ProjectEntry],
    ) -> None:
        self._days = days
        self._entries = entries
        self._hide_loading()
        today = date.today()
        lv = self.query_one('#entry-list', VimListView)
        await repopulate(
            lv, (CalDayListItem(day, today=today) for day in days)
        )
        booked = sum(d.total_hours for d in days)
        partial = (
            '  [yellow]partial[/yellow]' if bool(self._partial_hint) else ''
        )
        self.query_one('#entry-list-header', Static).update(
            f'{self.TITLE}  [dim]({booked:.0f}h over {len(days)}d)[/dim]'
            f'{partial}'
        )
        for idx, day in enumerate(days):
            if day.date == today:
                lv.index = idx
                break
        self._update_detail()

    @on(ListView.Highlighted, '#entry-list')
    def on_list_highlighted(self) -> None:
        self._update_detail()

    def _current_day(self) -> CalDay | None:
        idx = self.query_one('#entry-list', VimListView).index
        if idx is None or idx >= len(self._days):
            return None
        return self._days[idx]

    def _update_detail(self) -> None:
        day = self._current_day()
        if day is None:
            return
        self.query_one('#entry-detail', Static).update(
            _render_cal_day_detail(day, self._entries)
        )

    def action_refresh(self) -> None:
        """Re-read the window — the app-level `R` lands here."""
        with contextlib.suppress(Exception):
            self.query_one('#entry-loading', LoadingIndicator).display = True
        self._load_days()


# `notify` takes a Literal, so the classifier has to promise one rather
# than a bare str.
_Severity = Literal['information', 'warning', 'error']


def _classify_network_error(
    err: BaseException,
) -> tuple[str, _Severity] | None:
    """(message, severity) for network errors; None means re-raise."""
    import click
    import httpx

    # Tarn's errors, and a wrong setting: plain text, safe to show.
    if isinstance(err, click.ClickException):
        return err.message, 'error'
    if isinstance(err, httpx.TimeoutException):
        return 'Notion timed out — try again', 'warning'
    if isinstance(err, httpx.RequestError):
        return f'Network error: {err}', 'error'
    return None


_TAB_LABELS: dict[str, str] = {
    'tab-next-steps': 'Next Steps',
    'tab-inbox': 'Inbox',
    'tab-waiting': 'Waiting For',
    'tab-snoozed': 'Incubation',
    'tab-recurring': 'Recurring',
    'tab-someday': 'Someday',
}


def _entry_canonical_tab(entry: ProjectEntry, today: str) -> str:
    from gtd.notion.views import is_deferred

    status = entry.status or ''
    if status == 'Current Project':
        if is_deferred(entry, today):
            return 'tab-snoozed'
        return 'tab-next-steps'
    if status == 'Waiting For':
        return 'tab-waiting'
    if status == 'Recurring':
        return 'tab-recurring'
    if status == 'Someday/Maybe':
        return 'tab-someday'
    return 'tab-inbox'


class GTDSearchProvider(Provider):
    """Fuzzy search across all GTD entries."""

    _entry_index: list[tuple[str, str, ProjectEntry]]

    @override
    async def startup(self) -> None:
        self._entry_index = []
        try:
            entries = await asyncio.to_thread(self._fetch_all_entries)
            today = datetime.now().date().isoformat()
            seen: set[str] = set()
            for entry in entries:
                if entry.page_id in seen:
                    continue
                seen.add(entry.page_id)
                tab_id = _entry_canonical_tab(entry, today)
                self._entry_index.append((tab_id, _TAB_LABELS[tab_id], entry))
        except Exception:  # noqa: S110
            pass

    @staticmethod
    def _fetch_all_entries() -> list[ProjectEntry]:
        from gtd.notion.views import searchable_entries

        return searchable_entries()

    @override
    async def search(self, query: str) -> Hits:
        matcher = self.matcher(query)

        for tab_id, tab_label, entry in self._entry_index:
            search_text = entry.header
            if entry.context:
                search_text += f' {entry.context}'
            if entry.next_step:
                search_text += f' {entry.next_step}'
            score = matcher.match(search_text)
            if score > 0:
                icon = STATUS_ICONS.get(entry.status or '', '·')
                ctx = f'  [{entry.context}]' if entry.context else ''
                yield Hit(
                    score,
                    matcher.highlight(f'{icon} {entry.header.strip()}'),
                    partial(self._navigate_entry, tab_id, entry.page_id),
                    help=f'{tab_label}{ctx}',
                )

    async def _navigate_entry(self, tab_id: str, page_id: str) -> None:
        tc = self.app.query_one('#tabs', TabbedContent)
        tc.active = tab_id
        await asyncio.sleep(0.05)
        with contextlib.suppress(Exception):
            pane = tc.query_one(f'#{tab_id}', TabPane)
            pane.query_one(BaseEntryContent).select_entry(page_id)


class GTDApp(App[None]):
    TITLE = 'GTD'
    SUB_TITLE = f'v{get_version()}'
    COMMANDS: ClassVar[set[type[Provider] | Callable[[], type[Provider]]]] = {
        GTDSearchProvider
    }
    ENABLE_COMMAND_PALETTE = True

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('ctrl+p', 'command_palette', show=False),
        Binding('/', 'command_palette', 'Search', show=True),
        # Nothing here is priority: Textual checks priority bindings from the
        # App down *through* modals, so a priority key fires even while a
        # modal (weekly review, confirm prompt…) is open. `q` quitting the app
        # mid-review was the painful one. Without priority these still resolve
        # normally on the main screen and stay out of modals' way.
        Binding('h', 'tab_left', '←'),
        Binding('j', 'focus_list', '↓', priority=False),
        Binding('k', 'focus_list_up', '↑', priority=False),
        Binding('G', 'focus_list_bottom', show=False, priority=False),
        Binding('l', 'tab_right', '→'),
        Binding('tab', 'tab_right', 'Switch Pane', priority=False),
        Binding('down', 'focus_list', show=False),
        Binding('C', 'capture', 'Capture'),
        Binding('R', 'refresh', 'Refresh'),
        Binding('q', 'quit', 'Quit'),
        Binding('escape', 'quit', show=False),
    ]

    DEFAULT_CSS = """
    GTDApp { background: $surface; }
    TabPane { padding: 0; }
    """

    @override
    def compose(self) -> ComposeResult:
        yield Header()
        with TabbedContent(id='tabs'):
            with TabPane('Next Steps', id='tab-next-steps'):
                yield NextStepsContent()
            with TabPane('Calendar', id='tab-calendar'):
                yield CalendarContent()
            with TabPane('Inbox', id='tab-inbox'):
                yield InboxContent()
            with TabPane('Projects', id='tab-projects'):
                yield ProjectsContent()
            with TabPane('Waiting For', id='tab-waiting'):
                yield WaitingForContent()
            with TabPane('Incubation', id='tab-snoozed'):
                yield SnoozedContent()
            with TabPane('Recurring', id='tab-recurring'):
                yield RecurringContent()
            with TabPane('Someday', id='tab-someday'):
                yield SomedayContent()
            with TabPane('Lists', id='tab-lists'):
                yield ListsContent()
        yield SplitFooter()

    @on(VimListView.FocusTabBar)
    def on_focus_tab_bar(self) -> None:
        self.query_one(Tabs).focus()

    @on(TabbedContent.TabActivated)
    def on_tab_activated(self, event: TabbedContent.TabActivated) -> None:
        with contextlib.suppress(Exception):
            pane = self.query_one(f'#{event.tab.id}', TabPane)
            pane.query_one(VimListView).focus()

    def action_focus_list(self) -> None:
        """Drop focus from tab bar back to active tab's list."""
        tc = self.query_one('#tabs', TabbedContent)
        with contextlib.suppress(Exception):
            pane = tc.query_one(f'#{tc.active}', TabPane)
            lv = pane.query_one(VimListView)
            lv.focus()
            lv.action_cursor_down()

    def action_focus_list_up(self) -> None:
        """Focus active tab's list and move up."""
        tc = self.query_one('#tabs', TabbedContent)
        with contextlib.suppress(Exception):
            pane = tc.query_one(f'#{tc.active}', TabPane)
            lv = pane.query_one(VimListView)
            lv.focus()
            lv.action_cursor_up()

    def action_focus_list_bottom(self) -> None:
        """Focus active tab's list and jump to the last item."""
        tc = self.query_one('#tabs', TabbedContent)
        with contextlib.suppress(Exception):
            pane = tc.query_one(f'#{tc.active}', TabPane)
            lv = pane.query_one(VimListView)
            lv.focus()
            lv.action_cursor_bottom()

    def action_capture(self) -> None:
        """Capture a new item — available from anywhere in the app."""
        tc = self.query_one('#tabs', TabbedContent)
        with contextlib.suppress(Exception):
            pane = tc.query_one(f'#{tc.active}', TabPane)
            pane.query_one(BaseEntryContent).action_capture()

    def action_refresh(self) -> None:
        """Reload the active tab's list."""
        tc = self.query_one('#tabs', TabbedContent)
        with contextlib.suppress(Exception):
            pane = tc.query_one(f'#{tc.active}', TabPane)
            with contextlib.suppress(Exception):
                pane.query_one(BaseEntryContent).action_refresh()
                return
            pane.query_one(ListsContent).action_refresh()

    def action_tab_right(self) -> None:
        tc = self.query_one('#tabs', TabbedContent)
        tab_ids = [p.id for p in tc.query(TabPane) if p.id is not None]
        if not tab_ids:
            return
        try:
            idx = tab_ids.index(tc.active)
            tc.active = tab_ids[(idx + 1) % len(tab_ids)]
        except (ValueError, KeyError):
            pass

    def action_tab_left(self) -> None:
        tc = self.query_one('#tabs', TabbedContent)
        tab_ids = [p.id for p in tc.query(TabPane) if p.id is not None]
        if not tab_ids:
            return
        try:
            idx = tab_ids.index(tc.active)
            tc.active = tab_ids[(idx - 1) % len(tab_ids)]
        except (ValueError, KeyError):
            pass

    @override
    def _handle_exception(self, error: Exception) -> None:
        from textual.worker import WorkerFailed

        if isinstance(error, WorkerFailed):
            classified = _classify_network_error(error.error)
            if classified:
                msg, severity = classified
                # The row may already show the change: most actions update the
                # list first and write in the background.
                self.notify(
                    f'{msg.rstrip(".")}. Recent changes may not be saved; '
                    'R to refresh',
                    severity=severity,
                )
                return
        super()._handle_exception(error)


def run_gtd_tui() -> None:
    """Launch the unified GTD TUI."""
    backend.check()
    GTDApp().run()
