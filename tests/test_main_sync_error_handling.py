#!/usr/bin/env python3
"""
Test suite for Matrix sync loop retry and error handling in main().

Covers:
- timeout warnings and retries
- client error warnings and retries
- connection error exception logging
- returned SyncError polls surfaced to the supervisor as raised exceptions
"""

import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from aiohttp import ClientError
from nio import SyncError

from mmrelay.constants.network import CONNECTION_TYPE_SERIAL
from mmrelay.main import _wait_for_startup_drain_completion, main
from tests._test_main_helpers import (
    _async_noop,
)
from tests.helpers import (
    inline_to_thread,
    make_patched_get_running_loop,
)

# =============================================================================
# TestMatrixSyncLoopErrorHandling (converted from unittest.TestCase)
# =============================================================================


@pytest.mark.parametrize(
    "raised_exc, logger_method, expected_substr",
    [
        (asyncio.TimeoutError("Sync timeout"), "warning", "Matrix sync timed out"),
        (ClientError("Network error"), "warning", "Matrix sync failed, retrying"),
        (ConnectionError("Connection lost"), "exception", "Matrix sync failed"),
    ],
    ids=["timeout", "client_error", "connection_error"],
)
def test_sync_failure_logs_and_retries(
    raised_exc: Exception, logger_method: str, expected_substr: str
) -> None:
    """Sync failures log warnings/errors and retry."""
    config = {
        "matrix_rooms": [{"id": "!room:matrix.org"}],
        "matrix": {"homeserver": "https://matrix.org"},
        "meshtastic": {"connection_type": CONNECTION_TYPE_SERIAL},
    }

    call_count = 0

    async def run_test():
        mock_matrix_client = AsyncMock()
        mock_matrix_client.add_event_callback = MagicMock()
        mock_matrix_client.add_response_callback = MagicMock()
        mock_matrix_client.close = AsyncMock()
        created_events: list[asyncio.Event] = []
        real_event_cls = asyncio.Event

        def _capture_event(*_args, **_kwargs) -> asyncio.Event:
            event = real_event_cls()
            created_events.append(event)
            return event

        def sync_forever_side_effect(*_args, **_kwargs) -> None:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise raised_exc
            if not created_events:
                raise RuntimeError(
                    "No asyncio.Event was captured; main() may not create one before sync_forever"
                )
            for event in created_events:
                event.set()

        mock_matrix_client.sync_forever = AsyncMock(
            side_effect=sync_forever_side_effect
        )

        with (
            patch("mmrelay.main.initialize_database"),
            patch("mmrelay.main.load_plugins"),
            patch("mmrelay.main.start_message_queue"),
            patch(
                "mmrelay.main.connect_matrix",
                new_callable=AsyncMock,
                return_value=mock_matrix_client,
            ),
            patch("mmrelay.main.connect_meshtastic", return_value=MagicMock()),
            patch("mmrelay.main.join_matrix_room", new_callable=AsyncMock),
            patch("mmrelay.main.get_message_queue") as mock_get_queue,
            patch(
                "mmrelay.main.meshtastic_utils.get_nodedb_refresh_interval_seconds",
                return_value=0.0,
            ),
            patch(
                "mmrelay.main.meshtastic_utils.check_connection",
                side_effect=_async_noop,
            ),
            patch(
                "mmrelay.main.meshtastic_utils.refresh_node_name_tables",
                side_effect=_async_noop,
            ),
            patch("mmrelay.main.shutdown_plugins"),
            patch("mmrelay.main.stop_message_queue"),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.matrix_logger") as mock_logger,
            patch("mmrelay.main.asyncio.sleep"),
            patch("mmrelay.main.asyncio.Event", side_effect=_capture_event),
        ):
            mock_queue = MagicMock()
            mock_queue.ensure_processor_started = MagicMock()
            mock_get_queue.return_value = mock_queue

            await main(config)

        return mock_logger

    mock_logger = asyncio.run(run_test())

    assert call_count == 2  # first attempt + one retry

    method_calls = getattr(mock_logger, logger_method).call_args_list
    assert any(c.args and expected_substr in c.args[0] for c in method_calls)


