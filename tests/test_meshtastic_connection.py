from __future__ import annotations

import os
import sys
from concurrent.futures import Future
from types import ModuleType
from typing import Any, Callable
from unittest.mock import ANY, MagicMock, patch

import pytest
from meshtastic.stream_interface import StreamInterface

import mmrelay.meshtastic_utils as mu


def _stop_retry_and_mark_shutdown(_seconds: float) -> None:
    mu.shutting_down = True


def _make_websocket_module(interface_class: Any) -> ModuleType:
    """Build a stand-in for the client library's websocket_interface module."""
    module = ModuleType("meshtastic.websocket_interface")
    module.WebSocketInterface = interface_class  # type: ignore[attr-defined]
    return module


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestGetConnectionRetryWaitTime:
    def test_zero_attempts(self):
        from mmrelay.meshtastic.connection import _get_connection_retry_wait_time

        result = _get_connection_retry_wait_time(0)
        assert result == 0.0

    def test_negative_attempts(self):
        from mmrelay.meshtastic.connection import _get_connection_retry_wait_time

        result = _get_connection_retry_wait_time(-1)
        assert result == 0.0

    def test_positive_attempts(self):
        from mmrelay.meshtastic.connection import _get_connection_retry_wait_time

        result = _get_connection_retry_wait_time(2)
        assert result > 0


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestSerialPortExists:
    def test_existing_port(self):
        from mmrelay.meshtastic.connection import serial_port_exists

        mock_port = MagicMock()
        mock_port.device = "/dev/ttyUSB0"
        with patch.object(
            mu.serial.tools.list_ports, "comports", return_value=[mock_port]
        ):
            assert serial_port_exists("/dev/ttyUSB0") is True

    def test_non_existing_port(self):
        from mmrelay.meshtastic.connection import serial_port_exists

        with (
            patch(
                "mmrelay.meshtastic.connection.Path.is_char_device", return_value=False
            ),
            patch.object(mu.serial.tools.list_ports, "comports", return_value=[]),
        ):
            assert serial_port_exists("/dev/ttyUSB0") is False


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestGetConnectTimeProbeSettings:
    def test_none_config_returns_defaults(self):
        from mmrelay.meshtastic.connection import _get_connect_time_probe_settings

        enabled, timeout = _get_connect_time_probe_settings(None, "tcp")
        assert isinstance(enabled, bool)
        assert isinstance(timeout, float)

    def test_non_dict_config_returns_defaults(self):
        from mmrelay.meshtastic.connection import _get_connect_time_probe_settings

        enabled, timeout = _get_connect_time_probe_settings("not_a_dict", "tcp")
        assert isinstance(enabled, bool)

    def test_valid_config(self):
        from mmrelay.meshtastic.connection import _get_connect_time_probe_settings

        config = {
            "meshtastic": {
                "health_check": {
                    "enabled": True,
                    "connect_probe_enabled": True,
                    "probe_timeout": 30.0,
                }
            }
        }
        enabled, timeout = _get_connect_time_probe_settings(config, "tcp")
        assert enabled is True
        assert timeout == 30.0


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestScheduleConnectTimeCalibrationProbe:
    def test_disabled_probe(self):
        from mmrelay.meshtastic.connection import (
            _schedule_connect_time_calibration_probe,
        )

        config = {
            "meshtastic": {
                "health_check": {
                    "enabled": False,
                    "connect_probe_enabled": False,
                }
            }
        }
        client = MagicMock()
        client.localNode = MagicMock()
        _schedule_connect_time_calibration_probe(
            client, connection_type="tcp", active_config=config
        )

    def test_no_local_node(self):
        from mmrelay.meshtastic.connection import (
            _schedule_connect_time_calibration_probe,
        )

        config = {
            "meshtastic": {
                "health_check": {"enabled": True, "connect_probe_enabled": True}
            }
        }
        client = MagicMock()
        client.localNode = None
        _schedule_connect_time_calibration_probe(
            client, connection_type="tcp", active_config=config
        )

    def test_degraded_executor_skips(self):
        from mmrelay.meshtastic.connection import (
            _schedule_connect_time_calibration_probe,
        )

        config = {
            "meshtastic": {
                "health_check": {"enabled": True, "connect_probe_enabled": True}
            }
        }
        client = MagicMock()
        client.localNode = MagicMock()
        client.sendData = MagicMock()

        with patch.object(
            mu,
            "_submit_metadata_probe",
            side_effect=mu.MetadataExecutorDegradedError("degraded"),
        ):
            _schedule_connect_time_calibration_probe(
                client, connection_type="tcp", active_config=config
            )


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestRollbackConnectAttemptState:
    def test_rollback_with_none_client(self):
        from mmrelay.meshtastic.connection import _rollback_connect_attempt_state

        result = _rollback_connect_attempt_state(
            client=None,
            client_assigned_for_this_connect=False,
            startup_drain_armed_for_this_connect=False,
            startup_drain_applied_for_this_connect=False,
            reconnect_bootstrap_armed_for_this_connect=False,
        )
        assert result is False

    def test_rollback_with_assigned_client(self):
        from mmrelay.meshtastic.connection import _rollback_connect_attempt_state

        mock_client = MagicMock()
        mu.meshtastic_client = mock_client
        mu.meshtastic_iface = None
        mu._relay_active_client_id = id(mock_client)

        result = _rollback_connect_attempt_state(
            client=mock_client,
            client_assigned_for_this_connect=True,
            startup_drain_armed_for_this_connect=False,
            startup_drain_applied_for_this_connect=False,
            reconnect_bootstrap_armed_for_this_connect=False,
        )
        assert result is False
        assert mu.meshtastic_client is None

    def test_rollback_drain_state(self):
        from mmrelay.meshtastic.connection import _rollback_connect_attempt_state

        mock_timer = MagicMock()
        mu._relay_startup_drain_expiry_timer = mock_timer
        mu._relay_startup_drain_deadline_monotonic_secs = 999.0
        mu._startup_packet_drain_applied = True
        mu._relay_startup_drain_complete_event = MagicMock()

        result = _rollback_connect_attempt_state(
            client=None,
            client_assigned_for_this_connect=False,
            startup_drain_armed_for_this_connect=True,
            startup_drain_applied_for_this_connect=True,
            reconnect_bootstrap_armed_for_this_connect=False,
        )
        assert result is False
        assert mu._relay_startup_drain_deadline_monotonic_secs is None

    def test_rollback_reconnect_bootstrap(self):
        from mmrelay.meshtastic.connection import _rollback_connect_attempt_state

        mu._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs = 999.0

        result = _rollback_connect_attempt_state(
            client=None,
            client_assigned_for_this_connect=False,
            startup_drain_armed_for_this_connect=False,
            startup_drain_applied_for_this_connect=False,
            reconnect_bootstrap_armed_for_this_connect=True,
        )
        assert result is False
        assert mu._relay_reconnect_prestart_bootstrap_deadline_monotonic_secs is None


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestConnectMeshtastic:
    def test_shutdown_returns_none(self):
        from mmrelay.meshtastic.connection import connect_meshtastic

        mu.shutting_down = True
        result = connect_meshtastic()
        assert result is None
        mu.shutting_down = False

    def test_reconnecting_returns_none(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.shutting_down = False
        mu.reconnecting = True
        result = _connect_meshtastic_impl()
        assert result is None
        mu.reconnecting = False

    def test_no_config_returns_none(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = None
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        result = _connect_meshtastic_impl()
        assert result is None

    def test_no_meshtastic_section(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = {}
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        result = _connect_meshtastic_impl()
        assert result is None

    def test_no_connection_type(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = {"meshtastic": {}}
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        result = _connect_meshtastic_impl()
        assert result is None

    def test_unknown_connection_type(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = {"meshtastic": {"connection_type": "unknown"}}
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        result = _connect_meshtastic_impl()
        assert result is None

    def test_existing_client_returned(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        existing = MagicMock()
        mu.config = {"meshtastic": {"connection_type": "tcp"}}
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = existing
        mu.meshtastic_iface = None
        result = _connect_meshtastic_impl()
        assert result is existing

    def test_tcp_connection_returns_none_client_raises_connection_error(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = {
            "meshtastic": {
                "connection_type": "tcp",
                "host": "192.168.1.1",
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None

        with (
            patch.object(
                mu.meshtastic.tcp_interface,
                "TCPInterface",
                return_value=None,
            ),
            patch.object(mu.time, "sleep"),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()
            assert result is None
            mock_logger.error.assert_any_call(
                "Meshtastic %s connection path completed without a client.",
                "tcp",
            )
        assert mu.meshtastic_client is None


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestHandleTypedBleExceptionAfterRollback:
    """Direct unit tests for _handle_typed_ble_exception_after_rollback."""

    def test_shutting_down_returns_break(self):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        mu.shutting_down = True
        result = _handle_typed_ble_exception_after_rollback(
            Exception("whatever"),
            attempts=0,
            timeout_attempts=0,
            retry_limit=1,
            connection_type="ble",
            ble_address="AA:BB:CC:DD:EE:FF",
        )
        assert result == ("break", 0, 0)

    def test_discovery_error_exceeds_limit_returns_return(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeDiscoveryError(Exception):
            pass

        monkeypatch.setattr(mu, "BLEDiscoveryError", FakeDiscoveryError)
        mu.shutting_down = False
        result = _handle_typed_ble_exception_after_rollback(
            FakeDiscoveryError("not found"),
            attempts=2,
            timeout_attempts=0,
            retry_limit=1,
            connection_type="ble",
            ble_address="AA:BB:CC:DD:EE:FF",
        )
        assert result[0] == "return"
        assert result[1] == 3

    def test_timeout_error_logs_troubleshooting_for_ble(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeTimeoutError(TimeoutError):
            pass

        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        mu.shutting_down = False
        with patch.object(mu, "logger") as mock_logger:
            result = _handle_typed_ble_exception_after_rollback(
                FakeTimeoutError("timed out"),
                attempts=0,
                timeout_attempts=0,
                retry_limit=1,
                connection_type="ble",
                ble_address="AA:BB:CC:DD:EE:FF",
            )
        assert result[0] == "continue"
        mock_logger.warning.assert_any_call("BLE library timeout: %s", ANY)

    def test_timeout_error_infinite_retries_exceeds_max_timeout(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeTimeoutError(TimeoutError):
            pass

        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        mu.shutting_down = False
        result = _handle_typed_ble_exception_after_rollback(
            FakeTimeoutError("timed out"),
            attempts=5,
            timeout_attempts=mu.MAX_TIMEOUT_RETRIES_INFINITE + 1,
            retry_limit=mu.INFINITE_RETRIES,
            connection_type="ble",
            ble_address=None,
        )
        assert result[0] == "return"

    def test_timeout_error_finite_retries_exceeded(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeTimeoutError(TimeoutError):
            pass

        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        mu.shutting_down = False
        result = _handle_typed_ble_exception_after_rollback(
            FakeTimeoutError("timed out"),
            attempts=3,
            timeout_attempts=0,
            retry_limit=2,
            connection_type="ble",
            ble_address=None,
        )
        assert result[0] == "return"

    def test_dbus_error_logs_diagnostics_and_troubleshooting(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeDBusError(Exception):
            dbus_error_name = "org.bluez.Error.Failed"
            dbus_error_body = "busy"

        monkeypatch.setattr(mu, "BLEDBusTransportError", FakeDBusError)
        mu.shutting_down = False
        with patch.object(mu, "logger") as mock_logger:
            result = _handle_typed_ble_exception_after_rollback(
                FakeDBusError(),
                attempts=0,
                timeout_attempts=0,
                retry_limit=1,
                connection_type="ble",
                ble_address="AA:BB:CC:DD:EE:FF",
            )
        assert result[0] == "continue"
        mock_logger.debug.assert_any_call(
            "BLE DBus diagnostics name=%r body=%r",
            "org.bluez.Error.Failed",
            "busy",
        )

    def test_dbus_error_exceeds_limit_returns_return(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeDBusError(Exception):
            pass

        monkeypatch.setattr(mu, "BLEDBusTransportError", FakeDBusError)
        mu.shutting_down = False
        result = _handle_typed_ble_exception_after_rollback(
            FakeDBusError(),
            attempts=2,
            timeout_attempts=0,
            retry_limit=1,
            connection_type="ble",
            ble_address=None,
        )
        assert result[0] == "return"

    def test_suppressed_error_gate_reset_false(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeSuppressedError(Exception):
            pass

        monkeypatch.setattr(mu, "BLEConnectionSuppressedError", FakeSuppressedError)
        mu.shutting_down = False
        with patch.object(
            mu, "_reset_ble_connection_gate_state", return_value=False
        ) as mock_reset:
            result = _handle_typed_ble_exception_after_rollback(
                FakeSuppressedError("suppressed"),
                attempts=0,
                timeout_attempts=0,
                retry_limit=1,
                connection_type="ble",
                ble_address="AA:BB:CC:DD:EE:FF",
            )
        assert result[0] == "continue"
        mock_reset.assert_called_once()

    def test_suppressed_error_exceeds_limit_returns_return(self, monkeypatch):
        from mmrelay.meshtastic.connection import (
            _handle_typed_ble_exception_after_rollback,
        )

        class FakeSuppressedError(Exception):
            pass

        monkeypatch.setattr(mu, "BLEConnectionSuppressedError", FakeSuppressedError)
        mu.shutting_down = False
        result = _handle_typed_ble_exception_after_rollback(
            FakeSuppressedError("suppressed"),
            attempts=2,
            timeout_attempts=0,
            retry_limit=1,
            connection_type="ble",
            ble_address=None,
        )
        assert result[0] == "return"


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestGetTypedBleTimeoutError:
    """Direct unit tests for _get_typed_ble_timeout_error."""

    def test_direct_instance(self, monkeypatch):
        from mmrelay.meshtastic.connection import _get_typed_ble_timeout_error

        class FakeTimeoutError(TimeoutError):
            pass

        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        err = FakeTimeoutError("direct")
        assert _get_typed_ble_timeout_error(err) is err

    def test_wrapped_in_cause(self, monkeypatch):
        from mmrelay.meshtastic.connection import _get_typed_ble_timeout_error

        class FakeTimeoutError(TimeoutError):
            pass

        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        cause = FakeTimeoutError("cause")
        err = RuntimeError("wrapper")
        err.__cause__ = cause
        assert _get_typed_ble_timeout_error(err) is cause

    def test_no_match(self, monkeypatch):
        from mmrelay.meshtastic.connection import _get_typed_ble_timeout_error

        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", None)
        assert _get_typed_ble_timeout_error(RuntimeError("other")) is None


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestConnectMeshtasticTimeoutBranches:
    """Integration tests for connect_meshtastic timeout handling branches."""

    def _configure_ble(self) -> str:
        ble_address = "AA:BB:CC:DD:EE:FF"
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None
        return ble_address

    def test_interface_creation_shutdown_is_not_reported_as_timeout(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        self._configure_ble()

        class FakeBleInterface:
            def __init__(
                self,
                *,
                address: str,
                noProto: bool = False,
                debugOut: object | None = None,
                noNodes: bool = False,
                timeout: int | None = None,
                auto_reconnect: bool = False,
            ) -> None:
                del noProto, debugOut, noNodes, timeout
                self.address = address
                self.auto_reconnect = auto_reconnect

        pending_future = Future()
        mock_executor = MagicMock()
        mock_executor.submit.return_value = pending_future

        with (
            patch.object(mu.meshtastic.ble_interface, "BLEInterface", FakeBleInterface),
            patch.object(mu, "_get_ble_executor", return_value=mock_executor),
            patch.object(
                mu,
                "_wait_for_future_result_with_shutdown",
                side_effect=mu.FutureWaitShutdownError("Shutdown in progress"),
            ),
            patch.object(mu, "_ensure_ble_worker_available"),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        assert not any(
            "BLE interface creation timed out" in str(call)
            for call in mock_logger.error.call_args_list
        )
        assert not any(
            "stale BlueZ" in str(call) for call in mock_logger.warning.call_args_list
        )
        assert any(
            "interrupted by shutdown" in str(call)
            for call in mock_logger.debug.call_args_list
        )

    def test_ble_connect_shutdown_is_not_reported_as_timeout(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = self._configure_ble()

        class FakeBleInterface:
            def __init__(
                self,
                *,
                address: str,
                noProto: bool = False,
                debugOut: object | None = None,
                noNodes: bool = False,
                timeout: int | None = None,
                auto_reconnect: bool = False,
            ) -> None:
                del noProto, debugOut, noNodes, timeout
                self.address = address
                self.auto_reconnect = auto_reconnect

            def connect(self) -> None:
                return None

        class ImmediateExecutor:
            def submit(self, fn: Callable[..., Any], /, *args: Any) -> Future[Any]:
                future: Future[Any] = Future()
                try:
                    future.set_result(fn(*args))
                except BaseException as exc:
                    future.set_exception(exc)
                return future

        wait_count = 0

        def _wait_then_shutdown(
            future: Future[Any],
            *,
            timeout_seconds: float,
            poll_seconds: float = 1.0,
        ) -> Any:
            nonlocal wait_count
            del timeout_seconds, poll_seconds
            wait_count += 1
            if wait_count == 1:
                return future.result()
            raise mu.FutureWaitShutdownError("Shutdown in progress")

        mock_executor = ImmediateExecutor()
        with (
            patch.object(mu.meshtastic.ble_interface, "BLEInterface", FakeBleInterface),
            patch.object(mu, "_get_ble_executor", return_value=mock_executor),
            patch.object(
                mu,
                "_wait_for_future_result_with_shutdown",
                side_effect=_wait_then_shutdown,
            ),
            patch.object(mu, "_ensure_ble_worker_available"),
            patch.object(
                mu, "_get_ble_unresolved_teardown_generations", return_value=[]
            ),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        assert wait_count == 2
        assert mu.meshtastic_iface is None
        assert mu._ble_future is None
        assert mu._ble_future_address is None
        assert not any(
            "BLE connect() call timed out" in str(call)
            for call in mock_logger.error.call_args_list
        )
        assert not any(
            "stale BlueZ" in str(call) for call in mock_logger.warning.call_args_list
        )
        assert any(
            call.args[:2]
            == ("BLE connect() interrupted by shutdown for %s", ble_address)
            for call in mock_logger.debug.call_args_list
        )

    def test_typed_timeout_return_action(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeTimeoutError(TimeoutError):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeTimeoutError("timeout"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=FakeTimeoutError("typed"),
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("return", 1, 0),
            ),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_typed_timeout_break_action(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeTimeoutError(TimeoutError):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeTimeoutError("timeout"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=FakeTimeoutError("typed"),
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("break", 1, 0),
            ),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_typed_timeout_continue_action(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeTimeoutError(TimeoutError):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        calls = [FakeTimeoutError("timeout1"), FakeTimeoutError("timeout2")]
        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=calls,
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=FakeTimeoutError("typed"),
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                side_effect=[("continue", 1, 0), ("return", 2, 0)],
            ),
            patch.object(mu.time, "sleep"),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_typed_timeout_unhandled_then_shutdown(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeTimeoutError(TimeoutError):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)

        def _unhandled_and_shutdown(*args, **kwargs):
            mu.shutting_down = True
            return "unhandled", 1, 0

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeTimeoutError("timeout"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=FakeTimeoutError("typed"),
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                side_effect=_unhandled_and_shutdown,
            ),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_typed_timeout_unhandled_falls_through(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeTimeoutError(TimeoutError):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeTimeoutError)
        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeTimeoutError("timeout"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=FakeTimeoutError("typed"),
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("unhandled", 1, 0),
            ),
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_ble_connect_timeout_string_match(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = self._configure_ble()
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)
        err_msg = f"BLE connect() timed out for {ble_address}"
        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=TimeoutError(err_msg),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_timeout_infinite_retries_exceeds_max(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        self._configure_ble()
        mu.config["meshtastic"]["retries"] = mu.INFINITE_RETRIES
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=TimeoutError("generic timeout"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch.object(mu.time, "sleep"),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()
        assert result is None
        expected_attempt = mu.MAX_TIMEOUT_RETRIES_INFINITE + 1
        mock_logger.exception.assert_any_call(
            "Connection timed out after %s attempts (unlimited retries); aborting",
            expected_attempt,
        )


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestConnectMeshtasticExceptionBranches:
    """Tests for the general Exception handler in connect_meshtastic (lines 1856+)."""

    def _configure_ble(self) -> str:
        ble_address = "AA:BB:CC:DD:EE:FF"
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None
        return ble_address

    def test_exception_handler_break_action(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        self._configure_ble()
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("unexpected error"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("break", 1, 0),
            ),
        ):
            result = _connect_meshtastic_impl()
        assert result is None

    def test_exception_handler_shutdown_after_typed(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        self._configure_ble()
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        def _unhandled_and_shutdown(*args, **kwargs):
            mu.shutting_down = True
            return "unhandled", 1, 0

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("unexpected error"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                side_effect=_unhandled_and_shutdown,
            ),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()
        assert result is None
        mock_logger.debug.assert_any_call(
            "Shutdown in progress. Aborting connection attempts."
        )

    def test_exception_handler_duplicate_connect_suppression(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = self._configure_ble()
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        class FakeDuplicateSuppressedError(Exception):
            pass

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeDuplicateSuppressedError("dup"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("unhandled", 1, 0),
            ),
            patch.object(
                mu,
                "_is_ble_duplicate_connect_suppressed_error",
                return_value=True,
            ),
            patch.object(
                mu,
                "_reset_ble_connection_gate_state",
                return_value=False,
            ) as mock_reset,
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()
        assert result is None
        mock_logger.warning.assert_any_call(
            "Detected duplicate BLE connect suppression for %s",
            ble_address,
        )
        mock_reset.assert_called_once()

    def test_exception_handler_duplicate_connect_suppression_gate_reset_success(
        self, monkeypatch
    ):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = self._configure_ble()
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        class FakeDuplicateSuppressedError(Exception):
            pass

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeDuplicateSuppressedError("dup"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("unhandled", 1, 0),
            ),
            patch.object(
                mu,
                "_is_ble_duplicate_connect_suppressed_error",
                return_value=True,
            ),
            patch.object(
                mu,
                "_reset_ble_connection_gate_state",
                return_value=True,
            ) as mock_reset,
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()
        assert result is None
        mock_logger.warning.assert_any_call(
            "Detected duplicate BLE connect suppression for %s",
            ble_address,
        )
        mock_reset.assert_called_once()
        debug_calls = [
            c for c in mock_logger.debug.call_args_list if "gate reset" in str(c)
        ]
        assert len(debug_calls) == 0

    def test_exception_handler_non_duplicate_error_retries(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        self._configure_ble()
        mu.config["meshtastic"]["retries"] = 3
        for attr_name in (
            "BLEConnectionTimeoutError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("unexpected error"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ),
            patch(
                "mmrelay.meshtastic.connection._get_typed_ble_timeout_error",
                return_value=None,
            ),
            patch(
                "mmrelay.meshtastic.connection._handle_typed_ble_exception_after_rollback",
                return_value=("unhandled", 1, 0),
            ),
            patch.object(
                mu,
                "_is_ble_duplicate_connect_suppressed_error",
                return_value=False,
            ),
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()
        assert result is None
        mock_logger.warning.assert_any_call(
            "An unexpected error occurred on attempt %s: %s. Retrying in %s seconds...",
            2,
            ANY,
            ANY,
        )


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestTypedBleRetryHandling:
    def _configure_ble(self) -> str:
        ble_address = "AA:BB:CC:DD:EE:FF"
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None
        return ble_address

    def test_address_mismatch_does_not_retry(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeAddressMismatchError(Exception):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEAddressMismatchError", FakeAddressMismatchError)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeAddressMismatchError("expected AA got BB"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ) as mock_rollback,
            patch.object(mu.time, "sleep") as mock_sleep,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_rollback.assert_called()
        mock_sleep.assert_not_called()

    @pytest.mark.parametrize(
        "attr_name", ["BLEDiscoveryError", "BLEDeviceNotFoundError"]
    )
    def test_discovery_errors_retry_with_backoff(self, monkeypatch, attr_name):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeDiscoveryError(Exception):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, attr_name, FakeDiscoveryError)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeDiscoveryError("not found"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ) as mock_rollback,
            patch.object(
                mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown
            ) as mock_sleep,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_rollback.assert_called()
        mock_sleep.assert_called()

    def test_connection_timeout_error_uses_timeout_backoff(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeConnectionTimeoutError(TimeoutError):
            pass

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEConnectionTimeoutError", FakeConnectionTimeoutError)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeConnectionTimeoutError("library timeout"),
            ),
            patch.object(
                mu,
                "_rollback_connect_attempt_state",
                wraps=mu._rollback_connect_attempt_state,
            ) as mock_rollback,
            patch.object(
                mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown
            ) as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_rollback.assert_called()
        mock_sleep.assert_called()
        mock_logger.warning.assert_any_call("BLE library timeout: %s", ANY)

    def test_dbus_transport_error_retries_and_logs_diagnostics(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeDBusTransportError(Exception):
            dbus_error_name = "org.bluez.Error.Failed"
            dbus_error_body = "busy"

            def __str__(self) -> str:
                return "normalized dbus message"

        self._configure_ble()
        monkeypatch.setattr(mu, "BLEDBusTransportError", FakeDBusTransportError)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeDBusTransportError(),
            ),
            patch.object(
                mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown
            ) as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_sleep.assert_called()
        mock_logger.warning.assert_any_call(
            "BLE DBus transport error: %s",
            ANY,
        )
        mock_logger.debug.assert_any_call(
            "BLE DBus diagnostics name=%r body=%r",
            "org.bluez.Error.Failed",
            "busy",
        )

    def test_connection_suppressed_error_resets_gate_and_retries(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeConnectionSuppressedError(Exception):
            pass

        self._configure_ble()
        monkeypatch.setattr(
            mu,
            "BLEConnectionSuppressedError",
            FakeConnectionSuppressedError,
        )

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=FakeConnectionSuppressedError("suppressed"),
            ),
            patch.object(
                mu, "_reset_ble_connection_gate_state", return_value=True
            ) as mock_reset,
            patch.object(
                mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown
            ) as mock_sleep,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_reset.assert_called_once()
        mock_sleep.assert_called()

    def test_modern_mode_skips_preconnect_cleanup(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeMeshtasticBLEError(Exception):
            pass

        self._configure_ble()
        for attr_name in (
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionTimeoutError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)
        monkeypatch.setattr(mu, "MeshtasticBLEError", FakeMeshtasticBLEError)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("creation failed"),
            ),
            patch.object(mu, "_disconnect_ble_by_address") as mock_disconnect,
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_disconnect.assert_not_called()

    def test_legacy_mode_keeps_preconnect_cleanup(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        self._configure_ble()
        for attr_name in (
            "MeshtasticBLEError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionTimeoutError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("creation failed"),
            ),
            patch.object(mu, "_disconnect_ble_by_address") as mock_disconnect,
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_disconnect.assert_called_once()

    def test_auto_reconnect_only_still_calls_preconnect_cleanup(self, monkeypatch):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class FakeAutoReconnectBLE:
            def __init__(  # noqa: PLR0913
                self,
                *,
                address: str,
                noProto: bool,  # noqa: N803
                debugOut: object,  # noqa: N803
                noNodes: bool,  # noqa: N803
                timeout: int,
                auto_reconnect: bool = True,
            ) -> None:
                _ = (address, noProto, debugOut, noNodes, timeout, auto_reconnect)
                raise RuntimeError("creation failed")

        self._configure_ble()
        for attr_name in (
            "MeshtasticBLEError",
            "BLEDiscoveryError",
            "BLEDeviceNotFoundError",
            "BLEConnectionTimeoutError",
            "BLEConnectionSuppressedError",
            "BLEAddressMismatchError",
            "BLEDBusTransportError",
        ):
            monkeypatch.setattr(mu, attr_name, None)

        with (
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                FakeAutoReconnectBLE,
            ),
            patch.object(mu, "_disconnect_ble_by_address") as mock_disconnect,
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_disconnect.assert_called_once()


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestBleTeardownBarrier:
    def test_blocks_fresh_creation_when_teardown_unresolved(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = "AA:BB:CC:DD:EE:FF"
        address_key = mu._sanitize_ble_address(ble_address)
        mu._ble_generation_by_address[address_key] = 7
        mu._ble_teardown_unresolved_by_generation[(address_key, 7)] = 1
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None

        with (
            patch.object(mu, "_disconnect_ble_by_address"),
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(mu.meshtastic.ble_interface, "BLEInterface") as mock_ble_ctor,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        mock_ble_ctor.assert_not_called()

    def test_allows_fresh_creation_after_teardown_resolves(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = "11:22:33:44:55:66"
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None

        with (
            patch.object(mu, "_disconnect_ble_by_address"),
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("creation failed"),
            ) as mock_ble_ctor,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        assert mock_ble_ctor.call_count >= 1

    def test_reconnect_proceeds_after_late_worker_resolution(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        ble_address = "22:33:44:55:66:77"
        address_key = mu._sanitize_ble_address(ble_address)
        mu._ble_generation_by_address[address_key] = 3
        mu._ble_teardown_unresolved_by_generation[(address_key, 3)] = 1
        remaining, stale = mu._resolve_ble_teardown_timeout(ble_address, 3)
        assert remaining == 0
        assert stale is False

        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None

        with (
            patch.object(mu, "_disconnect_ble_by_address"),
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                side_effect=RuntimeError("creation failed"),
            ) as mock_ble_ctor,
        ):
            result = _connect_meshtastic_impl()

        assert result is None
        assert mock_ble_ctor.call_count >= 1

    def test_late_barrier_after_iface_creation_rolls_back_published_iface(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class BleInterfaceWithConnect:
            def __init__(  # noqa: PLR0913
                self,
                *,
                address: str,
                noProto: bool,  # noqa: N803
                debugOut: object,  # noqa: N803
                noNodes: bool,  # noqa: N803
                timeout: int,
                auto_reconnect: bool = True,
            ) -> None:
                _ = (noProto, debugOut, noNodes, timeout)
                self.address = address
                self.client = object()
                self.auto_reconnect = auto_reconnect
                self.connect = MagicMock()

        ble_address = "44:55:66:77:88:99"
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None

        unresolved_calls = 0

        def _unresolved_teardown_for_late_barrier(
            _address: str,
        ) -> list[tuple[int, int]]:
            nonlocal unresolved_calls
            unresolved_calls += 1
            if unresolved_calls == 1:
                # Allow interface creation pre-check.
                return []
            # Block at the post-creation barrier before connect().
            return [(1, 1)]

        def _sync_submit(
            fn: Callable[..., object], *args: object, **kwargs: object
        ) -> Future[object]:
            future: Future[object] = Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:  # noqa: BLE001 - test harness helper
                future.set_exception(exc)
            return future

        mock_executor = MagicMock()
        mock_executor.submit.side_effect = _sync_submit

        with (
            patch.object(
                mu, "_get_ble_unresolved_teardown_generations"
            ) as mock_unresolved,
            patch.object(mu, "_disconnect_ble_by_address"),
            patch.object(mu, "_get_ble_executor", return_value=mock_executor),
            patch.object(mu, "_disconnect_ble_interface") as mock_disconnect_iface,
            patch.object(mu.time, "sleep", side_effect=_stop_retry_and_mark_shutdown),
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                BleInterfaceWithConnect,
            ),
        ):
            mock_unresolved.side_effect = _unresolved_teardown_for_late_barrier
            result = _connect_meshtastic_impl()

        assert result is None
        assert unresolved_calls >= 2
        assert mock_disconnect_iface.call_count == 1
        disconnected_iface = mock_disconnect_iface.call_args.args[0]
        assert disconnected_iface is not None
        assert disconnected_iface.address == ble_address
        assert (
            mock_disconnect_iface.call_args.kwargs["reason"] == "connect setup failed"
        )
        assert disconnected_iface.connect.call_count == 0
        assert mu.meshtastic_iface is None
        assert mu.meshtastic_client is None

    def test_shutdown_before_connect_submits_disposes_published_iface(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        class BleInterfaceWithConnect:
            def __init__(  # noqa: PLR0913
                self,
                *,
                address: str,
                noProto: bool,  # noqa: N803
                debugOut: object,  # noqa: N803
                noNodes: bool,  # noqa: N803
                timeout: int,
                auto_reconnect: bool = True,
            ) -> None:
                _ = (noProto, debugOut, noNodes, timeout)
                self.address = address
                self.client = object()
                self.auto_reconnect = auto_reconnect
                self.connect = MagicMock()

        ble_address = "44:55:66:77:88:99"
        mu.config = {
            "meshtastic": {
                "connection_type": "ble",
                "ble_address": ble_address,
                "retries": 1,
            }
        }
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None

        unresolved_calls = 0

        def _unresolved_teardown_then_shutdown(
            _address: str,
        ) -> list[tuple[int, int]]:
            nonlocal unresolved_calls
            unresolved_calls += 1
            if unresolved_calls == 1:
                # Allow interface creation pre-check.
                return []
            # Shutdown lands after interface construction but before the
            # connect() submission check.
            mu.shutting_down = True
            return []

        def _sync_submit(
            fn: Callable[..., object], *args: object, **kwargs: object
        ) -> Future[object]:
            future: Future[object] = Future()
            try:
                future.set_result(fn(*args, **kwargs))
            except Exception as exc:  # noqa: BLE001 - test harness helper
                future.set_exception(exc)
            return future

        mock_executor = MagicMock()
        mock_executor.submit.side_effect = _sync_submit

        with (
            patch.object(
                mu, "_get_ble_unresolved_teardown_generations"
            ) as mock_unresolved,
            patch.object(mu, "_disconnect_ble_by_address"),
            patch.object(mu, "_get_ble_executor", return_value=mock_executor),
            patch.object(mu, "_disconnect_ble_interface") as mock_disconnect_iface,
            patch.object(
                mu.meshtastic.ble_interface,
                "BLEInterface",
                BleInterfaceWithConnect,
            ),
        ):
            mock_unresolved.side_effect = _unresolved_teardown_then_shutdown
            result = _connect_meshtastic_impl()

        assert result is None
        assert unresolved_calls >= 2
        assert mock_disconnect_iface.call_count == 1
        disconnected_iface = mock_disconnect_iface.call_args.args[0]
        assert disconnected_iface.address == ble_address
        assert (
            mock_disconnect_iface.call_args.kwargs["reason"] == "connect setup failed"
        )
        assert disconnected_iface.connect.call_count == 0
        assert mu.meshtastic_iface is None
        assert mu.meshtastic_client is None


@pytest.mark.skipif(os.name != "posix", reason="POSIX character devices")
def test_serial_alias_to_character_device_does_not_require_enumeration(tmp_path):
    from mmrelay.meshtastic.connection import serial_port_exists

    master, slave = os.openpty()
    try:
        alias = tmp_path / "stable-radio"
        alias.symlink_to(os.ttyname(slave))
        with patch.object(
            mu.serial.tools.list_ports,
            "comports",
            side_effect=OSError("enumeration unavailable"),
        ) as enumerate_ports:
            assert serial_port_exists(str(alias))
            enumerate_ports.assert_not_called()
    finally:
        os.close(slave)
        os.close(master)


@pytest.mark.skipif(os.name != "posix", reason="POSIX serial paths")
def test_regular_file_and_dangling_serial_alias_are_not_devices(tmp_path):
    from mmrelay.meshtastic.connection import serial_port_exists

    regular = tmp_path / "not-a-radio"
    regular.write_text("ordinary file")
    dangling = tmp_path / "missing-radio"
    dangling.symlink_to(tmp_path / "absent")
    with patch.object(mu.serial.tools.list_ports, "comports", return_value=[]):
        assert not serial_port_exists(str(regular))
        assert not serial_port_exists(str(dangling))


def test_serial_port_exists_rejects_nul_without_probing_filesystem():
    from mmrelay.meshtastic.connection import serial_port_exists

    with patch("mmrelay.meshtastic.connection.Path.is_char_device") as probe:
        assert not serial_port_exists("/dev/ttyUSB0\x00bad")
        probe.assert_not_called()


def test_serial_port_exists_handles_invalid_path(tmp_path):
    from mmrelay.meshtastic.connection import serial_port_exists

    with (
        patch(
            "mmrelay.meshtastic.connection.Path.is_char_device", side_effect=ValueError
        ),
        patch.object(mu.serial.tools.list_ports, "comports", return_value=[]),
    ):
        assert not serial_port_exists("/dev/radio-custom")


def test_probe_timer_start_failure_releases_owner(reset_meshtastic_globals):
    from mmrelay.meshtastic.connection import _schedule_connect_time_calibration_probe

    client = MagicMock()

    class FailingTimer:
        def __init__(self, _delay, _callback):
            pass

        def start(self):
            raise RuntimeError("no threads available")

        def cancel(self):
            pass

    with (
        patch.object(mu, "_get_connect_time_probe_settings", return_value=(True, 3.0)),
        patch(
            "mmrelay.meshtastic.connection._get_connect_probe_stabilization_deadline",
            return_value=(1000000000.0, "startup drain"),
        ),
        patch("mmrelay.meshtastic.connection.threading.Timer", FailingTimer),
    ):
        _schedule_connect_time_calibration_probe(
            client, connection_type="serial", active_config={}
        )
    assert mu._pending_connect_time_probe_timer is None


def test_probe_timer_unexpected_error_releases_owner_and_propagates(
    reset_meshtastic_globals,
):
    from mmrelay.meshtastic.connection import _schedule_connect_time_calibration_probe

    class BrokenTimer:
        def __init__(self, _delay, _callback):
            pass

        def start(self):
            raise ValueError("bad timer")

        def cancel(self):
            pass

    with (
        patch.object(mu, "_get_connect_time_probe_settings", return_value=(True, 3.0)),
        patch(
            "mmrelay.meshtastic.connection._get_connect_probe_stabilization_deadline",
            return_value=(1000000000.0, "startup drain"),
        ),
        patch("mmrelay.meshtastic.connection.threading.Timer", BrokenTimer),
        pytest.raises(ValueError, match="bad timer"),
    ):
        _schedule_connect_time_calibration_probe(
            MagicMock(), connection_type="serial", active_config={}
        )
    assert mu._pending_connect_time_probe_timer is None


@pytest.mark.usefixtures("reset_meshtastic_globals")
class TestWebsocketConnection:
    """WebSocket transport dispatch, dependency gaps, and reconnect."""

    # The dependency hint names the transport module the library must provide.
    DEPENDENCY_HINT_FRAGMENT = "meshtastic.websocket_interface"

    @staticmethod
    def _websocket_config(**overrides: Any) -> dict[str, Any]:
        section: dict[str, Any] = {
            "connection_type": "websocket",
            "websocket_url": "ws://meshtastic.local",
            "retries": 1,
            "timeout": 42,
        }
        section.update(overrides)
        return {"meshtastic": section}

    @staticmethod
    def _successful_client() -> MagicMock:
        client = MagicMock()
        client.getMyNodeInfo.return_value = {
            "user": {"shortName": "test", "hwModel": "test"}
        }
        return client

    def _connect_with_module(
        self, stub_module: ModuleType | None, config: dict[str, Any]
    ) -> Any:
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        with (
            patch.dict(sys.modules, {"meshtastic.websocket_interface": stub_module}),
            patch(
                "mmrelay.meshtastic_utils._get_device_metadata",
                return_value={"firmware_version": "2.8.1", "success": True},
            ),
            patch("mmrelay.meshtastic_utils.pub.sendMessage"),
        ):
            mu.config = config
            mu.shutting_down = False
            mu.reconnecting = False
            mu.meshtastic_client = None
            mu.meshtastic_iface = None
            return _connect_meshtastic_impl()

    def test_constructs_interface_with_url_and_timeout(self):
        client = self._successful_client()
        stub_class = MagicMock(return_value=client)
        result = self._connect_with_module(
            _make_websocket_module(stub_class), self._websocket_config()
        )
        assert result is client
        kwargs = stub_class.call_args.kwargs
        assert kwargs["url"] == "ws://meshtastic.local"
        assert kwargs["timeout"] == 42
        assert kwargs["connectTimeout"] == 10.0
        assert kwargs["tlsContext"] is None

    def test_connect_timeout_is_capped_at_ten_seconds(self):
        client = self._successful_client()
        stub_class = MagicMock(return_value=client)
        result = self._connect_with_module(
            _make_websocket_module(stub_class),
            self._websocket_config(timeout=3600),
        )
        assert result is client
        assert stub_class.call_args.kwargs["connectTimeout"] == 10.0

    def test_connect_timeout_never_exceeds_operation_timeout(self):
        client = self._successful_client()
        stub_class = MagicMock(return_value=client)
        result = self._connect_with_module(
            _make_websocket_module(stub_class), self._websocket_config(timeout=2)
        )
        assert result is client
        assert stub_class.call_args.kwargs["connectTimeout"] == 2.0

    def test_wss_url_with_ca_builds_tls_context(self, tmp_path):
        ca_path = tmp_path / "meshtastic-ca.pem"
        ca_path.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        client = self._successful_client()
        stub_class = MagicMock(return_value=client)
        config = self._websocket_config(
            websocket_url="wss://meshtastic.local", websocket_ca=str(ca_path)
        )
        sentinel_context = object()
        with patch(
            "mmrelay.meshtastic.connection.ssl.create_default_context",
            return_value=sentinel_context,
        ) as mock_context:
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is client
        mock_context.assert_called_once_with(cafile=str(ca_path))
        assert stub_class.call_args.kwargs["tlsContext"] is sentinel_context

    def test_ca_with_ws_url_is_rejected_without_retry(self, tmp_path):
        # A CA paired with a plaintext ws:// URL is a configuration error:
        # `mmrelay check` rejects it, and the runtime must refuse the
        # connection instead of silently dropping the configured CA.
        ca_path = tmp_path / "meshtastic-ca.pem"
        ca_path.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        stub_class = MagicMock()
        config = self._websocket_config(
            websocket_ca=str(ca_path), retries=0  # 0 means infinite retries
        )
        with (
            patch(
                "mmrelay.meshtastic.connection.ssl.create_default_context"
            ) as mock_context,
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is None
        mock_context.assert_not_called()
        stub_class.assert_not_called()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert "'websocket_ca' is only used with 'wss://' websocket_url" in error_text
        mock_logger.warning.assert_not_called()

    def test_missing_websocket_url_returns_none(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = {"meshtastic": {"connection_type": "websocket", "retries": 1}}
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None
        result = _connect_meshtastic_impl()
        assert result is None

    def test_missing_ca_file_is_rejected_without_retry(self):
        # ssl.create_default_context(cafile=...) raises OSError for a missing
        # CA file, which would otherwise enter the generic retry path and
        # back off forever on a filesystem problem.
        stub_class = MagicMock()
        config = self._websocket_config(
            websocket_url="wss://meshtastic.local",
            websocket_ca="/nonexistent/meshtastic-ca.pem",
            retries=0,  # 0 means infinite retries
        )
        with (
            patch(
                "mmrelay.meshtastic.connection.ssl.create_default_context"
            ) as mock_context,
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is None
        mock_context.assert_not_called()
        stub_class.assert_not_called()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert "not a readable file" in error_text

    @pytest.mark.skipif(
        os.name != "posix" or getattr(os, "geteuid", lambda: -1)() == 0,
        reason="file readability cannot be revoked for root or on this platform",
    )
    def test_unreadable_ca_file_is_rejected_without_retry(self, tmp_path):
        ca_path = tmp_path / "meshtastic-ca.pem"
        ca_path.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
        ca_path.chmod(0o000)
        stub_class = MagicMock()
        config = self._websocket_config(
            websocket_url="wss://meshtastic.local",
            websocket_ca=str(ca_path),
            retries=0,  # 0 means infinite retries
        )
        with (
            patch(
                "mmrelay.meshtastic.connection.ssl.create_default_context"
            ) as mock_context,
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is None
        mock_context.assert_not_called()
        stub_class.assert_not_called()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert "not a readable file" in error_text

    def test_ca_load_failure_is_rejected_without_retry(self, tmp_path):
        # Covers state that changes between the readability check and the
        # certificate load, and PEM content the ssl module rejects: both
        # surface as OSError from ssl.create_default_context().
        ca_path = tmp_path / "meshtastic-ca.pem"
        ca_path.write_text("garbage that is not a certificate\n", encoding="utf-8")
        stub_class = MagicMock()
        config = self._websocket_config(
            websocket_url="wss://meshtastic.local",
            websocket_ca=str(ca_path),
            retries=0,  # 0 means infinite retries
        )
        with (
            patch(
                "mmrelay.meshtastic.connection.ssl.create_default_context",
                side_effect=OSError("PEM lib error"),
            ) as mock_context,
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is None
        mock_context.assert_called_once_with(cafile=str(ca_path))
        stub_class.assert_not_called()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert "Failed to load websocket_ca" in error_text

    def test_missing_module_is_fatal_without_retry(self):
        # The transport module is absent from the client library. sys.modules
        # pinned to None forces the import failure regardless of which
        # client-library version is installed.
        with (
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                None,
                self._websocket_config(retries=0),  # 0 means infinite retries
            )
        assert result is None
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert self.DEPENDENCY_HINT_FRAGMENT in error_text

    def test_plain_import_error_at_construction_is_fatal_without_retry(self):
        # A broken installation can surface after the module imports: the
        # constructor raises a plain ImportError for the absent dependency.
        stub_class = MagicMock(side_effect=ImportError("No module named 'websockets'"))
        with (
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class),
                self._websocket_config(retries=0),  # 0 means infinite retries
            )
        assert result is None
        stub_class.assert_called_once()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert self.DEPENDENCY_HINT_FRAGMENT in error_text

    def test_hybrid_import_error_at_construction_is_fatal_without_retry(self):
        # The library may raise a guard class that inherits from both
        # ImportError and its stream-interface error base; matched by type.
        class HybridTransportError(ImportError, StreamInterface.StreamInterfaceError):
            """Mirror of an upstream guard that subclasses both bases."""

        stub_class = MagicMock(
            side_effect=HybridTransportError("websocket transport unavailable")
        )
        with (
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class),
                self._websocket_config(retries=0),  # 0 means infinite retries
            )
        assert result is None
        stub_class.assert_called_once()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert self.DEPENDENCY_HINT_FRAGMENT in error_text

    def test_radio_side_construction_error_stays_retryable(self):
        # A stream-interface error that is not an ImportError is a radio-side
        # failure, not a broken installation, and keeps the retry path.
        stub_class = MagicMock(
            side_effect=StreamInterface.StreamInterfaceError(
                "connect() called without an active stream"
            )
        )
        with (
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), self._websocket_config()
            )
        assert result is None
        # The generic retry path consumed the retry budget: two attempts,
        # one backoff sleep, and no dependency remediation message.
        assert stub_class.call_count == 2
        mock_sleep.assert_called_once()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert self.DEPENDENCY_HINT_FRAGMENT not in error_text

    def test_reconnect_after_lost_rebuilds_websocket_interface(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl
        from mmrelay.meshtastic.events import on_lost_meshtastic_connection
        from mmrelay.meshtastic_utils import connect_meshtastic

        client_first = self._successful_client()
        client_second = self._successful_client()
        stub_class = MagicMock(side_effect=[client_first, client_second])
        stub_module = _make_websocket_module(stub_class)
        config = self._websocket_config()

        mu.config = config
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None
        mu._ble_future = None
        mu._ble_future_address = None
        mu._ble_executor_degraded_addresses = set()

        with (
            patch.dict(sys.modules, {"meshtastic.websocket_interface": stub_module}),
            patch(
                "mmrelay.meshtastic_utils._get_device_metadata",
                return_value={"firmware_version": "2.8.1", "success": True},
            ),
            patch("mmrelay.meshtastic_utils.pub.sendMessage"),
        ):
            first = _connect_meshtastic_impl()
            assert first is client_first

            # A lost connection tears down the client and schedules reconnect.
            mock_loop = MagicMock()
            mock_loop.is_closed.return_value = False
            mock_loop.is_running.return_value = True
            mu.event_loop = mock_loop
            scheduled_reconnect_task = MagicMock()

            def _schedule_coroutine(coro, _loop):
                coro.close()
                return scheduled_reconnect_task

            with (
                patch.object(mu, "_disconnect_ble_interface"),
                patch.object(mu, "reset_executor_degraded_state"),
                patch.object(
                    mu.asyncio,
                    "run_coroutine_threadsafe",
                    side_effect=_schedule_coroutine,
                ),
            ):
                on_lost_meshtastic_connection(interface=first)
            assert mu.reconnecting is True
            assert mu.meshtastic_client is None

            # The reconnect coroutine calls connect_meshtastic(config, True),
            # which must dispatch through the websocket branch again.
            reconnected = connect_meshtastic(passed_config=config, force_connect=True)
        assert reconnected is client_second
        assert reconnected is not first
        assert stub_class.call_count == 2
        assert stub_class.call_args.kwargs["url"] == "ws://meshtastic.local"
        mu.reconnecting = False
