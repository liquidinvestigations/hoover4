"""The coordinator reads the end of an abandoned `Operation` child."""

import asyncio
import gc

from tasks.P_admin.updates.workflows import _read_child_outcome


def _handler_calls(end) -> list:
    """End a future with `end`, read it with `_read_child_outcome`, collect it, and return the
    calls of the loop exception handler."""
    loop = asyncio.new_event_loop()
    calls = []
    loop.set_exception_handler(lambda loop, context: calls.append(context))
    try:
        future = loop.create_future()
        future.add_done_callback(_read_child_outcome)
        end(future)
        loop.run_until_complete(asyncio.sleep(0))
        del future
        gc.collect()
    finally:
        loop.close()
    return calls


def test_a_failed_child_logs_no_unread_exception():
    assert _handler_calls(lambda future: future.set_exception(RuntimeError("child failed"))) == []


def test_a_cancelled_child_is_read_without_an_error():
    assert _handler_calls(lambda future: future.cancel()) == []


def test_an_unread_failed_child_logs_an_unread_exception():
    """The control case. Without the read, asyncio reports the exception."""
    loop = asyncio.new_event_loop()
    calls = []
    loop.set_exception_handler(lambda loop, context: calls.append(context))
    try:
        future = loop.create_future()
        future.set_exception(RuntimeError("child failed"))
        loop.run_until_complete(asyncio.sleep(0))
        del future
        gc.collect()
    finally:
        loop.close()
    assert len(calls) == 1 and "never retrieved" in calls[0]["message"]
