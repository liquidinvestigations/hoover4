"""Thin ClickHouse and Manticore clients for the collection search MCP server.

Both databases are talked to over plain HTTP rather than through a driver: the queries
here are a handful of SELECTs, and an HTTP call keeps the container small and its
dependency surface tiny (this image should not need to be rebuilt every time a driver
bumps a major version).
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from typing import Any, Callable, NamedTuple, TypeVar

import requests

from agent_common import storage_identity

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = float(os.getenv("BACKEND_TIMEOUT_SECONDS", "30"))

# The database and table names come from agent_common/storage_identity.py.
GLOBAL_DB = storage_identity.global_database()


def collection_db(collectionname: str) -> str:
    """The ClickHouse database holding one collection's data."""
    return storage_identity.collection_database(collectionname)


def physical_table(logical: str) -> str:
    """The Manticore table of a logical name such as ``<shard>_pages``."""
    return storage_identity.manticore_table(logical)


def _clickhouse_url() -> str:
    return os.getenv("CLICKHOUSE_URL", "http://clickhouse:8123").rstrip("/")


def _manticore_url() -> str:
    return os.getenv("MANTICORE_URL", "http://manticore:9308").rstrip("/")


def _manticore_vectors_url() -> str:
    return os.getenv("MANTICORE_VECTORS_URL", "").rstrip("/")


def clickhouse_query(sql: str, database: str, params: dict[str, Any] | None = None) -> list[dict]:
    """Run a SELECT and return rows as dicts.

    Uses `JSONEachRow` rather than TSV so column types survive the round trip, and
    ClickHouse's own `param_*` mechanism for values so nothing is string-interpolated
    into the query.
    """
    query_params = {
        "database": database, "async_insert": 1, "wait_for_async_insert": 1,
        "user": storage_identity.setting("clickhouse_user"),
        "password": storage_identity.setting("clickhouse_password"),
        "default_format": "JSONEachRow",
    }
    for key, value in (params or {}).items():
        query_params[f"param_{key}"] = value

    response = requests.post(
        _clickhouse_url(), params=query_params, data=sql.encode(), timeout=DEFAULT_TIMEOUT
    )
    if response.status_code != 200:
        raise RuntimeError(f"ClickHouse error {response.status_code}: {response.text[:400]}")

    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


def manticore_query(sql: str) -> list[dict]:
    """Run one Manticore SQL statement over the HTTP endpoint and return its rows.

    Manticore's `/sql?mode=raw` returns a list with a single result object; an empty
    result set still carries an `error` field, which is checked here so a broken query
    surfaces as an exception instead of silently returning nothing.
    """
    return _manticore_query(_manticore_url(), sql)


def manticore_vectors_query(sql: str) -> list[dict]:
    """Run one KNN statement on the vectors endpoint.

    A missing endpoint is an unavailable vector ranking.  It never routes a vectors
    table to the text endpoint.
    """
    url = _manticore_vectors_url()
    if not url:
        raise RuntimeError("MANTICORE_VECTORS_URL is not configured")
    return _manticore_query(url, sql)


def manticore_search_timeout_seconds() -> int:
    """Return the configured shard search budget."""
    try:
        return max(1, min(600, int(os.getenv("HOOVER4_SEARCH_TIMEOUT_SECONDS", "30"))))
    except ValueError:
        return 30


def manticore_query_options(max_matches: int, *, pages: bool = True) -> str:
    """Return the configured search budget and page expansion limit."""
    seconds = manticore_search_timeout_seconds()
    options = f"OPTION max_matches={max_matches},max_query_time={seconds * 1000}"
    try:
        expansion = int(os.getenv("HOOVER4_MANTICORE_EXPANSION_LIMIT", "0"))
    except ValueError:
        expansion = 0
    if pages and expansion > 0:
        options += f",expansion_limit={expansion}"
    return options


