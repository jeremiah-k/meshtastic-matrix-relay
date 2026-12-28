"""
Tests for CLI utilities and command registry.

This module tests the centralized CLI command registry and utility functions
that provide consistent command references across the application.
"""

import asyncio
import ssl
import sys
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mmrelay.cli_utils import (
    CLI_COMMANDS,
    DEPRECATED_COMMANDS,
    get_command,
    get_deprecation_warning,
    msg_for_e2ee_support,
    msg_or_run_auth_login,
    msg_regenerate_credentials,
    msg_require_auth_login,
    msg_retry_auth_login,
    msg_run_auth_login,
    msg_setup_auth,
    msg_setup_authentication,
    msg_suggest_check_config,
    msg_suggest_generate_config,
    require_command,
    retry_command,
    suggest_command,
    validate_command,
)
from mmrelay.constants.app import CREDENTIALS_FILENAME
from mmrelay.constants.config import (
    CONFIG_KEY_ACCESS_TOKEN,
    CONFIG_KEY_DEVICE_ID,
    CONFIG_KEY_HOMESERVER,
    CONFIG_KEY_USER_ID,
)


@pytest.fixture
def base_credentials():
    """Return base mock credentials dict for logout tests."""
    return {
        "homeserver": "https://matrix.org",
        "access_token": "test_token",
        CONFIG_KEY_DEVICE_ID: "test_device",
    }


@pytest.fixture
def mock_credentials(base_credentials):
    """Return mock credentials dict with optional per-test overrides."""

    def _mock_credentials(**overrides):
        return {**base_credentials, **overrides}

    return _mock_credentials


_REAL_NIO_LOGOUT_SHAPES: dict[str, type] | None = None


def _real_nio_logout_shapes() -> dict[str, type]:
    """Load the real mindroom-nio logout response classes for typed fixtures.

    The suite replaces ``sys.modules["nio"]`` with a mock before application
    imports, so ``mmrelay.cli_utils`` binds fallback classes in-process. The
    logout evidence tests need the real typed objects; real wire parsing is
    proven separately in ``tests/test_mindroom_nio_runtime_contract.py``.
    """
    global _REAL_NIO_LOGOUT_SHAPES
    if _REAL_NIO_LOGOUT_SHAPES is None:
        saved = {
            name: module
            for name, module in sys.modules.items()
            if name == "nio" or name.startswith("nio.")
        }
        for name in saved:
            del sys.modules[name]
        try:
            import nio.responses as real_responses
        finally:
            for name in [
                name for name in sys.modules if name == "nio" or name.startswith("nio.")
            ]:
                del sys.modules[name]
            sys.modules.update(saved)
        _REAL_NIO_LOGOUT_SHAPES = {
            "LogoutResponse": real_responses.LogoutResponse,
            "LogoutError": real_responses.LogoutError,
        }
    return _REAL_NIO_LOGOUT_SHAPES


def _typed_logout_response(transport_status: int) -> Any:
    """Build a real ``nio.LogoutResponse`` carrying a transport status."""
    response = _real_nio_logout_shapes()["LogoutResponse"]()
    response.transport_response = SimpleNamespace(status=transport_status)
    return response


def _typed_logout_error(
    *,
    errcode: str | None = "M_UNKNOWN_TOKEN",
    http_status: int | None = 401,
    transport_status: int | None = None,
    soft_logout: bool = False,
) -> Any:
    """Build a real ``nio.LogoutError`` with the SDK's parsed field layout.

    The transport status mirrors the explicit HTTP status unless a
    contradictory value is supplied.
    """
    error = _real_nio_logout_shapes()["LogoutError"](
        "unknown error",
        status_code=errcode,
        http_status=http_status,
        soft_logout=soft_logout,
    )
    error.transport_response = SimpleNamespace(
        status=http_status if transport_status is None else transport_status
    )
    return error


def _patch_real_logout_types() -> ExitStack:
    """Point ``mmrelay.cli_utils``' logout response types at the real classes.

    ``create=True`` lets the patch install ``LogoutResponse`` in test runs that
    predate the typed binding in ``mmrelay.cli_utils``.
    """
    shapes = _real_nio_logout_shapes()
    stack = ExitStack()
    stack.enter_context(
        patch("mmrelay.cli_utils.LogoutError", shapes["LogoutError"], create=True)
    )
    stack.enter_context(
        patch("mmrelay.cli_utils.LogoutResponse", shapes["LogoutResponse"], create=True)
    )
    return stack


async def _run_server_logout_against_typed_response(
    logout_response: Any, home: Path
) -> tuple[bool, int, Path, Path]:
    """Run ``logout_matrix_bot`` against a typed server response in ``home``.

    Builds a temporary credentials file plus a cross-signing sidecar, executes
    the real local cleanup against them, and returns the result, the number of
    cleanup calls, and both paths for file assertions.
    """
    from mmrelay.cli_utils import _cleanup_local_session_data, logout_matrix_bot

    credentials_path = home / "credentials.json"
    credentials_path.write_text("test-session", encoding="utf-8")
    store_dir = home / "store"
    store_dir.mkdir()
    cross_signing_path = store_dir / "cross_signing.json"
    cross_signing_path.write_text("test-signing-keys", encoding="utf-8")

    removals: list[int] = []

    def counting_cleanup() -> bool:
        removals.append(1)
        return _cleanup_local_session_data()

    mock_main_client = AsyncMock()
    mock_main_client.restore_login = MagicMock()
    mock_main_client.logout.return_value = logout_response
    mock_main_client.close = AsyncMock()

    credentials = {
        CONFIG_KEY_HOMESERVER: "https://matrix.example.org",
        CONFIG_KEY_USER_ID: "@bot:example.org",
        CONFIG_KEY_ACCESS_TOKEN: "test-access-token",
        CONFIG_KEY_DEVICE_ID: "test-device",
    }

    with (
        _patch_real_logout_types(),
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=credentials),
        ),
        patch("mmrelay.cli_utils.AsyncClient", return_value=mock_main_client),
        patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
        patch(
            "mmrelay.paths.resolve_all_paths",
            return_value={
                "credentials_path": str(credentials_path),
                "store_dir": str(store_dir),
            },
        ),
        patch("mmrelay.cli_utils._cleanup_local_session_data", counting_cleanup),
    ):
        result = await logout_matrix_bot(password=None)
    return result, len(removals), credentials_path, cross_signing_path


