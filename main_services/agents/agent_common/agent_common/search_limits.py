"""The time limits of the agent search tools, calculated from search_timeout_seconds.

The website calculates its route limits from the same value with the same rules
(`website/backend/src/db_utils/manticore_utils.rs`). The worker keeps a copy of these rules
in `tasks/P_agent/model_timeouts.py`, because the worker cannot import this package. The
three copies share one table of test inputs.
"""

from __future__ import annotations

import os
import re

SEARCH_TIMEOUT_ENV = "HOOVER4_SEARCH_TIMEOUT_SECONDS"
DEFAULT_SEARCH_SECONDS = 30
CLIENT_GRACE_SECONDS = 5
ROUTE_FLOOR_SECONDS = 30
SEARCH_ROUTE_FACTOR = 4
READ_MARGIN_SECONDS = 10
ACTIVITY_FLOOR_SECONDS = 300
CONNECT_ALLOWANCE_SECONDS = 30
PROCESSING_ALLOWANCE_SECONDS = 30
SEARCH_ROUTES = frozenset({"search/results", "search/facet_values", "search/histogram"})

_U64_MAX_TEXT = "18446744073709551615"
_DIGITS = re.compile(r"[0-9]+")
# The characters that Rust `str::trim` removes: the Unicode White_Space property. Python
# `str.strip()` also removes four C0 controls (U+001C to U+001F), which Rust keeps.
_RUST_WHITESPACE = (" \t\n\v\f\r\x85\xa0        "
                    "        　")


def parse_search_seconds(raw: str | None) -> int:
    """Read the value as the Rust parser does: an unsigned 64-bit integer, else 30, then 1 to 600."""
    if raw is None:
        return DEFAULT_SEARCH_SECONDS
    text = raw.strip(_RUST_WHITESPACE)
    if text.startswith("+"):
        text = text[1:]
    if not _DIGITS.fullmatch(text):
        return DEFAULT_SEARCH_SECONDS
    digits = text.lstrip("0") or "0"
    if len(digits) > 20 or (len(digits) == 20 and digits > _U64_MAX_TEXT):
        return DEFAULT_SEARCH_SECONDS
    return max(1, min(600, int(digits)))


def search_seconds() -> int:
    """The search timeout of this process, from `HOOVER4_SEARCH_TIMEOUT_SECONDS`."""
    return parse_search_seconds(os.getenv(SEARCH_TIMEOUT_ENV))


def route_seconds(route: str, s: int) -> int:
    """The limit of one website agent route, as the website sets it."""
    if route.strip("/") in SEARCH_ROUTES:
        return max(ROUTE_FLOOR_SECONDS, SEARCH_ROUTE_FACTOR * (s + CLIENT_GRACE_SECONDS))
    return max(ROUTE_FLOOR_SECONDS, s + CLIENT_GRACE_SECONDS)


def route_read_seconds(route: str, s: int) -> int:
    """The socket read limit of the collection server for one route: the route limit and 10 s."""
    return route_seconds(route, s) + READ_MARGIN_SECONDS


def tool_activity_seconds(s: int) -> int:
    """The start-to-close limit of one `tool_call` attempt: one search route read, 30 s for the
    connection and 30 s for processing, and never under 300 s."""
    search_read = route_read_seconds("search/histogram", s)
    return max(ACTIVITY_FLOOR_SECONDS, CONNECT_ALLOWANCE_SECONDS + search_read + PROCESSING_ALLOWANCE_SECONDS)
