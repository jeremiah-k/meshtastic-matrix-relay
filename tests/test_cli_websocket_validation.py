"""WebSocket endpoint validation keeps relay configuration honest.

Covers the websocket_url/websocket_ca validators and the check_config
rules for the 'websocket' connection type, plus the redaction applied to
rejected endpoint diagnostics.
"""

import os
import tempfile
import unittest
from unittest.mock import MagicMock, mock_open, patch

import pytest

from mmrelay.cli import _is_valid_websocket_ca, check_config
from mmrelay.meshtastic.websocket_url import (
    is_valid_websocket_url,
    redact_websocket_url,
)

CONFIG_PATH = "/test/config.yaml"
WEBSOCKET_CA_HINT = "   websocket_ca must be a readable PEM certificate file path:"


@pytest.mark.parametrize(
    "url",
    [
        "ws://meshtastic.local",
        "wss://meshtastic.local",
        "ws://192.168.1.100",
        "wss://192.168.1.100:4403",
        "ws://[::1]:4403",
        "wss://meshtastic.local/api/v1/ws",
    ],
)
def test_websocket_url_accepts_valid_endpoints(url):
    assert is_valid_websocket_url(url)


@pytest.mark.parametrize(
    "url",
    [
        "http://meshtastic.local",
        "https://meshtastic.local",
        "meshtastic.local",
        "ws://",
        "ws:///api/v1/ws",
        "ws://user:pass@meshtastic.local",
        "ws://user@meshtastic.local",
        "wss://user:pass@meshtastic.local",
        "ws://meshtastic.local/path with space",
        "ws://meshtastic.local\t",
        "ws://meshtastic.local/api/v1/ws?token=secret",
        "wss://meshtastic.local/api/v1/ws?token=secret",
        "ws://meshtastic.local#insecure",
        "wss://meshtastic.local/api/v1/ws#insecure",
        "",
        None,
        4403,
    ],
)
def test_websocket_url_rejects_invalid_endpoints(url):
    assert not is_valid_websocket_url(url)


def test_websocket_url_rejects_malformed_port():
    assert not is_valid_websocket_url("ws://meshtastic.local:notaport")
    assert not is_valid_websocket_url("ws://meshtastic.local:0")


def test_websocket_ca_accepts_readable_file():
    with tempfile.TemporaryDirectory() as tmp_dir:
        ca_path = os.path.join(tmp_dir, "meshtastic-ca.pem")
        with open(ca_path, "w", encoding="utf-8") as ca_file:
            ca_file.write("-----BEGIN CERTIFICATE-----\n")
        assert _is_valid_websocket_ca(ca_path)


def test_websocket_ca_rejects_missing_or_unreadable_paths():
    with tempfile.TemporaryDirectory() as tmp_dir:
        assert not _is_valid_websocket_ca(os.path.join(tmp_dir, "missing.pem"))
        assert not _is_valid_websocket_ca(tmp_dir)  # A directory is not a CA file
    assert not _is_valid_websocket_ca("")
    assert not _is_valid_websocket_ca(None)
    assert not _is_valid_websocket_ca(4403)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("ws://meshtastic.local", "ws://meshtastic.local"),
        (
            "wss://meshtastic.local:4403/api/v1/ws",
            "wss://meshtastic.local:4403/api/v1/ws",
        ),
        ("wss://user:pass@meshtastic.local", "wss://***:***@meshtastic.local"),
        ("ws://user@meshtastic.local", "ws://***:***@meshtastic.local"),
        (
            "ws://meshtastic.local/api/v1/ws?token=secret",
            "ws://meshtastic.local/api/v1/ws?<redacted>",
        ),
        ("wss://meshtastic.local#insecure", "wss://meshtastic.local#<redacted>"),
        (
            "wss://user:pass@meshtastic.local?token=secret",
            "wss://***:***@meshtastic.local?<redacted>",
        ),
        ("wss://[", "<invalid websocket_url>"),
        ("wss://meshtastic.local/\x1b[31m", "<invalid websocket_url>"),
        ("wss://meshtastic.local/private path", "<invalid websocket_url>"),
        ("", "<invalid websocket_url>"),
        (4403, "<invalid websocket_url>"),
        (None, "<invalid websocket_url>"),
    ],
)
def test_redact_websocket_url_masks_secret_parts(raw, expected):
    assert redact_websocket_url(raw) == expected