class TestCommandRegistry:
    """Test the CLI command registry constants."""

    def test_cli_commands_structure(self):
        """Test that CLI_COMMANDS has expected structure and commands."""
        from collections.abc import Mapping

        assert isinstance(CLI_COMMANDS, Mapping)
        assert len(CLI_COMMANDS) > 0

        # Test key commands exist
        expected_commands = [
            "generate_config",
            "check_config",
            "auth_login",
            "auth_status",
            "service_install",
            "start_relay",
            "show_version",
            "show_help",
        ]

        for cmd in expected_commands:
            assert cmd in CLI_COMMANDS
            assert isinstance(CLI_COMMANDS[cmd], str)
            assert len(CLI_COMMANDS[cmd]) > 0

    def test_deprecated_commands_structure(self):
        """Test that DEPRECATED_COMMANDS maps old flags to new command keys."""
        from collections.abc import Mapping

        assert isinstance(DEPRECATED_COMMANDS, Mapping)

        # Test expected deprecated mappings
        expected_mappings = {
            "--generate-config": "generate_config",
            "--check-config": "check_config",
            "--install-service": "service_install",
            "--auth": "auth_login",
        }

        for old_flag, new_key in expected_mappings.items():
            assert old_flag in DEPRECATED_COMMANDS
            assert DEPRECATED_COMMANDS[old_flag] == new_key
            # Ensure the new key exists in CLI_COMMANDS
            assert new_key in CLI_COMMANDS


class TestGetCommand:
    """Test the get_command function."""

    def test_get_command_valid_keys(self):
        """Test get_command returns correct commands for valid keys."""
        assert get_command("generate_config") == "mmrelay config generate"
        assert get_command("check_config") == "mmrelay config check"
        assert get_command("auth_login") == "mmrelay auth login"
        assert get_command("start_relay") == "mmrelay"

    def test_get_command_invalid_key(self):
        """Test get_command raises KeyError for invalid keys."""
        with pytest.raises(KeyError, match="Unknown CLI command key: invalid_key"):
            get_command("invalid_key")

    def test_get_command_empty_key(self):
        """Test get_command raises KeyError for empty key."""
        with pytest.raises(KeyError):
            get_command("")


class TestGetDeprecationWarning:
    """Test the get_deprecation_warning function."""

    def test_deprecation_warning_with_replacement(self):
        """Test deprecation warning for flags with known replacements."""
        warning = get_deprecation_warning("--generate-config")
        assert "Warning: --generate-config is deprecated" in warning
        assert "mmrelay config generate" in warning

    def test_deprecation_warning_without_replacement(self):
        """Test deprecation warning for unknown deprecated flags."""
        warning = get_deprecation_warning("--unknown-flag")
        assert "Warning: --unknown-flag is deprecated" in warning
        assert "mmrelay --help" in warning

    def test_deprecation_warning_empty_flag(self):
        """Test deprecation warning for empty flag."""
        warning = get_deprecation_warning("")
        assert "Warning:  is deprecated" in warning
        assert "mmrelay --help" in warning


class TestSuggestCommand:
    """Test the suggest_command function."""

    def test_suggest_command_basic(self):
        """Test suggest_command formats messages correctly."""
        result = suggest_command("generate_config", "to create a sample configuration")
        assert (
            result == "Run 'mmrelay config generate' to create a sample configuration."
        )

    def test_suggest_command_different_purposes(self):
        """Test suggest_command with different purposes."""
        result = suggest_command("check_config", "to validate settings")
        assert result == "Run 'mmrelay config check' to validate settings."

    def test_suggest_command_invalid_key(self):
        """Test suggest_command raises KeyError for invalid command key."""
        with pytest.raises(KeyError):
            suggest_command("invalid_key", "to do something")


class TestRequireCommand:
    """Test the require_command function."""

    def test_require_command_basic(self):
        """Test require_command formats messages correctly."""
        result = require_command("auth_login", "to set up authentication")
        assert result == "Please run 'mmrelay auth login' to set up authentication."

    def test_require_command_invalid_key(self):
        """Test require_command raises KeyError for invalid command key."""
        with pytest.raises(KeyError):
            require_command("invalid_key", "to do something")


class TestRetryCommand:
    """Test the retry_command function."""

    def test_retry_command_without_context(self):
        """Test retry_command without additional context."""
        result = retry_command("auth_login")
        assert result == "Try running 'mmrelay auth login' again."

    def test_retry_command_with_context(self):
        """Test retry_command with additional context."""
        result = retry_command("auth_login", "after fixing the configuration")
        assert (
            result
            == "Try running 'mmrelay auth login' again after fixing the configuration."
        )

    def test_retry_command_empty_context(self):
        """Test retry_command with empty context string."""
        result = retry_command("auth_login", "")
        assert result == "Try running 'mmrelay auth login' again."


class TestValidateCommand:
    """Test the validate_command function."""

    def test_validate_command_basic(self):
        """Test validate_command formats messages correctly."""
        result = validate_command("check_config", "to validate your configuration")
        assert result == "Use 'mmrelay config check' to validate your configuration."