# =============================================================================
# Returned SyncError surfacing (supervisor contract)
# =============================================================================
#
# The Matrix SDK delivers a failed poll to response callbacks as a returned
# SyncError and keeps polling on its own; it never raises the failure. These
# tests emulate that contract in a fake sync_forever: an error poll is
# dispatched to every response callback registered on the client, and if a
# callback raises, the exception unwinds sync_forever exactly as the SDK's
# BaseException handler does after cancelling and draining its child tasks.
# Without a callback that raises, the fake keeps tight-polling, mirroring the
# SDK's zero-timeout retry loop on a failing server.

_BODY_TEXT = "simulated homeserver failure"


def _make_error_response(
    http_status: int = 503,
    errcode: str = "M_UNKNOWN",
    retry_after_ms: int | None = None,
    transport_status: int | None = None,
) -> SimpleNamespace:
    """Build a duck-typed SyncError with the SDK's evidence attributes."""
    return SimpleNamespace(
        message=_BODY_TEXT,
        status_code=errcode,
        retry_after_ms=retry_after_ms,
        soft_logout=False,
        http_status=http_status,
        transport_response=SimpleNamespace(
            status=http_status if transport_status is None else transport_status
        ),
    )


async def _run_main_with_fake_sync(
    poll_outcomes: dict[int, str],
    error_response: SimpleNamespace,
    *,
    shorten_waits_to: float | None = None,
    interrupt_first_cooldown: bool = False,
    ready_file_path: Path | None = None,
    ready_heartbeat_seconds: int | None = None,
    startup_drain_event: threading.Event | None = None,
    poll_gate: asyncio.Event | None = None,
    sync_failed_event: asyncio.Event | None = None,
    before_ready_file_write: Any = None,
) -> dict[str, Any]:
    """
    Run main() with a fake sync_forever emulating the SDK's sync contract.

    poll_outcomes maps a poll number to "error" (dispatch the SyncError to
    the registered response callbacks and propagate any callback raise),
    "success", or "shutdown" (set the shutdown events and finish). Every
    poll is appended to the timeline before its outcome runs, and every
    asyncio.wait_for call is recorded with its requested timeout. Waits are
    optionally shortened so cooldown budgets are asserted by value, not by
    sleeping real seconds.
    """
    timeline: list[tuple[str, Any]] = []
    registered: list[tuple[Any, Any]] = []
    created_events: list[asyncio.Event] = []
    real_event_cls = asyncio.Event
    real_wait_for = asyncio.wait_for
    interrupt_state = {"scheduled": False}
    global_poll = {"n": 0}
    ready_path = Path(ready_file_path) if ready_file_path is not None else None

    def _capture_event(*_args: Any, **_kwargs: Any) -> asyncio.Event:
        event = real_event_cls()
        created_events.append(event)
        return event

    def _record_response_callback(callback: Any, cb_filter: Any = None) -> None:
        registered.append((callback, cb_filter))

    def _set_all_events() -> None:
        for event in created_events:
            event.set()

    async def fake_sync_forever(*_args: Any, **_kwargs: Any) -> None:
        # The supervisor builds a fresh sync_forever call per loop iteration,
        # so poll numbers are tracked globally across iterations.
        while True:
            poll = global_poll["n"] + 1
            global_poll["n"] = poll
            if ready_path is not None:
                timeline.append(("marker", ready_path.exists()))
            timeline.append(("poll", poll))
            outcome = poll_outcomes.get(poll, "shutdown")
            if outcome == "gated_error":
                assert poll_gate is not None
                await poll_gate.wait()
                outcome = "error"
            if outcome == "error":
                timeline.append(("error-response", poll))
                # nio dispatches a returned SyncError through the registered
                # response callbacks; a raise unwinds sync_forever.
                for callback, _cb_filter in registered:
                    try:
                        await callback(error_response)
                    except BaseException:
                        if sync_failed_event is not None:
                            sync_failed_event.set()
                        raise
            elif outcome == "shutdown":
                timeline.append(("shutdown-request", poll))
                _set_all_events()
                return

    mock_matrix_client = AsyncMock()
    mock_matrix_client.add_event_callback = MagicMock()
    mock_matrix_client.add_response_callback = MagicMock(
        side_effect=_record_response_callback
    )
    mock_matrix_client.sync_forever = AsyncMock(side_effect=fake_sync_forever)
    mock_matrix_client.close = AsyncMock()

    def _recording_wait_for(awaitable: Any, timeout: Any = None, **kwargs: Any) -> Any:
        if ready_path is not None:
            timeline.append(("marker", ready_path.exists()))
        timeline.append(("wait", timeout))
        if interrupt_first_cooldown and timeout is not None and timeout >= 2.0:
            # The supervisor's cooldown wait is the only multi-second wait in
            # this scenario; schedule the shutdown a few real milliseconds
            # into it so the interruption lands mid-wait.
            if not interrupt_state["scheduled"]:
                interrupt_state["scheduled"] = True
                asyncio.get_running_loop().call_later(0.02, _set_all_events)
        effective = timeout
        if shorten_waits_to is not None and effective is not None:
            if effective > shorten_waits_to:
                effective = shorten_waits_to
        return real_wait_for(awaitable, timeout=effective, **kwargs)

    async def _to_thread(func: Any, *args: Any, **kwargs: Any) -> Any:
        if before_ready_file_write is not None and (
            getattr(func, "__name__", "") == "_write_ready_file"
        ):
            await before_ready_file_write()
        return inline_to_thread(func, *args, **kwargs)

    config = {
        "matrix_rooms": [{"id": "!room:matrix.org"}],
        "matrix": {"homeserver": "https://matrix.org"},
        "meshtastic": {"connection_type": CONNECTION_TYPE_SERIAL},
    }

    with (
        patch("mmrelay.main.initialize_database"),
        patch("mmrelay.main.load_plugins"),
        patch("mmrelay.main.start_message_queue"),
        patch(
            "mmrelay.main.connect_matrix",
            new_callable=AsyncMock,
            return_value=mock_matrix_client,
        ),
        patch("mmrelay.main.connect_meshtastic", return_value=MagicMock()),
        patch("mmrelay.main.join_matrix_room", new_callable=AsyncMock),
        patch("mmrelay.main.get_message_queue") as mock_get_queue,
        patch(
            "mmrelay.main.meshtastic_utils.get_nodedb_refresh_interval_seconds",
            return_value=0.0,
        ),
        patch(
            "mmrelay.main.meshtastic_utils.check_connection",
            side_effect=_async_noop,
        ),
        patch(
            "mmrelay.main.meshtastic_utils.refresh_node_name_tables",
            side_effect=_async_noop,
        ),
        patch("mmrelay.main.shutdown_plugins"),
        patch("mmrelay.main.stop_message_queue"),
        patch(
            "mmrelay.main.asyncio.get_running_loop",
            side_effect=make_patched_get_running_loop(),
        ),
        patch("mmrelay.main.asyncio.to_thread", new=_to_thread),
        patch("mmrelay.main.asyncio.Event", side_effect=_capture_event),
        patch("mmrelay.main.asyncio.wait_for", new=_recording_wait_for),
        patch(
            "mmrelay.main.meshtastic_utils.get_startup_drain_complete_event",
            return_value=startup_drain_event,
        ),
        patch(
            "mmrelay.main._ready_file_path",
            str(ready_file_path) if ready_file_path is not None else None,
        ),
        patch(
            "mmrelay.main._ready_heartbeat_seconds",
            ready_heartbeat_seconds if ready_heartbeat_seconds is not None else 0,
        ),
        patch("mmrelay.main.matrix_logger") as mock_logger,
    ):
        mock_queue = MagicMock()
        mock_queue.ensure_processor_started = MagicMock()
        mock_get_queue.return_value = mock_queue

        await main(config)

    def _rendered(call: Any) -> str:
        args = call.args
        try:
            return args[0] % args[1:]
        except (TypeError, ValueError, KeyError):
            return " ".join(str(arg) for arg in args)

    warnings = [_rendered(call) for call in mock_logger.warning.call_args_list]
    exceptions = [_rendered(call) for call in mock_logger.exception.call_args_list]
    return {
        "timeline": timeline,
        "registered": registered,
        "warnings": warnings,
        "exceptions": exceptions,
        "mock_logger": mock_logger,
        "mock_client": mock_matrix_client,
    }