#: Attempts one search call gets before the search that needs it fails. The website
#: search fan-out uses the same count and the same waits.
SEARCH_ATTEMPTS = 3
RETRY_WAITS_SECONDS = (0.25, 1.0)

T = TypeVar("T")


class ManticoreRefused(RuntimeError):
    """Manticore answered and refused the statement. Another attempt fails the same way."""


def with_retries(label: str, call: Callable[[], T]) -> T:
    """Run `call` until it succeeds or uses `SEARCH_ATTEMPTS`, and raise the last error.

    A refused statement and a timeout are raised at once. The first fails the same way
    each time, and the second already used the whole search budget.
    """
    for attempt in range(1, SEARCH_ATTEMPTS + 1):
        try:
            return call()
        except (ManticoreRefused, requests.Timeout):
            raise
        except Exception as exc:  # noqa: BLE001 - a transport or datastore failure can pass
            if attempt == SEARCH_ATTEMPTS:
                raise
            log.warning("%s: attempt %d failed, retrying: %s", label, attempt, exc)
            time.sleep(RETRY_WAITS_SECONDS[attempt - 1])
    raise AssertionError("unreachable")


def _manticore_query(url: str, sql: str) -> list[dict]:
    """Run one Manticore SQL statement against one selected endpoint."""
    response = requests.post(
        f"{url}/sql",
        params={"mode": "raw"},
        auth=(storage_identity.setting("manticore_user"), storage_identity.setting("manticore_password")),
        data={"query": sql},
        timeout=manticore_search_timeout_seconds() + 5,
    )
    if response.status_code != 200:
        message = f"Manticore error {response.status_code}: {response.text[:400]}"
        if response.status_code < 500 and response.status_code not in (401, 403):
            raise ManticoreRefused(message)
        raise RuntimeError(message)

    payload = response.json()
    if isinstance(payload, list):
        payload = payload[0] if payload else {}
    if payload.get("error"):
        raise ManticoreRefused(f"Manticore query failed: {payload['error']}")
    warning = str(payload.get("warning") or "")
    if payload.get("timed_out") or any(
        marker in warning.casefold()
        for marker in ("max_query_time", "query time exceeded", "timed out", "query timedout")
    ):
        raise requests.Timeout(f"Manticore stopped the query before completion: {warning}")
    return payload.get("data", [])


def escape_manticore_string(value: str) -> str:
    """Escape a value for a single-quoted Manticore SQL string literal.

    Manticore has no parameter binding over the HTTP SQL endpoint, so this is the only
    barrier between user text and the query. Backslash first, then the quote and the
    NUL byte. The other order would escape the backslashes that the later passes add. A
    raw NUL byte is a syntax error in Manticore, and ``\\0`` is accepted.
    """
    return value.replace("\\", "\\\\").replace("'", "\\'").replace("\0", "\\0")


#: The only full-text field in a shard pages table. Everything else in the schema
#: (`collection_dataset`, `file_hash`, `extracted_by`, `page_id`, `ner_*`) is an
#: attribute, so it belongs in WHERE, not in MATCH(). A `@field` naming anything else is
#: a hard 500 from Manticore: `no field 'title' found in schema`.
FULLTEXT_FIELDS = frozenset({"page_text"})

#: Manticore's boolean/proximity keywords. They are not search terms, so they do not
#: count when deciding whether a query has anything positive to match on.
_MATCH_KEYWORDS = frozenset(
    {"AND", "OR", "NOT", "MAYBE", "NEAR", "NOTNEAR", "SENTENCE", "PARAGRAPH", "ZONE", "ZONESPAN"}
)

#: `@field`, `@!field`, `@(a,b)` or `@*`, the field-prefix operator in all its spellings.
_FIELD_OPERATOR_RE = re.compile(r"@(!?)(\*|\(([^)]*)\)|\w+)")


class MatchQueryError(ValueError):
    """A `MATCH()` expression that cannot be repaired into something searchable."""


