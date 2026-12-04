"""Shared WebSocket endpoint validation for configuration surfaces.

``mmrelay check`` and the connect path must agree on what a usable
``websocket_url`` looks like. Startup does not run the configuration
check, so the connect path is the only enforcement point most operators
reach: an endpoint the CLI rejects must also be refused at connection
time instead of surfacing inside the retry loop.
"""

from __future__ import annotations

import urllib.parse

__all__ = ["is_valid_websocket_url", "redact_websocket_url"]

_WEBSOCKET_SCHEMES = ("ws", "wss")
_REDACTED_MARKER = "<redacted>"
_REDACTED_URL = "<invalid websocket_url>"


def _has_unsafe_url_characters(url: str) -> bool:
    return any(ord(char) < 32 or ord(char) == 127 or char.isspace() for char in url)


def is_valid_websocket_url(url: str) -> bool:
    """
    Validate that the URL is a ws:// or wss:// WebSocket endpoint with a host.

    Args:
        url (str): WebSocket URL to validate

    Returns:
        bool: True if the URL format is valid, False otherwise
    """
    if not isinstance(url, str) or not url:
        return False

    # Control characters and whitespace make the URL unusable as a transport
    # endpoint and can hide the real host from the reader
    if _has_unsafe_url_characters(url):
        return False

    try:
        parts = urllib.parse.urlsplit(url)
        port = parts.port  # Accessing .port raises ValueError on invalid syntax
    except ValueError:
        return False

    if parts.scheme not in _WEBSOCKET_SCHEMES:
        return False

    if not parts.hostname:
        return False

    # Embedded credentials would leak secrets into configuration files and logs
    if parts.username is not None or parts.password is not None:
        return False

    # Query strings and fragments are not part of a WebSocket endpoint; the
    # client library's PhoneAPI URL handling rejects them at connect time,
    # where a rejection would surface as an endless connect retry loop
    if parts.query or parts.fragment:
        return False

    if port == 0:
        return False

    return True


def redact_websocket_url(url: str) -> str:
    """
    Return a diagnostic-safe form of the URL.

    Credentials, query values, and fragment values never appear in the
    result, so a rejected endpoint can be logged without disclosing
    secrets carried in those parts.

    Args:
        url (str): WebSocket URL as it appeared in the configuration

    Returns:
        str: Redacted URL for display and logging
    """
    if not isinstance(url, str) or not url or _has_unsafe_url_characters(url):
        return _REDACTED_URL

    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        # Malformed URLs (unmatched brackets, bad port syntax) cannot be
        # split safely, and echoing the raw value could disclose secrets.
        return _REDACTED_URL

    netloc = parts.netloc
    if (parts.username is not None or parts.password is not None) and "@" in netloc:
        netloc = f"***:***@{netloc.rsplit('@', 1)[1]}"

    return urllib.parse.urlunsplit(
        (
            parts.scheme,
            netloc,
            parts.path,
            _REDACTED_MARKER if parts.query else "",
            _REDACTED_MARKER if parts.fragment else "",
        )
    )
