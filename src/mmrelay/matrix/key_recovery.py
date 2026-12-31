"""Bounded, per-client recovery for undecryptable Megolm sessions.

The decryption-failure callback used to await key-request HTTP inline: while
one failed decryption waited on a to-device send, no later callback ran, and
a burst of undecryptable events serialized behind it. This module owns that
work instead: a scheduler bound to one Matrix client that admits at most
``max_active`` concurrent key requests with at most ``max_waiting`` queued
sessions, deduplicates per room and session against the SDK's own
outstanding-request registry, and drains on client close before the crypto
store is released.

Recovery uses the SDK's ``request_room_key`` only. An SDK-pending request
for the same room, including one left over from a previous process, is a
deduplicated no-op: there is no wait, no manual resend, no expiry, and no
mutation of SDK queues. A session id inside an undecryptable event is not
authenticated until the event decrypts, so dedup and suppression state is
keyed by room and session together and never persists beyond this
scheduler and the SDK's own registry: a same-id entry recorded for a
different room never suppresses this room's recovery inside the scheduler.
The SDK's own registry is keyed by session id alone, so its duplicate guard
still refuses ``request_room_key`` while another room's genuine pending
request holds that session id; that collision is logged as an SDK refusal,
never as a benign duplicate, and the genuine entry is not mutated. The one
regression this guard can produce — a non-2xx reply that the SDK parses as
a success-typed response and records as pending — is undone here: the false
entry this scheduler's own failed attempt created for this room is
discarded, in memory and in the store, before the bounded retry continues.
A pending condition that persists is reported through a rate-limited
sanitized diagnostic for operator investigation instead of an automatic
replay. Logs carry event and room identifiers only — never session ids,
keys, or message content.
"""

from __future__ import annotations

import asyncio
import importlib
import logging
import uuid
import weakref
from collections import OrderedDict
from time import monotonic
from typing import Any

import aiohttp

from mmrelay.constants.config import (
    E2EE_KEY_REQUEST_BASE_DELAY,
    E2EE_KEY_REQUEST_MAX_DELAY,
)
from mmrelay.matrix.response import http_status, http_status_conflict, matrix_errcode


# Stub roots so the scheduler's except clauses classify exceptions the way
# the real classes do: LocalProtocolError is a protocol-state error while the
# transport errors are retryable failures, and neither is a subclass of the
# other. Two distinct response kinds mirror the real SDK's shape.
class _StubLocalProtocolError(Exception):
    """Fallback for nio.exceptions.LocalProtocolError in test mode."""


class _StubLocalTransportError(Exception):
    """Fallback for nio.exceptions.LocalTransportError in test mode."""


class _StubRemoteTransportError(Exception):
    """Fallback for nio.exceptions.RemoteTransportError in test mode."""


class _StubResponseBase:
    def __init__(self, *args: Any, **kwargs: Any) -> None:
        for name, value in zip(("message", "status_code"), args, strict=False):
            setattr(self, name, value)
        for name, value in kwargs.items():
            setattr(self, name, value)


class _StubRoomKeyRequestResponse(_StubResponseBase):
    """Fallback for nio.responses.RoomKeyRequestResponse in test mode."""


class _StubRoomKeyRequestError(_StubResponseBase):
    """Fallback for nio.responses.RoomKeyRequestError in test mode."""


# The suite runs with a mocked ``nio`` module, so the response and exception
# classes are resolved through a guarded import exactly like the facade does.
# In-process the guarded import falls back to the stubs above; against the
# installed provider these are the real classes.
try:
    _nio_exceptions = importlib.import_module("nio.exceptions")
    _nio_responses = importlib.import_module("nio.responses")
    LocalProtocolError = _nio_exceptions.LocalProtocolError
    LocalTransportError = _nio_exceptions.LocalTransportError
    RemoteTransportError = _nio_exceptions.RemoteTransportError
    RoomKeyRequestResponse = _nio_responses.RoomKeyRequestResponse
    RoomKeyRequestError = _nio_responses.RoomKeyRequestError
