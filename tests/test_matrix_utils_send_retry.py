"""Send-retry classification, server cooldowns, and per-attempt authorization.

Split from tests/test_matrix_utils_relay.py per the testing guide's
2,000-line file cap. The shared send doubles (RoomSendError,
_absent_encryption_event, _confirmed_send) stay in the relay module and
are imported from there.
"""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nio import RoomGetStateEventError

import mmrelay.matrix_utils
from mmrelay.matrix_utils import _send_matrix_message_with_retry
from tests.test_matrix_utils_relay import (
    RoomSendError,
    _absent_encryption_event,
    _confirmed_send,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("reset_matrix_utils_globals"),
]

# ============================================================================
# Send retry classification, server cooldowns, and per-attempt authorization
# ============================================================================


sleep_calls: list[float] = []


async def _record_sleep(seconds: float = 0.0) -> None:
    """Stand in for asyncio.sleep, recording each requested delay."""
    sleep_calls.append(seconds)


async def sent_attempts(error: object) -> int:
    """Run one retry-loop call whose first attempt fails with ``error``.

    Any later attempt returns a confirmed send. The return value is the
    number of ``room_send`` awaits, and every retry sleep is recorded in
    ``sleep_calls``, which is cleared at the start of each call.
    """
    sleep_calls.clear()
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    responses = [error, _confirmed_send("$sent"), _confirmed_send("$sent")]

    async def _first_error_then_confirmed(**kwargs):
        return responses.pop(0) if responses else _confirmed_send("$sent")

    mock_client.room_send = AsyncMock(side_effect=_first_error_then_confirmed)
    with patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep):
        await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )
    return mock_client.room_send.await_count


async def test_definitive_and_unknown_stop_without_retry():
    assert (
        await sent_attempts(
            RoomSendError("denied", status_code="M_FORBIDDEN", http_status=403)
        )
        == 1
    )
    assert await sent_attempts(RoomSendError("unknown")) == 1


async def test_retry_after_is_honored_or_stopped():
    assert (
        await sent_attempts(
            RoomSendError(
                "slow",
                status_code="M_LIMIT_EXCEEDED",
                http_status=429,
                retry_after_ms=2500,
            )
        )
        == 2
    )
    assert sleep_calls == [2.5]
    assert (
        await sent_attempts(
            RoomSendError(
                "too long",
                status_code="M_LIMIT_EXCEEDED",
                http_status=429,
                retry_after_ms=40000,
            )
        )
        == 1
    )


