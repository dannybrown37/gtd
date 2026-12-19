"""Narrowing for values read out of JSON, which carries no types."""


def text_or_none(value: object) -> str | None:
    return value if isinstance(value, str) else None
