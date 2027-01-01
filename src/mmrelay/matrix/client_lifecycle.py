"""Release the Matrix provider client and its ordinary crypto store database."""

from __future__ import annotations

import asyncio
import inspect
import logging
from collections.abc import Callable

from mmrelay.matrix.key_recovery import drain_missing_session_recovery

__all__ = ["close_matrix_client", "close_matrix_store"]


async def close_matrix_client(
    client: object, logger: logging.Logger | None = None
) -> None:
    """Drain the provider close, then release the client's crypto store.

    Before closing, the key recovery scheduler bound to this client stops
    admitting new key requests and cancels and drains its work with a
    bounded wait, so a key request parked inside the SDK transport's OAuth
    rotation cannot hold this cleanup past its deadline; that cancelled
    task keeps finishing the shielded rotation after the drain — rotation
    persistence writes through the OAuth credential store, never this
    database — and then exits on its own. The SDK's ``AsyncClient.close()``
    closes the
    HTTP session only; the ordinary store database (a peewee ``SqliteDatabase``
    holding the device identity, keys, trust and sync cursor) is closed in a
    ``finally`` so it releases even when the provider close fails, without
    masking a cancellation or the provider's exception.

    A cancellation that arrives while the drain is still waiting releases the
    store synchronously and propagates unchanged: the cleanup never loses the
    store release to a cancelled drain, and it never starts an unbounded
    provider close after the cancellation.
    """
    try:
        await drain_missing_session_recovery(client)
    except asyncio.CancelledError:
        close_matrix_store(client, logger)
        raise
    except Exception:
        # A failed drain must not mask the client close or the store release.
        (logger or logging.getLogger(__name__)).warning(
            "Matrix key recovery drain failed", exc_info=True
        )
    try:
        close = getattr(client, "close", None)
        if callable(close):
            result = close()
            if inspect.isawaitable(result):
                await result
    finally:
        close_matrix_store(client, logger)


def _sync_method(target: object, name: str) -> Callable[[], object] | None:
    """Return the named method when it is a synchronous callable, else None."""
    method = getattr(target, name, None)
    if callable(method) and not inspect.iscoroutinefunction(method):
        return method
    return None


def close_matrix_store(client: object, logger: logging.Logger | None = None) -> None:
    """Close the ordinary crypto store database opened for a Matrix client.

    This is a synchronous cleanup on the owning thread: it only ever invokes
    synchronous store methods, so an async-typed method cannot be awaited
    here and is never called. A database that already reports itself closed
    is left alone; the ordinary database (a peewee ``SqliteDatabase``) is
    released through ``close()`` alone; nothing is ever deleted. Store close
    failures are logged and never raised, so a cancellation or the
    provider's exception is never masked.
    """
    database = getattr(getattr(client, "store", None), "database", None)
    if database is None:
        return
    try:
        is_closed = _sync_method(database, "is_closed")
        if is_closed is not None and is_closed():
            return
        close = _sync_method(database, "close")
        if close is not None:
            close()
    except Exception:
        (logger or logging.getLogger(__name__)).warning(
            "Matrix crypto store close failed", exc_info=True
        )