except (ImportError, AttributeError):
    LocalProtocolError = _StubLocalProtocolError
    LocalTransportError = _StubLocalTransportError
    RemoteTransportError = _StubRemoteTransportError
    RoomKeyRequestResponse = _StubRoomKeyRequestResponse
    RoomKeyRequestError = _StubRoomKeyRequestError


# Transport failures and per-attempt timeouts are the only exceptions worth a
# bounded retry; LocalProtocolError is classified separately because the
# SDK raises it both for a benign duplicate and for unusable crypto state.
# The transport classes are what the SDK would raise on its documented
# transport path; the connection failure is what the real ``AsyncClient``
# actually surfaces when a request's HTTP call drops (nio's ``_send``
# re-raises it once the caller's retry limits are exhausted). Certificate
# connection failures (``ClientConnectorSSLError`` /
# ``ClientConnectorCertificateError``, via ``ClientSSLError`` ->
# ``ClientConnectionError``) are inside this bounded transient set and
# receive at most ``max_attempts`` attempts within the per-attempt bound;
# broader ``aiohttp.ClientError`` failures outside the connection-error
# class stay terminal.
RECOVERY_TRANSIENT_EXCEPTIONS: tuple[type[BaseException], ...] = (
    LocalTransportError,
    RemoteTransportError,
    aiohttp.ClientConnectionError,
    asyncio.TimeoutError,
)

# Request errors are terminal unless the status explicitly reports a
# transient server-side condition; unknown or hostile bodies fail closed.
_TRANSIENT_REQUEST_ERROR_STATUSES = frozenset({"M_LIMIT_EXCEEDED", "M_UNAVAILABLE"})


def _event_id(event: Any) -> Any:
    """Return the event id for diagnostics without assuming the attribute exists."""
    return getattr(event, "event_id", None)


def _transient_http_failure(response: object) -> bool:
    """Return whether hard HTTP 429/5xx evidence marks this response as failed.

    Consulted before trusting any response type: against the pinned SDK, a
    503 with an unparseable body comes back as a success-typed response and
    the session is recorded as pending in the SDK's registry, so the type
    alone is not success evidence. Only a consistent hard status counts;
    conflicting evidence is not failure evidence.
    """
    status = http_status(response)
    return status is not None and (status == 429 or 500 <= status < 600)


def _request_error_is_transient(response: object) -> bool:
    """Classify a ``RoomKeyRequestError`` from HTTP evidence first.

    The SDK reports the Matrix errcode in ``status_code`` and the HTTP
    status separately, so the errcode alone misreads a 503 carrying
    ``M_UNKNOWN`` (or carrying no errcode at all) as terminal after one
    attempt. Consistent HTTP 429 and 5xx evidence is transient; every
    other HTTP status — 403 ``M_FORBIDDEN`` included — is terminal.
    Without usable HTTP evidence the well-formed errcode decides as
    before; conflicting HTTP evidence is not transient evidence and fails
    closed.
    """
    if _transient_http_failure(response):
        return True
    if http_status(response) is not None:
        # Hard HTTP evidence present and not transient: terminal, whatever
        # the errcode claims.
        return False
    if http_status_conflict(response):
        return False
    return matrix_errcode(response) in _TRANSIENT_REQUEST_ERROR_STATUSES


def _discard_failed_pending_request(
    client: Any, session_id: str, room_id: str
) -> bool:
    """Remove the pending key-request entry a failed HTTP response left behind.

    The SDK parses a non-2xx reply whose body does not validate as a Matrix
    error (an empty body, or a proxy's HTML page) as a success-typed
    ``RoomKeyRequestResponse``, records it in ``outgoing_key_requests`` and
    persists it in the crypto store before returning. Left in place, that
    entry suppresses every later key request for the session through the
    SDK's duplicate guard, including after a restart, even though no key
    request was sent. Only an entry naming this room is discarded; a genuine
    request recorded for another room is never mutated.
    """
    registry = getattr(client, "outgoing_key_requests", None)
    if not isinstance(registry, dict):
        return False
    entry = registry.get(session_id)
    if entry is None or getattr(entry, "room_id", None) != room_id:
        return False
    registry.pop(session_id, None)
    store = getattr(getattr(client, "olm", None), "store", None)
    remove = getattr(store, "remove_outgoing_key_request", None)
    if callable(remove):
        try:
            remove(entry)
        except Exception as exc:  # noqa: BLE001 - store cleanup is best effort
            logging.getLogger(__name__).debug(
                "Could not remove failed key-request persistence (%s)",
                type(exc).__name__,
            )
    return True


