"""Configuration and SDK adapter for the WebSocket PhoneAPI transport."""

import importlib
import ssl
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from mmrelay.constants.network import CONFIG_KEY_WEBSOCKET_CA, CONFIG_KEY_WEBSOCKET_URL

# The pinned SDK exposes the replacement verdict through its failure message.
_SESSION_REPLACED = "WebSocket PhoneAPI session was replaced by another client"


class WebSocketConfigurationError(ValueError):
    """The configured endpoint or installed SDK cannot provide WebSocket."""


def websocket_settings(
    config: Mapping[str, object],
) -> tuple[str, ssl.SSLContext | None]:
    """Validate the WebSocket endpoint and load an optional trusted CA."""
    url = config.get(CONFIG_KEY_WEBSOCKET_URL)
    if (
        not isinstance(url, str)
        or not url
        or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in url)
        or any(c in url for c in ("?", "#", "\\"))
    ):
        raise WebSocketConfigurationError(
            "meshtastic.websocket_url must be a ws:// or wss:// URL"
        )
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        raise WebSocketConfigurationError(
            "meshtastic.websocket_url contains an invalid host or port"
        ) from None
    if (
        parts.scheme not in ("ws", "wss")
        or not parts.hostname
        or parts.username is not None
        or parts.netloc.endswith(":")
        or port == 0
    ):
        raise WebSocketConfigurationError(
            "meshtastic.websocket_url requires ws:// or wss:// with a host "
            "and optional port and path"
        )

    ca = config.get(CONFIG_KEY_WEBSOCKET_CA)
    if ca is None:
        return url, None
    if not isinstance(ca, str) or not ca.strip() or parts.scheme != "wss":
        raise WebSocketConfigurationError(
            "meshtastic.websocket_ca requires a PEM file path and a wss:// URL"
        )
    try:
        return url, ssl.create_default_context(cafile=str(Path(ca).expanduser()))
    except (OSError, ValueError, RuntimeError):
        raise WebSocketConfigurationError(
            "Could not load the PEM file configured in meshtastic.websocket_ca"
        ) from None


def websocket_factory() -> Callable[..., Any]:
    """Load the optional SDK transport when this connection is selected."""
    try:
        module = importlib.import_module("meshtastic.websocket_interface")
        importlib.import_module("websockets.asyncio.client")
    except ImportError:
        raise WebSocketConfigurationError(
            "WebSocket transport requires a compatible mtjk SDK and the "
            "mmrelay websocket extra"
        ) from None
    factory: object = getattr(module, "WebSocketInterface", None)
    if not callable(factory):
        raise WebSocketConfigurationError(
            "The installed mtjk SDK does not provide WebSocketInterface"
        )
    return factory


def websocket_session_replaced(interface_or_error: object) -> bool:
    """Identify a deliberate handoff during setup or on an active session."""
    failure = (
        interface_or_error
        if isinstance(interface_or_error, Exception)
        else getattr(interface_or_error, "failure", None)
    )
    return isinstance(failure, Exception) and str(failure) == _SESSION_REPLACED


def yield_websocket_session() -> None:
    """Retire the configured WebSocket connection for this relay process."""
    import mmrelay.meshtastic_utils as facade

    with facade.meshtastic_lock:
        if facade._websocket_session_yielded:
            return
        facade._websocket_session_yielded = True
        facade.logger.warning(
            "Another client took the WebSocket PhoneAPI session. "
            "Restart MMRelay when the radio is available."
        )
