"""Tests for Matrix utility E2EE (End-to-End Encryption) functions."""

import asyncio
import contextlib
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nio import ToDeviceResponse

import mmrelay.matrix_utils as matrix_utils_module
from mmrelay.constants.app import CREDENTIALS_FILENAME
from mmrelay.matrix_utils import (
    connect_matrix,
    login_matrix_bot,
    on_decryption_failure,
)

pytestmark = pytest.mark.asyncio

# Real asyncio primitives captured at import time: several tests patch
# asyncio.sleep/asyncio.wait_for globally to keep retry paths fast, and the
# helpers below must keep pumping the real event loop while that patch is
# active.
_real_sleep = asyncio.sleep
_real_wait_for = asyncio.wait_for


def _matrix_capabilities(
    *,
    encryption_available: bool = True,
    provider_distribution: str = "matrix-nio",
    crypto_backend: str = "olm",
    install_hint: str = "install matrix-nio[e2e] / python-olm",
    recommended_e2ee_extra: str = "matrix-nio[e2e]",
    both_known_providers_installed: bool = False,
) -> SimpleNamespace:
    return SimpleNamespace(
        encryption_available=encryption_available,
        provider_distribution=provider_distribution,
        provider_name=provider_distribution,
        provider_version="0.25.2",
        crypto_backend=crypto_backend,
        install_hint=install_hint,
        recommended_e2ee_extra=recommended_e2ee_extra,
        both_known_providers_installed=both_known_providers_installed,
    )


@pytest.fixture(autouse=True)
def matrix_capabilities_available(monkeypatch):
    """Keep E2EE auth tests independent from the developer environment."""

    monkeypatch.setattr(
        "mmrelay.matrix.auth.get_matrix_capabilities",
        lambda: _matrix_capabilities(),
    )


def _make_session_event(session_id: str) -> MagicMock:
    event = MagicMock()
    event.event_id = f"$event-{session_id}"
    event.session_id = session_id
    return event


async def _await_condition(condition, timeout: float = 2.0) -> None:
    """Bounded, deterministic wait for a background scheduler state change."""

    async def poll() -> None:
        while not condition():
            await _real_sleep(0)

    await _real_wait_for(poll(), timeout)


async def _pump_loops(ticks: int = 10) -> None:
    for _ in range(ticks):
        await _real_sleep(0)


def _other_tasks() -> list[asyncio.Task]:
    current = asyncio.current_task()
    return [task for task in asyncio.all_tasks() if task is not current]


