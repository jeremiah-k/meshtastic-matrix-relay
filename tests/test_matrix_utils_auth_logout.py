"""Tests for Matrix logout functionality."""

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import NoReturn
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mmrelay.cli_utils import logout_matrix_bot
from mmrelay.constants.config import CONFIG_KEY_DEVICE_ID
from tests.test_cli_utils import (
    _patch_real_logout_types,
    _real_nio_logout_shapes,
    _run_server_logout_against_typed_response,
    _typed_logout_error,
    _typed_logout_response,
    base_credentials,
    mock_credentials,
)


@pytest.mark.asyncio
@patch("mmrelay.cli_utils.AsyncClient", MagicMock(spec=True))
async def test_logout_matrix_bot_no_credentials():
    """Test logout when no credentials exist."""
    with patch(
        "mmrelay.config.async_load_credentials", new=AsyncMock(return_value=None)
    ):
        result = await logout_matrix_bot(password="test_password")
        assert result is True


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "credentials",
    [
        pytest.param({"user_id": "test"}, id="missing_homeserver"),
        pytest.param({"homeserver": "matrix.org"}, id="missing_user_id"),
    ],
)
@patch("mmrelay.cli_utils.AsyncClient", MagicMock(spec=True))
@patch("mmrelay.cli_utils._cleanup_local_session_data", return_value=True)
async def test_logout_matrix_bot_invalid_credentials(mock_cleanup, credentials):
    """Test logout with invalid/incomplete credentials falls back to local cleanup."""
    with patch(
        "mmrelay.config.async_load_credentials", new=AsyncMock(return_value=credentials)
    ):
        result = await logout_matrix_bot(password="test_password")
        assert result is True
        mock_cleanup.assert_called_once()


@pytest.mark.asyncio
async def test_logout_matrix_bot_password_verification_success():
    """Test successful logout with password verification."""
    mock_credentials = {
        "homeserver": "https://matrix.org",
        "user_id": "@test:matrix.org",
        "access_token": "test_token",
        CONFIG_KEY_DEVICE_ID: "test_device",
    }

    with (
        _patch_real_logout_types(),
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_credentials),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch(
            "mmrelay.cli_utils._cleanup_local_session_data", return_value=True
        ) as mock_cleanup,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
    ):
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

        mock_async_client.side_effect = [mock_temp_client, mock_main_client]

        result = await logout_matrix_bot(password="test_password")

        assert result is True
        mock_temp_client.login.assert_called_once()
        mock_temp_client.logout.assert_called_once()
        mock_main_client.logout.assert_called_once()
        mock_cleanup.assert_called_once()


@pytest.mark.asyncio
async def test_logout_matrix_bot_password_verification_failure():
    """Test logout with failed password verification."""
    mock_credentials = {
        "homeserver": "https://matrix.org",
        "user_id": "@test:matrix.org",
        "access_token": "test_token",
        CONFIG_KEY_DEVICE_ID: "test_device",
    }

    with (
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_credentials),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
    ):
        mock_temp_client = AsyncMock()
        mock_temp_client.login.side_effect = Exception("Invalid password")
        mock_temp_client.close = AsyncMock()
        mock_async_client.return_value = mock_temp_client

        result = await logout_matrix_bot(password="wrong_password")

        assert result is False
        mock_temp_client.login.assert_called_once()
        mock_temp_client.close.assert_called_once()


@pytest.mark.asyncio
async def test_logout_matrix_bot_server_logout_failure():
    """Retain credentials when server logout fails."""
    mock_credentials = {
        "homeserver": "https://matrix.org",
        "user_id": "@test:matrix.org",
        "access_token": "test_token",
        CONFIG_KEY_DEVICE_ID: "test_device",
    }

    with (
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_credentials),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch(
            "mmrelay.cli_utils._cleanup_local_session_data", return_value=True
        ) as mock_cleanup,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
    ):
        mock_temp_client = AsyncMock()
        mock_temp_client.login.return_value = MagicMock(access_token="temp_token")
        mock_temp_client.logout = AsyncMock()
        mock_temp_client.close = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout.side_effect = Exception("Server error")
        mock_main_client.close = AsyncMock()

        mock_async_client.side_effect = [mock_temp_client, mock_main_client]

        result = await logout_matrix_bot(password="test_password")

        assert result is False
        mock_cleanup.assert_not_called()