# The SDK raises this exact message when a session already has an outstanding
# key request (async_client.request_room_key); it is only treated as a benign
# duplicate when the registry corroborates it.
_DEDUP_MESSAGE = "A key sharing request is already sent out for this session id."

# Number of decryption failures observed against one SDK-pending session
# before a diagnostic is emitted, and the minimum interval between repeats.
_PENDING_DIAGNOSTIC_THRESHOLD = 3
_RATE_LIMIT_SECONDS = 300.0

# Hard cap on remembered SDK-pending observations, matching the scheduler's
# waiting-queue bound. Pruning to the SDK registry keeps this small in
# practice; the cap only backstops a pathological registry.
_PENDING_OBSERVATIONS_LIMIT = 32

# Admission cap on the SDK's persistent outstanding-key-request registry. The
# SDK keeps one registry entry (and one stored row) per accepted request until
# the key arrives; active/waiting bounds alone would let the registry grow for
# the process lifetime while events keep naming new session ids.
_MAX_SDK_PENDING_REQUESTS = 32

# Drain waits at most this long for cancelled recoveries to unwind. A task
# parked inside the SDK transport's OAuth token rotation is shielded from
# cancellation there and cannot die until the rotation completes; waiting
# unbounded would hold the client close — and with it the crypto store
# release — hostage to that rotation. The bound leaves the cancelled task
# free to finish that protected work after the wait and exit on its own.
_DRAIN_WAIT_TIMEOUT = 5.0

__all__ = [
    "LocalProtocolError",
    "MissingSessionRecovery",
    "RECOVERY_TRANSIENT_EXCEPTIONS",
    "RemoteTransportError",
    "RoomKeyRequestError",
    "RoomKeyRequestResponse",
    "drain_missing_session_recovery",
    "get_recovery",
]


class _RateLimiter:
    """Minimum-interval gate for repeated operational warnings."""

    def __init__(self, min_interval: float) -> None:
        self._min_interval = min_interval
        self._last_emit = float("-inf")

    def allow(self) -> bool:
        now = monotonic()
        if now - self._last_emit >= self._min_interval:
            self._last_emit = now
            return True
        return False