class TestMessageTemplates:
    """Test the predefined message template functions."""

    def test_msg_suggest_generate_config(self):
        """Test msg_suggest_generate_config returns expected message."""
        result = msg_suggest_generate_config()
        assert "mmrelay config generate" in result
        assert "sample configuration file" in result

    def test_msg_suggest_check_config(self):
        """Test msg_suggest_check_config returns expected message."""
        result = msg_suggest_check_config()
        assert "mmrelay config check" in result
        assert "validate your configuration" in result

    def test_msg_require_auth_login(self):
        """Test msg_require_auth_login returns expected message."""
        result = msg_require_auth_login()
        assert "mmrelay auth login" in result
        assert CREDENTIALS_FILENAME in result

    def test_msg_retry_auth_login(self):
        """Test msg_retry_auth_login returns expected message."""
        result = msg_retry_auth_login()
        assert "mmrelay auth login" in result
        assert "again" in result

    def test_msg_run_auth_login(self):
        """Test msg_run_auth_login returns expected message."""
        result = msg_run_auth_login()
        assert "mmrelay auth login" in result
        assert "device_id" in result

    def test_msg_for_e2ee_support(self):
        """Test msg_for_e2ee_support returns expected message."""
        result = msg_for_e2ee_support()
        assert "E2EE support" in result
        assert "mmrelay auth login" in result

    def test_msg_setup_auth(self):
        """Test msg_setup_auth returns expected message."""
        result = msg_setup_auth()
        assert "Setup:" in result
        assert "mmrelay auth login" in result

    def test_msg_or_run_auth_login(self):
        """Test msg_or_run_auth_login returns expected message."""
        result = msg_or_run_auth_login()
        assert "or run" in result
        assert "mmrelay auth login" in result
        assert CREDENTIALS_FILENAME in result

    def test_msg_setup_authentication(self):
        """Test msg_setup_authentication returns expected message."""
        result = msg_setup_authentication()
        assert "Setup authentication" in result
        assert "mmrelay auth login" in result

    def test_msg_regenerate_credentials(self):
        """Test msg_regenerate_credentials returns expected message."""
        result = msg_regenerate_credentials()
        assert "mmrelay auth login" in result
        assert "device_id" in result
        assert "again" in result


class TestIntegration:
    """Test integration between different functions."""

    def test_all_deprecated_commands_have_valid_replacements(self):
        """Test that all deprecated commands map to valid CLI commands."""
        for _old_flag, new_key in DEPRECATED_COMMANDS.items():
            # Should not raise KeyError
            command = get_command(new_key)
            assert isinstance(command, str)
            assert len(command) > 0

    def test_message_functions_use_valid_commands(self):
        """Test that all message functions reference valid commands."""
        # These should not raise KeyError
        msg_suggest_generate_config()
        msg_suggest_check_config()
        msg_require_auth_login()
        msg_retry_auth_login()
        msg_run_auth_login()
        msg_for_e2ee_support()
        msg_setup_auth()
        msg_or_run_auth_login()
        msg_setup_authentication()
        msg_regenerate_credentials()


class TestCreateSslContext:
    """Test the _create_ssl_context function."""

    @pytest.fixture(autouse=True)
    def isolate_tls_environment(self, monkeypatch):
        monkeypatch.delenv("SSL_CERT_FILE", raising=False)
        monkeypatch.delenv("SSL_CERT_DIR", raising=False)

    @pytest.mark.parametrize("setting", ["SSL_CERT_FILE", "SSL_CERT_DIR"])
    def test_explicit_ca_settings_are_not_replaced_by_certifi(
        self, setting, monkeypatch
    ):
        from mmrelay.cli_utils import _create_ssl_context

        monkeypatch.setenv(setting, "/operator/private-ca")
        with (
            patch("ssl.create_default_context") as create,
            patch("mmrelay.cli_utils.certifi") as bundle,
        ):
            assert _create_ssl_context() is create.return_value
        create.assert_called_once_with(
            cafile="/operator/private-ca" if setting == "SSL_CERT_FILE" else None,
            capath="/operator/private-ca" if setting == "SSL_CERT_DIR" else None,
        )
        bundle.where.assert_not_called()

    def test_invalid_explicit_ca_does_not_fall_back(self, monkeypatch, tmp_path):
        from mmrelay.cli_utils import _create_ssl_context

        bundle = tmp_path / "invalid.pem"
        bundle.write_text("invalid CA data")
        monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
        with pytest.raises(ssl.SSLError):
            _create_ssl_context()

    @patch("ssl.create_default_context")
    @patch("mmrelay.cli_utils.certifi", None)
    def test_create_ssl_context_no_certifi(self, mock_ssl_context):
        """Test _create_ssl_context when certifi is not installed."""
        from mmrelay.cli_utils import _create_ssl_context

        _create_ssl_context()
        mock_ssl_context.assert_called_once_with()

    @patch("ssl.create_default_context")
    @patch("mmrelay.cli_utils.certifi")
    def test_create_ssl_context_with_certifi(self, mock_certifi, mock_ssl_context):
        """Test _create_ssl_context when certifi is installed."""
        from mmrelay.cli_utils import _create_ssl_context

        mock_certifi.where.return_value = "/fake/path"
        _create_ssl_context()
        mock_ssl_context.assert_called_once_with(cafile="/fake/path")

    @patch("ssl.create_default_context", side_effect=ssl.SSLError("SSL error"))
    @patch("mmrelay.cli_utils.certifi", None)
    def test_create_ssl_context_ssl_error(self, mock_ssl_context):
        """Test _create_ssl_context when ssl.create_default_context fails."""
        from mmrelay.cli_utils import _create_ssl_context

        result = _create_ssl_context()
        assert result is None