class TestCheckConfigWebsocketConnection(unittest.TestCase):
    """check_config rules for the 'websocket' connection type."""

    def setUp(self):
        self.valid_config = {
            "matrix": {
                "homeserver": "https://matrix.org",
                "access_token": "test_token",
                "bot_user_id": "@bot:matrix.org",
            },
            "matrix_rooms": [{"id": "!room1:matrix.org", "meshtastic_channel": 0}],
            "meshtastic": {
                "connection_type": "websocket",
                "websocket_url": "wss://meshtastic.local",
                "broadcast_enabled": True,
            },
        }
        self.mock_args = MagicMock()
        self.mock_args.config = CONFIG_PATH

    def _run_check_config(self, config, existing_files=(CONFIG_PATH,)):
        """Run check_config with a stubbed config file.

        ``existing_files`` are the paths for which ``os.path.isfile`` reports
        True, so tests can present a real CA file without touching the
        filesystem for the config lookup.
        """
        with (
            patch("mmrelay.cli._validate_credentials_json", return_value=False),
            patch("mmrelay.cli._validate_e2ee_config", return_value=True),
            patch("mmrelay.config.os.makedirs"),
            patch(
                "mmrelay.cli.os.path.isfile",
                side_effect=lambda path: path in existing_files,
            ),
            patch("builtins.open", mock_open(read_data="")),
            patch(
                "mmrelay.cli.validate_yaml_syntax", return_value=(True, None, config)
            ),
            patch("builtins.print") as mock_print,
            patch("sys.argv", ["mmrelay", "--config", CONFIG_PATH]),
        ):
            result = check_config(self.mock_args)
        return result, mock_print

    def test_accepts_wss_url_without_ca(self):
        result, _ = self._run_check_config(self.valid_config)
        self.assertTrue(result)

    def test_accepts_wss_url_with_ca_file(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            ca_path = os.path.join(tmp_dir, "meshtastic-ca.pem")
            with open(ca_path, "w", encoding="utf-8") as ca_file:
                ca_file.write("-----BEGIN CERTIFICATE-----\n")
            config = {
                **self.valid_config,
                "meshtastic": {
                    **self.valid_config["meshtastic"],
                    "websocket_ca": ca_path,
                },
            }
            result, _ = self._run_check_config(
                config, existing_files=(CONFIG_PATH, ca_path)
            )
        self.assertTrue(result)

    def test_accepts_ws_url_without_ca(self):
        config = {
            **self.valid_config,
            "meshtastic": {
                **self.valid_config["meshtastic"],
                "websocket_url": "ws://192.168.1.100",
            },
        }
        result, _ = self._run_check_config(config)
        self.assertTrue(result)

    def test_rejects_missing_websocket_url(self):
        config = {
            **self.valid_config,
            "meshtastic": {"connection_type": "websocket"},
        }
        result, mock_print = self._run_check_config(config)
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: Missing 'websocket_url' for 'websocket' connection type"
        )

    def test_rejects_non_websocket_scheme(self):
        config = {
            **self.valid_config,
            "meshtastic": {
                **self.valid_config["meshtastic"],
                "websocket_url": "http://meshtastic.local",
            },
        }
        result, mock_print = self._run_check_config(config)
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: Invalid 'websocket_url' value: http://meshtastic.local"
        )

    def test_rejects_embedded_credentials(self):
        config = {
            **self.valid_config,
            "meshtastic": {
                **self.valid_config["meshtastic"],
                "websocket_url": "wss://user:pass@meshtastic.local",
            },
        }
        result, mock_print = self._run_check_config(config)
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: Invalid 'websocket_url' value: wss://***:***@meshtastic.local"
        )
        printed = " ".join(str(call) for call in mock_print.call_args_list)
        self.assertNotIn("wss://user:pass@meshtastic.local", printed)

    def test_rejects_query_string(self):
        config = {
            **self.valid_config,
            "meshtastic": {
                **self.valid_config["meshtastic"],
                "websocket_url": "ws://meshtastic.local/api/v1/ws?token=secret",
            },
        }
        result, mock_print = self._run_check_config(config)
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: Invalid 'websocket_url' value: "
            "ws://meshtastic.local/api/v1/ws?<redacted>"
        )
        printed = " ".join(str(call) for call in mock_print.call_args_list)
        self.assertNotIn("token=secret", printed)

    def test_rejects_fragment(self):
        config = {
            **self.valid_config,
            "meshtastic": {
                **self.valid_config["meshtastic"],
                "websocket_url": "wss://meshtastic.local#insecure",
            },
        }
        result, mock_print = self._run_check_config(config)
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: Invalid 'websocket_url' value: wss://meshtastic.local#<redacted>"
        )

    def test_rejects_missing_ca_file(self):
        config = {
            **self.valid_config,
            "meshtastic": {
                **self.valid_config["meshtastic"],
                "websocket_ca": "/nonexistent/meshtastic-ca.pem",
            },
        }
        result, mock_print = self._run_check_config(config)
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: Invalid 'websocket_ca' value: /nonexistent/meshtastic-ca.pem"
        )
        mock_print.assert_any_call(WEBSOCKET_CA_HINT)

    def test_rejects_ca_with_ws_url(self):
        with tempfile.TemporaryDirectory() as tmp_dir:
            ca_path = os.path.join(tmp_dir, "meshtastic-ca.pem")
            with open(ca_path, "w", encoding="utf-8") as ca_file:
                ca_file.write("-----BEGIN CERTIFICATE-----\n")
            config = {
                **self.valid_config,
                "meshtastic": {
                    **self.valid_config["meshtastic"],
                    "websocket_url": "ws://meshtastic.local",
                    "websocket_ca": ca_path,
                },
            }
            result, mock_print = self._run_check_config(
                config, existing_files=(CONFIG_PATH, ca_path)
            )
        self.assertFalse(result)
        mock_print.assert_any_call(
            "Error: 'websocket_ca' is only used with 'wss://' websocket_url values"
        )


if __name__ == "__main__":
    unittest.main()
