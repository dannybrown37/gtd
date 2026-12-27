"""Manage commands: mark done, defer, waiting for, notion dispatch."""

from typing import Any

from gtd.backend import rules
from gtd.notion.client import (
    build_property_update,
    complete_page,
    snooze_entry,
    update_page,
)
from gtd.notion.entries import (
    _edit_notes,
    _parse_date_input,
    list_entries,
    select_entry,
    show_triage,
)
from gtd.notion.log import _confirm_delete
from gtd.notion.schema import (
    WAITING_FOR_STATUS,
    default_waiting_for_follow_up,
)
from gtd.notion.triage import process_triage
from gtd.notion.views import entries_for_status
from gtd.ui import CancelAction, prompt_input


def mark_done() -> None:
    """Interactively select a Current Project to mark as done."""
    entries = entries_for_status('Current Project')

    if not entries:
        print('No current projects.')
        return

    entry = select_entry(entries, prompt='Mark done')
    if not entry:
        return

    if not _confirm_delete(entry, rules().done_question):
        print('  Cancelled.')
        return

    complete_page(entry.page_id)
    print(f'✓ "{entry.header}" → {rules().done_result}')


def defer_entry() -> None:
    """Set a follow-up date on a current project."""
    entries = entries_for_status('Current Project')

    if not entries:
        print('No current projects.')
        return

    entry = select_entry(entries, prompt='Defer')
    if not entry:
        return

    date_input = prompt_input(
        'Follow-up date (e.g. Monday, Jul 15, in 3 days): ',
    )
    if not bool(date_input):
        return

    date_str = _parse_date_input(date_input)
    if not bool(date_str):
        return

    snooze_entry(entry, date_str)
    print(f'✓ "{entry.header}" deferred until {date_str}')


def set_waiting_for() -> None:
    """Move a current project to Waiting For status."""
    entries = entries_for_status('Current Project')

    if not entries:
        print('No current projects.')
        return

    entry = select_entry(entries, prompt='Waiting For')
    if not entry:
        return

    waiting_on = prompt_input(
        'Who/what are you waiting on? '
        f'(current: {entry.next_step or "none"}): ',
    )
    if waiting_on is None:
        return

    default_follow_up = default_waiting_for_follow_up()
    followup = prompt_input(
        f'Follow-up date (blank for {default_follow_up}): ',
    )
    follow_up_date = (
        _parse_date_input(followup) if bool(followup) else default_follow_up
    )

    kwargs: dict[str, Any] = {'status': WAITING_FOR_STATUS}
    if waiting_on:
        kwargs['next_step'] = waiting_on
    if bool(follow_up_date):
        kwargs['follow_up_date'] = follow_up_date

    props = build_property_update(**kwargs)
    update_page(entry.page_id, props)
    msg = f'✓ "{entry.header.strip()}" → Waiting For'
    if bool(follow_up_date):
        msg += f' (follow up {follow_up_date})'
    print(msg)

    _edit_notes(entry)


def notion_command(args: list[str]) -> None:
    """Dispatch notion subcommands.

    Usage:
        pm notion             — list all entries grouped by status
        pm notion triage      — show items needing triage
        pm notion process     — interactively process triage items
        pm notion <context>   — filter by context name
        pm notion -v [...]    — verbose output (show details)
    """
    verbose = '-v' in args or '--verbose' in args
    args = [a for a in args if a not in ('-v', '--verbose')]

    if not args:
        list_entries(verbose=verbose)
    elif args[0] == 'triage':
        show_triage(verbose=verbose)
    elif args[0] == 'process':
        try:
            process_triage()
        except CancelAction:
            return
    elif args[0] == 'help':
        print(notion_command.__doc__)
    else:
        context = ' '.join(args)
        list_entries(context=context, verbose=verbose)
