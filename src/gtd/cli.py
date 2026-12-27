"""GTD CLI — David Allen's Getting Things Done powered by Notion."""

import os
import shutil
import sys

import click

from gtd.backend import BACKENDS
from gtd.ui import CancelAction


@click.group(invoke_without_command=True)
@click.version_option(package_name='gtd-tui')
@click.option('-v', '--verbose', is_flag=True, help='Show details')
@click.pass_context
def cli(ctx: click.Context, verbose: bool) -> None:
    """gtd — Getting Things Done CLI powered by Notion."""
    ctx.ensure_object(dict)
    ctx.obj['verbose'] = verbose

    if ctx.invoked_subcommand is None:
        from gtd.gtd_tui import run_gtd_tui

        run_gtd_tui()


@cli.command()
@click.option(
    '--upgrade',
    is_flag=True,
    help='Upgrade existing database schema',
)
def init(upgrade: bool) -> None:
    """Set up or upgrade the GTD Notion database."""
    from gtd.notion.init import init_database

    try:
        init_database(upgrade=upgrade)
    except CancelAction:
        return


@cli.command()
def triage() -> None:
    """Interactively process items needing triage."""
    from gtd.notion.triage import (
        process_triage,
    )

    try:
        process_triage()
    except CancelAction:
        return


@cli.command(name='filter')
@click.argument('context', nargs=-1, required=True)
@click.pass_context
def filter_context(ctx: click.Context, context: tuple[str, ...]) -> None:
    """Filter by context name (e.g. gtd filter Phone)."""
    from gtd.notion.entries import (
        list_entries,
    )

    context_str = ' '.join(context)
    list_entries(
        context=context_str,
        verbose=ctx.obj.get('verbose', False),
    )


@cli.command()
def today() -> None:
    """Show actionable items for today."""
    from gtd.notion.today import (
        list_today,
    )

    list_today()


@cli.command()
def snooze() -> None:
    """Snooze today's items until tomorrow."""
    from gtd.notion.today import (
        snooze_today,
    )

    try:
        snooze_today()
    except CancelAction:
        return


@cli.command()
def done() -> None:
    """Mark a current project as done (archives it)."""
    from gtd.notion.commands import (
        mark_done,
    )

    try:
        mark_done()
    except CancelAction:
        return


@cli.command()
def review() -> None:
    """Run the GTD weekly review ritual."""
    from gtd.notion.review import (
        weekly_review,
    )

    try:
        weekly_review()
    except CancelAction:
        return


@cli.command()
def update() -> None:
    """Update fields on an existing project."""
    from gtd.notion.entries import (
        update_entry,
    )

    try:
        update_entry()
    except CancelAction:
        return


@cli.command()
def defer() -> None:
    """Defer a project by setting a follow-up date."""
    from gtd.notion.commands import (
        defer_entry,
    )

    try:
        defer_entry()
    except CancelAction:
        return


@cli.command()
def someday() -> None:
    """Review Someday/Maybe items — keep, activate, or drop."""
    from gtd.notion.review import (
        review_someday,
    )

    try:
        review_someday()
    except CancelAction:
        return


@cli.command()
@click.argument('header', nargs=-1)
def capture(header: tuple[str, ...]) -> None:
    """Quick-capture an item to the GTD inbox.

    Examples:
        gtd capture Buy groceries
        gtd capture               (interactive prompt)
    """
    from gtd.notion.capture import capture_item

    try:
        capture_item(header=' '.join(header) if header else None)
    except CancelAction:
        return


@cli.group(invoke_without_command=True)
@click.pass_context
def areas(ctx: click.Context) -> None:
    """Manage Areas of Focus (Notion 'Area' select options)."""
    if ctx.invoked_subcommand is None:
        from gtd.notion.client import get_areas

        area_list = get_areas()
        if not area_list:
            click.echo('No horizons defined. Use: gtd areas add "Health"')
            return
        for i, name in enumerate(area_list, 1):
            click.echo(f'{i}. {name}')


@areas.command('add')
@click.argument('name')
def areas_add(name: str) -> None:
    """Add a new Area of Focus."""
    from gtd.backend import require_editable_options
    from gtd.notion.client import add_area, get_areas

    require_editable_options()
    if any(a.lower() == name.lower() for a in get_areas()):
        click.echo(f'Area "{name}" already exists.')
        return
    add_area(name)
    click.echo(f'Added: {name}')


@areas.command('remove')
@click.argument('name')
def areas_remove(name: str) -> None:
    """Remove an Area of Focus."""
    from gtd.backend import require_editable_options
    from gtd.notion.client import get_areas, remove_area

    require_editable_options()
    match = next((a for a in get_areas() if a.lower() == name.lower()), None)
    if match is None:
        click.echo(f'Area "{name}" not found.')
        return
    remove_area(match)
    click.echo(f'Removed: {match}')