async def test_typed_503_retries_reuses_tx_id_across_attempts():
    """A typed 503 retries to exhaustion on one stable transaction id."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(
        return_value=RoomSendError(
            "unavailable", status_code="M_UNKNOWN", http_status=503
        )
    )

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 4
    tx_ids = [
        call.kwargs.get("tx_id") for call in mock_client.room_send.await_args_list
    ]
    assert len(set(tx_ids)) == 1
    assert isinstance(tx_ids[0], str)
    assert tx_ids[0].startswith("mmrelay-")


@pytest.mark.parametrize(
    "response",
    [
        _confirmed_send("$bad id"),
        _confirmed_send("$"),
        _confirmed_send("$event123", room_id="!foreign:matrix.org"),
        _confirmed_send("$event123", status=503),
    ],
    ids=["malformed-id-space", "bare-$", "foreign-room", "success-over-503"],
)
async def test_unconfirmed_success_shapes_stop_without_retry(response):
    """Invalid success-shaped results stop unconfirmed without replay.

    A 2xx response with a malformed event id, a response for a foreign
    room, and a success-shaped response over a 503 transport status are
    not `RoomSendError`, so none of them is retried as transient: the
    loop stops on the first attempt with one unconfirmed diagnostic.
    """
    sleep_calls.clear()
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=response)

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 1
    assert sleep_calls == []
    diagnostics = [
        call
        for call in mock_logger.error.call_args_list
        if call.args
        and "was not confirmed by the response; not retrying" in str(call.args[0])
    ]
    assert len(diagnostics) == 1
    assert "!room:matrix.org" in str(diagnostics[0].args)


async def test_retry_after_beyond_float_range_stops_without_sleep():
    """A non-negative integer cooldown without a float representation is over-cap."""
    huge = int("9" * 400)
    error = RoomSendError(
        "huge", status_code="M_LIMIT_EXCEEDED", http_status=429, retry_after_ms=huge
    )
    assert await sent_attempts(error) == 1
    assert sleep_calls == []


async def test_over_cap_cooldown_on_final_attempt_logs_diagnostic():
    """The over-cap cooldown diagnostic fires on the last attempt too.

    Attempts one to three return a 429 with a cooldown inside the retry
    cap and are honored exactly; the fourth attempt returns a 429 whose
    cooldown exceeds the cap, so the loop stops with the cap diagnostic,
    no sleep after it, and `None`.
    """
    sleep_calls.clear()
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    honored = RoomSendError(
        "slow",
        status_code="M_LIMIT_EXCEEDED",
        http_status=429,
        retry_after_ms=2500,
    )
    over_cap = RoomSendError(
        "too long",
        status_code="M_LIMIT_EXCEEDED",
        http_status=429,
        retry_after_ms=40000,
    )
    responses = [honored, honored, honored, over_cap]

    async def _cooldown_sequence(**kwargs):
        return responses.pop(0)

    mock_client.room_send = AsyncMock(side_effect=_cooldown_sequence)

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 4
    assert sleep_calls == [2.5, 2.5, 2.5]
    cap_diagnostics = [
        call
        for call in mock_logger.error.call_args_list
        if call.args and "retry cap; not retrying" in str(call.args[0])
    ]
    assert len(cap_diagnostics) == 1
    assert "!room:matrix.org" in str(cap_diagnostics[0].args)


async def test_finite_retry_after_seconds_handles_beyond_float_int():
    """The helper is total for every retry_after_ms the SDK can produce.

    The error schema types ``retry_after_ms`` as an unbounded integer and
    ``ErrorResponse.from_dict`` passes it through unvalidated, so an
    integer literal beyond float range arrives as a Python ``int``. The
    helper must classify it as an over-cap delay without raising, and must
    decline negative, bool, and absent values. The real-SDK parse is
    proven by
    tests/test_matrix_sdk_contracts.py::test_real_sdk_parse_of_beyond_float_retry_after_reaches_callback.
    """
    from mmrelay.matrix.relay import _finite_retry_after_seconds

    huge = int("9" * 400)
    beyond_float = RoomSendError(
        "huge", status_code="M_LIMIT_EXCEEDED", http_status=429, retry_after_ms=huge
    )
    delay = _finite_retry_after_seconds(beyond_float)
    assert delay is not None
    assert delay > 30.0
    assert _finite_retry_after_seconds(RoomSendError("plain")) is None
    assert (
        _finite_retry_after_seconds(
            RoomSendError("neg", status_code="M_LIMIT_EXCEEDED", retry_after_ms=-1)
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError("flag", status_code="M_LIMIT_EXCEEDED", retry_after_ms=True)
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError(
                "nan", status_code="M_LIMIT_EXCEEDED", retry_after_ms=float("nan")
            )
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError(
                "inf", status_code="M_LIMIT_EXCEEDED", retry_after_ms=float("inf")
            )
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError("zero", status_code="M_LIMIT_EXCEEDED", retry_after_ms=0)
        )
        == 0.0
    )


async def test_room_send_failure_kind_maps_status_and_errcode_evidence():
    """Hard status evidence classifies first; errcode only without a status."""
    from mmrelay.matrix.relay import _room_send_failure_kind

    assert (
        _room_send_failure_kind(
            RoomSendError("slow", status_code="M_LIMIT_EXCEEDED", http_status=429)
        )
        == "transient"
    )
    assert (
        _room_send_failure_kind(
            RoomSendError("down", status_code="M_UNKNOWN", http_status=503)
        )
        == "transient"
    )
    assert (
        _room_send_failure_kind(
            RoomSendError("denied", status_code="M_FORBIDDEN", http_status=403)
        )
        == "definitive"
    )
    assert (
        _room_send_failure_kind(RoomSendError("denied", status_code="M_FORBIDDEN"))
        == "definitive"
    )
    assert _room_send_failure_kind(RoomSendError("mystery")) == "unknown"

    conflicting = RoomSendError(
        "conflict", status_code="M_LIMIT_EXCEEDED", http_status=429
    )
    conflicting.transport_response = SimpleNamespace(status=503)
    assert _room_send_failure_kind(conflicting) != "transient"


async def test_protocol_error_stops_without_retry_or_sleep():
    """A pre-handoff protocol error can never succeed on retry."""

    class _FakeLocalProtocolError(Exception):
        pass

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(
        side_effect=_FakeLocalProtocolError("bug in request")
    )

    with (
        patch("mmrelay.matrix_utils.NioLocalProtocolError", _FakeLocalProtocolError),
        patch(
            "mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 1
    mock_sleep.assert_not_awaited()
    diagnostics = " | ".join(
        str(call.args) for call in mock_logger.error.call_args_list
    )
    assert "!room:matrix.org" in diagnostics
    assert "_FakeLocalProtocolError" in diagnostics
    assert "bug in request" not in diagnostics


async def test_state_change_between_attempts_stops_before_next_send():
    """A B1 state flip between attempts stops the loop before the next send.

    The first attempt times out and the room flips to encrypted while E2EE
    is unavailable, so the recheck before the second attempt refuses: the
    loop stops with exactly one ``room_send`` await and no sleep beyond the
    single backoff that separated the attempts.
    """
    mock_client = MagicMock()
    mock_room = MagicMock(encrypted=False)
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.e2ee_enabled = False
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client

    async def _timeout_then_flip(**kwargs):
        mock_room.encrypted = True
        raise asyncio.TimeoutError()

    mock_client.room_send = AsyncMock(side_effect=_timeout_then_flip)

    with patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 1


async def test_transient_state_read_failure_retries_within_budget():
    """A transient encryption-state read failure spends the retry budget.

    For a plaintext room the state proof reads the server's encryption event
    before any send. A timeout on that read is a transient proof failure, not
    a policy refusal: nothing was sent, so the loop retries the proof and
    then sends once it succeeds.
    """
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        side_effect=[
            asyncio.TimeoutError(),
            _absent_encryption_event("!room:matrix.org"),
        ]
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$sent"))

    sleep_calls.clear()

    async def _record(seconds: float = 0.0) -> None:
        sleep_calls.append(seconds)

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is not None
    assert mock_client.room_get_state_event.await_count == 2
    assert mock_client.room_send.await_count == 1
    assert len(sleep_calls) == 1


async def test_policy_refusal_stops_without_retry_or_state_retry():
    """A policy refusal (unknown cached state) never retries and never sends."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=None)}
    mock_client.room_get_state_event = AsyncMock()
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$sent"))

    sleep_calls.clear()

    async def _record(seconds: float = 0.0) -> None:
        sleep_calls.append(seconds)

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 0
    assert mock_client.room_get_state_event.await_count == 0
    assert sleep_calls == []