class PreparedMatch(NamedTuple):
    """The result of turning free text into a `MATCH()` expression.

    `expr` is escaped and ready to interpolate into a single-quoted Manticore string
    literal, and is `""` when the query was unusable. `error` explains why in words the
    model can act on, and `repairs` lists what was silently fixed so the tool can tell it
    what its query became.
    """

    expr: str
    error: str | None = None
    repairs: tuple[str, ...] = ()


def _boolean_word_tokens(query: str) -> list[tuple[int, int]]:
    """Split a query into tokens for :func:`_rewrite_boolean_words`, as `(start, end)`.

    Whitespace separates tokens, `(` and `)` outside quotes are tokens of their own, and
    a quoted run, closed or not, stays inside the token that holds it.
    """
    tokens: list[tuple[int, int]] = []
    start: int | None = None
    in_phrase = False
    for i, char in enumerate(query):
        if char == '"':
            in_phrase = not in_phrase
            if start is None:
                start = i
            continue
        if in_phrase:
            continue
        if char.isspace() or char in "()":
            if start is not None:
                tokens.append((start, i))
                start = None
            if char in "()":
                tokens.append((i, i + 1))
            continue
        if start is None:
            start = i
    if start is not None:
        tokens.append((start, len(query)))
    return tokens


def _is_boolean_term(word: str) -> bool:
    return word not in {"OR", "AND", "NOT", "|", "(", ")"}


def _rewrite_boolean_words(query: str) -> tuple[str, list[str]]:
    """Read the words `OR`, `AND` and `NOT` as the operators they are in a Boolean search.

    Manticore reads these words as ordinary search terms, so `a OR b` finds only a text
    that holds all three words. The rule: `OR` between two terms becomes `|`, a bare
    `AND` is dropped because every word must occur anyway, and `NOT x` becomes `-x`. An
    `OR` or `NOT` with no term on the needed side is dropped. A `from:` or `to:` prefix of
    a word is dropped and the word stays. Only the upper-case words
    are operators, and nothing inside double quotes changes. Each operator token is
    replaced in place and the rest of the text is kept as it is, so `"a b"~3` and an
    unbalanced quote reach the later passes unchanged.

    The Rust copy is `rewrite_boolean_words` in
    `website/backend/src/db_utils/manticore_match.rs`. The two copies are one rule and
    change in one patch.
    """
    tokens = _boolean_word_tokens(query)
    words = [query[start:end] for start, end in tokens]
    or_read = and_dropped = not_read = stray = prefix_dropped = 0
    out: list[str] = []
    # The last token written to the output, for the left side of an `OR`.
    last_written: str | None = None
    join_next = False
    cursor = 0
    for i, ((start, end), word) in enumerate(zip(tokens, words)):
        if not join_next:
            out.append(query[cursor:start])
        join_next = False
        cursor = end
        after = words[i + 1] if i + 1 < len(words) else None
        written: str | None
        if word == "AND":
            and_dropped += 1
            written = None
        elif word == "OR":
            before_ok = last_written is not None and (_is_boolean_term(last_written) or last_written == ")")
            after_ok = after is not None and (_is_boolean_term(after) or after == "(")
            if before_ok and after_ok:
                or_read += 1
                written = "|"
            else:
                stray += 1
                written = None
        elif word == "NOT":
            if after is not None and (_is_boolean_term(after) or after == "("):
                not_read += 1
                join_next = True
                written = "-"
            else:
                stray += 1
                written = None
        else:
            written = word
            stripped = _without_address_prefix(word)
            if stripped is not None:
                prefix_dropped += 1
                written = stripped
        if written is not None:
            out.append(written)
            if written != "-":
                last_written = written
    out.append(query[cursor:])

    repairs = []
    if or_read:
        repairs.append(f"read {or_read} OR as |, because OR is an ordinary word in a search")
    if and_dropped:
        repairs.append(f"dropped {and_dropped} AND, because every word of a query must occur anyway")
    if not_read:
        repairs.append(f"read {not_read} NOT x as -x, because NOT is an ordinary word in a search")
    if stray:
        repairs.append(f"dropped {stray} OR or NOT with no word on one side")
    if prefix_dropped:
        repairs.append(
            f"dropped {prefix_dropped} from: or to: and kept the word after it, because a "
            "search has no from or to field"
        )
    return "".join(out), repairs