def _run_scenario(**kwargs: Any) -> dict[str, Any]:
    return asyncio.run(_run_main_with_fake_sync(**kwargs))


def _wait_requests(timeline: list[tuple[str, Any]]) -> list[Any]:
    return [value for kind, value in timeline if kind == "wait"]


def _waits_between_error_and_next_poll(timeline: list[tuple[str, Any]]) -> list[Any]:
    """Return each cooldown wait requested between a failed poll and the next.

    Shutdown bookkeeping also records wait_for calls after the loop exits,
    and cancelling the not-yet-done shutdown task records a 0.0-second wait
    inside this window, so only waits at least one second long count as
    cooldown evidence.
    """
    waits: list[Any] = []
    in_error_window = False
    for kind, value in timeline:
        if kind == "error-response":
            in_error_window = True
        elif kind == "poll" and in_error_window:
            in_error_window = False
        elif kind == "wait" and in_error_window:
            if isinstance(value, (int, float)) and value >= 1.0:
                waits.append(value)
    return waits


def test_returned_sync_error_surfaces_to_supervisor_without_tight_poll(
    reset_meshtastic_globals,
) -> None:
    """A returned SyncError waits out one supervisor cooldown, not a tight re-poll."""
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success"},
        error_response=_make_error_response(),
        shorten_waits_to=0.05,
    )

    # Exactly one response callback is registered, filtered to SyncError:
    # nio dispatches only returned SyncError responses through that filter,
    # so a wrong filter in main() would silence every poll failure and the
    # registration count alone would never catch it.
    assert len(result["registered"]) == 1
    assert result["registered"][0][1] is SyncError

    # The supervisor waits out a cooldown between the failed poll and the
    # next poll; the failed poll never produces an immediate second poll.
    timeline = result["timeline"]
    assert ("poll", 1) in timeline
    assert ("error-response", 1) in timeline
    assert ("wait", 5.0) in timeline
    assert ("poll", 2) in timeline
    poll_one = timeline.index(("poll", 1))
    error_one = timeline.index(("error-response", 1))
    cooldown_wait = timeline.index(("wait", 5.0))
    poll_two = timeline.index(("poll", 2))
    assert poll_one < error_one < cooldown_wait < poll_two

    # The failure never reaches the generic sync-failure branches: the
    # sanitized warning is logged once and no exception-level report runs.
    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert "status=503" in sanitized[0]
    assert "errcode=M_UNKNOWN" in sanitized[0]
    assert result["exceptions"] == []

    # Recovery happened: the relay resumed polling and exited by shutdown,
    # not by a permanent stop.
    assert ("shutdown-request", 3) in timeline

    # No raw response text crosses into any log line.
    for message in result["warnings"] + result["exceptions"]:
        assert _BODY_TEXT not in message


