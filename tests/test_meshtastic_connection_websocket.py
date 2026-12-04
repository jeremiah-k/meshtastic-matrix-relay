"""WebSocket transport connection tests.

Covers the websocket branch of the connect path: construction arguments,
configuration-error refusal without retry, missing-dependency handling,
and reconnect dispatch through the websocket branch.
"""

from __future__ import annotations

import os
import sys
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from meshtastic.stream_interface import StreamInterface

import mmrelay.meshtastic_utils as mu


def _make_websocket_module(interface_class: Any) -> ModuleType:
    """Build a stand-in for the client library's websocket_interface module."""
    module = ModuleType("meshtastic.websocket_interface")
    module.WebSocketInterface = interface_class  # type: ignore[attr-defined]
    return module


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

    @pytest.mark.parametrize(
        ("label", "websocket_url"),
        [
            ("scheme", "http://meshtastic.local"),
            ("credentials", "wss://user:pass@meshtastic.local"),
            ("query", "ws://meshtastic.local/api/v1/ws?token=secret"),
            ("fragment", "wss://meshtastic.local#insecure"),
            ("whitespace", "ws://meshtastic.local\t"),
        ],
    )
    def test_invalid_url_shape_is_rejected_without_retry(
        self, label: str, websocket_url: str
    ):
        # The client library raises ValueError for these during construction,
        # and the generic retry path would back off forever because the
        # default retry budget is infinite. The runtime must refuse them as
        # configuration errors before any construction work, without
        # echoing secret-bearing URL parts into the logs.
        stub_class = MagicMock()
        config = self._websocket_config(websocket_url=websocket_url, retries=0)
        with (
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is None
        stub_class.assert_not_called()
        mock_sleep.assert_not_called()
        error_text = " ".join(str(call) for call in mock_logger.error.call_args_list)
        assert "Invalid websocket_url" in error_text
        assert "user:pass" not in error_text
        assert "token=secret" not in error_text

    def test_malformed_url_with_ca_is_rejected_without_retry(self, tmp_path):
        # urlsplit raises ValueError for unmatched brackets before the
        # websocket_ca pairing guard can run; a ValueError reaching the
        # generic retry path would retry forever under the default budget.
        stub_class = MagicMock()
        config = self._websocket_config(
            websocket_url="wss://[",
            websocket_ca=str(tmp_path / "meshtastic-ca.pem"),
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
        stub_class.assert_not_called()
        mock_context.assert_not_called()
        mock_sleep.assert_not_called()
        error_calls = [str(call) for call in mock_logger.error.call_args_list]
        assert any(
            "Invalid websocket_url" in call and "<invalid websocket_url>" in call
            for call in error_calls
        )

    def test_missing_websocket_url_returns_none_without_retry(self):
        from mmrelay.meshtastic.connection import _connect_meshtastic_impl

        mu.config = {"meshtastic": {"connection_type": "websocket", "retries": 1}}
        mu.shutting_down = False
        mu.reconnecting = False
        mu.meshtastic_client = None
        mu.meshtastic_iface = None
        with patch.object(mu.time, "sleep") as mock_sleep:
            result = _connect_meshtastic_impl()
        assert result is None
        mock_sleep.assert_not_called()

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
        # Drives the real ssl module: PEM content the ssl module rejects
        # surfaces as ssl.SSLError, an OSError subclass, from
        # ssl.create_default_context(). The guard must refuse the connection
        # instead of letting the load failure enter the retry loop.
        ca_path = tmp_path / "meshtastic-ca.pem"
        ca_path.write_text("garbage that is not a certificate\n", encoding="utf-8")
        stub_class = MagicMock()
        config = self._websocket_config(
            websocket_url="wss://meshtastic.local",
            websocket_ca=str(ca_path),
            retries=0,  # 0 means infinite retries
        )
        with (
            patch.object(mu.time, "sleep") as mock_sleep,
            patch.object(mu, "logger") as mock_logger,
        ):
            result = self._connect_with_module(
                _make_websocket_module(stub_class), config
            )
        assert result is None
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