async def test_on_decryption_failure():
    """The callback schedules bounded recovery without awaiting key-request HTTP inline."""
    from mmrelay.matrix.key_recovery import RoomKeyRequestResponse

    mock_room = MagicMock()
    mock_room.room_id = "!room123:matrix.org"
    mock_event = MagicMock()
    mock_event.event_id = "$event123"
    mock_event.session_id = "session-123"

    with (
        patch("mmrelay.matrix_utils.matrix_client") as mock_client,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        mock_client.user_id = "@bot:matrix.org"
        mock_client.device_id = "DEVICE123"
        mock_client.outgoing_key_requests = {}
        requests = []

        async def request_room_key(event, tx_id=None):
            requests.append((event.session_id, tx_id))
            return RoomKeyRequestResponse(
                tx_id, event.session_id, mock_room.room_id, "m.megolm.v1.aes-sha2"
            )

        mock_client.request_room_key = request_room_key

        await on_decryption_failure(mock_room, mock_event)
        await _await_condition(lambda: len(requests) == 1)
        await _pump_loops()

        # The room_id correction is preserved.
        assert mock_event.room_id == "!room123:matrix.org"
        # One bounded background request through the SDK API, with a
        # transaction id.
        assert len(requests) == 1
        assert requests[0][0] == "session-123"
        assert isinstance(requests[0][1], str)
        # Initial decryption-failure error plus the recovery's success info.
        assert mock_logger.error.call_count == 1
        assert mock_logger.info.call_count == 1
        # No inline sleeps: neither backoff nor the key-sharing delay.
        mock_sleep.assert_not_awaited()
        assert not _other_tasks()


async def test_on_decryption_failure_without_matrix_client_logs_and_returns():
    """Test on_decryption_failure exits early when matrix_client is unavailable."""
    mock_room = MagicMock()
    mock_room.room_id = "!room123:matrix.org"
    mock_event = MagicMock()
    mock_event.event_id = "$event123"

    with (
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch(
            "mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep,
    ):
        await on_decryption_failure(mock_room, mock_event)

        # Initial decrypt error + unavailable matrix client error.
        assert mock_logger.error.call_count == 2
        mock_event.as_key_request.assert_not_called()
        mock_sleep.assert_not_awaited()


async def test_on_decryption_failure_missing_device_id():
    """Missing device_id should prevent key requests and log an error."""
    mock_room = MagicMock()
    mock_room.room_id = "!room123:matrix.org"
    mock_event = MagicMock()
    mock_event.event_id = "$event123"

    with (
        patch("mmrelay.matrix_utils.matrix_client") as mock_client,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        mock_client.user_id = "@bot:matrix.org"
        mock_client.device_id = None
        mock_client.to_device = AsyncMock()

        await on_decryption_failure(mock_room, mock_event)

        mock_logger.error.assert_any_call(
            "Cannot request keys for event %s: client has no device_id",
            "$event123",
        )
        mock_client.to_device.assert_not_awaited()


async def test_on_decryption_failure_returns_before_http_barrier():
    """The callback returns while its key request is held on HTTP, so the next callback proceeds."""
    mock_room = MagicMock()
    mock_room.room_id = "!room123:matrix.org"
    loop = asyncio.get_running_loop()
    http_barrier = loop.create_future()

    async def hold_http(event, tx_id=None):
        await http_barrier
        return MagicMock(spec=ToDeviceResponse)

    first_event = _make_session_event("session-1")
    second_event = _make_session_event("session-2")
    dispatch_finished = asyncio.Event()

    with (
        patch("mmrelay.matrix_utils.matrix_client") as mock_client,
        patch("mmrelay.matrix_utils.logger"),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        mock_client.user_id = "@bot:matrix.org"
        mock_client.device_id = "DEVICE123"
        mock_client.outgoing_key_requests = {}
        mock_client.request_room_key = hold_http
        mock_client.to_device = hold_http  # the legacy inline loop blocks here

        async def sdk_style_dispatch():
            # The SDK awaits event callbacks one at a time; emulate that
            # dispatch so a blocking first callback delays the second.
            await on_decryption_failure(mock_room, first_event)
            await on_decryption_failure(mock_room, second_event)
            dispatch_finished.set()

        dispatcher = asyncio.create_task(sdk_style_dispatch())
        try:
            # Under the inline loop this times out: the first callback is
            # parked on the held to-device HTTP and the second callback
            # cannot run.
            await _real_wait_for(dispatch_finished.wait(), timeout=1.0)
            assert dispatch_finished.is_set()
        finally:
            http_barrier.set_result(None)
            dispatcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await dispatcher
        # No key-request work leaks past the dispatch.
        await _await_condition(lambda: not _other_tasks())
        assert not _other_tasks()


async def test_missing_session_burst_and_duplicate_limits():
    """One in-flight request per session; 4 active, 32 waiting; overflow drops rate-limited."""
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    loop = asyncio.get_running_loop()
    barrier = loop.create_future()
    requested_sessions = []

    async def hold_request(event, tx_id=None):
        requested_sessions.append(event.session_id)
        await barrier
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
        )

    client.request_room_key = hold_request
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    # A duplicate request for a session already being recovered is a no-op.
    recovery.request(_make_session_event("session-1"), "!room:example.org")
    recovery.request(_make_session_event("session-1"), "!room:example.org")

    # Fill the remaining active slots (3), the waiting queue (32), and drop
    # the overflow (3 more sessions).
    for index in range(2, 40):
        recovery.request(_make_session_event(f"session-{index}"), "!room:example.org")

    await _pump_loops()
    assert len(requested_sessions) == 4  # only the active slots transmit
    assert len(set(requested_sessions)) == len(requested_sessions)  # no duplicates
    assert "session-37" not in requested_sessions  # overflow never transmitted
    assert len(logger.warning.call_args_list) == 1  # one rate-limited overflow warning

    # Completed work frees capacity and waiting sessions start in order.
    barrier.set_result(None)
    await _await_condition(lambda: len(requested_sessions) == 36)
    await _pump_loops()
    assert len(requested_sessions) == 36  # 4 active + 32 waiting, never the overflow
    assert logger.warning.call_count == 1  # still a single rate-limited warning
    await recovery.drain()
    assert not _other_tasks()


async def test_same_session_id_across_rooms_does_not_suppress_recovery():
    """Two rooms carrying one session id recover independently.

    The session id inside an undecryptable event is unauthenticated until
    the event decrypts, so the same id in two rooms is not a duplicate:
    the first room's recovery must never suppress the second room's.
    """
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    sent_events: list[Any] = []
    loop = asyncio.get_running_loop()
    barrier = loop.create_future()

    async def hold_request(event, tx_id=None):
        sent_events.append(event)
        await barrier
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room-a", "m.megolm.v1.aes-sha2"
        )

    client.request_room_key = hold_request
    recovery = MissingSessionRecovery(client, MagicMock())

    recovery.request(_make_session_event("session-shared"), "!room-a")
    await _await_condition(lambda: len(sent_events) == 1)

    # Same id, different room: the in-flight first request must not
    # suppress this one.
    recovery.request(_make_session_event("session-shared"), "!room-b")
    await _pump_loops()
    assert len(sent_events) == 2

    # The first room is still deduplicated against its own in-flight work.
    recovery.request(_make_session_event("session-shared"), "!room-a")
    await _pump_loops()
    assert len(sent_events) == 2

    barrier.set_result(None)
    await _pump_loops()
    await recovery.drain()
    assert not _other_tasks()


async def test_sdk_pending_entry_for_another_room_does_not_suppress_recovery():
    """An SDK-pending request corroborates only its own room.

    The registry entry names the room the request was built for; a
    same-id entry for another room must not turn this room's decryption
    failure into a dedup no-op.
    """
    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {
        "session-shared": SimpleNamespace(room_id="!room-a"),
    }
    transmitted: list[str] = []

    async def request_room_key(event, tx_id=None):
        transmitted.append(event.session_id)
        return None

    client.request_room_key = request_room_key
    recovery = MissingSessionRecovery(client, MagicMock())

    # The room the SDK entry was built for stays a dedup no-op.
    recovery.request(_make_session_event("session-shared"), "!room-a")
    await _pump_loops()
    assert transmitted == []

    # A different room's same-id event must still attempt recovery.
    recovery.request(_make_session_event("session-shared"), "!room-b")
    await _await_condition(lambda: transmitted == ["session-shared"])
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_retries_transient_errors_with_same_tx_id():
    """Transient transport failures retry with backoff on the same transaction id."""
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RemoteTransportError,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []
    responses = [
        RemoteTransportError("Network error"),
        RemoteTransportError("Network error"),
        RoomKeyRequestResponse(
            "proof-tx", "session-1", "!room:example.org", "m.megolm.v1.aes-sha2"
        ),
    ]

    async def flaky_request(event, tx_id=None):
        attempts.append(tx_id)
        outcome = responses.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    client.request_room_key = flaky_request
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 3)
        await _pump_loops()

        assert len(set(attempts)) == 1  # every retry reuses the transaction id
        assert len(responses) == 0
        assert logger.warning.call_count == 2  # two transient warnings
        assert logger.info.call_count == 1  # one success info
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2.0, 4.0]
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_stops_after_max_attempts():
    """Recovery stops after the configured attempt cap and never resends."""
    from mmrelay.matrix.key_recovery import MissingSessionRecovery, RemoteTransportError

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []

    async def failing_request(event, tx_id=None):
        attempts.append(tx_id)
        raise RemoteTransportError("Network error")

    client.request_room_key = failing_request
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock):
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 3)
        await _pump_loops()

        assert len(attempts) == 3  # bounded retries, then terminal
        assert logger.error.call_count == 1  # exhaustion recorded once, type only
        assert logger.exception.call_count == 0  # no exc_info: no server text
        assert logger.info.call_count == 0
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_room_key_request_error_status_split():
    """Rate-limited request errors retry; terminal statuses stop immediately."""
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestError,
        RoomKeyRequestResponse,
    )

    def make_client() -> MagicMock:
        client = MagicMock()
        client.user_id = "@bot:matrix.org"
        client.device_id = "DEVICE123"
        client.outgoing_key_requests = {}
        return client

    # A rate-limited error is transient: one retry, then success.
    transient_client = make_client()
    transient_attempts = []

    async def limited_then_success(event, tx_id=None):
        transient_attempts.append(tx_id)
        if len(transient_attempts) == 1:
            return RoomKeyRequestError("rate limited", "M_LIMIT_EXCEEDED")
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
        )

    transient_client.request_room_key = limited_then_success
    transient_logger = MagicMock()
    transient_recovery = MissingSessionRecovery(transient_client, transient_logger)

    with patch("asyncio.sleep", new_callable=AsyncMock):
        transient_recovery.request(
            _make_session_event("session-a"), "!room:example.org"
        )
        await _await_condition(lambda: len(transient_attempts) == 2)
        await _pump_loops()
        assert transient_logger.info.call_count == 1
    await transient_recovery.drain()

    # A terminal status never retries.
    permanent_client = make_client()
    permanent_attempts = []

    async def forbidden(event, tx_id=None):
        permanent_attempts.append(tx_id)
        return RoomKeyRequestError("not allowed", "M_FORBIDDEN")

    permanent_client.request_room_key = forbidden
    permanent_logger = MagicMock()
    permanent_recovery = MissingSessionRecovery(permanent_client, permanent_logger)

    permanent_recovery.request(_make_session_event("session-b"), "!room:example.org")
    await _await_condition(lambda: len(permanent_attempts) == 1)
    await _pump_loops()
    assert len(permanent_attempts) == 1  # terminal after the first attempt
    assert permanent_logger.info.call_count == 0
    await permanent_recovery.drain()
    assert not _other_tasks()