def test_sync_error_retry_after_is_not_shortened_by_30s_cap(
    reset_meshtastic_globals,
) -> None:
    """A longer valid 429 retry delay is honored, not capped or shortened."""
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success"},
        error_response=_make_error_response(
            http_status=429,
            errcode="M_LIMIT_EXCEEDED",
            retry_after_ms=45000,
        ),
        shorten_waits_to=0.05,
    )

    timeline = result["timeline"]
    assert ("poll", 1) in timeline
    assert ("error-response", 1) in timeline
    assert ("wait", 45.0) in timeline
    assert ("poll", 2) in timeline
    error_one = timeline.index(("error-response", 1))
    cooldown_wait = timeline.index(("wait", 45.0))
    poll_two = timeline.index(("poll", 2))
    assert error_one < cooldown_wait < poll_two

    # Neither the five-second floor nor a thirty-second cap may shorten the
    # server's cooldown: the cooldown wait itself is requested at 45.0.
    cooldown_waits = _waits_between_error_and_next_poll(timeline)
    assert cooldown_waits == [45.0]
    assert 30.0 not in _wait_requests(timeline)

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert "status=429" in sanitized[0]
    assert "errcode=M_LIMIT_EXCEEDED" in sanitized[0]
    assert "retrying in 45.0 seconds" in sanitized[0]