#: The prefixes of a word that a model writes for the sender or the recipient of an email.
#: A search has no such field, so the prefix goes and the word stays.
ADDRESS_PREFIXES = ("from:", "to:")


def _without_address_prefix(word: str) -> str | None:
    """The word after a `from:` or `to:` prefix, in any case, or None when the word has no
    such prefix or nothing after it. The Rust copy is `without_address_prefix` in
    `website/backend/src/db_utils/manticore_match.rs`."""
    lowered = word.lower()
    for prefix in ADDRESS_PREFIXES:
        if lowered.startswith(prefix) and len(word) > len(prefix):
            return word[len(prefix):]
    return None


def _rewrite_field_operators(query: str) -> tuple[str, list[str]]:
    """Turn `@field` into a plain word unless `field` really is a full-text field.

    `who paid @acme` is prose, not syntax: Manticore reads `@acme` as a field prefix and
    fails the whole query with `no field 'acme' found in schema` rather than searching
    for the word. Since `page_text` is the only field there is, anything else was a false
    positive and the useful reading is the literal word.

    An `@` with a word character right before it is part of a word, as in the address
    `name@host`. It becomes `\\@`, the escape the website search uses for every `@`, so
    Manticore reads it as a character of the word and the address stays one term.
    """
    repairs: list[str] = []

    def replace(m: re.Match) -> str:
        start = m.start()
        if start > 0 and (query[start - 1].isalnum() or query[start - 1] == "_"):
            return "\\" + m.group(0)
        negated, body, group = m.group(1), m.group(2), m.group(3)
        if body == "*" and not negated:
            return m.group(0)  # `@*` = all fields, always valid
        names = [n.strip() for n in (group.split(",") if group is not None else [body]) if n.strip()]
        if not negated and names and all(n in FULLTEXT_FIELDS for n in names):
            return m.group(0)
        repairs.append(
            f"{m.group(0)!r} is not a searchable field, so it was read as plain text "
            f"(the only field is {', '.join(sorted(FULLTEXT_FIELDS))})"
        )
        return " ".join(names)

    return _FIELD_OPERATOR_RE.sub(replace, query), repairs


def _balance_quotes(query: str) -> tuple[str, list[str]]:
    """Drop a dangling `"`. An unbalanced quote is `syntax error, unexpected $end`."""
    if query.count('"') % 2 == 0:
        return query, []
    cut = query.rfind('"')
    return (
        query[:cut] + query[cut + 1:],
        ['dropped an unbalanced ": a phrase search needs both quotes'],
    )


def _balance_parens(query: str) -> tuple[str, list[str]]:
    """Close or drop unbalanced `(`. Same `unexpected $end` failure as a stray quote.

    A missing `)` is closed rather than dropped, because `(test | document` is a complete
    thought with a typo in it and `(test | document)` is what was meant. A surplus `)`
    has no such reading and is removed.
    """
    out: list[str] = []
    depth = 0
    dropped = 0
    in_phrase = False
    for char in query:
        if char == '"':
            in_phrase = not in_phrase
        if in_phrase:
            out.append(char)
            continue
        if char == "(":
            depth += 1
        elif char == ")":
            if depth == 0:
                dropped += 1
                continue
            depth -= 1
        out.append(char)

    repairs = []
    if dropped:
        repairs.append(f"dropped {dropped} unmatched ')'")
    if depth:
        repairs.append(f"added {depth} missing ')' to close the grouping")
    return "".join(out) + ")" * depth, repairs