class TestCleanupLocalSessionData:
    """Removing authentication must preserve encryption identity material."""

    def test_cleanup_retains_keys(self, tmp_path):
        from mmrelay.cli_utils import _cleanup_local_session_data

        credentials = tmp_path / "credentials.json"
        credentials.write_text("test-session")
        store = tmp_path / "store"
        store.mkdir()
        sidecar = store / "cross_signing.json"
        sidecar.write_text("test-signing-keys")
        with patch(
            "mmrelay.paths.resolve_all_paths",
            return_value={
                "credentials_path": str(credentials),
                "store_dir": str(store),
            },
        ):
            assert _cleanup_local_session_data() is True
        assert not credentials.exists()
        assert sidecar.read_text() == "test-signing-keys"

    def test_cleanup_no_credentials(self, tmp_path):
        from mmrelay.cli_utils import _cleanup_local_session_data

        with patch(
            "mmrelay.paths.resolve_all_paths",
            return_value={
                "credentials_path": str(tmp_path / "absent.json"),
            },
        ):
            assert _cleanup_local_session_data() is True

    def test_cleanup_permission_error(self, tmp_path):
        from mmrelay.cli_utils import _cleanup_local_session_data

        with (
            patch(
                "mmrelay.paths.resolve_all_paths",
                return_value={
                    "credentials_path": str(tmp_path / "credentials.json"),
                },
            ),
            patch("mmrelay.cli_utils.os.remove", side_effect=PermissionError),
        ):
            assert _cleanup_local_session_data() is False