def test_shutdown_during_cooldown_stops_without_restart(
    reset_meshtastic_globals,
) -> None:
    """Shutdown requested mid-cooldown interrupts the wait and stops the loop."""
    result = _run_scenario(
        poll_outcomes={1: "error"},
        error_response=_make_error_response(),
        interrupt_first_cooldown=True,
    )

    timeline = result["timeline"]
    # The cooldown was requested and interrupted by shutdown before any
    # restart: exactly one poll, one failed response, and the cooldown as
    # the first multi-second wait of the run.
    assert [entry for entry in timeline if entry[0] == "poll"] == [("poll", 1)]
    assert ("error-response", 1) in timeline
    multi_second_waits = [
        value
        for value in _wait_requests(timeline)
        if isinstance(value, (int, float)) and value >= 1.0
    ]
    assert multi_second_waits[0] == 5.0
    assert not any(kind == "shutdown-request" for kind, _ in timeline)

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1


def test_server_error_with_forbidden_errcode_keeps_polling_without_credential_removal(
    reset_meshtastic_globals,
):
    """A 503 carrying M_FORBIDDEN is a server error and keeps the session."""
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success"},
        error_response=_make_error_response(
            http_status=503,
            errcode="M_FORBIDDEN",
        ),
        shorten_waits_to=0.05,
    )

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert "status=503" in sanitized[0]
    assert "errcode=M_FORBIDDEN" in sanitized[0]

    # The poll failure never touches credentials: no logout or teardown call
    # besides the ordinary shutdown close, and polling resumed.
    result["mock_client"].logout.assert_not_called()
    assert ("poll", 2) in result["timeline"]
    assert _waits_between_error_and_next_poll(result["timeline"]) == [5.0]


def test_unknown_token_poll_error_keeps_bounded_cadence_and_credentials(
    reset_meshtastic_globals,
) -> None:
    """A 401 carrying M_UNKNOWN_TOKEN retries on the bounded cadence with the session intact."""
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success"},
        error_response=_make_error_response(
            http_status=401,
            errcode="M_UNKNOWN_TOKEN",
        ),
        shorten_waits_to=0.05,
    )

    timeline = result["timeline"]
    # Bounded cadence: the cooldown floor applies, then polling resumes.
    assert _waits_between_error_and_next_poll(timeline) == [5.0]
    assert ("poll", 2) in timeline

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert "status=401" in sanitized[0]
    assert "errcode=M_UNKNOWN_TOKEN" in sanitized[0]

    result["mock_client"].logout.assert_not_called()


