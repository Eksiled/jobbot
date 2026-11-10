"""Treat reconnect-cancelled Telegram requests as network failures (B86, class B)."""
import asyncio
import contextlib


class RequestCancelled(ConnectionError):
    """A Telegram request cancelled by a client reconnect, not task cancellation."""


@contextlib.contextmanager
def reconnect_cancel_as_network():
    """Convert reconnect cancellation while preserving actual task cancellation."""
    try:
        yield
    except asyncio.CancelledError as exc:
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise
        raise RequestCancelled('Telegram request cancelled (reconnect)') from exc