@pytest.mark.asyncio
async def test_logout_matrix_bot_missing_user_id_fetch_success():
    """Test logout when user_id is missing but can be fetched via whoami()."""
    mock_credentials = {
        "homeserver": "https://matrix.org",
        "access_token": "test_token",
        CONFIG_KEY_DEVICE_ID: "test_device",
    }

    with (
        _patch_real_logout_types(),
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_credentials.copy()),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.config.save_credentials") as mock_save_credentials,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
        patch(
            "mmrelay.cli_utils._cleanup_local_session_data", return_value=True
        ) as mock_cleanup,
    ):
        mock_whoami_client = AsyncMock()
        mock_whoami_client.close = AsyncMock()
        mock_whoami_response = MagicMock()
        mock_whoami_response.user_id = "@fetched:matrix.org"
        mock_whoami_client.whoami.return_value = mock_whoami_response

        mock_password_client = AsyncMock()
        mock_password_client.close = AsyncMock()
        mock_password_client.login = AsyncMock(
            return_value=MagicMock(access_token="temp_token")
        )
        mock_password_client.logout = AsyncMock()

        mock_main_client = AsyncMock()
        mock_main_client.restore_login = MagicMock()
        mock_main_client.logout = AsyncMock(
            return_value=_typed_logout_response(transport_status=200)
        )
        mock_main_client.close = AsyncMock()

        mock_async_client.side_effect = [
            mock_whoami_client,
            mock_password_client,
            mock_main_client,
        ]

        result = await logout_matrix_bot(password="test_password")

        assert result is True
        mock_whoami_client.whoami.assert_called_once()
        expected_credentials = mock_credentials.copy()
        expected_credentials["user_id"] = "@fetched:matrix.org"
        mock_save_credentials.assert_called_once_with(expected_credentials)
        mock_password_client.login.assert_called_once()
        mock_main_client.logout.assert_called_once()
        mock_cleanup.assert_called_once()


@pytest.mark.asyncio
async def test_logout_matrix_bot_timeout():
    """Test logout with timeout during password verification."""
    mock_credentials = {
        "homeserver": "https://matrix.org",
        "user_id": "@test:matrix.org",
        "access_token": "test_token",
        CONFIG_KEY_DEVICE_ID: "test_device",
    }

    with (
        patch(
            "mmrelay.config.async_load_credentials",
            new=AsyncMock(return_value=mock_credentials),
        ),
        patch("mmrelay.cli_utils.AsyncClient") as mock_async_client,
        patch("mmrelay.cli_utils.asyncio.wait_for") as mock_wait_for,
        patch("mmrelay.cli_utils._create_ssl_context", return_value=None),
    ):
        mock_temp_client = AsyncMock()
        mock_temp_client.close = AsyncMock()
        mock_async_client.return_value = mock_temp_client

        def _timeout_wait_for(
            awaitable: object,
            timeout: float | None = None,
            **kwargs: object,
        ) -> NoReturn:
            """
            Simulate asyncio.wait_for timeout by closing a coroutine awaitable.

            Parameters:
                awaitable: Coroutine to close; if it is a coroutine, will be closed.
                timeout: Ignored. Present to match the wait_for signature.

            Raises:
                asyncio.TimeoutError: Always raised to simulate a timeout.
            """
            del timeout, kwargs
            if asyncio.iscoroutine(awaitable):
                awaitable.close()
            raise asyncio.TimeoutError()

        mock_wait_for.side_effect = _timeout_wait_for

        result = await logout_matrix_bot(password="test_password")

    assert result is False
    mock_temp_client.close.assert_called_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("code_field", ["status_code", "errcode"])
async def test_password_logout_removes_an_invalid_session_without_password(
    tmp_path: Path, code_field: str
) -> None:
    """A corroborated 401 M_UNKNOWN_TOKEN removes the saved session."""
    import json

    logout_error_class = _real_nio_logout_shapes()["LogoutError"]

    credentials = tmp_path / "credentials.json"
    credentials.write_text(
        json.dumps(
            {
                "homeserver": "https://matrix.example.com",
                "user_id": "@bot:example.com",
                "device_id": "DEVICE",
                "access_token": "test-invalid-token",
            }
        )
    )
    response = logout_error_class(
        "Invalid token",
        status_code="M_UNKNOWN_TOKEN" if code_field == "status_code" else None,
        http_status=401,
        soft_logout=False,
    )
    if code_field == "errcode":
        # Legacy shims report the Matrix error name only in ``errcode``; the
        # evidence helper reads both attributes.
        response.errcode = "M_UNKNOWN_TOKEN"
    response.transport_response = SimpleNamespace(status=401)
    client = MagicMock()
    client.logout = AsyncMock(return_value=response)
    client.close = AsyncMock()
    client.login = AsyncMock(side_effect=AssertionError("Password verification"))
    with (
        _patch_real_logout_types(),
        patch("mmrelay.cli_utils.AsyncClient", return_value=client),
    ):
        assert await logout_matrix_bot(credentials_path=str(credentials)) is True
    assert not credentials.exists()
    client.login.assert_not_awaited()
    client.logout.assert_awaited_once()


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