def test_response_callback_registered_once_across_loop_restarts(
    reset_meshtastic_globals,
) -> None:
    """Restarting the supervision loop never accumulates response callbacks."""
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success", 3: "error", 4: "success"},
        error_response=_make_error_response(),
        shorten_waits_to=0.05,
    )

    # One registration despite two failed polls across two loop iterations,
    # and that registration carries the SyncError filter main() must pass.
    assert len(result["registered"]) == 1
    assert result["registered"][0][1] is SyncError

    timeline = result["timeline"]
    # Both error rounds surface through the callback and cool down, and both
    # recoveries poll again.
    error_polls = [value for kind, value in timeline if kind == "error-response"]
    assert error_polls == [1, 3]
    cooldown_waits = _waits_between_error_and_next_poll(timeline)
    assert cooldown_waits == [5.0, 5.0]
    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 2


def test_sync_poll_failure_handled_once_without_fallthrough(
    reset_meshtastic_globals,
) -> None:
    """Each SyncPollFailed is handled once, with no generic-branch fallthrough."""
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success", 3: "error", 4: "success"},
        error_response=_make_error_response(),
        shorten_waits_to=0.05,
    )

    # Exactly one sanitized warning per failed poll and no exception-level
    # report: the failure is neither swallowed nor re-reported by the
    # generic RuntimeError branch.
    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 2
    assert result["exceptions"] == []


# =============================================================================
# SyncPollFailed evidence mapping (response callback contract)
# =============================================================================


def test_on_sync_error_raises_sync_poll_failed_with_sanitized_evidence() -> None:
    """The callback raises SyncPollFailed carrying only sanitized evidence."""
    from mmrelay.matrix.sync_failure import SyncPollFailed, on_sync_error

    response = _make_error_response(
        http_status=503,
        errcode="M_FORBIDDEN",
        retry_after_ms=45000,
    )

    with pytest.raises(SyncPollFailed) as excinfo:
        asyncio.run(on_sync_error(response))

    assert excinfo.value.status == 503
    assert excinfo.value.errcode == "M_FORBIDDEN"
    assert excinfo.value.retry_after == 45.0
    # No response body text crosses into the exception.
    assert _BODY_TEXT not in str(excinfo.value)


def test_on_sync_error_drops_evidence_on_conflicting_status() -> None:
    """Conflicting hard statuses carry neither a status nor an errcode."""
    from mmrelay.matrix.sync_failure import SyncPollFailed, on_sync_error

    response = _make_error_response(
        http_status=503,
        errcode="M_FORBIDDEN",
        transport_status=401,
    )

    with pytest.raises(SyncPollFailed) as excinfo:
        asyncio.run(on_sync_error(response))

    assert excinfo.value.status is None
    assert excinfo.value.errcode is None
    assert excinfo.value.retry_after is None


@pytest.mark.parametrize(
    "retry_after_ms",
    [-1, -0.5, float("inf"), float("nan"), True, False, "30000", None, object()],
    ids=[
        "negative-int",
        "negative-float",
        "infinite",
        "nan",
        "true",
        "false",
        "string",
        "none",
        "object",
    ],
)
def test_on_sync_error_ignores_invalid_retry_after(retry_after_ms: object) -> None:
    """Only a finite, non-negative, non-bool retry_after_ms becomes a delay."""
    from mmrelay.matrix.sync_failure import SyncPollFailed, on_sync_error

    response = _make_error_response(retry_after_ms=retry_after_ms)  # type: ignore[arg-type]

    with pytest.raises(SyncPollFailed) as excinfo:
        asyncio.run(on_sync_error(response))

    assert excinfo.value.retry_after is None


def test_cooldown_seconds_never_goes_below_floor_or_caps_valid_delays() -> None:
    """The supervisor wait honors longer delays and keeps the floor."""
    from mmrelay.matrix.sync_failure import cooldown_seconds

    assert cooldown_seconds(None) == 5.0
    assert cooldown_seconds(0.0) == 5.0
    assert cooldown_seconds(4.0) == 5.0
    assert cooldown_seconds(5.0) == 5.0
    assert cooldown_seconds(45.0) == 45.0
    huge_seconds = 10**300 / 1000.0
    assert cooldown_seconds(huge_seconds) == huge_seconds


