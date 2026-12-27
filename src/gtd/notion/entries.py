"""Entry listing, selection, and field editing."""

import contextlib
import json as json_mod
import sys
import tempfile
from collections.abc import Generator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from dateutil import parser as dateparser


__all__ = [
    'list_entries',
    'select_entry',
    'show_triage',
    'update_entry',
    'update_entry_by_ref',
]

from gtd.backend import rules, switched
from gtd.clipboard import copy_text
from gtd.notion.client import (
    build_property_update,
    get_page_body,
    get_select_options,
    replace_page_body,
    update_page,
)
from gtd.notion.display import format_entry_list
from gtd.notion.models import ProjectEntry
from gtd.notion.schema import STATUSES
from gtd.notion.views import fetch_entries
from gtd.ui import edit_text, fzf_on_a_list, prompt_input


ADD_NEW = '[+ Add new]'

_RELATIVE_DAYS = {
    'today': 0,
    'tomorrow': 1,
    'yesterday': -1,
}


def _parse_date_input(raw: str) -> str | None:
    """Parse a date string, returning YYYY-MM-DD or None."""
    lowered = raw.lower().strip()
    if lowered in _RELATIVE_DAYS:
        result = datetime.now() + timedelta(days=_RELATIVE_DAYS[lowered])
        return result.strftime('%Y-%m-%d')
    try:
        parsed = dateparser.parse(raw, fuzzy=True)
    except (ValueError, OverflowError):
        parsed = None
    if parsed:
        return parsed.strftime('%Y-%m-%d')
    print(f'  Could not parse "{raw}", skipping.')
    return None


def _entry_preview_text(
    entry: ProjectEntry,
    body: str = '',
) -> str:
    """Build a preview string for an entry."""
    lines = [
        f'── {entry.header.strip()} ──',
        '',
        f'Status:    {entry.status}',
        f'Context:   {entry.context or "(none)"}',
        f'Next step: {entry.next_step or "(none)"}',
        f'Success condition: {entry.success_condition or "(none)"}',
        f'Due:       {entry.due_date or "(none)"}',
        f'Follow-up: {entry.follow_up_date or "(none)"}',
    ]
    if body:
        lines.append('')
        lines.append('── Notes ──')
        for line in body.split('\n'):
            lines.append(f'  {line}')
    return '\n'.join(lines)


@switched('store')
@contextlib.contextmanager
def entry_preview(
    entries: list[ProjectEntry], *, include_body: bool
) -> Generator[str]:
    """An fzf preview command that shows the highlighted entry."""
    preview_data = {
        e.header.strip(): {
            'props': _entry_preview_text(e),
            'page_id': e.page_id if include_body else None,
            'body': None,
        }
        for e in entries
    }

    fd, data_path = tempfile.mkstemp(suffix='.json')
    with open(fd, 'w') as f:  # noqa: PTH123
        f.write(json_mod.dumps(preview_data))

    fd2, script_path = tempfile.mkstemp(suffix='.py')
    with open(fd2, 'w') as f:  # noqa: PTH123
        f.write(
            'import json, sys, os, fcntl\n'
            f'DATA = "{data_path}"\n'
            'key = sys.argv[1]\n'
            'with open(DATA) as f:\n'
            '    fcntl.flock(f, fcntl.LOCK_SH)\n'
            '    d = json.load(f)\n'
            'entry = d.get(key, {})\n'
            'if not entry:\n'
            '    sys.exit(0)\n'
            'print(entry["props"])\n'
            'page_id = entry.get("page_id")\n'
            'if not page_id:\n'
            '    sys.exit(0)\n'
            'body = entry.get("body")\n'
            'if body is None:\n'
            '    import httpx\n'
            '    token = os.environ.get("NOTION_NOTES_TOKEN", "")\n'
            '    url = f"https://api.notion.com/v1/blocks/{page_id}'
            '/children"\n'
            '    h = {"Authorization": f"Bearer {token}",'
            ' "Notion-Version": "2022-06-28"}\n'
            '    prefixes = {"paragraph": "", '
            '"bulleted_list_item": "• ",'
            ' "numbered_list_item": "· ",'
            ' "to_do": "☐ "}\n'
            '    try:\n'
            '        resp = httpx.get(url, headers=h)\n'
            '        blocks = resp.json().get("results", [])\n'
            '        lines = []\n'
            '        for b in blocks:\n'
            '            bt = b["type"]\n'
            '            if bt in prefixes:\n'
            '                texts = b[bt].get("rich_text", [])\n'
            '                c = " ".join('
            't["plain_text"] for t in texts).strip()\n'
            '                if c:\n'
            '                    lines.append(prefixes[bt] + c)\n'
            '        body = chr(10).join(lines)\n'
            '    except Exception:\n'
            '        body = ""\n'
            '    d[key]["body"] = body\n'
            '    with open(DATA, "w") as f:\n'
            '        fcntl.flock(f, fcntl.LOCK_EX)\n'
            '        json.dump(d, f)\n'
            'if body and body.strip():\n'
            '    print()\n'
            '    print("── Notes ──")\n'
            '    for line in body.split(chr(10)):\n'
            '        print(f"  {line}")\n',
        )

    try:
        yield f'{sys.executable} {script_path} {{}}'
    finally:
        Path(data_path).unlink(missing_ok=True)
        Path(script_path).unlink(missing_ok=True)


