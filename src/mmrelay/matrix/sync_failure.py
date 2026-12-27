"""Surface returned Matrix sync errors to the supervisor as raised exceptions.

The Matrix SDK never raises a failed sync poll: it hands the ``SyncError``
to response callbacks and keeps polling — with a zero server-side timeout
while the failures continue — so a supervisor that waits for
``sync_forever`` to raise never observes the failure and the homeserver's
``retry_after`` cooldown is never honored. MMRelay registers ``on_sync_error``
once per client; it converts a returned ``SyncError`` into a raised
``SyncPollFailed`` carrying only sanitized evidence, unwinding
``sync_forever`` whose SDK handler cancels and drains its child tasks before
re-raising.
"""

from __future__ import annotations

import math

from mmrelay.matrix.response import http_status, http_status_conflict, matrix_errcode

_RETRY_AFTER_ATTRIBUTE = "retry_after_ms"
_SYNC_POLL_FAILED_FLOOR_SECONDS = 5.0


class SyncPollFailed(RuntimeError):
    """A returned ``SyncError`` surfaced to the supervisor as a raised exception.

    Carries only sanitized poll evidence: ``status`` is the hard HTTP status
    (``None`` when explicit and transport statuses conflict), ``errcode`` the
    Matrix ``M_*`` code, and ``retry_after`` the server's retry delay in
    seconds when it is a finite, non-negative number. Response bodies and
    other raw text never cross into this exception.
    """

    status: int | None
    errcode: str | None
    retry_after: float | None

    def __init__(
        self,
        status: int | None = None,
        errcode: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        self.status = status
        self.errcode = errcode
        self.retry_after = retry_after
        parts = []
        if status is not None:
            parts.append(f"status={status}")
        if errcode is not None:
            parts.append(f"errcode={errcode}")
        if retry_after is not None:
            parts.append(f"retry_after={retry_after}")
        super().__init__(", ".join(parts) or "matrix sync poll returned an error")


def cooldown_seconds(retry_after: float | None) -> float:
    """Return the supervisor's wait for a surfaced sync-poll failure.

    The wait honors a server-provided retry delay and never waits less than
    :data:`_SYNC_POLL_FAILED_FLOOR_SECONDS`, so a failing homeserver is
    retried on a bounded cadence instead of a tight loop.
    """
    if retry_after is not None and retry_after > _SYNC_POLL_FAILED_FLOOR_SECONDS:
        return retry_after
    return _SYNC_POLL_FAILED_FLOOR_SECONDS


def _retry_after_seconds(response: object) -> float | None:
    """Return the response's retry delay in seconds when it is usable evidence.

    Only a finite, non-negative, non-bool number for ``retry_after_ms`` is
    accepted; anything else is ignored rather than guessed. The error schema
    types ``retry_after_ms`` as an unbounded integer, so an integer without a
    float representation is unusable evidence, not a delay.
    """
    value = getattr(response, _RETRY_AFTER_ATTRIBUTE, None)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if value < 0:
        return None
    try:
        if not math.isfinite(value):
            return None
    except OverflowError:
        return None
    return value / 1000.0


async def on_sync_error(response: object) -> None:
    """Raise :class:`SyncPollFailed` from a returned ``SyncError`` response.

    Registered as an SDK response callback for ``SyncError``. Conflicting
    hard statuses are contradictory evidence: neither the status nor the
    errcode is carried. Nothing but the sanitized fields is read from the
    response.
    """
    if http_status_conflict(response):
        status = None
        errcode = None
    else:
        status = http_status(response)
        errcode = matrix_errcode(response)
    raise SyncPollFailed(
        status=status,
        errcode=errcode,
        retry_after=_retry_after_seconds(response),
    )