@cli.group(invoke_without_command=True)
@click.pass_context
def contexts(ctx: click.Context) -> None:
    """Manage GTD contexts (Computer, Home, Phone, etc.)."""
    if ctx.invoked_subcommand is None:
        from gtd.notion.client import get_contexts

        context_list = sorted(get_contexts())
        if not context_list:
            click.echo('No contexts defined. Use: gtd contexts add "Home"')
            return
        for i, c in enumerate(context_list, 1):
            click.echo(f'{i}. {c}')


@contexts.command('add')
@click.argument('name')
def contexts_add(name: str) -> None:
    """Add a new context."""
    from gtd.backend import require_editable_options
    from gtd.notion.client import add_context, get_contexts

    require_editable_options()
    if name in get_contexts():
        click.echo(f'Context "{name}" already exists.')
        return
    add_context(name)
    click.echo(f'Added: {name}')


@contexts.command('remove')
@click.argument('name')
def contexts_remove(name: str) -> None:
    """Remove a context."""
    from gtd.backend import require_editable_options
    from gtd.notion.client import (
        get_contexts,
        remove_context,
    )

    require_editable_options()
    if name not in get_contexts():
        click.echo(f'Context "{name}" not found.')
        return
    remove_context(name)
    click.echo(f'Removed: {name}')


@contexts.command('rename')
@click.argument('old_name')
@click.argument('new_name')
def contexts_rename(old_name: str, new_name: str) -> None:
    """Rename a context and update all items with that context."""
    from gtd.backend import require_editable_options
    from gtd.notion.client import (
        get_contexts,
        query_database,
        rename_context,
    )

    require_editable_options()
    if old_name not in get_contexts():
        click.echo(f'Context "{old_name}" not found.')
        return
    if new_name in get_contexts():
        click.echo(f'Context "{new_name}" already exists.')
        return

    # Show how many items will be updated
    pages = query_database(
        filter_obj={'property': 'Context', 'select': {'equals': old_name}}
    )
    item_count = len(pages)

    rename_context(old_name, new_name)
    if item_count:
        click.echo(
            f'Renamed: {old_name} → {new_name} ({item_count} item'
            f'{"s" if item_count != 1 else ""} updated)'
        )
    else:
        click.echo(f'Renamed: {old_name} → {new_name}')


@cli.command()
def dump() -> None:
    """Rapid-fire brain dump — capture everything, triage later."""
    from gtd.notion.review import brain_dump

    try:
        brain_dump()
    except CancelAction:
        return


def _interactive_menu(verbose: bool) -> None:  # noqa: C901, PLR0912, PLR0915
    """Launch interactive fzf menu for GTD actions."""
    from gtd.notion.commands import (
        defer_entry,
        mark_done,
        set_waiting_for,
    )
    from gtd.notion.entries import (
        list_entries,
        update_entry,
    )
    from gtd.notion.review import (
        brain_dump,
        review_someday,
        weekly_review,
    )
    from gtd.notion.today import (
        list_today,
        snooze_today,
    )
    from gtd.notion.capture import (
        capture_item,
    )
    from gtd.notion.triage import (
        process_triage,
    )
    from gtd.ui import (
        fzf_on_a_list,
        pause,
    )

    if shutil.which('fzf') is None:
        click.echo(
            'Error: fzf is required but not found on PATH.\n'
            'Install it: https://github.com/junegunn/fzf#installation',
        )
        sys.exit(1)

    menu_items = [
        ('Do', 'Today'),
        ('Do', 'Snooze until tomorrow'),
        ('Do', 'Capture new item'),
        ('Do', 'Brain dump'),
        ('Do', 'Triage inbox'),
        ('Manage', 'Update project'),
        ('Manage', 'Defer project until date'),
        ('Manage', 'Waiting For'),
        ('Manage', 'Mark done (delete)'),
        ('Review', 'Weekly Review'),
        ('Review', 'Review Someday/Maybe'),
        ('View', 'View all projects'),
        ('View', 'Filter by context'),
    ]

    labels = [
        f'{i + 1:>2}. {cat:<10}{action}'
        for i, (cat, action) in enumerate(menu_items)
    ]
    label_to_action = {
        label.strip(): action
        for label, (_, action) in zip(
            labels,
            menu_items,
            strict=True,
        )
    }

    while True:
        try:
            selection = fzf_on_a_list(labels, prompt='GTD')
        except CancelAction:
            break
        if not bool(selection):
            break

        action = label_to_action.get(selection)
        if not bool(action):
            continue

        try:
            match action:
                case 'Today':
                    list_today()
                case 'Snooze until tomorrow':
                    snooze_today()
                case 'View all projects':
                    list_entries(verbose=verbose)
                    pause()
                case 'Triage inbox':
                    process_triage()
                case 'Capture new item':
                    capture_item()
                case 'Brain dump':
                    brain_dump()
                case 'Update project':
                    update_entry()
                case 'Defer project until date':
                    defer_entry()
                case 'Waiting For':
                    set_waiting_for()
                case 'Mark done (delete)':
                    mark_done()
                case 'Weekly Review':
                    weekly_review()
                case 'Review Someday/Maybe':
                    review_someday()
                case 'Filter by context':
                    from gtd.notion.client import (
                        get_select_options,
                    )

                    contexts = get_select_options('Context')
                    ctx = fzf_on_a_list(contexts, prompt='Context')
                    if bool(ctx):
                        list_entries(context=ctx, verbose=verbose)
                        pause()
                case _:
                    continue
        except CancelAction:
            continue