def select_entry(
    entries: list[ProjectEntry],
    *,
    prompt: str = 'Select',
    include_body: bool = True,
) -> ProjectEntry | None:
    """Show an fzf picker with preview for a list of entries."""
    if not entries:
        return None

    entry_map = {e.header.strip(): e for e in entries}
    headers = list(entry_map.keys())

    with entry_preview(entries, include_body=include_body) as preview:
        selection = fzf_on_a_list(headers, prompt=prompt, preview=preview)

    if not bool(selection):
        return None
    return entry_map[selection]


def _pick_option(options: list[str], prompt: str) -> str | None:
    """Pick a context, area or category, or type a new one.

    Where the options are a stored list, new ones are added to it elsewhere.
    """
    if rules().options_editable:
        return fzf_on_a_list(options, prompt=prompt)
    picked = fzf_on_a_list([*options, ADD_NEW], prompt=prompt)
    if picked == ADD_NEW:
        return prompt_input('New name: ') or None
    return picked


def _edit_notes(entry: ProjectEntry) -> None:
    """Open the editor to edit a page's notes."""
    body = get_page_body(entry.page_id)
    new_body = edit_text(body)
    if new_body != body:
        try:
            replace_page_body(entry.page_id, new_body, was=body)
        except Exception:
            # The editor's file is gone, so this is the last copy.
            if copy_text(new_body):
                print('  Notes not saved. Your text is on the clipboard.')
            else:
                print(f'  Notes not saved. Your text:\n\n{new_body}\n')
            raise
        print(f'  ✓ Notes updated for "{entry.header.strip()}"')
    else:
        print('  (no changes)')


def _collect_field_updates(  # noqa: C901, PLR0912
    entry: ProjectEntry,
    fields: list[str],
) -> dict[str, Any]:
    """Prompt for updated values for the selected fields."""
    kwargs: dict[str, Any] = {}

    if 'Name' in fields:
        new_name = prompt_input(
            f'Name (current: {entry.header.strip()}): ',
        )
        if new_name is not None:
            kwargs['name'] = new_name

    if 'Next actionable step' in fields:
        step = prompt_input(
            f'Next step (current: {entry.next_step or "none"}): ',
        )
        if step is not None:
            kwargs['next_step'] = step

    if 'Success condition' in fields:
        outcome = prompt_input(
            'Success condition'
            f' (current: {entry.success_condition or "none"}): ',
        )
        if outcome is not None:
            kwargs['success_condition'] = outcome

    if 'Context' in fields:
        contexts = get_select_options('Context')
        ctx = _pick_option(contexts, f'"{entry.header}" → Context')
        if bool(ctx):
            kwargs['context'] = ctx

    if 'Status' in fields:
        status = fzf_on_a_list(
            STATUSES,
            prompt=f'"{entry.header}" → Status',
        )
        if bool(status):
            kwargs['status'] = status
            if status == 'Waiting For':
                waiting_on = prompt_input(
                    'Who/what are you waiting on? '
                    f'(current: {entry.next_step or "none"}): ',
                )
                if waiting_on is not None:
                    kwargs['next_step'] = waiting_on
                followup = prompt_input(
                    'Follow-up date (e.g. Friday, in 3 days): ',
                )
                if bool(followup):
                    parsed = _parse_date_input(followup)
                    if bool(parsed):
                        kwargs['follow_up_date'] = parsed

    if 'Due date' in fields:
        due = prompt_input(
            'Due date (blank to clear, e.g. Jul 15): ',
        )
        if due is not None:
            if due == '':
                kwargs['due_date'] = ''
            else:
                result = _parse_date_input(due)
                if bool(result):
                    kwargs['due_date'] = result

    if 'Follow-up date' in fields:
        fup = prompt_input('Follow-up date (blank to clear): ')
        if fup is not None:
            if fup == '':
                kwargs['follow_up_date'] = ''
            else:
                result = _parse_date_input(fup)
                if bool(result):
                    kwargs['follow_up_date'] = result

    return kwargs