def _neutralise_stray_operators(query: str) -> tuple[str, list[str]]:
    """Keep balanced phrase groups and replace stray operators with word separators."""
    allowed, stack = set(), []
    for i, char in enumerate(query):
        if char == '"':
            stack.clear()
        elif char == "(":
            stack.append(i)
        elif char == ")" and stack:
            start = stack.pop()
            allowed.update((start, i))
            allowed.update(j for j in range(start + 1, i) if query[j] == "|")
    out, word = [], ""
    in_phrase, stray = False, 0
    for i, char in enumerate(query):
        if char == '"':
            in_phrase = not in_phrase
            word = ""
            out.append(char)
        elif in_phrase:
            if char in "|()" and i not in allowed:
                out.append(" ")
                stray += 1
            elif char == "\\":
                stray += 1
            else:
                out.append(char)
        elif char in "/~":
            attached = query[:i].rstrip().endswith('"') or (char == "/" and word.upper() in _MATCH_KEYWORDS)
            out.append(char if attached else " ")
            stray += int(not attached)
            word = ""
        else:
            word = "" if char.isspace() else word + char
            out.append(char)
    repairs = [f"neutralised {stray} operator character that cannot stand where it was"] if stray else []
    return "".join(out), repairs


def _tokens(query: str) -> list[tuple[str, str]]:
    """Split a repaired query into `(kind, text)` tokens: `word`, `phrase`, `open`, `close`,
    `pipe` and `not`. A phrase keeps its quotes and its `~N` or `/N`. The quotes are
    balanced, because :func:`_balance_quotes` ran first. The Rust copy is `tokens` in
    `website/backend/src/db_utils/manticore_match.rs`.
    """
    out: list[tuple[str, str]] = []
    word = ""
    i = 0
    while i < len(query):
        c = query[i]
        if c == '"':
            if word:
                out.append(("word", word))
                word = ""
            end = query.index('"', i + 1) if '"' in query[i + 1:] else len(query)
            phrase = query[i:end + 1]
            j = end + 1
            while j < len(query) and query[j].isspace():
                j += 1
            if j < len(query) and query[j] in "~/":
                k = j + 1
                while k < len(query) and not query[k].isspace() and query[k] not in '()|"':
                    k += 1
                phrase += query[j:k]
                end = k - 1
            out.append(("phrase", phrase))
            i = end + 1
            continue
        if c in "()|":
            if word:
                out.append(("word", word))
                word = ""
            out.append(({"(": "open", ")": "close", "|": "pipe"}[c], c))
        elif c in "-!" and not word:
            out.append(("not", c))
        elif c.isspace():
            if word:
                out.append(("word", word))
                word = ""
        else:
            word += c
        i += 1
    if word:
        out.append(("word", word))
    return out


_ENDS_OPERAND = frozenset({"word", "phrase", "close"})
_STARTS_OPERAND = frozenset({"word", "phrase", "open", "not"})
_NEGATION_ONLY = (
    "query only excludes terms; Manticore cannot run a search made of "
    "negations alone. Add at least one word to search for, e.g. "
    "'contract -draft' rather than '-draft'."
)
_MISSING_OPERAND = "an alternative needs a word on each side of the |, for example 'invoice | report'"


def _word_matches(word: str) -> bool:
    word = word.strip("/~^=*$")
    # `NEAR/3` and `ZONE/2` carry their distance in the token, so compare on the part
    # before the slash. A field selector names a field, not a word to match.
    if word.split("/", 1)[0].upper() in _MATCH_KEYWORDS or word.startswith("@"):
        return False
    return any(c.isalnum() for c in word)