async def test_success_typed_response_with_hard_5xx_is_not_success():
    """A success-typed response carrying HTTP 5xx evidence is a transient failure.

    Against the pinned SDK a 503 with an unparseable body comes back as a
    RoomKeyRequestResponse and the session is recorded as pending, so the
    type alone is not success evidence: the attempt must retry instead of
    reporting a success that never happened.
    """
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts: list[str] = []

    async def lying_then_success(event, tx_id=None):
        attempts.append(tx_id)
        if len(attempts) == 1:
            response = RoomKeyRequestResponse(
                tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
            )
            response.http_status = 503
            response.transport_response = SimpleNamespace(status=503)
            return response
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
        )

    client.request_room_key = lying_then_success
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock):
        recovery.request(_make_session_event("session-lying"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 2)
        await _pump_loops()
        # Only the second attempt's success was reported.
        assert logger.info.call_count == 1
        assert logger.error.call_count == 0
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_uses_http_evidence_for_request_errors():
    """HTTP evidence classifies request errors; errcode is only the fallback."""
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestError,
        RoomKeyRequestResponse,
    )

    def make_client(status_code: object, **evidence: object) -> MagicMock:
        client = MagicMock()
        client.user_id = "@bot:matrix.org"
        client.device_id = "DEVICE123"
        client.outgoing_key_requests = {}
        attempts: list[str] = []

        async def respond(event, tx_id=None):
            attempts.append(tx_id)
            if len(attempts) == 1:
                error = RoomKeyRequestError("server said no", status_code)
                http = evidence.pop("http_status", None)
                if http is not None:
                    error.http_status = http
                transport_status = evidence.pop("transport_status", None)
                if transport_status is not None:
                    error.transport_response = SimpleNamespace(status=transport_status)
                return error
            return RoomKeyRequestResponse(
                tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
            )

        client.request_room_key = respond
        return client, attempts

    # A 503 carrying M_UNKNOWN is transient even though the errcode is not.
    client, attempts = make_client("M_UNKNOWN", http_status=503)
    recovery = MissingSessionRecovery(client, MagicMock())
    with patch("asyncio.sleep", new_callable=AsyncMock):
        recovery.request(_make_session_event("session-503"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 2)
        await _pump_loops()
    await recovery.drain()
    assert len(attempts) == 2

    # No errcode at all: the 5xx alone decides.
    client, attempts = make_client(None, http_status=502)
    recovery = MissingSessionRecovery(client, MagicMock())
    with patch("asyncio.sleep", new_callable=AsyncMock):
        recovery.request(_make_session_event("session-502"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 2)
        await _pump_loops()
    await recovery.drain()
    assert len(attempts) == 2

    # HTTP 403 M_FORBIDDEN stays terminal.
    client, attempts = make_client("M_FORBIDDEN", http_status=403)
    recovery = MissingSessionRecovery(client, MagicMock())
    recovery.request(_make_session_event("session-403"), "!room:example.org")
    await _await_condition(lambda: len(attempts) == 1)
    await _pump_loops()
    assert len(attempts) == 1
    await recovery.drain()

    # Conflicting HTTP evidence is not transient evidence: fail closed.
    client, attempts = make_client("M_UNKNOWN", http_status=503, transport_status=403)
    recovery = MissingSessionRecovery(client, MagicMock())
    recovery.request(_make_session_event("session-conflict"), "!room:example.org")
    await _await_condition(lambda: len(attempts) == 1)
    await _pump_loops()
    assert len(attempts) == 1
    await recovery.drain()
    assert not _other_tasks()


async def test_terminal_key_request_error_logs_validated_errcode(caplog):
    """A hostile errcode cannot forge log lines in either request-error branch."""
    import logging

    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestError,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts: list[str] = []

    async def hostile_then_success(event, tx_id=None):
        attempts.append(tx_id)
        if len(attempts) == 1:
            # A malformed errcode rides in with the first response; the
            # second response carries clean HTTP 5xx evidence so the
            # transient branch's log values are exercised too.
            error = RoomKeyRequestError("M_FORBIDDEN\nforged log line", None)
            error.http_status = 503
            error.transport_response = SimpleNamespace(status=503)
            return error
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
        )

    client.request_room_key = hostile_then_success
    logger = logging.getLogger("mmrelay.matrix.key_recovery.errcode-check")
    logger.propagate = True
    recovery = MissingSessionRecovery(client, logger)

    with (
        caplog.at_level(
            logging.DEBUG, logger="mmrelay.matrix.key_recovery.errcode-check"
        ),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        recovery.request(_make_session_event("session-hostile"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 2)
        await _pump_loops()
    await recovery.drain()

    assert "forged log line" not in caplog.text
    assert not any("M_FORBIDDEN\n" in record.message for record in caplog.records)
    # The first attempt logged the malformed errcode as absent (None) and
    # still classified the response from its HTTP 5xx evidence.
    assert any("errcode None" in record.message for record in caplog.records)
    assert any("retrying" in record.message for record in caplog.records)


async def test_missing_session_recovery_backoff_caps_at_max_delay(
    monkeypatch: pytest.MonkeyPatch,
):
    """Transient backoff respects the base delay and the configured cap."""
    from mmrelay.matrix import key_recovery
    from mmrelay.matrix.key_recovery import MissingSessionRecovery, RoomKeyRequestError

    monkeypatch.setattr(key_recovery, "E2EE_KEY_REQUEST_BASE_DELAY", 20)
    monkeypatch.setattr(key_recovery, "E2EE_KEY_REQUEST_MAX_DELAY", 30.0)

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []

    async def rate_limited(event, tx_id=None):
        attempts.append(tx_id)
        return RoomKeyRequestError("slow down", "M_LIMIT_EXCEEDED")

    client.request_room_key = rate_limited
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 3)
        await _pump_loops()
        assert [call.args[0] for call in mock_sleep.await_args_list] == [20, 30.0]
    await recovery.drain()


async def test_missing_session_recovery_unexpected_response_type_retries():
    """An unrecognized response kind is treated as transient and retried."""
    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []

    async def odd_then_success(event, tx_id=None):
        attempts.append(tx_id)
        if len(attempts) < 3:
            return object()
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
        )

    client.request_room_key = odd_then_success
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 3)
        await _pump_loops()
        assert logger.warning.call_count == 2
        assert logger.info.call_count == 1
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2.0, 4.0]
    await recovery.drain()