class MissingSessionRecovery:
    """Bounded, deduplicated scheduler for one client's missing-session key requests.

    ``request()`` never awaits HTTP: it classifies the event synchronously and
    either starts a background recovery task, queues it, drops it with a
    rate-limited warning, or records it as a deduplicated no-op. Every
    transmission goes through the originating client's ``request_room_key``
    with at most ``max_attempts`` attempts per session, one transaction id
    per session, and a per-attempt timeout. Nothing here mutates SDK queues
    or promises decryption or redelivery.
    """

    def __init__(
        self,
        client: object,
        logger: logging.Logger,
        *,
        max_active: int = 4,
        max_waiting: int = 32,
        max_attempts: int = 3,
        attempt_timeout: float = 10.0,
        max_pending: int = _MAX_SDK_PENDING_REQUESTS,
    ) -> None:
        # The client is held weakly: the registry below keys schedulers
        # weakly by the same client, so a scheduler that referenced its
        # client strongly would keep its own registry entry alive forever.
        self._client_ref: weakref.ReferenceType[Any] = weakref.ref(client)
        self._logger = logger
        self._max_active = max_active
        self._max_waiting = max_waiting
        self._max_attempts = max_attempts
        self._attempt_timeout = attempt_timeout
        self._max_pending = max_pending
        self._active: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._waiting: OrderedDict[tuple[str, str], tuple[Any, str]] = OrderedDict()
        self._pending_observations: dict[tuple[str, str], int] = {}
        self._admitting = True
        self._overflow_limiter = _RateLimiter(_RATE_LIMIT_SECONDS)
        self._pending_limiter = _RateLimiter(_RATE_LIMIT_SECONDS)
        self._pending_capacity_limiter = _RateLimiter(_RATE_LIMIT_SECONDS)

    def _client_object(self) -> Any:
        """Return the bound client, or None once it has been collected."""
        return self._client_ref()

    def request(self, event: Any, room_id: str) -> None:
        """Admit one decryption failure for bounded background recovery.

        Synchronous and never awaiting: safe to call from the SDK's callback
        dispatch. Sessions already being recovered, already queued, or
        already pending in the SDK are deduplicated no-ops.
        """
        if not self._admitting:
            self._logger.debug(
                "Dropping key recovery for event %s: client is closing",
                getattr(event, "event_id", None),
            )
            return
        session_id = getattr(event, "session_id", None)
        if not session_id:
            self._logger.error(
                "Cannot request keys for event %s: event has no session id",
                getattr(event, "event_id", None),
            )
            return
        # One room's in-flight or queued work must not suppress another
        # room's recovery for a same-id session: the id is unauthenticated
        # until the event decrypts, so the dedup key carries both.
        key = (room_id, session_id)
        if key in self._active or key in self._waiting:
            self._logger.debug(
                "Key recovery already scheduled for event %s", _event_id(event)
            )
            return
        if self._is_sdk_pending(session_id, room_id):
            self._observe_pending(key, event, room_id)
            return
        if self._sdk_pending_full():
            self._log_pending_capacity(event, room_id)
            return
        client = self._client_object()
        if client is None:
            # The client was collected without a drain (no cleanup ran); the
            # work dies with it, quietly.
            self._logger.debug(
                "Dropping key recovery for event %s: the client is gone",
                _event_id(event),
            )
            return
        if not self._recovery_ready(client):
            self._logger.error(
                "Cannot request keys for event %s: "
                "client has no usable logged-in E2EE identity",
                _event_id(event),
            )
            return
        if len(self._active) >= self._max_active:
            if len(self._waiting) >= self._max_waiting:
                if self._overflow_limiter.allow():
                    self._logger.warning(
                        "Key recovery backlog full for room %r (event %s); "
                        "dropping new decryption failures instead of "
                        "queueing unbounded work",
                        room_id,
                        _event_id(event),
                    )
                else:
                    self._logger.debug(
                        "Key recovery backlog full; dropped key recovery for "
                        "event %s",
                        _event_id(event),
                    )
                return
            self._waiting[key] = (event, room_id)
            return
        self._start(key, event, room_id)

    async def drain(self) -> None:
        """Stop admission, cancel in-flight recoveries, and wait for them to finish.

        Queued room-session pairs are dropped unstarted. The wait is
        bounded: a task parked inside the SDK transport's OAuth token
        rotation is shielded from cancellation there and cannot finish
        until the rotation does, so waiting unbounded would hold the client
        close — and with it the crypto store release — past its deadline.
        Such a cancelled task keeps finishing that protected work after the
        wait gives up on it, then exits on its own. Idempotent: a second
        drain of an already-drained scheduler is a no-op.
        """
        self._admitting = False
        tasks = list(self._active.values())
        self._active.clear()
        self._waiting.clear()
        self._pending_observations.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            done, _pending = await asyncio.wait(tasks, timeout=_DRAIN_WAIT_TIMEOUT)
            for task in done:
                if not task.cancelled():
                    # Retrieve the outcome gather() would have swallowed, so
                    # a failed task cannot surface as a late warning.
                    task.exception()

    def _sdk_pending_requests(self) -> dict[str, Any]:
        """Return the SDK's outstanding key-request registry, or an empty one."""
        client = self._client_object()
        if client is None:
            return {}
        requests = getattr(client, "outgoing_key_requests", None)
        return requests if isinstance(requests, dict) else {}

    def _sdk_pending_full(self) -> bool:
        """Return whether the SDK's persistent pending-request registry is at the cap."""
        return len(self._sdk_pending_requests()) >= self._max_pending

    def _log_pending_capacity(self, event: Any, room_id: str) -> None:
        """Report a recovery dropped because the SDK registry is at its cap."""
        if self._pending_capacity_limiter.allow():
            self._logger.warning(
                "Key recovery limit reached (%d SDK-pending key requests); "
                "dropping new decryption recovery for room %r (event %s) "
                "until pending requests resolve",
                self._max_pending,
                room_id,
                _event_id(event),
            )
        else:
            self._logger.debug(
                "Key recovery limit reached; dropped recovery for event %s",
                _event_id(event),
            )

    def _is_sdk_pending(self, session_id: str, room_id: str) -> bool:
        """Return whether the SDK already holds this room's key request.

        The SDK's registry is keyed by session id, but each entry names the
        room its request was built for. An entry that names a different
        room does not suppress this room's request: the session id inside
        an undecryptable event is unauthenticated, so two rooms can carry
        the same id and only the entry's own room is corroborated. An
        entry that carries no room evidence stays a no-op for safety.
        """
        entry = self._sdk_pending_requests().get(session_id)
        if entry is None:
            return False
        entry_room = getattr(entry, "room_id", None)
        return entry_room is None or entry_room == room_id

    def _recovery_ready(self, client: Any) -> bool:
        """Require a logged-in client with an identity and loaded SDK crypto."""
        if not getattr(client, "user_id", None):
            return False
        if not getattr(client, "device_id", None):
            return False
        if not getattr(client, "logged_in", True):
            return False
        if getattr(client, "olm", None) is None:
            return False
        return True

    def _observe_pending(self, key: tuple[str, str], event: Any, room_id: str) -> None:
        """Record a dedup no-op against an SDK-pending room-session pair.

        No wait, resend, expiry, or queue mutation. Once the condition
        persists across enough observations, emit one rate-limited
        sanitized diagnostic for operator investigation.
        """
        count = self._pending_observations.get(key, 0) + 1
        self._pending_observations[key] = count
        self._prune_pending_observations(key)
        self._logger.debug(
            "Key request for event %s is already pending in the SDK; not resending",
            _event_id(event),
        )
        if count >= _PENDING_DIAGNOSTIC_THRESHOLD and self._pending_limiter.allow():
            self._logger.warning(
                "Key requests for a session in room %r remain outstanding after "
                "%d undecryptable events (event %s); no automatic replay is "
                "attempted; investigate the client's key-sharing state",
                room_id,
                count,
                _event_id(event),
            )

    def _prune_pending_observations(self, current_key: tuple[str, str]) -> None:
        """Drop observation entries the SDK registry no longer supports.

        The SDK's outstanding-request registry is the truth for resolution:
        an entry whose room-session pair is no longer pending has served its
        purpose and must not accumulate for the process lifetime. Entries
        beyond the cap are evicted oldest-first, keeping the pair under
        observation. Neither prune changes the dedup contract: an
        SDK-pending pair stays a no-op — no wait, resend, expiry, or queue
        mutation — and a resolved pair simply becomes recoverable again.
        """
        for key in [
            key
            for key in self._pending_observations
            if not self._is_sdk_pending(key[1], key[0])
        ]:
            del self._pending_observations[key]
        while len(self._pending_observations) > _PENDING_OBSERVATIONS_LIMIT:
            for key in self._pending_observations:
                if key != current_key:
                    del self._pending_observations[key]
                    break
            else:
                break

    def _start(self, key: tuple[str, str], event: Any, room_id: str) -> None:
        task = asyncio.create_task(self._recover(key, event, room_id))
        self._active[key] = task

    def _finish(self, key: tuple[str, str]) -> None:
        """Release the room-session pair's slot and start queued work in arrival order."""
        self._active.pop(key, None)
        if not self._admitting:
            return
        while self._waiting and len(self._active) < self._max_active:
            next_key, (next_event, next_room) = self._waiting.popitem(last=False)
            self._start(next_key, next_event, next_room)

    def _is_benign_duplicate(
        self, session_id: str, room_id: str, exc: BaseException
    ) -> bool:
        """Treat the SDK's duplicate raise as benign only when corroborated.

        Corroboration is the SDK registry entry for this session, and it must
        name this room (or carry no room evidence): the SDK registry is keyed
        by session id alone, so an entry recorded for another room blocks this
        room's ``request_room_key`` too. That collision is not a duplicate of
        this room's request and must not be reported as one.
        """
        if str(exc) != _DEDUP_MESSAGE:
            return False
        entry = self._sdk_pending_requests().get(session_id)
        if entry is None:
            return False
        entry_room = getattr(entry, "room_id", None)
        return entry_room is None or entry_room == room_id

    async def _recover(self, key: tuple[str, str], event: Any, room_id: str) -> None:
        """Run the bounded attempt loop for one room-session pair with one transaction id."""
        session_id = key[1]
        client = self._client_object()
        if client is None:
            # The client was collected mid-flight; drop the work quietly.
            self._logger.debug(
                "Dropping key recovery for event %s: the client is gone",
                _event_id(event),
            )
            return
        tx_id = str(uuid.uuid4())
        try:
            if self._sdk_pending_full():
                self._log_pending_capacity(event, room_id)
                return
            for attempt in range(self._max_attempts):
                is_last_attempt = attempt >= self._max_attempts - 1
                try:
                    response = await asyncio.wait_for(
                        client.request_room_key(event, tx_id=tx_id),
                        timeout=self._attempt_timeout,
                    )
                except asyncio.CancelledError:
                    raise
                except LocalProtocolError as exc:
                    if self._is_benign_duplicate(session_id, room_id, exc):
                        self._logger.info(
                            "Key request for event %s is already pending in the "
                            "SDK; no duplicate sent",
                            _event_id(event),
                        )
                    elif str(exc) == _DEDUP_MESSAGE:
                        self._logger.error(
                            "Key request for event %s was refused by the SDK: "
                            "another room's pending request holds this session id",
                            _event_id(event),
                        )
                    else:
                        self._logger.error(
                            "Key request for event %s stopped: %s",
                            _event_id(event),
                            type(exc).__name__,
                        )
                    return
                except RECOVERY_TRANSIENT_EXCEPTIONS as exc:
                    if is_last_attempt:
                        # The exception type name only: SDK exception messages
                        # can carry server-controlled response text, and a
                        # traceback would put it in the log.
                        self._logger.error(
                            "Key request for event %s failed after %d attempts (%s)",
                            _event_id(event),
                            self._max_attempts,
                            type(exc).__name__,
                        )
                        return
                    self._logger.warning(
                        "Key request attempt %d for event %s failed transiently "
                        "(%s); retrying",
                        attempt + 1,
                        _event_id(event),
                        type(exc).__name__,
                    )
                except Exception as exc:
                    # Anything else escaping the SDK is terminal for this
                    # session; the slot frees and the loop never retries. The
                    # type name only — never the exception text or a traceback.
                    self._logger.error(
                        "Key request for event %s failed unexpectedly (%s)",
                        _event_id(event),
                        type(exc).__name__,
                    )
                    return
                else:
                    status = http_status(response)
                    conflict = http_status_conflict(response)
                    success_typed = isinstance(response, RoomKeyRequestResponse)
                    if (
                        success_typed
                        and not conflict
                        and (status is None or 200 <= status < 300)
                    ):
                        self._logger.info(
                            "Requested keys for failed decryption of event %s "
                            "(attempt %d/%d)",
                            _event_id(event),
                            attempt + 1,
                            self._max_attempts,
                        )
                        return
                    if success_typed:
                        # A non-2xx reply whose body does not parse as a Matrix
                        # error arrives success-typed: the SDK recorded and
                        # persisted the session as pending before returning,
                        # although no key request was sent. Discard that false
                        # entry so the retry and later events are not
                        # suppressed by it.
                        if _discard_failed_pending_request(client, session_id, room_id):
                            self._logger.debug(
                                "Discarded SDK pending key request for event %s "
                                "left by a failed HTTP response (http %s)",
                                _event_id(event),
                                status,
                            )
                    # An error response, or a success-typed response whose
                    # hard HTTP status says the server actually failed (a
                    # 503 with an unparseable body arrives success-typed and
                    # the SDK records the session as pending): classify from
                    # the evidence, retry transient failures, and stop on
                    # terminal ones.
                    if isinstance(response, RoomKeyRequestError) or success_typed:
                        if _request_error_is_transient(response):
                            if is_last_attempt:
                                self._logger.error(
                                    "Key request for event %s failed after %d "
                                    "attempts (last errcode %s, http %s)",
                                    _event_id(event),
                                    self._max_attempts,
                                    matrix_errcode(response),
                                    http_status(response),
                                )
                                return
                            self._logger.warning(
                                "Key request attempt %d for event %s was "
                                "limited or deferred (errcode %s, http %s); "
                                "retrying",
                                attempt + 1,
                                _event_id(event),
                                matrix_errcode(response),
                                http_status(response),
                            )
                        else:
                            self._logger.error(
                                "Key request for event %s stopped with terminal "
                                "errcode %s (http %s)",
                                _event_id(event),
                                matrix_errcode(response),
                                http_status(response),
                            )
                            return
                    else:
                        response_type = type(response).__name__
                        if is_last_attempt:
                            self._logger.error(
                                "Key request for event %s returned unexpected "
                                "response type %s after %d attempts",
                                _event_id(event),
                                response_type,
                                self._max_attempts,
                            )
                            return
                        self._logger.warning(
                            "Unexpected key request response type %s for event "
                            "%s (attempt %d/%d)",
                            response_type,
                            _event_id(event),
                            attempt + 1,
                            self._max_attempts,
                        )
                if not is_last_attempt:
                    await asyncio.sleep(
                        min(
                            E2EE_KEY_REQUEST_BASE_DELAY * (2.0**attempt),
                            E2EE_KEY_REQUEST_MAX_DELAY,
                        )
                    )
        except asyncio.CancelledError:
            raise
        finally:
            self._finish(key)


