"""Shared Textual widgets and modals for the GTD TUI."""

from __future__ import annotations

from typing import ClassVar, TYPE_CHECKING, override

from textual import on
from textual.binding import Binding, BindingType
from textual.containers import Horizontal, ScrollableContainer, Vertical
from textual.message import Message
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Input,
    Label,
    ListItem,
    ListView,
    Static,
)

if TYPE_CHECKING:
    from collections.abc import Iterable

    from textual.app import ComposeResult
    from textual.events import Key


_MODAL_CSS = """
.modal-box {
    background: $surface;
    border: solid $accent;
    padding: 1 2;
    height: auto;
}
.modal-title {
    text-style: bold;
    margin-bottom: 1;
    height: auto;
    width: 1fr;
}
.modal-subtitle {
    color: $text-muted;
    margin-bottom: 1;
    height: auto;
    width: 1fr;
}
.field-label {
    margin-top: 1;
    color: $text-muted;
}
.modal-buttons {
    margin-top: 1;
    align-horizontal: right;
}
.modal-buttons Button {
    margin-left: 1;
}
"""


class InputModal(ModalScreen[str | None]):
    """Single text input modal."""

    DEFAULT_CSS = (
        _MODAL_CSS
        + """
    InputModal { align: center middle; }
    InputModal .modal-box { width: 60; }
    """
    )

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Cancel')
    ]

    def __init__(
        self,
        title: str,
        placeholder: str = '',
        initial: str = '',
        subtitle: str = '',
    ) -> None:
        super().__init__()
        self._title = title
        self._placeholder = placeholder
        self._initial = initial
        self._subtitle = subtitle

    @override
    def compose(self) -> ComposeResult:
        with Vertical(classes='modal-box'):
            yield Label(self._title, classes='modal-title')
            if self._subtitle:
                yield Label(self._subtitle, classes='modal-subtitle')
            yield Input(
                value=self._initial,
                placeholder=self._placeholder,
                id='the-input',
            )

    def on_mount(self) -> None:
        self.query_one('#the-input', Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Input.Submitted)
    def submitted(self) -> None:
        self.dismiss(self.query_one('#the-input', Input).value.strip())


class TwoFieldModal(ModalScreen[tuple[str, str] | None]):
    """Two-field input modal."""

    DEFAULT_CSS = (
        _MODAL_CSS
        + """
    TwoFieldModal { align: center middle; }
    TwoFieldModal .modal-box { width: 70; }
    """
    )

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Cancel', show=False)
    ]

    def __init__(
        self,
        title: str,
        label1: str,
        *,
        placeholder1: str = '',
        label2: str = '',
        placeholder2: str = '',
        initial1: str = '',
        initial2: str = '',
    ) -> None:
        super().__init__()
        self._title = title
        self._label1 = label1
        self._placeholder1 = placeholder1
        self._label2 = label2
        self._placeholder2 = placeholder2
        self._initial1 = initial1
        self._initial2 = initial2

    @override
    def compose(self) -> ComposeResult:
        with Vertical(classes='modal-box'):
            yield Label(self._title, classes='modal-title')
            yield Label(self._label1, classes='field-label')
            yield Input(
                value=self._initial1,
                placeholder=self._placeholder1,
                id='input1',
            )
            yield Label(self._label2, classes='field-label')
            yield Input(
                value=self._initial2,
                placeholder=self._placeholder2,
                id='input2',
            )
            with Horizontal(classes='modal-buttons'):
                yield Button('OK', variant='primary', id='ok')
                yield Button('Cancel', id='cancel')

    def on_mount(self) -> None:
        self.query_one('#input1', Input).focus()

    @on(Button.Pressed, '#ok')
    def confirm(self) -> None:
        v1 = self.query_one('#input1', Input).value.strip()
        v2 = self.query_one('#input2', Input).value.strip()
        self.dismiss((v1, v2) if v1 else None)

    @on(Button.Pressed, '#cancel')
    def action_cancel(self) -> None:
        self.dismiss(None)