def _operand_error(tokens: list[tuple[str, str]]) -> str | None:
    """The error of the alternatives and the negations of a repaired query, or `None`.

    Every `|` needs an operand on each side. Manticore rejects a query built only from
    negations: `-zzz` alone is `query is non-computable (single NOT operator)`. A word, or
    a phrase with a letter or a digit, matches when no `-` or `!` applies to it or to a
    group that holds it. The Rust copy is `check_operands`.
    """
    for i, (kind, _) in enumerate(tokens):
        if kind == "pipe":
            before = i > 0 and tokens[i - 1][0] in _ENDS_OPERAND
            after = i + 1 < len(tokens) and tokens[i + 1][0] in _STARTS_OPERAND
            if not (before and after):
                return _MISSING_OPERAND
    groups: list[bool] = []
    pending = False
    matches = False
    for kind, text in tokens:
        negated = pending or (groups[-1] if groups else False)
        if kind == "not":
            pending = True
            continue
        if kind == "open":
            groups.append(negated)
        elif kind == "close":
            if groups:
                groups.pop()
        elif kind == "word":
            matches = matches or (not negated and _word_matches(text))
        elif kind == "phrase":
            matches = matches or (not negated and any(c.isalnum() for c in text))
        pending = False
    return None if matches else _NEGATION_ONLY


def prepare_match_query(query: str) -> PreparedMatch:
    """Turn caller text into a `MATCH()` expression, repairing what can be repaired.

    Operators are **passed through** rather than stripped: `"exact phrase"`, `-exclude`,
    `term*`, `a | b`, `^start`, `=exact`, `NEAR/3` and `^3` boosts are what the agent uses in
    Manticore's extended syntax and the agent is told how to use them (see
    :mod:`.prompts`). What this does instead is head off the three shapes that come back
    as an HTTP 500 the model cannot interpret:

    * an unbalanced `"` or `(`: `syntax error, unexpected $end`
    * a query with no positive term, `non-computable (single NOT operator)`
    * an empty query, `MATCH('')` is not an error at all, which is worse: it matches
      **every row** in the shard

    The words `OR`, `AND` and `NOT` are read first, by :func:`_rewrite_boolean_words`,
    and each rewrite is one line of `repairs`.

    Escaping is unchanged and stays last: `\\` and `'` are what could break out of the
    SQL string literal, and that is a separate concern from the query language living
    inside it.
    """
    if not query or not query.strip():
        return PreparedMatch("", error="query is empty")

    cleaned, repairs = _rewrite_boolean_words(query)
    if re.search(r"(?<![\w*])\*[^\W_]{1,2}\*(?![\w*])", query):
        repairs.append("Infix searches require at least three characters between the asterisks.")
    cleaned, quote_repairs = _balance_quotes(cleaned)
    cleaned, paren_repairs = _balance_parens(cleaned)
    cleaned, operator_repairs = _neutralise_stray_operators(cleaned)
    # Field escaping follows phrase repair so the existing address escape stays unchanged.
    cleaned, field_repairs = _rewrite_field_operators(cleaned)
    repairs = repairs + field_repairs + quote_repairs + paren_repairs + operator_repairs

    cleaned = " ".join(cleaned.split())
    tokens = _tokens(cleaned)
    # A single `|` at the end, after a complete operand, is dropped.
    if len(tokens) >= 2 and tokens[-1][0] == "pipe" and tokens[-2][0] in _ENDS_OPERAND:
        tokens.pop()
        cleaned = cleaned.rstrip().removesuffix("|").rstrip()
        repairs.append("dropped the | at the end, because an alternative needs a word after it")
    if not tokens:
        return PreparedMatch("", error="query has no searchable terms")

    error = _operand_error(tokens)
    if error:
        return PreparedMatch("", error=error, repairs=tuple(repairs))

    return PreparedMatch(escape_manticore_string(cleaned), repairs=tuple(repairs))


def sanitize_match_query(query: str) -> str:
    """The escaped `MATCH()` expression for `query`, or `""` if it is unusable.

    Thin wrapper over :func:`prepare_match_query` for callers that only need the string.
    """
    return prepare_match_query(query).expr
