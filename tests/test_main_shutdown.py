#!/usr/bin/env python3
"""
Test suite for shutdown and connection failure paths in main().

Covers:
- Meshtastic/Matrix connection failures at startup
- Shutdown cleanup: client close, BLE disconnect, plugin timeout
- Blocking cleanup off event-loop thread
- Shutdown timeout warnings and unexpected close errors
- Shutdown step exception logging and suppression
"""

import asyncio
import threading
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mmrelay.constants.network import (
    CONNECTION_TYPE_SERIAL,
    MESHTASTIC_CLOSE_TIMEOUT_SECS,
)
from mmrelay.main import main
from tests._test_main_helpers import (
    _async_noop,
    _ImmediateEvent,
    _make_async_raise,
    _make_async_return,
    _reset_all_mmrelay_globals,
    _thread_backed_to_thread,
)
from tests.constants import TEST_MATRIX_HOMESERVER, TEST_ROOM_ID_1
from tests.helpers import (
    inline_to_thread,
    make_patched_get_running_loop,
)


@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.stop_message_queue")
def test_main_meshtastic_connection_failure(
    mock_stop_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_start_queue,
    mock_load_plugins,
    mock_init_db,
    mock_connect_meshtastic,
    mock_config,
):
    """
    Test that startup fails fast when Meshtastic connection cannot be established.
    """
    # Mock Meshtastic connection to return None (failure)
    mock_connect_meshtastic.return_value = None

    # Call main function (should fail before Matrix connection is attempted)
    with (
        patch(
            "mmrelay.main.asyncio.get_running_loop",
            side_effect=make_patched_get_running_loop(),
        ),
        patch(
            "mmrelay.main.asyncio.to_thread",
            side_effect=inline_to_thread,
        ),
    ):
        with pytest.raises(ConnectionError):
            asyncio.run(main(mock_config))

    mock_connect_matrix.assert_not_called()
    mock_join_room.assert_not_called()


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.stop_message_queue")
def test_main_matrix_connection_failure(
    mock_stop_queue,
    mock_connect_matrix,
    mock_connect_meshtastic,
    mock_start_queue,
    mock_load_plugins,
    mock_init_db,
    mock_config,
):
    """
    Test that an exception during Matrix connection is raised and not suppressed during main application startup.

    Mocks the Matrix connection to raise an exception and verifies that the main function propagates the error.
    """
    # Mock Meshtastic client
    mock_meshtastic_client = MagicMock()
    mock_connect_meshtastic.return_value = mock_meshtastic_client

    mock_connect_matrix.side_effect = _make_async_raise(
        RuntimeError("Matrix connection failed")
    )
    # Should raise the Matrix connection exception
    try:
        with (
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch(
                "mmrelay.main.asyncio.to_thread",
                side_effect=inline_to_thread,
            ),
        ):
            with pytest.raises(RuntimeError, match="Matrix connection failed"):
                asyncio.run(main(mock_config))
    finally:
        _reset_all_mmrelay_globals()


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.shutdown_plugins")
@patch("mmrelay.main.stop_message_queue")
def test_main_closes_meshtastic_client_on_shutdown(
    _mock_stop_queue,
    _mock_shutdown_plugins,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """Shutdown should close the Meshtastic client when present."""

    mock_meshtastic_client = MagicMock()
    del mock_meshtastic_client.close_ble_and_release
    mock_connect_meshtastic.return_value = mock_meshtastic_client

    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    with (
        patch(
            "mmrelay.main.asyncio.get_running_loop",
            side_effect=make_patched_get_running_loop(),
        ),
        patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
        patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
        patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
        patch("mmrelay.main.get_message_queue") as mock_get_queue,
    ):
        mock_queue = MagicMock()
        mock_queue.ensure_processor_started = MagicMock()
        mock_get_queue.return_value = mock_queue

        try:
            asyncio.run(main(mock_config))
        finally:
            _reset_all_mmrelay_globals()

    mock_meshtastic_client.close.assert_called_once()


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.stop_message_queue")
@patch("mmrelay.main.meshtastic_utils._disconnect_ble_interface")
def test_main_shutdown_disconnects_ble_interface(
    mock_disconnect_iface,
    _mock_stop_queue,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """Shutdown should use BLE-specific disconnect when the interface is BLE."""

    mock_iface = MagicMock()

    def _connect_meshtastic(*_args: Any, **_kwargs: Any) -> Any:
        """
        Install the test Meshtastic interface into mmrelay.meshtastic_utils and return it.

        This helper ignores any positional or keyword arguments. It assigns the module-level
        `mock_iface` to `mmrelay.meshtastic_utils.meshtastic_iface` and returns that object.

        Returns:
            mock_iface: The mock Meshtastic interface that was assigned.
        """
        import mmrelay.meshtastic_utils as mu

        mu.meshtastic_iface = mock_iface
        return mock_iface

    mock_connect_meshtastic.side_effect = _connect_meshtastic

    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    mock_queue = MagicMock()
    mock_queue.ensure_processor_started = MagicMock()
    mock_get_queue.return_value = mock_queue

    try:
        with (
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
        ):
            asyncio.run(main(mock_config))

        mock_disconnect_iface.assert_called_once_with(mock_iface, reason="shutdown")
        import mmrelay.meshtastic_utils as mu

        assert mu.meshtastic_iface is None
    finally:
        _reset_all_mmrelay_globals()


def test_main_shutdown_cancels_reconnect_before_ble_disconnect_and_unsubscribes(
    mock_config,
):
    """Shutdown should cancel reconnect before BLE disconnect and unsubscribe callbacks."""

    import mmrelay.meshtastic_utils as mu

    _reset_all_mmrelay_globals()

    mock_iface = MagicMock()
    reconnect_task = MagicMock()
    mu.reconnect_task = reconnect_task

    def _connect_meshtastic(*_args: Any, **_kwargs: Any) -> Any:
        mu.meshtastic_iface = mock_iface
        return mock_iface

    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()

    def _assert_disconnect_after_cancel(iface: Any, reason: str = "") -> None:
        assert iface is mock_iface
        assert reason == "shutdown"
        assert reconnect_task.cancel.called

    try:
        with (
            patch("mmrelay.main.initialize_database"),
            patch("mmrelay.main.load_plugins"),
            patch("mmrelay.main.start_message_queue"),
            patch(
                "mmrelay.main.connect_meshtastic",
                side_effect=_connect_meshtastic,
            ),
            patch(
                "mmrelay.main.connect_matrix",
                side_effect=_make_async_return(mock_matrix_client),
            ),
            patch("mmrelay.main.join_matrix_room", side_effect=_async_noop),
            patch("mmrelay.main.shutdown_plugins"),
            patch("mmrelay.main.stop_message_queue"),
            patch("mmrelay.main.get_message_queue") as mock_get_queue,
            patch(
                "mmrelay.main.meshtastic_utils._disconnect_ble_interface",
                side_effect=_assert_disconnect_after_cancel,
            ) as mock_disconnect_iface,
            patch(
                "mmrelay.main.meshtastic_utils.unsubscribe_meshtastic_callbacks",
            ) as mock_unsubscribe_callbacks,
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
        ):
            mock_queue = MagicMock()
            mock_queue.ensure_processor_started = MagicMock()
            mock_get_queue.return_value = mock_queue

            asyncio.run(main(mock_config))

        reconnect_task.cancel.assert_called_once()
        mock_disconnect_iface.assert_called_once_with(mock_iface, reason="shutdown")
        mock_unsubscribe_callbacks.assert_called_once()
    finally:
        _reset_all_mmrelay_globals()


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
def test_main_shutdown_runs_blocking_cleanup_off_event_loop_thread(
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """
    shutdown_plugins/stop_message_queue should run off the event-loop thread.
    """
    mock_connect_meshtastic.return_value = MagicMock()
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    cleanup_context: dict[str, bool] = {}

    def _shutdown_plugins_side_effect() -> None:
        cleanup_context["plugins_has_running_loop"] = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            cleanup_context["plugins_has_running_loop"] = False

    def _stop_queue_side_effect() -> None:
        cleanup_context["queue_has_running_loop"] = True
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            cleanup_context["queue_has_running_loop"] = False

    try:
        with (
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", new=_thread_backed_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
            patch(
                "mmrelay.main.shutdown_plugins",
                side_effect=_shutdown_plugins_side_effect,
            ),
            patch(
                "mmrelay.main.stop_message_queue",
                side_effect=_stop_queue_side_effect,
            ),
            patch("mmrelay.main.get_message_queue") as mock_get_queue,
        ):
            mock_queue = MagicMock()
            mock_queue.ensure_processor_started = MagicMock()
            mock_get_queue.return_value = mock_queue
            asyncio.run(main(mock_config))

        assert not cleanup_context["plugins_has_running_loop"]
        assert not cleanup_context["queue_has_running_loop"]
        mock_matrix_client.close.assert_awaited_once()
    finally:
        _reset_all_mmrelay_globals()


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
def test_main_shutdown_plugin_timeout_continues_cleanup(
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """
    A stuck plugin shutdown should time out and still continue queue/client cleanup.
    """
    mock_connect_meshtastic.return_value = MagicMock()
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    block_event = threading.Event()

    def _blocking_shutdown_plugins() -> None:
        block_event.wait(timeout=0.5)

    with (
        patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
        patch(
            "mmrelay.main.asyncio.get_running_loop",
            side_effect=make_patched_get_running_loop(),
        ),
        patch("mmrelay.main.asyncio.to_thread", new=_thread_backed_to_thread),
        patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
        patch("mmrelay.main.get_message_queue") as mock_get_queue,
        patch(
            "mmrelay.main.shutdown_plugins",
            side_effect=_blocking_shutdown_plugins,
        ) as mock_shutdown_plugins,
        patch("mmrelay.main.stop_message_queue") as mock_stop_queue,
        patch("mmrelay.main._PLUGIN_SHUTDOWN_TIMEOUT_SECONDS", 0.01),
        patch("mmrelay.main.logger") as mock_logger,
    ):
        mock_queue = MagicMock()
        mock_queue.ensure_processor_started = MagicMock()
        mock_get_queue.return_value = mock_queue
        try:
            asyncio.run(main(mock_config))
        finally:
            block_event.set()
            _reset_all_mmrelay_globals()

    mock_shutdown_plugins.assert_called_once()
    mock_stop_queue.assert_called_once()
    mock_matrix_client.close.assert_awaited_once()
    assert any(
        call.args[0] == "Timed out stopping %s after %.1fs; continuing shutdown"
        and call.args[1] == "plugins"
        for call in mock_logger.warning.call_args_list
    )


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.shutdown_plugins")
@patch("mmrelay.main.stop_message_queue")
@patch("mmrelay.main.meshtastic_logger")
def test_main_shutdown_timeout_warns_and_continues(
    mock_meshtastic_logger,
    _mock_stop_queue,
    _mock_shutdown_plugins,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """Shutdown should warn and continue when Meshtastic close times out."""

    mock_iface = MagicMock()

    def _connect_meshtastic(*_args: Any, **_kwargs: Any) -> Any:
        """
        Install the provided mock Meshtastic interface into the mmrelay.meshtastic_utils module for tests.

        Sets mmrelay.meshtastic_utils.meshtastic_client to the mock interface and mmrelay.meshtastic_utils.meshtastic_iface to None.

        Returns:
            The mock Meshtastic interface that was installed.
        """
        import mmrelay.meshtastic_utils as mu

        mu.meshtastic_client = mock_iface
        mu.meshtastic_iface = None
        return mock_iface

    mock_connect_meshtastic.side_effect = _connect_meshtastic
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    mock_queue = MagicMock()
    mock_queue.ensure_processor_started = MagicMock()
    mock_get_queue.return_value = mock_queue

    import mmrelay.meshtastic_utils as mu

    original_client = mu.meshtastic_client
    original_iface = mu.meshtastic_iface
    original_shutting_down = mu.shutting_down
    original_reconnecting = mu.reconnecting
    with mu._ble_executor_lock:
        original_ble_future = mu._ble_future
        original_ble_future_address = mu._ble_future_address
        original_ble_future_started_at = mu._ble_future_started_at
        original_ble_future_timeout_secs = mu._ble_future_timeout_secs
    try:
        pending_ble_future = MagicMock()
        pending_ble_future.done.return_value = False
        with mu._ble_executor_lock:
            mu._ble_future = pending_ble_future
            mu._ble_future_address = "AA:BB:CC:DD:EE:FF"
            mu._ble_future_started_at = mu.time.monotonic() - 3.0
            mu._ble_future_timeout_secs = 20.0
        with (
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
            patch(
                "mmrelay.main.meshtastic_utils._run_blocking_with_timeout",
                side_effect=TimeoutError(
                    "meshtastic-client-close-shutdown timed out after 10.0s"
                ),
            ),
        ):
            asyncio.run(main(mock_config))
    finally:
        mu.meshtastic_client = original_client
        mu.meshtastic_iface = original_iface
        mu.shutting_down = original_shutting_down
        mu.reconnecting = original_reconnecting
        with mu._ble_executor_lock:
            mu._ble_future = original_ble_future
            mu._ble_future_address = original_ble_future_address
            mu._ble_future_started_at = original_ble_future_started_at
            mu._ble_future_timeout_secs = original_ble_future_timeout_secs

    mock_meshtastic_logger.warning.assert_any_call(
        "Meshtastic client close timed out during %s - may cause notification errors",
        "shutdown",
    )
    _mock_stop_queue.assert_called_once()
    mock_matrix_client.close.assert_awaited_once()


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.shutdown_plugins")
@patch("mmrelay.main.stop_message_queue")
@patch("mmrelay.main.meshtastic_logger")
def test_main_shutdown_logs_unexpected_close_error(
    mock_meshtastic_logger,
    _mock_stop_queue,
    _mock_shutdown_plugins,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """Shutdown should log unexpected errors from close futures."""

    mock_connect_meshtastic.return_value = MagicMock()
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    mock_queue = MagicMock()
    mock_queue.ensure_processor_started = MagicMock()
    mock_get_queue.return_value = mock_queue

    import mmrelay.meshtastic_utils as mu

    original_client = mu.meshtastic_client
    original_iface = mu.meshtastic_iface
    original_shutting_down = mu.shutting_down
    original_reconnecting = mu.reconnecting
    try:
        with (
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
            patch(
                "mmrelay.main.meshtastic_utils._run_blocking_with_timeout",
                side_effect=ValueError("boom"),
            ),
        ):
            asyncio.run(main(mock_config))
    finally:
        mu.meshtastic_client = original_client
        mu.meshtastic_iface = original_iface
        mu.shutting_down = original_shutting_down
        mu.reconnecting = original_reconnecting

    assert any(
        "Unexpected error during Meshtastic client close" in str(call)
        for call in mock_meshtastic_logger.exception.call_args_list
    )


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.shutdown_plugins")
@patch("mmrelay.main.stop_message_queue")
@patch("mmrelay.main.meshtastic_utils._run_blocking_with_timeout")
def test_main_shutdown_uses_blocking_timeout_helper(
    mock_run_blocking_with_timeout,
    _mock_stop_queue,
    _mock_shutdown_plugins,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """
    Ensure main uses daemon-thread timeout helper for Meshtastic close.
    """

    mock_meshtastic_client = MagicMock()
    del mock_meshtastic_client.close_ble_and_release
    mock_connect_meshtastic.return_value = mock_meshtastic_client
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    mock_queue = MagicMock()
    mock_queue.ensure_processor_started = MagicMock()
    mock_get_queue.return_value = mock_queue

    import mmrelay.meshtastic_utils as mu

    def _run_helper_side_effect(
        close_callable: Any, *_args: Any, **_kwargs: Any
    ) -> None:
        close_callable()

    mock_run_blocking_with_timeout.side_effect = _run_helper_side_effect

    original_client = mu.meshtastic_client
    original_iface = mu.meshtastic_iface
    original_shutting_down = mu.shutting_down
    original_reconnecting = mu.reconnecting
    timeout_sentinel = MESHTASTIC_CLOSE_TIMEOUT_SECS + 1
    try:
        with (
            patch(
                "mmrelay.main.MESHTASTIC_CLOSE_TIMEOUT_SECS",
                timeout_sentinel,
            ),
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
        ):
            asyncio.run(main(mock_config))

        mock_run_blocking_with_timeout.assert_called_once()
        _args, kwargs = mock_run_blocking_with_timeout.call_args
        close_callable = _args[0]
        assert callable(close_callable)
        mock_meshtastic_client.close.assert_called_once()
        assert kwargs == {
            "timeout": timeout_sentinel,
            "label": "meshtastic-client-close-shutdown",
            "timeout_log_level": None,
        }
    finally:
        mu.meshtastic_client = original_client
        mu.meshtastic_iface = original_iface
        mu.shutting_down = original_shutting_down
        mu.reconnecting = original_reconnecting


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.stop_message_queue")
@patch("mmrelay.main.meshtastic_utils._log_ble_shutdown_state")
@patch("mmrelay.main.meshtastic_logger")
@patch("mmrelay.main.meshtastic_utils._run_blocking_with_timeout")
def test_main_shutdown_success_logs_close_complete(
    mock_run_blocking_with_timeout,
    mock_meshtastic_logger,
    mock_log_ble_shutdown_state,
    _mock_stop_queue,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """Successful close should log completion."""

    mock_connect_meshtastic.return_value = MagicMock()
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    mock_queue = MagicMock()
    mock_queue.ensure_processor_started = MagicMock()
    mock_get_queue.return_value = mock_queue

    import mmrelay.meshtastic_utils as mu

    def _run_helper_side_effect(
        close_callable: Any, *_args: Any, **_kwargs: Any
    ) -> None:
        close_callable()

    mock_run_blocking_with_timeout.side_effect = _run_helper_side_effect

    original_client = mu.meshtastic_client
    original_iface = mu.meshtastic_iface
    original_shutting_down = mu.shutting_down
    original_reconnecting = mu.reconnecting
    try:
        with (
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
        ):
            asyncio.run(main(mock_config))
    finally:
        mu.meshtastic_client = original_client
        mu.meshtastic_iface = original_iface
        mu.shutting_down = original_shutting_down
        mu.reconnecting = original_reconnecting

    mock_run_blocking_with_timeout.assert_called_once()
    mock_log_ble_shutdown_state.assert_called_once_with(context="shutdown")
    mock_meshtastic_logger.info.assert_any_call("Meshtastic client closed successfully")


class _FakeStoreDatabase:
    """Recorder standing in for the SDK's leased SQLite store database."""

    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def test_key_recovery_drains_before_client_close():
    """Client cleanup stops key-recovery admission and drains it before the store closes.

    The production cleanup path is close_matrix_client(): it must cancel and
    drain the key recovery bound to the retiring client before the provider
    close and the store close, and after the drain the retired client admits
    no new key requests.
    """
    import asyncio
    import logging

    from mmrelay.matrix.client_lifecycle import close_matrix_client
    from mmrelay.matrix.key_recovery import get_recovery

    real_sleep = asyncio.sleep
    real_wait_for = asyncio.wait_for
    sequence = []
    transmissions = []

    async def _await_condition(condition, timeout: float = 2.0) -> None:
        async def poll() -> None:
            while not condition():
                await real_sleep(0)

        await real_wait_for(poll(), timeout)

    async def _pump(ticks: int = 10) -> None:
        for _ in range(ticks):
            await real_sleep(0)

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}

    async def slow_request(event, tx_id=None):
        transmissions.append(event.session_id)
        try:
            await real_sleep(3600)  # held "HTTP"
        except asyncio.CancelledError:
            sequence.append("recovery-cancelled")
            raise

    client.request_room_key = slow_request

    async def provider_close():
        sequence.append("provider-close")

    client.close = provider_close
    database = _FakeStoreDatabase()
    original_close = database.close

    def recording_close() -> None:
        sequence.append("store-close")
        original_close()

    database.close = recording_close
    client.store = SimpleNamespace(database=database)
    logger = MagicMock()

    def make_event(session_id: str) -> MagicMock:
        event = MagicMock()
        event.event_id = f"$event-{session_id}"
        event.session_id = session_id
        return event

    async def scenario() -> None:
        recovery = get_recovery(client, logging.getLogger("mmrelay.test.key-recovery"))
        assert recovery is not None
        recovery.request(make_event("session-1"), "!room:example.org")
        await _await_condition(lambda: len(transmissions) == 1)
        sequence.append("request-in-flight")

        await close_matrix_client(client, logger)

        assert sequence == [
            "request-in-flight",
            "recovery-cancelled",
            "provider-close",
            "store-close",
        ]
        assert database.closed

        # After the drain the retired client admits no new key requests.
        recovery.request(make_event("session-late"), "!room:example.org")
        await _pump()
        assert transmissions == ["session-1"]
        assert (
            len([t for t in asyncio.all_tasks() if t is not asyncio.current_task()])
            == 0
        )

    asyncio.run(scenario())


def test_client_close_releases_store_before_shielded_rotation_finishes():
    """close_matrix_client releases the store without waiting out an OAuth rotation.

    A key request parked inside the SDK transport's finish_task shield keeps
    its token rotation running through cancellation. The drain's wait is
    bounded, so the cleanup must reach the synchronous store release before
    that rotation completes — and the rotation still finishes and persists
    its credentials afterwards.
    """
    import asyncio
    import logging

    from mmrelay.matrix.client_lifecycle import close_matrix_client
    from mmrelay.matrix.key_recovery import get_recovery
    from mmrelay.matrix.oauth_async import finish_task

    real_sleep = asyncio.sleep
    real_wait_for = asyncio.wait_for
    rotation_done = []
    transmissions = []
    release_rotation = asyncio.Event()

    async def _await_condition(condition, timeout: float = 2.0) -> None:
        async def poll() -> None:
            while not condition():
                await real_sleep(0)

        await real_wait_for(poll(), timeout)

    async def _pump(ticks: int = 10) -> None:
        for _ in range(ticks):
            await real_sleep(0)

    client = MagicMock()
    client.user_id = "@bot:matrix.org"
    client.device_id = "DEVICE123"
    client.outgoing_key_requests = {}

    async def request_in_rotation(event, tx_id=None):
        transmissions.append(event.session_id)

        async def rotation() -> None:
            # Held open by an event, not a timer: the store-release
            # assertions below must observe a pending rotation regardless of
            # event-loop scheduling delays.
            await release_rotation.wait()
            rotation_done.append(True)

        # The OAuth transport finishes the rotation through cancellation.
        await finish_task(asyncio.create_task(rotation()))

    client.request_room_key = request_in_rotation
    database = _FakeStoreDatabase()
    client.store = SimpleNamespace(database=database)
    logger = logging.getLogger("mmrelay.test.rotation-release")

    def make_event(session_id: str) -> MagicMock:
        event = MagicMock()
        event.event_id = f"$event-{session_id}"
        event.session_id = session_id
        return event

    async def scenario() -> None:
        recovery = get_recovery(client, logger)
        assert recovery is not None
        recovery.request(make_event("session-1"), "!room:example.org")
        await _await_condition(lambda: transmissions == ["session-1"])

        # The bounded drain must not hold the cleanup until the 1s
        # rotation finishes: the 0.5s close budget expires first and the
        # store is already released through the cancellation path.
        with pytest.raises(asyncio.TimeoutError):
            await real_wait_for(close_matrix_client(client, logger), timeout=0.5)
        assert database.closed
        assert not rotation_done  # the rotation was still in flight

        # Release the shielded rotation only after the store-release
        # assertions, then let the cancelled task finish and exit.
        release_rotation.set()
        await _await_condition(lambda: bool(rotation_done), timeout=3.0)
        await _pump()
        assert (
            len([t for t in asyncio.all_tasks() if t is not asyncio.current_task()])
            == 0
        )

    asyncio.run(scenario())


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.shutdown_plugins")
@patch("mmrelay.main.stop_message_queue")
def test_main_shutdown_close_timeout_releases_store_with_key_request_in_flight(
    _mock_stop_queue,
    _mock_shutdown_plugins,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """A cleanup close that times out during the key-recovery drain still releases the store.

    The provider close is cancelled while the drain is waiting on an
    in-flight key request that unwinds slowly after cancellation: the store
    database must be released anyway and the existing "Timed out closing
    Matrix client" line must be logged, without sleeping real seconds.
    """
    import logging

    from mmrelay.matrix.key_recovery import get_recovery

    mock_connect_meshtastic.return_value = MagicMock()
    mock_matrix_client = MagicMock()
    mock_matrix_client.user_id = "@bot:matrix.org"
    mock_matrix_client.device_id = "DEVICE123"
    mock_matrix_client.outgoing_key_requests = {}

    request_started = asyncio.Event()

    async def slow_request(event, tx_id=None):
        request_started.set()
        try:
            await asyncio.sleep(3600)
        finally:
            await asyncio.shield(asyncio.sleep(1))

    mock_matrix_client.request_room_key = slow_request

    close_started = asyncio.Event()

    async def hanging_provider_close():
        close_started.set()
        await asyncio.sleep(3600)

    mock_matrix_client.close = hanging_provider_close
    database = _FakeStoreDatabase()
    mock_matrix_client.store = SimpleNamespace(database=database)
    matrix_logger = MagicMock()

    async def connect_with_in_flight_request(*args, **kwargs):
        recovery = get_recovery(
            mock_matrix_client, logging.getLogger("mmrelay.test.fix1")
        )
        assert recovery is not None
        event = MagicMock()
        event.event_id = "$event-shutdown"
        event.session_id = "session-shutdown"
        recovery.request(event, "!room:example.org")
        # Bounded readiness: prove the recovery task really entered the
        # request before shutdown runs, so a scheduler that never starts it
        # fails here instead of passing without exercising the drain race.
        await asyncio.wait_for(request_started.wait(), timeout=5)
        return mock_matrix_client

    mock_connect_matrix.side_effect = connect_with_in_flight_request
    mock_join_room.side_effect = _async_noop

    with (
        patch("mmrelay.main.MATRIX_CLIENT_CLOSE_TIMEOUT_SECS", 0.05),
        patch("mmrelay.main.matrix_logger", matrix_logger),
        patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
        patch(
            "mmrelay.main.asyncio.get_running_loop",
            side_effect=make_patched_get_running_loop(),
        ),
        patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
        patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
    ):
        mock_queue = MagicMock()
        mock_queue.ensure_processor_started = MagicMock()
        mock_get_queue.return_value = mock_queue
        try:
            asyncio.run(main(mock_config))
        finally:
            _reset_all_mmrelay_globals()

    assert database.closed
    # The close timeout fired during the recovery drain, before the
    # provider close ran: the in-flight key request, not the provider,
    # held the cleanup past its budget.
    assert not close_started.is_set()
    timeout_lines = [
        call
        for call in matrix_logger.error.call_args_list
        if call.args
        and call.args[0]
        == "Timed out closing Matrix client during %s; continuing shutdown"
    ]
    assert timeout_lines, matrix_logger.error.call_args_list
    assert timeout_lines[0].args[1] == "shutdown"


@patch("mmrelay.main.initialize_database")
@patch("mmrelay.main.load_plugins")
@patch("mmrelay.main.start_message_queue")
@patch("mmrelay.main.connect_meshtastic")
@patch("mmrelay.main.connect_matrix")
@patch("mmrelay.main.join_matrix_room")
@patch("mmrelay.main.get_message_queue")
@patch("mmrelay.main.shutdown_plugins")
@patch("mmrelay.main.stop_message_queue")
def test_main_shutdown_releases_matrix_crypto_store(
    _mock_stop_queue,
    _mock_shutdown_plugins,
    mock_get_queue,
    mock_join_room,
    mock_connect_matrix,
    mock_connect_meshtastic,
    _mock_start_queue,
    _mock_load_plugins,
    _mock_init_db,
    mock_config,
):
    """Shutdown closes the Matrix client's crypto store database, not just HTTP."""

    mock_connect_meshtastic.return_value = MagicMock()
    mock_matrix_client = MagicMock()
    mock_matrix_client.close = AsyncMock()
    database = _FakeStoreDatabase()
    mock_matrix_client.store = SimpleNamespace(database=database)
    mock_connect_matrix.side_effect = _make_async_return(mock_matrix_client)
    mock_join_room.side_effect = _async_noop

    with (
        patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
        patch(
            "mmrelay.main.asyncio.get_running_loop",
            side_effect=make_patched_get_running_loop(),
        ),
        patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
        patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
    ):
        mock_queue = MagicMock()
        mock_queue.ensure_processor_started = MagicMock()
        mock_get_queue.return_value = mock_queue
        try:
            asyncio.run(main(mock_config))
        finally:
            _reset_all_mmrelay_globals()

    mock_matrix_client.close.assert_awaited_once()
    assert database.closed


# =============================================================================
# TestRunBlockingShutdownStep (converted from unittest.TestCase)
# =============================================================================


def test_exception_in_shutdown_step_logs_error():
    """Exceptions in shutdown step are captured and logged."""
    config = {
        "matrix_rooms": [{"id": "!room:matrix.org"}],
        "matrix": {"homeserver": "https://matrix.org"},
        "meshtastic": {"connection_type": CONNECTION_TYPE_SERIAL},
    }

    mock_matrix_client = MagicMock()
    mock_matrix_client.add_event_callback = MagicMock()
    mock_matrix_client.close = AsyncMock()

    try:
        with (
            patch("mmrelay.main.initialize_database"),
            patch("mmrelay.main.load_plugins"),
            patch("mmrelay.main.start_message_queue"),
            patch(
                "mmrelay.main.connect_matrix",
                side_effect=_make_async_return(mock_matrix_client),
            ),
            patch("mmrelay.main.connect_meshtastic", return_value=MagicMock()),
            patch("mmrelay.main.join_matrix_room", side_effect=_async_noop),
            patch("mmrelay.main.get_message_queue") as mock_get_queue,
            patch("mmrelay.main.shutdown_plugins") as mock_shutdown,
            patch("mmrelay.main.stop_message_queue") as mock_stop_message_queue,
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
            patch("mmrelay.main.logger") as mock_logger,
        ):
            mock_queue = MagicMock()
            mock_queue.ensure_processor_started = MagicMock()
            mock_get_queue.return_value = mock_queue

            mock_shutdown.side_effect = ValueError("Shutdown error")

            asyncio.run(main(config))

            mock_shutdown.assert_called_once()
            mock_stop_message_queue.assert_called_once()
            mock_matrix_client.close.assert_awaited_once()

            assert any(
                "Error while stopping" in str(call)
                for call in mock_logger.error.call_args_list
            )
    finally:
        _reset_all_mmrelay_globals()


def test_exception_in_stop_message_queue_logs_error() -> None:
    """Message queue shutdown failures should be logged and not abort teardown."""
    config = {
        "matrix_rooms": [{"id": "!room:matrix.org"}],
        "matrix": {"homeserver": "https://matrix.org"},
        "meshtastic": {"connection_type": CONNECTION_TYPE_SERIAL},
    }

    mock_matrix_client = MagicMock()
    mock_matrix_client.add_event_callback = MagicMock()
    mock_matrix_client.close = AsyncMock()

    try:
        with (
            patch("mmrelay.main.initialize_database"),
            patch("mmrelay.main.load_plugins"),
            patch("mmrelay.main.start_message_queue"),
            patch(
                "mmrelay.main.connect_matrix",
                side_effect=_make_async_return(mock_matrix_client),
            ),
            patch("mmrelay.main.connect_meshtastic", return_value=MagicMock()),
            patch("mmrelay.main.join_matrix_room", side_effect=_async_noop),
            patch("mmrelay.main.get_message_queue") as mock_get_queue,
            patch("mmrelay.main.shutdown_plugins") as mock_shutdown,
            patch("mmrelay.main.stop_message_queue") as mock_stop_message_queue,
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch("mmrelay.main.asyncio.to_thread", side_effect=inline_to_thread),
            patch("mmrelay.main.meshtastic_utils.check_connection", new=_async_noop),
            patch("mmrelay.main.logger") as mock_logger,
        ):
            mock_queue = MagicMock()
            mock_queue.ensure_processor_started = MagicMock()
            mock_get_queue.return_value = mock_queue
            mock_stop_message_queue.side_effect = ValueError("Queue stop error")

            asyncio.run(main(config))

            mock_shutdown.assert_called_once()
            mock_stop_message_queue.assert_called_once()
            mock_matrix_client.close.assert_awaited_once()

            assert any(
                "Error while stopping" in str(call) and "message queue" in str(call)
                for call in mock_logger.error.call_args_list
            )
    finally:
        _reset_all_mmrelay_globals()


@pytest.mark.parametrize("exception_class", [KeyboardInterrupt, SystemExit])
def test_shutdown_exceptions_are_logged_and_suppressed(exception_class):
    """KeyboardInterrupt and SystemExit raised by shutdown steps should be logged, not re-raised."""
    config = {
        "matrix_rooms": [{"id": TEST_ROOM_ID_1}],
        "matrix": {"homeserver": TEST_MATRIX_HOMESERVER},
        "meshtastic": {"connection_type": CONNECTION_TYPE_SERIAL},
    }

    mock_matrix_client = MagicMock()
    mock_matrix_client.add_event_callback = MagicMock()
    mock_matrix_client.close = AsyncMock()

    try:
        with (
            patch("mmrelay.main.initialize_database"),
            patch("mmrelay.main.load_plugins"),
            patch("mmrelay.main.start_message_queue"),
            patch(
                "mmrelay.main.connect_matrix",
                side_effect=_make_async_return(mock_matrix_client),
            ),
            patch("mmrelay.main.connect_meshtastic", return_value=MagicMock()),
            patch("mmrelay.main.join_matrix_room", side_effect=_async_noop),
            patch("mmrelay.main.get_message_queue") as mock_get_queue,
            patch("mmrelay.main.shutdown_plugins") as mock_shutdown,
            patch("mmrelay.main.stop_message_queue") as mock_stop_message_queue,
            patch("mmrelay.main.asyncio.Event", return_value=_ImmediateEvent()),
            patch(
                "mmrelay.main.asyncio.get_running_loop",
                side_effect=make_patched_get_running_loop(),
            ),
            patch(
                "mmrelay.main.asyncio.to_thread",
                side_effect=inline_to_thread,
            ),
            patch(
                "mmrelay.main.meshtastic_utils.check_connection",
                new=_async_noop,
            ),
            patch("mmrelay.main.logger") as mock_logger,
        ):
            mock_queue = MagicMock()
            mock_queue.ensure_processor_started = MagicMock()
            mock_get_queue.return_value = mock_queue
            mock_shutdown.side_effect = exception_class()

            asyncio.run(main(config))

            mock_shutdown.assert_called_once()
            mock_stop_message_queue.assert_called_once()
            mock_matrix_client.close.assert_awaited_once()

        assert any(
            "Error while stopping" in str(call)
            for call in mock_logger.error.call_args_list
        )
    finally:
        _reset_all_mmrelay_globals()