class SelectModal(ModalScreen[str | None]):
    """Filterable selection modal.

    Filter mode (Input focused): type to filter, arrows navigate.
    Browse mode (ListView focused): j/k navigate, any printable char
    (except j/k) jumps back to Input. Tab toggles between modes.

    If allow_new=True, typing a value with no matches and pressing Enter
    creates a new option with that value. When it only matches part of
    another option, the last row offers it as a new one.
    """

    DEFAULT_CSS = (
        _MODAL_CSS
        + """
    SelectModal { align: center middle; }
    SelectModal .modal-box { width: 70; max-height: 35; }
    SelectModal Input { margin-bottom: 1; }
    SelectModal ListView {
        height: auto;
        max-height: 20;
        border: solid $panel;
    }
    SelectModal #new-hint { padding: 0 1; color: $text-muted; }
    """
    )

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Cancel'),
        Binding('down', 'cursor_down', show=False),
        Binding('up', 'cursor_up', show=False),
        Binding('j', 'cursor_down', show=False),
        Binding('k', 'cursor_up', show=False),
        Binding('tab', 'toggle_focus', show=False),
    ]

    def __init__(
        self,
        title: str,
        items: list[str],
        *,
        allow_new: bool = False,
        hidden_prefix: str | None = None,
    ) -> None:
        super().__init__()
        self._title = title
        self._all_items = items
        self._allow_new = allow_new
        self._hidden_prefix = hidden_prefix
        self._filtered = self._matching('')
        self._new_row: str | None = None

    def _matching(self, query: str) -> list[str]:
        """Items matching `query`, minus any hidden-prefix ones.

        `hidden_prefix` keeps a long tail of options (`@Person` contexts) out
        of the browse list without making them unreachable: type the prefix
        and they appear. They are only withheld while the query lacks it.
        """
        items = [i for i in self._all_items if query.lower() in i.lower()]
        if bool(self._hidden_prefix) and self._hidden_prefix not in query:
            items = [i for i in items if not i.startswith(self._hidden_prefix)]
        return items

    @override
    def compose(self) -> ComposeResult:
        placeholder = 'tab → filter'
        if bool(self._hidden_prefix):
            placeholder += f'  ·  {self._hidden_prefix} → people'
        with Vertical(classes='modal-box'):
            yield Label(self._title, classes='modal-title')
            yield Input(placeholder=placeholder, id='filter-input')
            yield ListView(
                *[ListItem(Label(item)) for item in self._filtered],
                id='select-list',
            )
            yield Static('', id='new-hint')

    def on_mount(self) -> None:
        lv = self.query_one('#select-list', ListView)
        if self._filtered:
            lv.index = 0
        lv.focus()
        self.query_one('#new-hint', Static).display = False

    @on(Input.Changed, '#filter-input')
    async def filter_changed(self, event: Input.Changed) -> None:
        self._filtered = self._matching(event.value)
        self._new_row = None
        typed = event.value.strip().casefold()
        exact = any(typed == item.casefold() for item in self._all_items)
        if self._allow_new and typed and self._filtered and not exact:
            self._new_row = f'+ New: "{event.value.strip()}"'
            self._filtered.append(self._new_row)
        lv = self.query_one('#select-list', ListView)
        hint = self.query_one('#new-hint', Static)
        await repopulate(
            lv,
            (
                ListItem(Label(item, markup=item != self._new_row))
                for item in self._filtered
            ),
        )
        if self._allow_new and event.value and not self._filtered:
            hint.update(f'↵ to create new: "{event.value}"')
            hint.display = True
            lv.display = False
        else:
            hint.display = False
            lv.display = True

    @on(Input.Submitted, '#filter-input')
    def input_submitted(self) -> None:
        inp = self.query_one('#filter-input', Input)
        if self._allow_new and inp.value and not self._filtered:
            self.dismiss(inp.value)
            return
        self._select_current()

    @on(ListView.Selected, '#select-list')
    def item_selected(self) -> None:
        self._select_current()

    def on_key(self, event: Key) -> None:
        lv = self.query_one('#select-list', ListView)
        inp = self.query_one('#filter-input', Input)
        nav_keys = ('j', 'k')
        # `is_printable` is already False when character is None, so the
        # explicit check changes nothing at runtime -- it is the half of
        # that guarantee the type checker can see.
        char = event.character
        browsing = lv.has_focus and event.is_printable and char is not None
        if browsing and char not in nav_keys:
            inp.focus()
            inp.value += char
            inp.cursor_position = len(inp.value)
            event.stop()

    def _select_current(self) -> None:
        lv = self.query_one('#select-list', ListView)
        idx = lv.index
        if idx is not None and idx < len(self._filtered):
            chosen = self._filtered[idx]
            if chosen == self._new_row:
                chosen = self.query_one('#filter-input', Input).value.strip()
            self.dismiss(chosen)

    def action_cursor_down(self) -> None:
        self.query_one('#select-list', ListView).action_cursor_down()

    def action_cursor_up(self) -> None:
        self.query_one('#select-list', ListView).action_cursor_up()

    def action_toggle_focus(self) -> None:
        lv = self.query_one('#select-list', ListView)
        inp = self.query_one('#filter-input', Input)
        if inp.has_focus:
            lv.focus()
        else:
            inp.focus()

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmModal(ModalScreen[bool]):
    """Yes/no confirmation modal."""

    DEFAULT_CSS = (
        _MODAL_CSS
        + """
    ConfirmModal { align: center middle; }
    ConfirmModal .modal-box { width: 60; border: solid $warning; }
    """
    )

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('escape', 'cancel', 'Cancel'),
        Binding('y', 'yes', show=False),
        Binding('n', 'cancel', show=False),
    ]

    def __init__(self, question: str) -> None:
        super().__init__()
        self._question = question

    @override
    def compose(self) -> ComposeResult:
        with Vertical(classes='modal-box'):
            yield Label(self._question, classes='modal-title')
            with Horizontal(classes='modal-buttons'):
                yield Button('Yes (y)', variant='warning', id='yes')
                yield Button('No (n/esc)', variant='primary', id='no')

    def on_mount(self) -> None:
        self.query_one('#no', Button).focus()

    def action_yes(self) -> None:
        self.dismiss(result=True)

    @on(Button.Pressed, '#yes')
    def yes(self) -> None:
        self.dismiss(result=True)

    @on(Button.Pressed, '#no')
    def action_cancel(self) -> None:
        self.dismiss(result=False)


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


