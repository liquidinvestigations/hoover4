"""Log the time of each phase of an automatic OCR file as one `[ocr-phase]` line.

A line starts with fixed fields in a fixed order, so a parser can read it:

    [ocr-phase] op=<id> activity=<id> attempt=<n> file=<hash12> engine=<engine>
    scope=<file|group> phase=<name> ms=<n> requests=<n> result=<ok|reused|failed>

Optional `key=value` fields follow. `requests` counts the service calls of the worker (one
call to the PDF service, or one image OCR call). `engine_requests` counts the pages that the
engine recognizes, so one PDF service call can make 32. `reused` counts staged outputs that an
earlier attempt wrote. `adopted` counts staged outputs made from earlier OCR results without
an OCR request. A group line has `file=-` and `files=<n>`. A failed phase has
`error=<exception type>`. The phase names and their extra fields are listed in the Readme of
`tasks/P3_parse_files`.
"""

import logging
import time
from contextlib import contextmanager
from dataclasses import dataclass, field

log = logging.getLogger(__name__)

#: The phase clock. A test replaces it.
clock = time.monotonic


def activity_identity() -> tuple[str, int]:
    """Return `(activity id, attempt)` of the current activity, or `("-", 0)` outside one."""
    try:
        from temporalio import activity
        info = activity.info()
    except (RuntimeError, ImportError):
        return "-", 0
    return info.activity_id, info.attempt


def format_line(op: str, activity_id: str, attempt: int, file: str, engine: str, scope: str, phase: str,
                ms: float, requests: int, result: str, extra: dict | None = None) -> str:
    """Return the `[ocr-phase]` line. A value of None in `extra` is left out."""
    line = (f"[ocr-phase] op={op or '-'} activity={activity_id or '-'} attempt={attempt} "
            f"file={(file or '-')[:12]} engine={engine or '-'} scope={scope} phase={phase} "
            f"ms={int(round(ms))} requests={int(requests)} result={result}")
    return line + "".join(f" {key}={value}" for key, value in (extra or {}).items() if value is not None)


def emit(op: str, file: str, phase: str, ms: float, *, engine: str = "", scope: str = "file",
         requests: int = 0, result: str = "ok", **extra) -> None:
    activity_id, attempt = activity_identity()
    log.info("%s", format_line(op, activity_id, attempt, file, engine, scope, phase, ms, requests, result, extra))


@dataclass
class PhaseRecord:
    """The counts of one phase. The code inside the phase sets them."""
    requests: int = 0
    engine_requests: int | None = None
    reused: int | None = None
    adopted: int | None = None
    result: str = "ok"
    extra: dict = field(default_factory=dict)

    def add(self, other: "PhaseRecord") -> None:
        self.requests += other.requests
        if other.engine_requests is not None:
            self.engine_requests = (self.engine_requests or 0) + other.engine_requests
        if other.reused is not None:
            self.reused = (self.reused or 0) + other.reused
        if other.adopted is not None:
            self.adopted = (self.adopted or 0) + other.adopted


@contextmanager
def phase(op: str, file: str, name: str, *, engine: str = "", scope: str = "file",
          parent: PhaseRecord | None = None, **extra):
    """Time the block and log its line, also when the block raises or is cancelled.

    The counts of the block are added to `parent`, the record of the whole file.
    """
    record = PhaseRecord(extra=dict(extra))
    started = clock()
    try:
        yield record
    except BaseException as exc:
        record.result = "failed"
        record.extra["error"] = type(exc).__name__
        raise
    finally:
        if parent is not None:
            parent.add(record)
        emit(op, file, name, (clock() - started) * 1000, engine=engine, scope=scope, requests=record.requests,
             result=record.result, engine_requests=record.engine_requests, reused=record.reused,
             adopted=record.adopted, **record.extra)


def group_scope(files: int) -> str:
    return "group" if files > 1 else "file"
