"""The limit table of `agent_common.search_limits`. The same table is in
`website/backend/src/db_utils/manticore_utils.rs` and
`processing/tests/unit/test_model_timeouts.py`, and the three change in one patch."""

import pytest

from agent_common import search_limits as sl

# input, S, short route, search route, search read, activity, worker read
TABLE = [
    (None, 30, 35, 140, 150, 300, 310),
    ("", 30, 35, 140, 150, 300, 310),
    ("abc", 30, 35, 140, 150, 300, 310),
    ("-1", 30, 35, 140, 150, 300, 310),
    ("0", 1, 30, 30, 40, 300, 310),
    ("1", 1, 30, 30, 40, 300, 310),
    (" 30 ", 30, 35, 140, 150, 300, 310),
    ("+45", 45, 50, 200, 210, 300, 310),
    ("120", 120, 125, 500, 510, 570, 580),
    ("600", 600, 605, 2420, 2430, 2490, 2500),
    ("601", 600, 605, 2420, 2430, 2490, 2500),
    ("18446744073709551616", 30, 35, 140, 150, 300, 310),
    ("18446744073709551615", 600, 605, 2420, 2430, 2490, 2500),
    ("1_000", 30, 35, 140, 150, 300, 310),
    ("9" * 5000, 30, 35, 140, 150, 300, 310),
    ("0" * 5000, 1, 30, 30, 40, 300, 310),
    ("00045", 45, 50, 200, 210, 300, 310),
    ("４５", 30, 35, 140, 150, 300, 310),
    ("\x1c45\x1c", 30, 35, 140, 150, 300, 310),
]


@pytest.mark.parametrize("raw, s, short, search, read, activity, worker_read", TABLE)
def test_the_limits_follow_the_search_timeout(raw, s, short, search, read, activity, worker_read):
    assert sl.parse_search_seconds(raw) == s
    assert sl.route_seconds("documents/metadata", s) == short
    assert sl.route_seconds("search/histogram", s) == search
    assert sl.route_seconds("/search/results", s) == search
    assert sl.route_read_seconds("search/facet_values", s) == read
    assert sl.route_read_seconds("documents/metadata", s) == short + 10
    assert sl.tool_activity_seconds(s) == activity
    assert activity + 10 == worker_read


def test_the_process_value_comes_from_the_environment(monkeypatch):
    monkeypatch.setenv(sl.SEARCH_TIMEOUT_ENV, "120")
    assert sl.search_seconds() == 120
    monkeypatch.delenv(sl.SEARCH_TIMEOUT_ENV)
    assert sl.search_seconds() == 30