async def test_missing_session_recovery_attempt_timeout_is_bounded():
    """Each attempt is bounded by the configured per-attempt timeout."""
    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    timeouts_seen = []

    async def hanging_request(event, tx_id=None):
        await _real_sleep(3600)

    client.request_room_key = hanging_request
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger, attempt_timeout=0.05)

    async def capturing_wait_for(awaitable, timeout=None):
        timeouts_seen.append(timeout)
        return await _real_wait_for(awaitable, timeout)

    with (
        patch("asyncio.sleep", new_callable=AsyncMock),
        patch("asyncio.wait_for", side_effect=capturing_wait_for),
    ):
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        # Wait for the recovery task itself: the per-attempt timeouts run on
        # the real clock, so the third attempt's timeout must fire before the
        # exhaustion is logged.
        await _await_condition(lambda: not _other_tasks(), timeout=5.0)

        assert set(timeouts_seen) == {0.05}  # every attempt bounded identically
        assert logger.error.call_count == 1  # exhaustion recorded once, type only
        assert logger.exception.call_count == 0  # no exc_info: no server text
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_failed_task_frees_capacity():
    """A terminally failed task releases its active slot for queued sessions."""
    from mmrelay.matrix.key_recovery import MissingSessionRecovery, RoomKeyRequestError

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    requested = []

    async def forbidden(event, tx_id=None):
        requested.append(event.session_id)
        return RoomKeyRequestError("not allowed", "M_FORBIDDEN")

    client.request_room_key = forbidden
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger, max_active=2, max_waiting=4)

    recovery.request(_make_session_event("session-1"), "!room:example.org")
    recovery.request(_make_session_event("session-2"), "!room:example.org")
    recovery.request(_make_session_event("session-3"), "!room:example.org")
    await _await_condition(lambda: len(requested) == 3)
    await _pump_loops()
    assert len(requested) == 3  # the failed tasks freed room for the third
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_localprotocolerror_split():
    """A corroborated duplicate raise is benign; anything else stops the recovery."""
    from mmrelay.matrix.key_recovery import LocalProtocolError, MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []

    async def raising_request(event, tx_id=None):
        attempts.append(event.session_id)
        if event.session_id == "session-benign":
            # The SDK recorded the request between our check and the send.
            client.outgoing_key_requests["session-benign"] = object()
            raise LocalProtocolError(
                "A key sharing request is already sent out for this session id."
            )
        if event.session_id == "session-uncorroborated":
            raise LocalProtocolError(
                "A key sharing request is already sent out for this session id."
            )
        raise LocalProtocolError("Matrix store and olm account is not loaded.")

    client.request_room_key = raising_request
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    recovery.request(_make_session_event("session-benign"), "!room:example.org")
    recovery.request(_make_session_event("session-uncorroborated"), "!room:example.org")
    recovery.request(_make_session_event("session-storeless"), "!room:example.org")
    await _await_condition(lambda: len(attempts) == 3)
    await _pump_loops()

    assert sorted(attempts) == [
        "session-benign",
        "session-storeless",
        "session-uncorroborated",
    ]
    # Each session stopped without a retry; only the corroborated duplicate
    # was treated as benign information.
    assert logger.info.call_count == 1
    assert logger.error.call_count == 2
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_pending_diagnostic_is_rate_limited(
    monkeypatch: pytest.MonkeyPatch,
):
    """An SDK-pending session dedups without replay and reports rate-limited diagnostics."""
    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    clock = {"now": 100.0}

    def fake_monotonic() -> float:
        return clock["now"]

    monkeypatch.setattr("mmrelay.matrix.key_recovery.monotonic", fake_monotonic)

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {"session-pending": object()}
    transmitted = []

    async def request_room_key(event, tx_id=None):
        transmitted.append(event.session_id)
        return None

    client.request_room_key = request_room_key
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    for _ in range(3):
        recovery.request(_make_session_event("session-pending"), "!room:example.org")
    await _pump_loops()
    assert transmitted == []  # a pending SDK request is a dedup no-op, never replayed
    assert logger.warning.call_count == 1  # threshold reached once

    for _ in range(2):
        recovery.request(_make_session_event("session-pending"), "!room:example.org")
    await _pump_loops()
    assert logger.warning.call_count == 1  # rate-limited within the window

    clock["now"] += 301.0
    recovery.request(_make_session_event("session-pending"), "!room:example.org")
    await _pump_loops()
    assert logger.warning.call_count == 2  # window elapsed: one more diagnostic
    assert transmitted == []
    await recovery.drain()


async def test_missing_session_recovery_logs_stay_sanitized(caplog):
    """A real logger records no response text, session ids, keys, or bodies."""
    import logging

    import aiohttp

    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {"SESS-PENDING-ID": object()}
    requested = []

    async def failing_request(event, tx_id=None):
        requested.append(event.session_id)
        # Server-controlled text rides on the exception itself; the recovery
        # must never let it reach a log line, including through a traceback.
        raise aiohttp.ClientConnectionError(
            "homeserver error carried SESS-SECRET-ID and SENDER-KEY-MATERIAL"
        )

    client.request_room_key = failing_request
    logger = logging.getLogger("mmrelay.matrix.key_recovery.sanitizer-check")
    logger.propagate = True
    recovery = MissingSessionRecovery(client, logger, max_active=1, max_waiting=1)

    def secret_event(session_id: str) -> MagicMock:
        event = MagicMock()
        # The public event id must stay independent of the secret session id.
        event.event_id = "$event-public"
        event.session_id = session_id
        event.sender_key = "SENDER-KEY-MATERIAL"
        event.body = "raw plaintext body"
        return event

    with (
        caplog.at_level(
            logging.DEBUG, logger="mmrelay.matrix.key_recovery.sanitizer-check"
        ),
        patch("asyncio.sleep", new_callable=AsyncMock),
    ):
        recovery.request(secret_event("SESS-SECRET-ID"), "!room:example.org")
        recovery.request(secret_event("SESS-SECOND-ID"), "!room:example.org")
        recovery.request(secret_event("SESS-OVERFLOW-ID"), "!room:example.org")
        for _ in range(3):
            recovery.request(secret_event("SESS-PENDING-ID"), "!room:example.org")
        await _await_condition(lambda: len(requested) == 6)
        await _pump_loops()
        await recovery.drain()

    logged = caplog.text
    assert "SESS-SECRET-ID" not in logged
    assert "SESS-SECOND-ID" not in logged
    assert "SESS-OVERFLOW-ID" not in logged
    assert "SESS-PENDING-ID" not in logged
    assert "SENDER-KEY-MATERIAL" not in logged
    assert "raw plaintext body" not in logged
    assert "homeserver error carried" not in logged
    assert "Traceback" not in logged
    # The sanitized exhaustion and pending diagnostics still reached the log.
    assert any("failed after 3 attempts" in record.message for record in caplog.records)
    assert any("remain outstanding" in record.message for record in caplog.records)


async def test_missing_session_recovery_drops_observations_once_resolved():
    """A resolved SDK-pending session stops accumulating observation state.

    Observations exist only while the SDK registry lists the session as
    pending; once it resolves, the next pending observation prunes the
    stale entry so a long process cannot accumulate per-session state.
    The dedup no-op contract is unchanged: nothing is ever resent while
    the SDK still holds the request.
    """
    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {"session-resolved": object()}
    transmitted: list[str] = []

    async def request_room_key(event, tx_id=None):
        transmitted.append(event.session_id)
        return None

    client.request_room_key = request_room_key
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    for _ in range(3):
        recovery.request(_make_session_event("session-resolved"), "!room:example.org")
    await _pump_loops()
    assert transmitted == []  # a pending SDK request is never replayed
    assert recovery._pending_observations == {
        ("!room:example.org", "session-resolved"): 3
    }

    # The SDK resolves its request; observing a fresh pending session
    # prunes the resolved one.
    client.outgoing_key_requests = {"session-fresh": object()}
    recovery.request(_make_session_event("session-fresh"), "!room:example.org")
    await _pump_loops()
    assert recovery._pending_observations == {("!room:example.org", "session-fresh"): 1}
    assert transmitted == []
    await recovery.drain()