def _edit_entry_fields(entry: ProjectEntry) -> None:
    """Prompt for field edits and push to Notion."""
    body = get_page_body(entry.page_id)
    preview = _entry_preview_text(entry, body)

    fields = fzf_on_a_list(
        [
            'Name',
            'Next actionable step',
            'Success condition',
            'Edit notes',
            'Context',
            'Status',
            'Due date',
            'Follow-up date',
        ],
        multiple=True,
        prompt=f'"{entry.header.strip()}" → Edit fields',
        preview_text=preview,
    )
    if not bool(fields):
        return

    if 'Edit notes' in fields:
        _edit_notes(entry)

    prop_fields = [f for f in fields if f != 'Edit notes']
    if not prop_fields:
        return

    kwargs = _collect_field_updates(entry, prop_fields)
    if not kwargs:
        return

    props = build_property_update(**kwargs)
    update_page(entry.page_id, props)
    print(f'  ✓ "{entry.header.strip()}" updated')


def update_entry() -> None:
    """Interactively update fields on an existing project."""
    active_statuses = [
        s for s in get_select_options('Status') if s != 'Triage'
    ]
    if not active_statuses:
        print('No statuses configured.')
        return

    found = fetch_entries(
        {
            'or': [
                {'property': 'Status', 'select': {'equals': s}}
                for s in active_statuses
            ],
        },
    )
    entries = [e for e in found if e.status in active_statuses]

    if not entries:
        print('No projects to update.')
        return

    entry = select_entry(entries, prompt='Update')
    if not entry:
        return

    _edit_entry_fields(entry)


def update_entry_by_ref(entry: ProjectEntry) -> None:
    """Update fields on a specific entry (no picker)."""
    _edit_entry_fields(entry)


def list_entries(
    *,
    status: str | None = None,
    context: str | None = None,
    verbose: bool = False,
) -> None:
    """List entries from the GTD Projects table."""
    filter_conditions = []
    if bool(status):
        filter_conditions.append(
            {
                'property': 'Status',
                'select': {'equals': status},
            }
        )
    if bool(context):
        filter_conditions.append(
            {
                'property': 'Context',
                'select': {'equals': context},
            }
        )

    filter_obj: dict[str, Any] | None = None
    if len(filter_conditions) == 1:
        filter_obj = filter_conditions[0]
    elif len(filter_conditions) > 1:
        filter_obj = {'and': filter_conditions}

    entries = [
        e
        for e in fetch_entries(filter_obj)
        if (not bool(status) or e.status == status)
        and (not bool(context) or e.context == context)
    ]

    if not bool(status):
        for s in STATUSES:
            group = [e for e in entries if e.status == s]
            if group:
                print(f'\n── {s} ({len(group)}) ──')
                print(format_entry_list(group, verbose=verbose))
        print()
    else:
        print(f'\n── {status} ({len(entries)}) ──')
        print(format_entry_list(entries, verbose=verbose))
        print()


def show_triage(*, verbose: bool = False) -> None:
    """Show items in Triage status."""
    list_entries(status='Triage', verbose=verbose)