_recoveries: "weakref.WeakKeyDictionary[object, MissingSessionRecovery]" = (
    weakref.WeakKeyDictionary()
)


def get_recovery(
    client: object, logger: logging.Logger | None = None
) -> MissingSessionRecovery | None:
    """Return the recovery scheduler bound to this client, creating it on first use.

    The scheduler is keyed by the client object itself, so a replacement
    client gets its own scheduler and a retired client's scheduler stays
    reachable for the cleanup drain until the client is garbage collected.
    """
    if client is None:
        return None
    try:
        # The lookup and the assignment both touch weak references: a client
        # that cannot be weak-referenced raises TypeError from either, and is
        # refused rather than leaked or crashed into.
        recovery = _recoveries.get(client)
        if recovery is None:
            recovery = MissingSessionRecovery(
                client, logger or logging.getLogger(__name__)
            )
            _recoveries[client] = recovery
    except TypeError:
        return None
    return recovery


async def drain_missing_session_recovery(client: object) -> None:
    """Stop and drain the key recovery bound to this client, if any.

    Called by the client cleanup before the provider close and the crypto
    store release. A client without a registered recovery drains nothing.
    """
    if client is None:
        return
    try:
        recovery = _recoveries.get(client)
    except TypeError:
        # A client that cannot be weak-referenced was never registered.
        return
    if recovery is not None:
        await recovery.drain()
