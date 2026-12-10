"""Small shared helpers: timestamps, dotted paths, strict JSON typing."""
from __future__ import annotations

import re
from datetime import date, datetime

TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+06:00$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class _Missing:
    __slots__ = ()

    def __repr__(self) -> str:  # pragma: no cover
        return "MISSING"


MISSING = _Missing()


def parse_ts(value) -> int | None:
    """Epoch seconds for a 'YYYY-MM-DDTHH:MM:SS+06:00' string, else None."""
    if not isinstance(value, str) or not TS_RE.match(value):
        return None
    try:
        return int(datetime.fromisoformat(value).timestamp())
    except ValueError:
        return None


def parse_date(value) -> date | None:
    if not isinstance(value, str) or not DATE_RE.match(value):
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def dhaka_date(ts: str) -> date:
    # Timestamps are always +06:00, so the local date is the first 10 chars.
    return date.fromisoformat(ts[:10])


def dhaka_hour(ts: str) -> int:
    return int(ts[11:13])


def get_path(obj, path: str):
    """Dotted path lookup. Absent or null -> MISSING."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict) or part not in cur:
            return MISSING
        cur = cur[part]
    return MISSING if cur is None else cur


def is_int(x) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def jtype(x) -> str:
    """JSON type name; booleans are not numbers."""
    if isinstance(x, bool):
        return "bool"
    if isinstance(x, int):
        return "int"
    if isinstance(x, float):
        return "float"
    if isinstance(x, str):
        return "str"
    if isinstance(x, list):
        return "list"
    if isinstance(x, dict):
        return "dict"
    return "null"


def same(a, b) -> bool:
    """Strict JSON equality: same type and same value."""
    return jtype(a) == jtype(b) and a == b
