"""Tests for selecting and configuring the WebSocket PhoneAPI transport."""

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

import mmrelay.meshtastic_utils as relay
from mmrelay.config import apply_env_config_overrides
from mmrelay.meshtastic import connection, websocket
from mmrelay.meshtastic.websocket import WebSocketConfigurationError, websocket_settings


@pytest.mark.parametrize(
    "url",
    [
        "",
        None,
        "http://radio.example",
        "ws://",
        "wss://user:secret@radio.example",
        "ws://radio.example:65536",
        "ws://radio.example:0",
        "wss://radio.example/?token=secret",
        "ws://radio.example/#fragment",
    ],
)
def test_invalid_endpoint_is_rejected_without_echoing_it(url: object) -> None:
    with pytest.raises(
        WebSocketConfigurationError, match="meshtastic.websocket_url"
    ) as error:
        websocket_settings({"websocket_url": url})
    assert "secret" not in str(error.value)


def test_ca_requires_tls(tmp_path: Path) -> None:
    with pytest.raises(WebSocketConfigurationError, match="requires .*wss://"):
        websocket_settings(
            {
                "websocket_url": "ws://radio.example",
                "websocket_ca": str(tmp_path / "ca.pem"),
            }
        )


def test_unreadable_ca_fails_before_dial(tmp_path: Path) -> None:
    with pytest.raises(WebSocketConfigurationError, match="Could not load the PEM"):
        websocket_settings(
            {
                "websocket_url": "wss://radio.example",
                "websocket_ca": str(tmp_path / "ca.pem"),
            }
        )


def test_environment_selects_websocket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MMRELAY_MESHTASTIC_CONNECTION_TYPE", "websocket")
    monkeypatch.setenv("MMRELAY_MESHTASTIC_WEBSOCKET_URL", "wss://radio.example")
    monkeypatch.setenv("MMRELAY_MESHTASTIC_WEBSOCKET_CA", "/etc/mmrelay/ca.pem")
    config = apply_env_config_overrides({})
    assert config["meshtastic"] == {
        "connection_type": "websocket",
        "websocket_url": "wss://radio.example",
        "websocket_ca": "/etc/mmrelay/ca.pem",
    }


@pytest.fixture
def websocket_config() -> dict[str, Any]:
    return {
        "meshtastic": {
            "connection_type": "websocket",
            "websocket_url": "wss://radio.example:9443/api/v1/ws",
            "timeout": 12,
        }
    }


@pytest.mark.usefixtures("reset_meshtastic_globals")
def test_connect_uses_configured_websocket_instead_of_tcp(
    monkeypatch: pytest.MonkeyPatch, websocket_config: dict[str, Any]
) -> None:
    client = Mock()
    client.getMyNodeInfo.return_value = {}
    client.failure = None
    client.isConnected.is_set.return_value = True
    factory = Mock(return_value=client)
    tcp = Mock(side_effect=AssertionError("TCP must stay closed"))
    monkeypatch.setattr(connection, "websocket_factory", lambda: factory)
    monkeypatch.setattr(relay.meshtastic.tcp_interface, "TCPInterface", tcp)
    monkeypatch.setattr(
        relay, "_get_device_metadata", lambda _client: {"firmware_version": "2.8.3"}
    )
    monkeypatch.setattr(relay, "ensure_meshtastic_callbacks_subscribed", Mock())
    monkeypatch.setattr(relay, "_schedule_startup_drain_deadline_cleanup", Mock())

    assert relay.connect_meshtastic(websocket_config) is client
    factory.assert_called_once_with(
        "wss://radio.example:9443/api/v1/ws", tlsContext=None, timeout=12
    )
    assert relay.meshtastic_client is client
    tcp.assert_not_called()


@pytest.mark.usefixtures("reset_meshtastic_globals")
def test_missing_websocket_sdk_fails_before_attempting_any_transport(
    monkeypatch: pytest.MonkeyPatch, websocket_config: dict[str, Any]
) -> None:
    unavailable = Mock(side_effect=ModuleNotFoundError("SDK module missing"))
    logger = Mock()
    monkeypatch.setattr(
        websocket, "importlib", SimpleNamespace(import_module=unavailable)
    )
    monkeypatch.setattr(relay, "logger", logger)

    assert relay.connect_meshtastic(websocket_config) is None
    logger.error.assert_called_once()
    assert "mmrelay websocket extra" in str(logger.error.call_args.args[1])


@pytest.mark.usefixtures("reset_meshtastic_globals")
@pytest.mark.parametrize("reconnecting", [False, True])
def test_replaced_session_yields_the_slot_even_during_reconnect(
    monkeypatch: pytest.MonkeyPatch,
    websocket_config: dict[str, Any],
    reconnecting: bool,
) -> None:
    from mmrelay.meshtastic import events

    client = Mock(
        failure=ConnectionError(
            "WebSocket PhoneAPI session was replaced by another client"
        )
    )
    monkeypatch.setattr(relay, "config", websocket_config)
    monkeypatch.setattr(relay, "meshtastic_client", client)
    monkeypatch.setattr(relay, "reconnecting", reconnecting)
    schedule = Mock()
    factory = Mock()
    monkeypatch.setattr(events, "_schedule_reconnect_after_disconnect", schedule)
    monkeypatch.setattr(connection, "websocket_factory", factory)

    events.on_lost_meshtastic_connection(client)

    assert relay.meshtastic_client is None
    assert relay.connect_meshtastic(websocket_config, force_connect=True) is None
    assert relay.connect_meshtastic(websocket_config) is None
    schedule.assert_not_called()
    factory.assert_not_called()


@pytest.mark.usefixtures("reset_meshtastic_globals")
def test_startup_replacement_ends_websocket_retry(
    monkeypatch: pytest.MonkeyPatch, websocket_config: dict[str, Any]
) -> None:
    factory = Mock(
        side_effect=ConnectionError(
            "WebSocket PhoneAPI session was replaced by another client"
        )
    )
    monkeypatch.setattr(connection, "websocket_factory", lambda: factory)

    assert relay.connect_meshtastic(websocket_config) is None
    assert relay.connect_meshtastic(websocket_config, force_connect=True) is None
    assert relay.meshtastic_client is None
    factory.assert_called_once()


@pytest.mark.usefixtures("reset_meshtastic_globals")
def test_ordinary_websocket_loss_schedules_reconnect(
    monkeypatch: pytest.MonkeyPatch, websocket_config: dict[str, Any]
) -> None:
    from mmrelay.meshtastic import events

    client = Mock(failure=ConnectionError("WebSocket PhoneAPI session closed"))
    schedule = Mock()
    monkeypatch.setattr(relay, "config", websocket_config)
    monkeypatch.setattr(relay, "meshtastic_client", client)
    monkeypatch.setattr(events, "_schedule_reconnect_after_disconnect", schedule)

    events.on_lost_meshtastic_connection(client)

    assert relay.meshtastic_client is None
    schedule.assert_called_once_with()