def test_beyond_float_retry_after_keeps_floor_cadence_without_escaping(
    reset_meshtastic_globals,
) -> None:
    """A retry_after_ms integer too large for a float is dropped, not fatal.

    The SDK's error schema types retry_after_ms as an unbounded integer, so a
    homeserver can deliver one that has no float representation. The callback
    must still raise SyncPollFailed (with the unusable delay dropped) and the
    supervisor must keep the floor cadence: no other exception type may
    escape the supervision block.
    """
    result = _run_scenario(
        poll_outcomes={1: "error", 2: "success"},
        error_response=_make_error_response(
            http_status=429,
            errcode="M_LIMIT_EXCEEDED",
            retry_after_ms=int("9" * 400),
        ),
        shorten_waits_to=0.05,
    )

    timeline = result["timeline"]
    assert ("poll", 1) in timeline
    assert ("error-response", 1) in timeline
    # The unusable delay becomes the floor cadence and polling resumes.
    assert _waits_between_error_and_next_poll(timeline) == [5.0]
    assert ("poll", 2) in timeline

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert "status=429" in sanitized[0]
    assert "errcode=M_LIMIT_EXCEEDED" in sanitized[0]
    assert "retrying in 5.0 seconds" in sanitized[0]
    assert result["exceptions"] == []


@pytest.mark.asyncio
async def test_startup_drain_wait_ignores_only_transient_sync_poll_failure(
    reset_meshtastic_globals, monkeypatch
) -> None:
    """A completed transient poll failure still waits for the drain prerequisite."""
    import mmrelay.main as main_module
    from mmrelay.matrix.sync_failure import SyncPollFailed

    drain_event = threading.Event()
    monkeypatch.setattr(
        main_module.meshtastic_utils,
        "get_startup_drain_complete_event",
        lambda: drain_event,
    )
    monkeypatch.setattr(main_module, "_STARTUP_DRAIN_WAIT_POLL_SECS", 0.01)

    async def _raise_transient() -> None:
        raise SyncPollFailed(status=429, errcode="M_LIMIT_EXCEEDED")

    transient_task = asyncio.create_task(_raise_transient())
    await asyncio.sleep(0)
    assert transient_task.done()

    shutdown_event = asyncio.Event()
    drain_wait = asyncio.create_task(
        _wait_for_startup_drain_completion(shutdown_event, sync_task=transient_task)
    )
    await asyncio.sleep(0.03)
    assert not drain_wait.done()

    shutdown_event.set()
    await asyncio.wait_for(drain_wait, timeout=1.0)

    drain_event.clear()
    shutdown_event.clear()
    drain_wait = asyncio.create_task(
        _wait_for_startup_drain_completion(shutdown_event, sync_task=transient_task)
    )
    await asyncio.sleep(0.03)
    assert not drain_wait.done()
    drain_event.set()
    await asyncio.wait_for(drain_wait, timeout=1.0)

    async def _raise_permanent() -> None:
        raise ConnectionError("permanent sync failure")

    permanent_task = asyncio.create_task(_raise_permanent())
    await asyncio.sleep(0)
    drain_event.clear()
    await asyncio.wait_for(
        _wait_for_startup_drain_completion(asyncio.Event(), sync_task=permanent_task),
        timeout=1.0,
    )

    await asyncio.gather(transient_task, permanent_task, return_exceptions=True)