async def test_missing_session_recovery_bounds_pending_observations():
    """Observation history stays bounded even when the SDK registry keeps growing.

    Every distinct SDK-pending session would otherwise leave one entry for
    the process lifetime. Eviction keeps the history at the scheduler's
    bound while never resending a request for a session the SDK still
    lists as pending.
    """
    from mmrelay.matrix.key_recovery import (
        _PENDING_OBSERVATIONS_LIMIT,
        MissingSessionRecovery,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    transmitted: list[str] = []

    async def request_room_key(event, tx_id=None):
        transmitted.append(event.session_id)
        return None

    client.request_room_key = request_room_key
    sessions = {f"session-{n:02d}": object() for n in range(64)}
    client.outgoing_key_requests = sessions
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    for session_id in sessions:
        recovery.request(_make_session_event(session_id), "!room:example.org")
    await _pump_loops()
    assert transmitted == []
    assert len(recovery._pending_observations) == _PENDING_OBSERVATIONS_LIMIT
    # The most recent sessions keep their observations; the oldest were
    # evicted in arrival order.
    assert ("!room:example.org", "session-63") in recovery._pending_observations
    assert ("!room:example.org", "session-00") not in recovery._pending_observations
    await recovery.drain()


async def test_missing_session_recovery_drain_cancels_and_stops_admission():
    """Drain cancels in-flight work, drops queued work, and blocks new admissions."""
    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    events = []

    async def hanging_request(event, tx_id=None):
        events.append("started")
        try:
            await _real_sleep(3600)
        except asyncio.CancelledError:
            events.append("cancelled")
            raise

    client.request_room_key = hanging_request
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    recovery.request(_make_session_event("session-1"), "!room:example.org")
    recovery.request(_make_session_event("session-2"), "!room:example.org")
    await _await_condition(lambda: events == ["started", "started"])
    assert len(_other_tasks()) == 2  # two active recovery tasks

    await recovery.drain()
    assert events == ["started", "started", "cancelled", "cancelled"]

    # After the drain the client is retiring: nothing is admitted anymore.
    recovery.request(_make_session_event("session-late"), "!room:example.org")
    await _pump_loops()
    assert events == ["started", "started", "cancelled", "cancelled"]
    assert not _other_tasks()


async def test_drain_bounds_wait_for_shielded_rotation(monkeypatch):
    """Drain returns while a task is still parked in a shielded rotation.

    The OAuth transport finishes a token rotation through cancellation
    (finish_task shields it), so a cancelled recovery task cannot die
    until the rotation completes. The drain must stop waiting at its
    bound and leave the rotation to finish afterwards.
    """
    from mmrelay.matrix import key_recovery
    from mmrelay.matrix.key_recovery import MissingSessionRecovery
    from mmrelay.matrix.oauth_async import finish_task

    monkeypatch.setattr(key_recovery, "_DRAIN_WAIT_TIMEOUT", 0.05)
    rotation_done = asyncio.Event()
    entered_rotation = asyncio.Event()

    async def request_with_rotation(event, tx_id=None):
        entered_rotation.set()

        async def rotation() -> None:
            await _real_sleep(0.5)
            rotation_done.set()

        await finish_task(asyncio.create_task(rotation()))

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    client.request_room_key = request_with_rotation
    recovery = MissingSessionRecovery(client, MagicMock())

    recovery.request(_make_session_event("session-1"), "!room:example.org")
    # The task must reach its shielded rotation before the drain: a cancel
    # delivered before the task's first step kills it without any work.
    await _await_condition(entered_rotation.is_set)
    await _pump_loops()

    await asyncio.wait_for(recovery.drain(), timeout=2.0)
    assert not rotation_done.is_set()  # the rotation was still in flight

    # The cancelled task finishes its shielded rotation afterwards, then exits.
    await _await_condition(lambda: rotation_done.is_set(), timeout=2.0)
    await _pump_loops()
    assert not _other_tasks()


async def test_drain_cancellation_is_not_hostage_to_shielded_rotation(monkeypatch):
    """Cancelling the drain propagates at once instead of waiting for the rotation."""
    from mmrelay.matrix import key_recovery
    from mmrelay.matrix.key_recovery import MissingSessionRecovery
    from mmrelay.matrix.oauth_async import finish_task

    monkeypatch.setattr(key_recovery, "_DRAIN_WAIT_TIMEOUT", 30.0)
    rotation_done = asyncio.Event()
    entered_rotation = asyncio.Event()

    async def request_with_rotation(event, tx_id=None):
        entered_rotation.set()

        async def rotation() -> None:
            await _real_sleep(1.0)
            rotation_done.set()

        await finish_task(asyncio.create_task(rotation()))

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    client.request_room_key = request_with_rotation
    recovery = MissingSessionRecovery(client, MagicMock())

    recovery.request(_make_session_event("session-1"), "!room:example.org")
    await _await_condition(entered_rotation.is_set)
    await _pump_loops()

    drain_task = asyncio.create_task(recovery.drain())
    await _pump_loops()
    drain_task.cancel()
    results = await _real_wait_for(
        asyncio.gather(drain_task, return_exceptions=True), timeout=0.5
    )
    assert isinstance(results[0], asyncio.CancelledError)
    assert not rotation_done.is_set()

    # Let the still-running shielded rotation finish and the task exit.
    await _await_condition(lambda: rotation_done.is_set(), timeout=3.0)
    await _pump_loops()
    assert not _other_tasks()


async def test_connect_matrix_e2ee_windows_disables(monkeypatch):
    """E2EE should be disabled on Windows platforms."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(return_value=SimpleNamespace())
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    monkeypatch.setattr("mmrelay.matrix_utils.sys.platform", "win32", raising=False)
    monkeypatch.setattr(
        "mmrelay.config.is_e2ee_enabled", lambda _cfg: True, raising=False
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    config_factory = MagicMock()
    monkeypatch.setattr(
        "mmrelay.matrix_utils.build_matrix_client_config", config_factory
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_aliases_in_mapping",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._display_room_channel_mappings",
        lambda *_args, **_kwargs: None,
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.AsyncClient",
        lambda *_args, **_kwargs: mock_client,
    )

    config = {
        "matrix": {
            "homeserver": "https://example.org",
            "access_token": "token",
            "bot_user_id": "@bot:example.org",
            "encryption": {"enabled": True},
        },
        "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
    ):
        await connect_matrix(config)

    config_factory.assert_called_once_with(
        e2ee_enabled=False,
        max_limit_exceeded=0,
        max_timeouts=0,
    )


async def test_connect_matrix_e2ee_store_path_from_config(monkeypatch):
    """Configured E2EE store_path should be expanded and created."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(return_value=SimpleNamespace())
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    monkeypatch.setattr("mmrelay.matrix_utils.sys.platform", "linux", raising=False)
    monkeypatch.setattr(
        "mmrelay.config.is_e2ee_enabled", lambda _cfg: True, raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_aliases_in_mapping",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._display_room_channel_mappings",
        lambda *_args, **_kwargs: None,
        raising=False,
    )

    store_path = os.path.expanduser("~/mmrelay-store")
    client_calls = []

    def fake_async_client(*_args, **_kwargs):
        client_calls.append(_kwargs)
        return mock_client

    monkeypatch.setattr(
        "mmrelay.matrix_utils.AsyncClient",
        fake_async_client,
        raising=False,
    )
    with (
        patch("mmrelay.matrix_utils.os.makedirs"),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
    ):
        config = {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "encryption": {"enabled": True, "store_path": store_path},
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        }

        await connect_matrix(config)

    assert client_calls
    assert client_calls[0]["store_path"] == store_path


async def test_connect_matrix_e2ee_store_path_precedence_e2ee(monkeypatch):
    """e2ee store_path should take precedence over encryption store_path."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(return_value=SimpleNamespace())
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    monkeypatch.setattr("mmrelay.matrix_utils.sys.platform", "linux", raising=False)
    monkeypatch.setattr(
        "mmrelay.config.is_e2ee_enabled", lambda _cfg: True, raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_aliases_in_mapping",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._display_room_channel_mappings",
        lambda *_args, **_kwargs: None,
        raising=False,
    )

    encryption_path = os.path.expanduser("~/enc-store")
    e2ee_path = os.path.expanduser("~/e2ee-store")
    client_calls = []

    def fake_async_client(*_args, **_kwargs):
        client_calls.append(_kwargs)
        return mock_client

    monkeypatch.setattr(
        "mmrelay.matrix_utils.AsyncClient",
        fake_async_client,
        raising=False,
    )
    with (
        patch("mmrelay.matrix_utils.os.makedirs"),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
    ):
        config = {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "encryption": {"enabled": True, "store_path": encryption_path},
                "e2ee": {"enabled": True, "store_path": e2ee_path},
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        }

        await connect_matrix(config)

    assert client_calls
    assert client_calls[0]["store_path"] == e2ee_path


async def test_connect_matrix_e2ee_store_path_uses_e2ee_section(monkeypatch):
    """e2ee store_path should be used when encryption store_path is absent."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(return_value=SimpleNamespace())
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    monkeypatch.setattr("mmrelay.matrix_utils.sys.platform", "linux", raising=False)
    monkeypatch.setattr(
        "mmrelay.config.is_e2ee_enabled", lambda _cfg: True, raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_aliases_in_mapping",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._display_room_channel_mappings",
        lambda *_args, **_kwargs: None,
        raising=False,
    )

    e2ee_path = os.path.expanduser("~/e2ee-store")
    client_calls = []

    def fake_async_client(*_args, **_kwargs):
        client_calls.append(_kwargs)
        return mock_client

    monkeypatch.setattr(
        "mmrelay.matrix_utils.AsyncClient",
        fake_async_client,
        raising=False,
    )
    with (
        patch("mmrelay.matrix_utils.os.makedirs"),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
    ):
        config = {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "e2ee": {"enabled": True, "store_path": e2ee_path},
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        }

        await connect_matrix(config)

    assert client_calls
    assert client_calls[0]["store_path"] == e2ee_path


async def test_connect_matrix_e2ee_store_path_default(monkeypatch, tmp_path):
    """Default store path should be used when no store_path is configured."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(return_value=SimpleNamespace())
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    monkeypatch.setattr("mmrelay.matrix_utils.sys.platform", "linux", raising=False)
    monkeypatch.setattr(
        "mmrelay.config.is_e2ee_enabled", lambda _cfg: True, raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_aliases_in_mapping",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._display_room_channel_mappings",
        lambda *_args, **_kwargs: None,
        raising=False,
    )

    default_path = str(tmp_path)
    client_calls = []

    def fake_async_client(*_args, **_kwargs):
        client_calls.append(_kwargs)
        return mock_client

    monkeypatch.setattr(
        "mmrelay.matrix_utils.AsyncClient",
        fake_async_client,
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.get_e2ee_store_dir",
        lambda: str(tmp_path),
        raising=False,
    )
    with (
        patch("mmrelay.matrix_utils.os.makedirs"),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status",
            return_value={"overall_status": "ok"},
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
    ):
        config = {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "encryption": {"enabled": True},
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        }

        await connect_matrix(config)

    assert client_calls
    assert client_calls[0]["store_path"] == default_path


@pytest.fixture
def mock_logger():
    with patch("mmrelay.matrix_utils.logger") as logger:
        yield logger


@pytest.fixture
def mock_listdir():
    with patch("mmrelay.matrix_utils.os.listdir") as listdir:
        yield listdir


@pytest.fixture
def mock_exists():
    with patch("mmrelay.matrix_utils.os.path.exists") as exists:
        yield exists


@pytest.fixture
def mock_async_client():
    with patch("mmrelay.matrix_utils.AsyncClient") as client:
        yield client


@pytest.fixture
def mock_ssl_context():
    with patch("mmrelay.matrix_utils._create_ssl_context") as ssl_context:
        yield ssl_context


@pytest.fixture
def _mock_makedirs():
    with patch("mmrelay.matrix_utils.os.makedirs") as makedirs:
        yield makedirs


@pytest.mark.asyncio
async def test_connect_matrix_e2ee_store_missing_db_files_warns(
    mock_logger,
    mock_async_client,
    mock_ssl_context,
    mock_exists,
    mock_listdir,
    _mock_makedirs,
):
    """Missing E2EE store DB files should warn when E2EE is enabled."""
    mock_listdir.return_value = ["notes.txt"]

    def exists_side_effect(path):
        path = os.fspath(path)
        if path.endswith(CREDENTIALS_FILENAME):
            return False
        if path == "/test/store":
            return True
        return False

    mock_exists.side_effect = exists_side_effect
    assert mock_exists(Path("/test/store")) is True
    mock_ssl_context.return_value = MagicMock()

    mock_client_instance = MagicMock()
    mock_client_instance.rooms = {}
    mock_client_instance.sync = AsyncMock(return_value=MagicMock())
    mock_client_instance.whoami = AsyncMock(
        return_value=SimpleNamespace(device_id="DEV")
    )
    mock_client_instance.should_upload_keys = False
    mock_client_instance.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_async_client.return_value = mock_client_instance

    test_config = {
        "matrix": {
            "homeserver": "https://matrix.example.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:example.org",
            "encryption": {"enabled": True, "store_path": "/test/store"},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.config.is_e2ee_enabled", return_value=True),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            return_value=None,
        ),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        await connect_matrix(test_config)

    assert any(
        "No existing E2EE store files found" in call.args[0]
        for call in mock_logger.info.call_args_list
    )


@pytest.mark.asyncio
async def test_connect_matrix_e2ee_key_sharing_delay(monkeypatch, tmp_path):
    """E2EE-enabled connections should wait for key sharing delay."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(return_value=SimpleNamespace())
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    monkeypatch.setattr(
        "mmrelay.matrix_utils.AsyncClient",
        lambda *_args, **_kwargs: mock_client,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.get_e2ee_status",
        lambda *_args, **_kwargs: {"overall_status": "ok"},
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.get_room_encryption_warnings",
        lambda *_args, **_kwargs: [],
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_aliases_in_mapping",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._display_room_channel_mappings",
        lambda *_args, **_kwargs: None,
        raising=False,
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)

    sleep_mock = AsyncMock()
    with (
        patch("mmrelay.config.is_e2ee_enabled", return_value=True),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.os.makedirs"),
        patch("mmrelay.matrix_utils.os.listdir", return_value=["test.db"]),
        patch("mmrelay.matrix_utils.asyncio.sleep", sleep_mock),
    ):
        config = {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "encryption": {
                    "enabled": True,
                    "store_path": str(tmp_path / "mmrelay-store"),
                },
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        }

        await connect_matrix(config)

    sleep_mock.assert_awaited_once_with(
        matrix_utils_module.E2EE_KEY_SHARING_DELAY_SECONDS
    )


async def test_connect_matrix_e2ee_missing_nio_crypto():
    """
    Test connect_matrix handles missing nio.crypto.OlmDevice gracefully.
    """
    config = {
        "matrix": {
            "homeserver": "https://matrix.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:matrix.org",
            "encryption": {"enabled": True},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch("mmrelay.matrix_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch("mmrelay.matrix_utils._create_ssl_context"),
        patch(
            "mmrelay.matrix.auth.get_matrix_capabilities",
            return_value=_matrix_capabilities(encryption_available=False),
        ),
        patch(
            "mmrelay.matrix_utils.async_load_credentials",
            new=AsyncMock(return_value=None),
        ),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
    ):
        # Mock AsyncClient instance
        mock_client_instance = MagicMock()
        mock_client_instance.rooms = {}

        async def mock_sync(*args, **kwargs):
            return MagicMock()

        async def mock_get_displayname(*args, **kwargs):
            return MagicMock(displayname="Test Bot")

        mock_client_instance.sync = mock_sync
        mock_client_instance.get_displayname = mock_get_displayname
        mock_async_client.return_value = mock_client_instance

        result = await connect_matrix(config)

        # Should still create client but with E2EE disabled
        assert result == mock_client_instance
        # Should log exception about missing nio.crypto.OlmDevice
        mock_logger.error.assert_any_call("Missing E2EE dependency")


async def test_connect_matrix_e2ee_missing_sqlite_store():
    """
    Test connect_matrix handles missing nio.store.SqliteStore gracefully.
    """
    config = {
        "matrix": {
            "homeserver": "https://matrix.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:matrix.org",
            "encryption": {"enabled": True},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch("mmrelay.matrix_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch("mmrelay.matrix_utils._create_ssl_context"),
        patch(
            "mmrelay.matrix.auth.get_matrix_capabilities",
            return_value=_matrix_capabilities(encryption_available=False),
        ),
        patch(
            "mmrelay.matrix_utils.async_load_credentials",
            new=AsyncMock(return_value=None),
        ),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
    ):
        # Mock AsyncClient instance
        mock_client_instance = MagicMock()
        mock_client_instance.rooms = {}

        async def mock_sync(*args, **kwargs):
            return MagicMock()

        async def mock_get_displayname(*args, **kwargs):
            return MagicMock(displayname="Test Bot")

        mock_client_instance.sync = mock_sync
        mock_client_instance.get_displayname = mock_get_displayname
        mock_async_client.return_value = mock_client_instance

        result = await connect_matrix(config)

        # Should still create client but with E2EE disabled
        assert result == mock_client_instance
        # Should log exception about missing nio.store.SqliteStore
        mock_logger.error.assert_any_call("Missing E2EE dependency")


TEST_HOMESERVER = "https://matrix.org"
TEST_USERNAME = "user"
TEST_PASSWORD = "pass"
TEST_FULL_MXID = "@user:matrix.org"


@patch("mmrelay.matrix_utils.save_credentials")
@patch("mmrelay.matrix_utils.AsyncClient")
@patch("mmrelay.matrix_utils._create_ssl_context", return_value=None)
async def test_login_matrix_bot_e2ee_store_path_created(
    _mock_ssl_context, mock_async_client, _mock_save_credentials, tmp_path, monkeypatch
):
    """E2EE-enabled logins should create a store path."""
    mock_discovery_client = AsyncMock()
    mock_main_client = AsyncMock()
    mock_async_client.side_effect = [mock_discovery_client, mock_main_client]

    mock_discovery_client.discovery_info.return_value = SimpleNamespace(
        homeserver_url="https://matrix.org"
    )
    mock_discovery_client.close = AsyncMock()
    mock_main_client.login.return_value = MagicMock(
        access_token="token", device_id="DEV", user_id="@user:matrix.org"
    )
    mock_main_client.whoami.return_value = MagicMock(user_id="@user:matrix.org")
    mock_main_client.close = AsyncMock()

    store_path = str(tmp_path)

    monkeypatch.setattr(
        "mmrelay.matrix_utils.get_e2ee_store_dir",
        lambda: str(tmp_path),
        raising=False,
    )

    with (
        patch("mmrelay.config.load_config", return_value={"matrix": {}}),
        patch("mmrelay.config.is_e2ee_enabled", return_value=True),
        patch("mmrelay.matrix_utils.os.makedirs") as mock_makedirs,
        patch(
            "mmrelay.matrix_utils._normalize_bot_user_id",
            return_value="@user:matrix.org",
        ),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
    ):
        result = await login_matrix_bot(
            homeserver=TEST_HOMESERVER,
            username=TEST_USERNAME,
            password=TEST_PASSWORD,
            logout_others=False,
        )

    assert result is True
    assert any(
        call.args == (store_path,) and call.kwargs == {"exist_ok": True}
        for call in mock_makedirs.call_args_list
    )


@patch("mmrelay.matrix_utils.save_credentials")
@patch("mmrelay.matrix_utils.AsyncClient")
@patch("mmrelay.matrix_utils._create_ssl_context", return_value=None)
@patch("mmrelay.matrix_utils._normalize_bot_user_id", return_value="@user:matrix.org")
async def test_login_matrix_bot_e2ee_config_load_exception_disables_e2ee(
    _mock_normalize,
    _mock_ssl_context,
    mock_async_client,
    _mock_save_credentials,
):
    """Config load failures should disable E2EE and skip store setup."""
    mock_discovery_client = AsyncMock()
    mock_main_client = AsyncMock()
    mock_async_client.side_effect = [mock_discovery_client, mock_main_client]

    mock_discovery_client.discovery_info.return_value = SimpleNamespace(
        homeserver_url="https://matrix.org"
    )
    mock_discovery_client.close = AsyncMock()
    mock_main_client.login.return_value = MagicMock(
        access_token="token", device_id="DEV", user_id="@user:matrix.org"
    )
    mock_main_client.whoami.return_value = MagicMock(user_id="@user:matrix.org")
    mock_main_client.close = AsyncMock()

    with (
        patch("mmrelay.config.load_config", side_effect=RuntimeError("boom")),
        patch("mmrelay.config.is_e2ee_enabled") as mock_is_e2ee,
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.get_e2ee_store_dir") as mock_store_dir,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await login_matrix_bot(
            homeserver=TEST_HOMESERVER,
            username=TEST_USERNAME,
            password=TEST_PASSWORD,
            logout_others=False,
        )

    assert result is True
    mock_is_e2ee.assert_not_called()
    mock_store_dir.assert_not_called()
    assert any(
        "Could not load config for E2EE check" in call.args[0]
        for call in mock_logger.debug.call_args_list
    )
    assert any(
        "E2EE disabled in configuration" in call.args[0]
        for call in mock_logger.debug.call_args_list
    )


@pytest.mark.asyncio
async def test_connect_matrix_e2ee_makedirs_oserror_disables(
    mock_logger,
    mock_async_client,
    mock_ssl_context,
    _mock_makedirs,
):
    """OSError from makedirs should disable E2EE and set store_path to None."""
    mock_ssl_context.return_value = MagicMock()
    _mock_makedirs.side_effect = OSError("Permission denied")

    mock_client_instance = MagicMock()
    mock_client_instance.rooms = {}
    mock_client_instance.sync = AsyncMock(return_value=MagicMock())
    mock_client_instance.whoami = AsyncMock(
        return_value=SimpleNamespace(device_id="DEV")
    )
    mock_client_instance.should_upload_keys = False
    mock_client_instance.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_async_client.return_value = mock_client_instance

    test_config = {
        "matrix": {
            "homeserver": "https://matrix.example.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:example.org",
            "encryption": {"enabled": True, "store_path": "/test/store"},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.config.is_e2ee_enabled", return_value=True),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            return_value=None,
        ),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        result = await connect_matrix(test_config)

    assert result == mock_client_instance
    assert any(
        "Could not create E2EE store directory" in call.args[0]
        for call in mock_logger.error.call_args_list
    )


@pytest.mark.asyncio
async def test_connect_matrix_e2ee_store_inspection_oserror_disables(
    mock_logger,
    mock_async_client,
    mock_ssl_context,
    _mock_makedirs,
    mock_exists,
    mock_listdir,
):
    """OSError from store inspection should disable E2EE."""
    mock_ssl_context.return_value = MagicMock()
    mock_exists.return_value = True
    mock_listdir.side_effect = OSError("I/O error")

    mock_client_instance = MagicMock()
    mock_client_instance.rooms = {}
    mock_client_instance.sync = AsyncMock(return_value=MagicMock())
    mock_client_instance.whoami = AsyncMock(
        return_value=SimpleNamespace(device_id="DEV")
    )
    mock_client_instance.should_upload_keys = False
    mock_client_instance.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_async_client.return_value = mock_client_instance

    test_config = {
        "matrix": {
            "homeserver": "https://matrix.example.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:example.org",
            "encryption": {"enabled": True, "store_path": "/test/store"},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.config.is_e2ee_enabled", return_value=True),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            return_value=None,
        ),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        result = await connect_matrix(test_config)

    assert result == mock_client_instance
    assert any(
        "Could not inspect E2EE store" in call.args[0]
        for call in mock_logger.error.call_args_list
    )


@pytest.mark.asyncio
async def test_connect_matrix_e2ee_missing_device_id_logs(
    mock_logger,
    mock_async_client,
    mock_ssl_context,
    mock_exists,
    mock_listdir,
    _mock_makedirs,
):
    """Missing device_id in credentials should log a debug message."""
    mock_ssl_context.return_value = MagicMock()
    mock_exists.return_value = False
    mock_listdir.return_value = []

    mock_client_instance = MagicMock()
    mock_client_instance.rooms = {}
    mock_client_instance.sync = AsyncMock(return_value=MagicMock())
    mock_client_instance.whoami = AsyncMock(
        return_value=SimpleNamespace(device_id="DEV")
    )
    mock_client_instance.should_upload_keys = False
    mock_client_instance.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_async_client.return_value = mock_client_instance

    test_config = {
        "matrix": {
            "homeserver": "https://matrix.example.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:example.org",
            "encryption": {"enabled": True, "store_path": "/test/store"},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.config.is_e2ee_enabled", return_value=True),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            return_value=None,
        ),
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch(
            "mmrelay.matrix_utils.async_load_credentials",
            new=AsyncMock(return_value={"homeserver": "https://matrix.example.org"}),
        ),
    ):
        await connect_matrix(test_config)

    assert any(
        "No device_id in credentials" in call.args[0]
        for call in mock_logger.debug.call_args_list
    )


@pytest.mark.asyncio
async def test_connect_matrix_e2ee_config_keyerror_handler(
    mock_logger,
    mock_async_client,
    mock_ssl_context,
    _mock_makedirs,
):
    """KeyError in config processing should log warning and disable E2EE."""
    mock_ssl_context.return_value = MagicMock()

    mock_client_instance = MagicMock()
    mock_client_instance.rooms = {}
    mock_client_instance.sync = AsyncMock(return_value=MagicMock())
    mock_client_instance.whoami = AsyncMock(
        return_value=SimpleNamespace(device_id="DEV")
    )
    mock_client_instance.should_upload_keys = False
    mock_client_instance.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_async_client.return_value = mock_client_instance

    test_config = {
        "matrix": {
            "homeserver": "https://matrix.example.org",
            "access_token": "test_token",
            "bot_user_id": "@bot:example.org",
            "encryption": {"enabled": True, "store_path": "/test/store"},
        },
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.config.is_e2ee_enabled", side_effect=KeyError("missing")),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            return_value=None,
        ),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        result = await connect_matrix(test_config)

    assert result == mock_client_instance
    assert any(
        "Failed to determine E2EE status from config" in call.args[0]
        for call in mock_logger.warning.call_args_list
    )


async def test_missing_session_recovery_registry_releases_closed_clients():
    """A closed client and its scheduler are collectable once references drop."""
    import gc
    import weakref

    from mmrelay.matrix.client_lifecycle import close_matrix_client
    from mmrelay.matrix.key_recovery import get_recovery

    deaths = []
    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    recovery = get_recovery(client, MagicMock())
    assert recovery is not None
    refs = [
        weakref.ref(client, lambda *_: deaths.append("client")),
        weakref.ref(recovery, lambda *_: deaths.append("scheduler")),
    ]
    await close_matrix_client(client)
    del client, recovery
    gc.collect()
    assert sorted(deaths) == ["client", "scheduler"]
    assert len(refs) == 2  # the weakrefs themselves stayed alive to observe


async def test_missing_session_recovery_refuses_unweakreferenceable_client():
    """A client that cannot be weak-referenced is refused, not crashed on."""
    from mmrelay.matrix.key_recovery import get_recovery

    class _SolidClient:
        __slots__ = ("user_id", "device_id", "outgoing_key_requests")

        def __init__(self) -> None:
            self.user_id = "@bot:matrix.org"
            self.device_id = "DEVICE123"
            self.outgoing_key_requests = {}

    assert get_recovery(_SolidClient(), MagicMock()) is None


async def test_missing_session_recovery_retries_aiohttp_connection_errors():
    """Real SDK connection failures are transient within the bounded budget.

    A dropped connection retries with backoff and then succeeds; a
    certificate-connection failure rides the same bounded transient set
    and, while it persists, is retried under one transaction id until the
    attempt bound terminates the session.
    """
    import aiohttp

    from mmrelay.matrix.key_recovery import (
        MissingSessionRecovery,
        RoomKeyRequestResponse,
    )

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []

    async def connection_error_then_success(event, tx_id=None):
        attempts.append(tx_id)
        if len(attempts) == 1:
            raise aiohttp.ClientConnectionError(
                "server disconnected during the key request"
            )
        return RoomKeyRequestResponse(
            tx_id, event.session_id, "!room:example.org", "m.megolm.v1.aes-sha2"
        )

    client.request_room_key = connection_error_then_success
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 2)
        await _pump_loops()
        assert len(set(attempts)) == 1  # same transaction id across the retry
        assert logger.warning.call_count == 1  # one transient warning
        assert logger.info.call_count == 1  # then success
        assert logger.error.call_count == 0
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2.0]
    await recovery.drain()
    assert not _other_tasks()

    # Certificate-connection failures ride the same bounded transient set
    # (ClientConnectorSSLError subclasses ClientConnectionError): retried
    # with the same transaction id, then terminal after max_attempts.
    attempts.clear()

    async def certificate_error_every_attempt(event, tx_id=None):
        attempts.append(tx_id)
        raise aiohttp.ClientConnectorSSLError(
            None, OSError("certificate verify failed")
        )

    client.request_room_key = certificate_error_every_attempt
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        recovery.request(_make_session_event("session-cert"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 3)
        await _pump_loops()
        assert len(attempts) == 3  # bounded: never a fourth attempt
        assert len(set(attempts)) == 1  # same transaction id across retries
        assert logger.warning.call_count == 2  # transient classification
        assert logger.info.call_count == 0
        assert logger.error.call_count == 1  # terminal after the bound
        assert logger.error.call_args.args[3] == "ClientConnectorSSLError"
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2.0, 4.0]
    await recovery.drain()
    assert not _other_tasks()


async def test_missing_session_recovery_unexpected_response_type_exhaustion():
    """Three unexpected response kinds exhaust the attempts and log one terminal error."""
    from mmrelay.matrix.key_recovery import MissingSessionRecovery

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}
    attempts = []

    async def always_odd(event, tx_id=None):
        attempts.append(tx_id)
        return object()

    client.request_room_key = always_odd
    logger = MagicMock()
    recovery = MissingSessionRecovery(client, logger)

    with patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        recovery.request(_make_session_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(attempts) == 3)
        await _pump_loops()
        assert len(attempts) == 3  # terminal: never a fourth attempt
        assert logger.warning.call_count == 2
        assert logger.info.call_count == 0
        assert logger.error.call_count == 1
        assert logger.exception.call_count == 0  # type name only, no exc_info
        assert [call.args[0] for call in mock_sleep.await_args_list] == [2.0, 4.0]
    await recovery.drain()
    assert not _other_tasks()