def _state_error(
    status: int, *, room_id: str = "!room:matrix.org", retry_after_ms=None
):
    """Build a typed state-read error carrying a hard HTTP status."""
    payload = {"errcode": "M_UNKNOWN", "error": "busy"}
    if retry_after_ms is not None:
        payload["retry_after_ms"] = retry_after_ms
    error = RoomGetStateEventError.from_dict(payload, room_id)
    error.http_status = status
    error.transport_response = SimpleNamespace(status=status)
    if retry_after_ms is not None:
        error.retry_after_ms = retry_after_ms
    return error


async def test_transient_state_http_failure_retries_proof_within_budget():
    """A typed 503 on the plaintext proof retries the read and then sends once."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        side_effect=[
            _state_error(503),
            _absent_encryption_event("!room:matrix.org"),
        ]
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$sent"))
    sleep_calls.clear()

    async def _record(seconds: float = 0.0) -> None:
        sleep_calls.append(seconds)

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record):
        result = await _send_matrix_message_with_retry(
            mock_client, "!room:matrix.org", {"msgtype": "m.text", "body": "hi"}
        )

    assert result is not None
    assert mock_client.room_get_state_event.await_count == 2
    assert mock_client.room_send.await_count == 1
    assert len(sleep_calls) == 1  # one backoff wait, no send before the proof


async def test_state_http_cooldown_is_honored_within_cap():
    """A 429 state read's retry_after_ms is slept exactly when it fits the cap."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        side_effect=[
            _state_error(429, retry_after_ms=2000),
            _absent_encryption_event("!room:matrix.org"),
        ]
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$sent"))
    sleep_calls.clear()

    async def _record(seconds: float = 0.0) -> None:
        sleep_calls.append(seconds)

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record):
        result = await _send_matrix_message_with_retry(
            mock_client, "!room:matrix.org", {"msgtype": "m.text", "body": "hi"}
        )

    assert result is not None
    assert sleep_calls == [2.0]
    assert mock_client.room_send.await_count == 1


async def test_state_http_cooldown_over_cap_stops_without_sleep():
    """An over-cap state-read cooldown stops the send without shortening it."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_state_error(503, retry_after_ms=60000)
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$sent"))
    sleep_calls.clear()

    async def _record(seconds: float = 0.0) -> None:
        sleep_calls.append(seconds)

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record):
        result = await _send_matrix_message_with_retry(
            mock_client, "!room:matrix.org", {"msgtype": "m.text", "body": "hi"}
        )

    assert result is None
    assert sleep_calls == []
    assert mock_client.room_get_state_event.await_count == 1
    assert mock_client.room_send.await_count == 0