async def repopulate(lv: ListView, items: Iterable[ListItem]) -> None:
    """Replace a ListView's items, highlighting the first selectable one.

    `clear()` only queues the DOM removal, so an index assigned in the same
    frame lands on the outgoing items and the incoming ones are left
    unhighlighted. Awaiting the clear keeps the highlight on the new content.
    """
    await lv.clear()
    lv.extend(items)
    lv.index = next(
        (i for i, child in enumerate(lv.children) if not child.disabled),
        None,
    )


def _nearest_enabled(lv: ListView, start: int) -> int | None:
    """Index of the first enabled item at or after `start`, else before it."""
    nodes = list(lv.children)
    if not nodes:
        return None
    for i in range(min(start, len(nodes) - 1), len(nodes)):
        if not nodes[i].disabled:
            return i
    for i in range(min(start, len(nodes)) - 1, -1, -1):
        if not nodes[i].disabled:
            return i
    return None


def remove_list_item(lv: ListView, item: ListItem) -> None:
    """Remove `item` from `lv`, keeping the highlight on a real item.

    `ListItem.remove()` leaves `ListView.index` untouched, so removing the
    highlighted item leaves the index pointing at whatever slides into its
    place without ever giving that widget the `-highlight` class: the list
    looks unhighlighted (only the focused ListView's background tint shows)
    even though actions still operate on the item. Mirrors the index fixup
    `ListView.pop` does, including its manual `watch_index` call for when
    the index number is unchanged but the widget behind it isn't.
    """

    async def _remove() -> None:
        # Resolved here, not at call time: back-to-back removals each queue
        # their own callback, so positions taken earlier can be stale.
        try:
            index = list(lv.children).index(item)
        except ValueError:
            return
        await item.remove()
        if lv.index is None:
            return
        if index < lv.index:
            lv.index -= 1
        elif index == lv.index:
            old_index = lv.index
            lv.index = _nearest_enabled(lv, index)
            if lv.index == old_index:
                lv.watch_index(old_index, lv.index)

    lv.call_next(_remove)


class VimListView(ListView):
    """ListView with j/k/G/gg vim-style navigation.

    Pressing k at the top posts FocusTabBar so the parent can send focus
    to the tab bar; j is handled normally by ListView.
    """

    class FocusTabBar(Message):
        """Posted when k is pressed at the top of the list."""

    BINDINGS: ClassVar[list[BindingType]] = [
        Binding('ctrl+p', 'cursor_up', show=False),
        Binding('j', 'cursor_down', show=False),
        Binding('k', 'cursor_up_or_tabs', show=False),
        Binding('up', 'cursor_up_or_tabs', show=False),
        Binding('G', 'cursor_bottom', show=False),
        Binding('g', 'cursor_top_pending', show=False),
    ]

    _awaiting_second_g: bool = False

    def enabled_indices(self) -> list[int]:
        return [i for i, child in enumerate(self._nodes) if not child.disabled]

    def on_key(self, event: Key) -> None:
        if event.key != 'g':
            self._awaiting_second_g = False

    def action_cursor_up_or_tabs(self) -> None:
        enabled = self.enabled_indices()
        first_enabled = enabled[0] if enabled else 0
        if self.index is None or self.index <= first_enabled:
            self.post_message(self.FocusTabBar())
        else:
            self.action_cursor_up()

    def action_cursor_bottom(self) -> None:
        self._awaiting_second_g = False
        if enabled := self.enabled_indices():
            self.index = enabled[-1]

    def action_cursor_top_pending(self) -> None:
        if not self._awaiting_second_g:
            self._awaiting_second_g = True
            return
        self._awaiting_second_g = False
        if enabled := self.enabled_indices():
            self.index = enabled[0]