def test_transient_sync_poll_failure_does_not_withhold_ready_marker(
    tmp_path: Path,
    reset_meshtastic_globals,
) -> None:
    """Transient poll failures publish and keep readiness across cooldowns."""
    drain_event = threading.Event()
    drain_event.set()
    ready_path = tmp_path / "ready"

    result = _run_scenario(
        poll_outcomes={1: "error", 2: "error", 3: "success"},
        error_response=_make_error_response(
            http_status=429,
            errcode="M_LIMIT_EXCEEDED",
            retry_after_ms=600000,
        ),
        shorten_waits_to=0.05,
        ready_file_path=ready_path,
        ready_heartbeat_seconds=0,
        startup_drain_event=drain_event,
    )

    timeline = result["timeline"]
    assert _waits_between_error_and_next_poll(timeline) == [600.0, 600.0]
    cooldown_indices = [
        index
        for index, (kind, value) in enumerate(timeline)
        if kind == "wait" and value == 600.0
    ]
    assert len(cooldown_indices) == 2
    for index in cooldown_indices:
        assert timeline[index - 1] == ("marker", True)
    assert timeline[timeline.index(("poll", 3)) - 1] == ("marker", True)

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 2
    assert result["exceptions"] == []
    assert not ready_path.exists()


def test_returned_sync_error_during_ready_write_keeps_marker(
    tmp_path: Path,
    reset_meshtastic_globals,
) -> None:
    """A transient failure during ready-file creation must not remove the marker."""
    drain_event = threading.Event()
    drain_event.set()
    ready_path = tmp_path / "ready"
    poll_gate = asyncio.Event()
    sync_failed = asyncio.Event()

    async def _fail_sync_during_ready_write() -> None:
        poll_gate.set()
        await sync_failed.wait()

    result = _run_scenario(
        poll_outcomes={1: "gated_error", 2: "success"},
        error_response=_make_error_response(
            http_status=429,
            errcode="M_LIMIT_EXCEEDED",
            retry_after_ms=45000,
        ),
        shorten_waits_to=0.05,
        ready_file_path=ready_path,
        ready_heartbeat_seconds=0,
        startup_drain_event=drain_event,
        poll_gate=poll_gate,
        sync_failed_event=sync_failed,
        before_ready_file_write=_fail_sync_during_ready_write,
    )

    timeline = result["timeline"]
    assert _waits_between_error_and_next_poll(timeline) == [45.0]
    cooldown_index = timeline.index(("wait", 45.0))
    assert timeline[cooldown_index - 1] == ("marker", True)
    assert timeline[timeline.index(("poll", 2)) - 1] == ("marker", True)
    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert result["exceptions"] == []
    assert not ready_path.exists()


def test_huge_representable_retry_after_is_honored_and_shutdown_interrupts(
    tmp_path: Path,
    reset_meshtastic_globals,
) -> None:
    """A huge representable delay uses a real timer and shutdown still cancels it."""
    drain_event = threading.Event()
    drain_event.set()
    ready_path = tmp_path / "ready"
    huge_seconds = 10**300 / 1000.0

    result = _run_scenario(
        poll_outcomes={1: "error"},
        error_response=_make_error_response(
            http_status=429,
            errcode="M_LIMIT_EXCEEDED",
            retry_after_ms=10**300,
        ),
        ready_file_path=ready_path,
        ready_heartbeat_seconds=0,
        startup_drain_event=drain_event,
        interrupt_first_cooldown=True,
    )

    timeline = result["timeline"]
    assert [entry for entry in timeline if entry[0] == "poll"] == [("poll", 1)]
    assert ("error-response", 1) in timeline
    huge_wait_index = timeline.index(("wait", huge_seconds))
    assert huge_wait_index > timeline.index(("error-response", 1))
    assert timeline[huge_wait_index - 1] == ("marker", True)
    assert not any(kind == "shutdown-request" for kind, _ in timeline)

    sanitized = [w for w in result["warnings"] if "sync poll failed" in w]
    assert len(sanitized) == 1
    assert "status=429" in sanitized[0]
    assert "errcode=M_LIMIT_EXCEEDED" in sanitized[0]
    assert result["exceptions"] == []
    assert not ready_path.exists()