class TestHandleMatrixError:
    """Test the _handle_matrix_error function."""

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_credentials(self, mock_get_logger):
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = 401
        error.errcode = "M_FORBIDDEN"
        result = _handle_matrix_error(error, "Password verification")
        assert result is True
        mock_logger.error.assert_any_call(
            "Password verification failed: Invalid credentials."
        )
        mock_logger.error.assert_any_call("Please check your username and password.")

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_credentials_forbidden_status_code(
        self, mock_get_logger
    ):
        """HTTP 403 login/logout responses should be categorized as credentials errors."""
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = 403
        error.errcode = None

        result = _handle_matrix_error(error, "Password verification")
        assert result is True
        mock_logger.error.assert_any_call(
            "Password verification failed: Invalid credentials."
        )
        mock_logger.error.assert_any_call("Please check your username and password.")

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_network(self, mock_get_logger):
        from mmrelay.cli_utils import NioLocalTransportError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = NioLocalTransportError("Connection failed")
        result = _handle_matrix_error(error, "Server logout", log_level="warning")
        assert result is True
        mock_logger.warning.assert_called_once_with(
            "Server logout failed due to network issues, proceeding with local cleanup."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_server(self, mock_get_logger):
        from mmrelay.cli_utils import _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = Exception("500 Internal Server Error")
        result = _handle_matrix_error(error, "Some context")
        assert result is True
        mock_logger.error.assert_called_once_with(
            "Some context failed due to server error, proceeding with local cleanup."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_unknown(self, mock_get_logger):
        from mmrelay.cli_utils import _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = ValueError("Some other error")
        result = _handle_matrix_error(error, "Another context")
        assert result is True
        mock_logger.error.assert_called_once_with(
            "Another context failed (ValueError), proceeding with local cleanup."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_login_server_status_code(self, mock_get_logger):
        """Nio login/logout errors with 5xx status should be categorized as server errors."""
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = 503
        error.errcode = None

        result = _handle_matrix_error(error, "Password verification")
        assert result is True
        mock_logger.error.assert_any_call(
            "Password verification failed: Matrix server error."
        )
        mock_logger.error.assert_any_call(
            "Please try again later or contact your Matrix server administrator."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_logout_other_status_code_sets_detail(
        self, mock_get_logger
    ):
        """Non-auth, non-5xx logout errors should flow through the 'other' category."""
        from mmrelay.cli_utils import NioLogoutError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLogoutError)
        error.status_code = 418
        error.errcode = "M_UNKNOWN"

        result = _handle_matrix_error(error, "Logout")
        assert result is True
        mock_logger.error.assert_called_once_with(
            "Logout failed (418), proceeding with local cleanup."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_unknown_connection_string_maps_to_network(
        self, mock_get_logger
    ):
        """Fallback string matching should classify connection/timeout errors as network."""
        from mmrelay.cli_utils import _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = Exception("Connection timeout while contacting homeserver")
        result = _handle_matrix_error(error, "Server logout", log_level="warning")
        assert result is True
        mock_logger.warning.assert_called_once_with(
            "Server logout failed due to network issues, proceeding with local cleanup."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_status_code_not_parseable(self, mock_get_logger):
        """Non-integer status_code should fall through to 'other' category."""
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = "not_a_number"
        error.errcode = None
        error.message = "weird error"

        result = _handle_matrix_error(error, "Test op")
        assert result is True

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_credentials_non_verification(self, mock_get_logger):
        """Credentials error with non-verification context uses 'invalid token' messaging."""
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = 401
        error.errcode = "M_FORBIDDEN"

        result = _handle_matrix_error(error, "Server logout", log_level="warning")
        assert result is True
        mock_logger.warning.assert_any_call(
            "Server logout failed due to invalid token (already logged out?), proceeding with local cleanup."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_5xx_beats_forbidden_errcode(self, mock_get_logger):
        """A hard 5xx is a server error even when the errcode says forbidden."""
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = "M_FORBIDDEN"
        error.errcode = None
        error.http_status = 503
        error.transport_response = SimpleNamespace(status=503)

        result = _handle_matrix_error(error, "Password verification")
        assert result is True
        mock_logger.error.assert_any_call(
            "Password verification failed: Matrix server error."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_conflicting_statuses_are_not_credentials(
        self, mock_get_logger
    ):
        """Conflicting hard statuses must not classify as invalid credentials."""
        from mmrelay.cli_utils import NioLoginError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = MagicMock(spec=NioLoginError)
        error.status_code = "M_FORBIDDEN"
        error.errcode = None
        error.http_status = 503
        error.transport_response = SimpleNamespace(status=403)

        result = _handle_matrix_error(error, "Password verification")
        assert result is True
        logged = [str(call.args[0]) for call in mock_logger.error.call_args_list]
        assert not any("Invalid credentials" in line for line in logged)
        assert any(
            "Password verification failed: M_FORBIDDEN" in line for line in logged
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_network_verification(self, mock_get_logger):
        """Network error with verification context shows connection advice."""
        from mmrelay.cli_utils import NioLocalTransportError, _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = NioLocalTransportError("Connection refused")
        result = _handle_matrix_error(error, "Password verification")
        assert result is True
        mock_logger.error.assert_any_call(
            "Password verification failed: Network connection error."
        )
        mock_logger.error.assert_any_call(
            "Please check your internet connection and Matrix server availability."
        )

    @patch("mmrelay.cli_utils._get_logger")
    def test_handle_matrix_error_fallback_forbidden_string(self, mock_get_logger):
        """Fallback string matching should classify 'forbidden' errors as credentials."""
        from mmrelay.cli_utils import _handle_matrix_error

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        error = RuntimeError("Access forbidden for this resource")
        result = _handle_matrix_error(error, "Server logout", log_level="warning")
        assert result is True
        mock_logger.warning.assert_called_once_with(
            "Server logout failed due to invalid token (already logged out?), proceeding with local cleanup."
        )


class TestCleanupLocalSessionDataEdgeCases:
    """Report unresolved credential paths instead of claiming successful cleanup."""

    @pytest.mark.parametrize("resolved", [None, {}])
    def test_cleanup_unresolved_paths(self, resolved):
        from mmrelay.cli_utils import _cleanup_local_session_data

        with patch(
            "mmrelay.paths.resolve_all_paths",
            return_value=resolved or {},
            side_effect=OSError("path error") if resolved is None else None,
        ):
            assert _cleanup_local_session_data() is False


class TestGetLoggerRuntimeError:
    """Test _get_logger RuntimeError edge case."""

    def test_get_logger_raises_runtime_error_when_logger_none(self):
        import mmrelay.cli_utils as mod

        original = mod.logger
        try:
            mod.logger = None
            with patch("mmrelay.cli_utils.get_logger", return_value=None):
                from mmrelay.cli_utils import _get_logger

                with pytest.raises(RuntimeError, match="Logger must be initialized"):
                    _get_logger()
        finally:
            mod.logger = original


class TestLogoutMatrixBot:
    """Test the logout_matrix_bot function."""

    @pytest.mark.asyncio
    @patch("mmrelay.cli_utils.AsyncClient", None)
    @patch("builtins.print")
    @patch("mmrelay.cli_utils._get_logger")
    async def test_logout_matrix_bot_async_client_none(
        self, mock_get_logger, mock_print
    ):
        """Test logout when AsyncClient is None (lines 562-565)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_logger = MagicMock()
        mock_get_logger.return_value = mock_logger

        dummy_input = "value"
        result = await logout_matrix_bot(password=dummy_input)

        assert result is False
        mock_logger.error.assert_called_once_with(
            "Matrix-nio library not available. Cannot perform logout."
        )
        mock_print.assert_called_once()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_fetch_user_id_success(self, mock_credentials):
        """Test logout when user_id is fetched successfully from whoami (line 603)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()

        mock_whoami_response = MagicMock()
        mock_whoami_response.user_id = "@test:matrix.org"

        mock_temp_client = AsyncMock()
        mock_temp_client.whoami.return_value = mock_whoami_response
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.config.save_credentials") as mock_save_creds,
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
        ):
            mock_async_client.side_effect = [mock_temp_client, MagicMock()]

            await logout_matrix_bot(password="test_password")

            # Should continue to password verification
            mock_temp_client.whoami.assert_called_once()
            mock_save_creds.assert_called_once()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_fetch_user_id_timeout(self, mock_credentials):
        """Test logout when fetching user_id times out (lines 615-620)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()

        mock_temp_client = AsyncMock()
        mock_temp_client.whoami.side_effect = asyncio.TimeoutError()
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            await logout_matrix_bot(password="test_password")

            mock_logger.error.assert_any_call("Timeout while fetching user_id")
            mock_temp_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_fetch_user_id_exception(self, mock_credentials):
        """
        Verify logout_matrix_bot handles an unexpected exception raised while fetching the user's ID from the temporary Matrix client: the exception is logged and the temporary client is closed.
        """
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()

        mock_temp_client = AsyncMock()
        mock_temp_client.whoami.side_effect = Exception("Unexpected database error")
        mock_temp_client.close = AsyncMock()

        # Create distinct exception classes to avoid aliasing to Exception
        class MockLocalTransportError(Exception):
            pass

        class MockRemoteTransportError(Exception):
            pass

        class MockLocalProtocolError(Exception):
            pass

        class MockRemoteProtocolError(Exception):
            pass

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("mmrelay.cli_utils.NioLocalTransportError", MockLocalTransportError),
            patch(
                "mmrelay.cli_utils.NioRemoteTransportError", MockRemoteTransportError
            ),
            patch("mmrelay.cli_utils.NioLocalProtocolError", MockLocalProtocolError),
            patch("mmrelay.cli_utils.NioRemoteProtocolError", MockRemoteProtocolError),
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            await logout_matrix_bot(password="test_password")

            mock_logger.exception.assert_called_once()
            mock_temp_client.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_ssl_context_none(self, mock_credentials):
        """
        Ensure logout_matrix_bot proceeds when SSL context creation returns None and emits a warning.

        Simulates valid credentials and AsyncClient instances, forces _create_ssl_context to return None, and asserts the logout flow completes while a warning is logged.
        """
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close = AsyncMock()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            await logout_matrix_bot(password="test_password")

            mock_logger.warning.assert_called()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_password_verified_success(self, mock_credentials):
        """Test logout when password is verified successfully (line 681)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close = AsyncMock()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
        ):
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")

            assert result is True
            mock_temp_client.login.assert_called_once()
            mock_temp_client.logout.assert_called_once()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_temp_session_logout_timeout(
        self, mock_credentials
    ):
        """
        Verify logout_matrix_bot continues when a temporary session logout times out.

        Asserts that a TimeoutError raised by the temporary client's logout is handled by logging a warning and that logout_matrix_bot completes successfully (returns True).
        """
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout.side_effect = asyncio.TimeoutError()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close = AsyncMock()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")

            mock_logger.warning.assert_any_call(
                "Timeout during temporary session logout, continuing..."
            )
            assert result is True

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_close_temp_client_oserror(self, mock_credentials):
        """Test logout when closing temp client raises OSError (lines 715-717)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close.side_effect = OSError("Connection reset")

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close = AsyncMock()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")

            # Should succeed despite close error
            assert result is True
            mock_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_server_logout_timeout(self, mock_credentials):
        """Test logout when server logout times out (lines 741-744)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.side_effect = asyncio.TimeoutError()
        mock_main_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")

            mock_logger.warning.assert_any_call(
                "Timeout during Matrix server logout; credentials and encryption keys retained."
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_server_logout_unclear_response(
        self, mock_credentials
    ):
        """Retain credentials when server revocation cannot be confirmed."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        # Logout response without transport_response attribute - use a regular object
        mock_main_client.logout.return_value = object()
        mock_main_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")

            mock_logger.warning.assert_any_call(
                "Logout response unclear; credentials retained."
            )
            assert result is False

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_close_main_client_timeout(self, mock_credentials):
        """
        Verify logout_matrix_bot returns True when closing the main client raises a TimeoutError.

        Patches credential loading, AsyncClient construction, SSL context creation, session cleanup, and logger; simulates a timeout when closing the main AsyncClient and asserts the function completes successfully and logs a debug message.
        """
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close.side_effect = asyncio.TimeoutError()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")

            # Should succeed despite close error
            assert result is True
            mock_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_process_exception(self, mock_credentials):
        """
        Ensure logout_matrix_bot handles exceptions raised during AsyncClient construction.

        Patches credential loading and SSL context creation, forces AsyncClient construction to raise an unexpected Exception, and asserts that logout_matrix_bot returns False, calls logger.exception once, and prints an error message.
        """
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("builtins.print") as mock_print,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = Exception("Unexpected error")

            result = await logout_matrix_bot(password="test_password")

            assert result is False
            mock_logger.exception.assert_called_once()
            mock_print.assert_called()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_no_active_session(self):
        """Test logout when no credentials are found (lines 666-668)."""
        from mmrelay.cli_utils import logout_matrix_bot

        with (
            patch("mmrelay.cli_utils.AsyncClient", MagicMock()),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=None),
            ),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            result = await logout_matrix_bot(password="test_password")
            assert result is True
            mock_logger.info.assert_any_call(
                "No active session found. Already logged out."
            )

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_no_active_session_empty_dict(self):
        """Test logout when credentials is empty dict (lines 666-668)."""
        from mmrelay.cli_utils import logout_matrix_bot

        with (
            patch("mmrelay.cli_utils.AsyncClient", MagicMock()),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value={}),
            ),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            result = await logout_matrix_bot(password="test_password")
            assert result is True
            mock_logger.info.assert_any_call(
                "No active session found. Already logged out."
            )

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_whoami_no_user_id(self, mock_credentials):
        """Test logout when whoami response has no user_id (lines 711-712)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()

        mock_whoami_response = MagicMock()
        mock_whoami_response.user_id = None

        mock_temp_client = AsyncMock()
        mock_temp_client.whoami.return_value = mock_whoami_response
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            await logout_matrix_bot(password="test_password")

            mock_logger.error.assert_any_call(
                "Failed to fetch user_id from whoami response"
            )

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_whoami_network_error(self, mock_credentials):
        """Test logout when whoami raises a network transport error (lines 731-732)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()

        class MockLocalTransportError(Exception):
            pass

        mock_temp_client = AsyncMock()
        mock_temp_client.whoami.side_effect = MockLocalTransportError("net fail")
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("mmrelay.cli_utils.NioLocalTransportError", MockLocalTransportError),
            patch("mmrelay.cli_utils.NioRemoteTransportError", MockLocalTransportError),
            patch("mmrelay.cli_utils.NioLocalProtocolError", MockLocalTransportError),
            patch("mmrelay.cli_utils.NioRemoteProtocolError", MockLocalTransportError),
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            await logout_matrix_bot(password="test_password")

            mock_logger.warning.assert_any_call(
                "Network error fetching user_id: net fail"
            )

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_whoami_close_failure(self, mock_credentials):
        """Test logout when temp client close fails during whoami (lines 740-742)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()

        mock_whoami_response = MagicMock()
        mock_whoami_response.user_id = None

        mock_temp_client = AsyncMock()
        mock_temp_client.whoami.return_value = mock_whoami_response
        mock_temp_client.close.side_effect = Exception("close failed")

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            await logout_matrix_bot(password="test_password")

            mock_logger.debug.assert_any_call(
                "Ignoring error while closing temporary Matrix client during logout",
                exc_info=True,
            )

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_invalid_credentials_cleanup_fails(
        self, mock_credentials
    ):
        """Test logout with invalid credentials and cleanup failure (line 758)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials()
        del mock_creds["homeserver"]

        with (
            patch("mmrelay.cli_utils.AsyncClient", MagicMock()),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=False),
            patch("builtins.print") as mock_print,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            result = await logout_matrix_bot(password="test_password")
            assert result is False
            mock_print.assert_any_call("❌ Local cleanup completed with some errors.")

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_password_login_error(self, mock_credentials):
        """Test logout when password verification returns LoginError (lines 790-791)."""
        from mmrelay.cli_utils import NioLoginError, logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_login_error = MagicMock(spec=NioLoginError)
        mock_login_error.status_code = 401
        mock_login_error.errcode = "M_FORBIDDEN"
        mock_login_error.message = "Bad password"

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = mock_login_error
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            result = await logout_matrix_bot(password="wrong_password")
            assert result is False

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_password_no_access_token(self, mock_credentials):
        """Test logout when password verification response lacks access_token (lines 807-809)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(spec=[])
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            result = await logout_matrix_bot(password="test_password")
            assert result is False
            mock_logger.error.assert_any_call("Password verification failed.")

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_password_verification_timeout(
        self, mock_credentials
    ):
        """Test logout when password verification times out (lines 812-818)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.side_effect = asyncio.TimeoutError()
        mock_temp_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.return_value = mock_temp_client

            result = await logout_matrix_bot(password="test_password")
            assert result is False
            mock_logger.error.assert_any_call(
                "Password verification timed out. Please check your network connection."
            )

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_password_close_oserror(self, mock_credentials):
        """Test logout when closing temp client after password verification raises OSError (lines 823-834)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close.side_effect = OSError("close fail")

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close = AsyncMock()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")
            assert result is True
            mock_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_server_logout_returns_logout_error(
        self, mock_credentials
    ):
        """Remove credentials only on corroborated typed logout error evidence."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        cases = {
            "corroborated_401_unknown_token": (
                _typed_logout_error(http_status=401),
                True,
            ),
            "forbidden_403": (
                _typed_logout_error(errcode="M_FORBIDDEN", http_status=403),
                False,
            ),
            "rate_limited_429": (
                _typed_logout_error(errcode="M_LIMIT_EXCEEDED", http_status=429),
                False,
            ),
            "missing_status": (
                _typed_logout_error(http_status=None),
                False,
            ),
            "bare_transport_object": (
                SimpleNamespace(transport_response=SimpleNamespace(status=200)),
                False,
            ),
        }
        for name, (logout_result, expected_result) in cases.items():
            mock_temp_client = AsyncMock()
            mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
            mock_temp_client.logout = AsyncMock()
            mock_temp_client.close = AsyncMock()

            mock_main_client = AsyncMock()
            mock_main_client.restore_login = MagicMock()
            mock_main_client.logout.return_value = logout_result
            mock_main_client.close = AsyncMock()

            with (
                _patch_real_logout_types(),
                patch(
                    "mmrelay.config.async_load_credentials",
                    new=AsyncMock(return_value=mock_creds),
                ),
                patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
                patch(
                    "mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()
                ),
                patch(
                    "mmrelay.cli_utils._cleanup_local_session_data", return_value=True
                ) as mock_cleanup,
            ):
                mock_async_client.side_effect = [mock_temp_client, mock_main_client]

                result = await logout_matrix_bot(password="test_password")

            assert result is expected_result, name
            assert mock_cleanup.call_count == (1 if expected_result else 0), name

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_server_logout_exception(self, mock_credentials):
        """Test logout when server logout raises an exception (lines 873-875)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.side_effect = Exception("server error")
        mock_main_client.close = AsyncMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")
            assert result is False

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_main_client_close_oserror(self, mock_credentials):
        """Test logout when closing main client raises OSError (lines 877-887)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close.side_effect = OSError("close fail")

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")
            assert result is True
            mock_logger.debug.assert_called()

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_cleanup_with_errors(self, mock_credentials):
        """Test logout when final local cleanup has errors (lines 894-896)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.return_value = _typed_logout_response(
            transport_status=200
        )
        mock_main_client.close = AsyncMock()

        with (
            _patch_real_logout_types(),
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=False),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("builtins.print") as mock_print,
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client, mock_main_client]

            result = await logout_matrix_bot(password="test_password")
            assert result is False
            mock_print.assert_any_call("⚠️  Logout completed with some errors.")

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_password_verify_async_client_becomes_none(
        self, mock_credentials
    ):
        """Test logout when AsyncClient becomes None during password verification (lines 780-782)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")
        mock_async_client = MagicMock()

        def make_ssl_and_nullify_client():
            import mmrelay.cli_utils as mod

            mod.AsyncClient = None
            return MagicMock()

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch(
                "mmrelay.cli_utils._create_ssl_context",
                side_effect=make_ssl_and_nullify_client,
            ),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=False),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("builtins.print"),
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger

            import mmrelay.cli_utils as cli_mod

            original_ac = cli_mod.AsyncClient
            cli_mod.AsyncClient = mock_async_client
            try:
                result = await logout_matrix_bot(password="test_password")
            finally:
                cli_mod.AsyncClient = original_ac

            assert result is False
            mock_logger.error.assert_called_with("Matrix AsyncClient not available")

    @pytest.mark.asyncio
    async def test_logout_matrix_bot_main_logout_async_client_becomes_none(
        self, mock_credentials
    ):
        """Test logout when AsyncClient becomes None before main session logout (lines 841-843)."""
        from mmrelay.cli_utils import logout_matrix_bot

        mock_creds = mock_credentials(user_id="@test:matrix.org")

        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()

        def close_and_nullify():
            import mmrelay.cli_utils as mod

            mod.AsyncClient = None

        mock_temp_client.close = AsyncMock(side_effect=close_and_nullify)

        with (
            patch(
                "mmrelay.config.async_load_credentials",
                new=AsyncMock(return_value=mock_creds),
            ),
            patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
            patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
            patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=False),
            patch("mmrelay.cli_utils._get_logger") as mock_get_logger,
            patch("builtins.print"),
        ):
            mock_logger = MagicMock()
            mock_get_logger.return_value = mock_logger
            mock_async_client.side_effect = [mock_temp_client]

            result = await logout_matrix_bot(password="test_password")

            assert result is False
            mock_logger.error.assert_called_with("Matrix AsyncClient not available")


@pytest.mark.asyncio
async def test_logout_keeps_credentials_on_5xx_unknown_token_or_contradiction(tmp_path):
    """A 5xx carrying M_UNKNOWN_TOKEN or conflicting statuses retains credentials."""
    scenarios = {
        "proxy_503_unknown_token": _typed_logout_error(http_status=503),
        "proxy_503_soft_logout": _typed_logout_error(http_status=503, soft_logout=True),
        "conflicting_status_evidence": _typed_logout_error(
            http_status=401, transport_status=403
        ),
    }
    for name, response in scenarios.items():
        home = tmp_path / name
        home.mkdir()
        result, removals, credentials_path, cross_signing_path = (
            await _run_server_logout_against_typed_response(response, home)
        )
        assert result is False, name
        assert removals == 0, name
        assert credentials_path.read_text(encoding="utf-8") == "test-session", name
        assert (
            cross_signing_path.read_text(encoding="utf-8") == "test-signing-keys"
        ), name


class _FakeStoreDatabase:
    """Recorder standing in for the SDK's leased SQLite store database."""

    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


@pytest.mark.asyncio
async def test_cli_temp_client_closes_store(mock_credentials):
    """CLI logout clients release their crypto store databases during cleanup."""
    from mmrelay.cli_utils import logout_matrix_bot

    mock_creds = mock_credentials(user_id="@test:matrix.org")

    temp_database = _FakeStoreDatabase()
    main_database = _FakeStoreDatabase()

    mock_temp_client = AsyncMock()
    mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
    mock_temp_client.logout = AsyncMock()
    mock_temp_client.close = AsyncMock()
    mock_temp_client.store = SimpleNamespace(database=temp_database)

    mock_main_client = AsyncMock()
    mock_main_client.restore_login = MagicMock()
    mock_main_client.logout.return_value = _typed_logout_response(transport_status=200)
    mock_main_client.close = AsyncMock()
    mock_main_client.store = SimpleNamespace(database=main_database)

    with (
        _patch_real_logout_types(),
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_creds),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
        patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
    ):
        mock_async_client.side_effect = [mock_temp_client, mock_main_client]

        result = await logout_matrix_bot(password="test_password")

        assert result is True

    assert temp_database.closed
    assert main_database.closed
    mock_temp_client.close.assert_awaited_once()
    mock_main_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_logout_matrix_bot_whoami_temp_client_closes_store(mock_credentials):
    """The whoami lookup client releases its crypto store database during cleanup."""
    from mmrelay.cli_utils import logout_matrix_bot

    mock_creds = mock_credentials()

    whoami_database = _FakeStoreDatabase()
    mock_whoami_client = AsyncMock()
    mock_whoami_client.whoami.return_value = MagicMock(user_id="@fetched:matrix.org")
    mock_whoami_client.close = AsyncMock()
    mock_whoami_client.store = SimpleNamespace(database=whoami_database)

    mock_password_client = AsyncMock()
    mock_password_client.login.return_value = MagicMock(access_token="temp_token")
    mock_password_client.logout = AsyncMock()
    mock_password_client.close = AsyncMock()

    mock_main_client = AsyncMock()
    mock_main_client.restore_login = MagicMock()
    mock_main_client.logout.return_value = _typed_logout_response(transport_status=200)
    mock_main_client.close = AsyncMock()

    with (
        _patch_real_logout_types(),
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_creds),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=MagicMock()),
        patch("mmrelay.config.save_credentials"),
        patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True),
    ):
        mock_async_client.side_effect = [
            mock_whoami_client,
            mock_password_client,
            mock_main_client,
        ]

        result = await logout_matrix_bot(password="test_password")

        assert result is True

    assert whoami_database.closed
    mock_whoami_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_logout_keeps_credentials_on_401_soft_logout(tmp_path):
    """A soft-logout 401 retains credentials and keys pending explicit policy."""
    response = _typed_logout_error(http_status=401, soft_logout=True)
    home = tmp_path / "soft_logout_401"
    home.mkdir()
    result, removals, credentials_path, cross_signing_path = (
        await _run_server_logout_against_typed_response(response, home)
    )
    assert result is False
    assert removals == 0
    assert credentials_path.read_text(encoding="utf-8") == "test-session"
    assert cross_signing_path.read_text(encoding="utf-8") == "test-signing-keys"


@pytest.mark.asyncio
async def test_logout_removes_only_on_typed_2xx_or_401_unknown_token(tmp_path):
    """Only typed 2xx or corroborated 401 evidence removes credentials once."""
    confirmed = {
        "typed_2xx_response": _typed_logout_response(transport_status=200),
        "typed_401_unknown_token": _typed_logout_error(http_status=401),
    }
    for name, response in confirmed.items():
        home = tmp_path / name
        home.mkdir()
        result, removals, credentials_path, cross_signing_path = (
            await _run_server_logout_against_typed_response(response, home)
        )
        assert result is True, name
        assert removals == 1, name
        assert not credentials_path.exists(), name
        assert (
            cross_signing_path.read_text(encoding="utf-8") == "test-signing-keys"
        ), name