@cli.group(invoke_without_command=True)
@click.pass_context
def config(ctx: click.Context) -> None:
    """View or set GTD configuration."""
    if ctx.invoked_subcommand is None:
        from gtd.notion.config import load_config

        cfg = load_config()
        if not cfg:
            click.echo('No configuration set.')
            return
        for k, v in cfg.items():
            click.echo(f'{k}: {v}')


@config.command('notes-editor')
@click.argument('mode', type=click.Choice(['inline', 'external']))
def config_notes_editor(mode: str) -> None:
    """Set notes editor: inline (TUI TextArea) or external (uses $EDITOR)."""
    from gtd.notion.config import load_config, save_config

    cfg = load_config()
    cfg['notes_editor'] = mode
    save_config(cfg)
    click.echo(f'notes_editor → {mode}')


@config.command('backend')
@click.argument('name', required=False, type=click.Choice(BACKENDS))
@click.option(
    '--host',
    help='SSH host or alias of the machine that runs tarn, e.g. my-server.',
)
@click.pass_context
def config_backend(
    ctx: click.Context, name: str | None, host: str | None
) -> None:
    """Choose where your data lives: notion (default) or tarn over SSH.

    Setting tarn tests the connection first, and saves only if it works.

    \b
    Examples:
        gtd config backend tarn --host my-server
        gtd config backend notion
    """
    from gtd import backend
    from gtd.notion.config import save_config

    if name is None:
        click.echo(f'{ctx.get_help()}\n')
        click.echo(f'Now: {backend.current()}')
        return
    cfg = backend.stored_settings()
    cfg['backend'] = name
    asked = False
    if name == backend.TARN:
        from gtd.tarn.link import checked_host, link
        from gtd.tarn.store import fetch_entries

        host = host or backend.stored_tarn_host()
        if host is None:
            asked = True
            host = _ask_for_host()
        link.host = checked_host(host)
        count = len(fetch_entries())
        cfg['tarn_host'] = host
        click.echo(f'✓ Connected to tarn: {count} open items')
    save_config(cfg)
    click.echo(f'backend → {name}')
    if asked:
        click.echo(f'Run again with: gtd config backend {name} --host {host}')
    for env in (backend.BACKEND_ENV, backend.TARN_HOST_ENV):
        if os.environ.get(env, ''):
            click.echo(f'Note: {env} is set, and it wins over the file.')


def _ask_for_host() -> str:
    if not sys.stdin.isatty():
        msg = 'Not at a terminal, so pass --host my-server.'
        raise click.UsageError(msg)
    return click.prompt('SSH host that runs tarn', type=str).strip()


@cli.command()
@click.pass_context
def fzf(ctx: click.Context) -> None:
    """Launch the legacy fzf-based interactive GTD menu."""
    _interactive_menu(verbose=ctx.obj.get('verbose', False))


@cli.command()
def tui() -> None:
    """Launch the interactive GTD TUI."""
    from gtd.gtd_tui import run_gtd_tui

    run_gtd_tui()


@cli.command()
@click.option('--host', default='0.0.0.0', show_default=True)  # noqa: S104
@click.option('--port', default=8000, show_default=True)
@click.option('--reload', is_flag=True, help='Auto-reload (dev only)')
def api(host: str, port: int, reload: bool) -> None:
    """Start the GTD HTTP API server (requires: gtd-tui[api])."""
    from gtd.backend import refuse_tarn

    refuse_tarn('The gtd API and web app')
    try:
        from gtd.api import app
    except ImportError:
        click.echo(
            'flask not installed. Run: uv tool install "gtd-tui[api]"',
            err=True,
        )
        raise SystemExit(1)  # noqa: B904
    app.run(host=host, port=port, use_reloader=reload)


def main() -> None:
    """Entry point for gtd command."""
    cli()
