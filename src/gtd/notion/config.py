"""Configuration management for GTD CLI."""

import json
import os
from pathlib import Path
from typing import Any

from gtd.untyped import text_or_none


CONFIG_DIR = Path.home() / '.config' / 'gtd'
CONFIG_PATH = CONFIG_DIR / 'config.json'


def load_config() -> dict[str, Any]:
    """Load config from file, returning empty dict if missing."""
    if not CONFIG_PATH.exists():
        return {}
    return json.loads(CONFIG_PATH.read_text())


def save_config(config: dict[str, Any]) -> None:
    """Save config for this user only: it can hold tokens and a host name.

    The mode is set on the open file before anything is written, so an older,
    looser file is never readable with the new contents in it.
    """
    CONFIG_PATH.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    CONFIG_PATH.parent.chmod(0o700)
    fd = os.open(CONFIG_PATH, os.O_WRONLY | os.O_CREAT, 0o600)
    with os.fdopen(fd, 'w') as f:
        os.fchmod(f.fileno(), 0o600)
        f.truncate()
        f.write(json.dumps(config, indent=2) + '\n')


def get_config_value(key: str) -> str | None:
    """Get a single text config value, or None if it is unset or not text."""
    return text_or_none(load_config().get(key))
