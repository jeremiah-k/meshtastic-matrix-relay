"""Tests for Matrix connect-time sync and retry behavior.

This module tests initial sync handling, timeout/retry logic,
and startup robustness during Matrix connection establishment.
"""

import asyncio
import contextlib
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nio import SyncError

import mmrelay.config as config_module
import mmrelay.matrix_utils as matrix_utils_module
from mmrelay.matrix_utils import NioLocalTransportError, connect_matrix


@pytest.mark.asyncio
async def test_connect_matrix_sync_timeout_closes_client(monkeypatch):
    """Initial sync timeout should close the client and raise ConnectionError."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(side_effect=asyncio.TimeoutError)
    mock_client.close = AsyncMock()
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    # Capture AsyncClient ssl argument for separate test
    def fake_async_client(*_args, **_kwargs):
        """Provide a preconfigured mock Matrix client for use in tests.

        Ignores all positional and keyword arguments and always returns the shared test mock client.

        Returns:
            mock_client: The preconfigured mock Matrix client instance used by tests.
        """
        return mock_client

    monkeypatch.setattr("mmrelay.matrix_utils.AsyncClient", fake_async_client)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.config",
        {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "encryption": {"enabled": True},
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        },
        raising=False,
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.MATRIX_INITIAL_SYNC_MAX_ATTEMPTS", 3, raising=False
    )
    mock_sleep = AsyncMock()
    monkeypatch.setattr("mmrelay.matrix_utils.asyncio.sleep", mock_sleep)

    with pytest.raises(ConnectionError):
        await connect_matrix()

    mock_client.close.assert_awaited_once()
    assert mock_client.sync.await_count == 3
    assert [call.args[0] for call in mock_sleep.await_args_list] == [
        matrix_utils_module.MATRIX_SYNC_RETRY_DELAY_SECS,
        min(
            matrix_utils_module.MATRIX_SYNC_RETRY_DELAY_SECS * 2.0,
            matrix_utils_module.MATRIX_INITIAL_SYNC_RETRY_MAX_DELAY_SECS,
        ),
    ]
    import mmrelay.matrix_utils as mx

    assert mx.matrix_client is None


@pytest.mark.asyncio
async def test_connect_matrix_sync_timeout_retry_then_success(monkeypatch):
    """A transient initial-sync timeout should retry and succeed without failing startup."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock(
        side_effect=[asyncio.TimeoutError(), SimpleNamespace()]
    )
    mock_client.close = AsyncMock()
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    def fake_async_client(*_args, **_kwargs):
        return mock_client

    monkeypatch.setattr("mmrelay.matrix_utils.AsyncClient", fake_async_client)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.config",
        {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
                "encryption": {"enabled": True},
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        },
        raising=False,
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        # One timeout + one retry success requires 2 total attempts.
        "mmrelay.matrix_utils.MATRIX_INITIAL_SYNC_MAX_ATTEMPTS",
        2,
        raising=False,
    )
    mock_sleep = AsyncMock()
    monkeypatch.setattr("mmrelay.matrix_utils.asyncio.sleep", mock_sleep)

    client = await connect_matrix()

    assert client is mock_client
    assert mock_client.sync.await_count == 2
    mock_sleep.assert_awaited_once_with(
        matrix_utils_module.MATRIX_SYNC_RETRY_DELAY_SECS
    )


@pytest.mark.asyncio
async def test_connect_matrix_sync_error_closes_client(monkeypatch):
    """If initial sync returns an error response, the client should close and raise."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    error_response = SyncError("sync failed")
    mock_client.sync = AsyncMock(return_value=error_response)
    mock_client.close = AsyncMock()
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    def fake_async_client(*_args, **_kwargs):
        """Provide a preconfigured mock Matrix client for use in tests.

        Ignores all positional and keyword arguments and always returns the shared test mock client.

        Returns:
            mock_client: The preconfigured mock Matrix client instance used by tests.
        """
        return mock_client

    monkeypatch.setattr("mmrelay.matrix_utils.AsyncClient", fake_async_client)
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.config",
        {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        },
        raising=False,
    )

    with pytest.raises(ConnectionError):
        await connect_matrix()

    mock_client.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_connect_matrix_sync_error_close_failure_logs():
    """Sync error handling should ignore close failures and still raise."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    error_response = SyncError("sync failed")
    mock_client.sync = AsyncMock(return_value=error_response)
    mock_client.close = AsyncMock(side_effect=NioLocalTransportError("close failed"))
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )

    def fake_async_client(*_args, **_kwargs):
        """Return the preconfigured mock Matrix client, ignoring all positional and keyword arguments.

        This helper supplies the shared mock client instance for tests that expect an async client factory.

        Returns:
            mock_client: The mock Matrix client instance used by the test suite.
        """
        return mock_client

    config = {
        "matrix": {
            "homeserver": "https://example.org",
            "access_token": "token",
            "bot_user_id": "@bot:example.org",
        },
        "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.AsyncClient", fake_async_client),
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch("mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock()),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        with pytest.raises(ConnectionError):
            await connect_matrix(config)

    assert mock_client.close.await_count == 1
    assert any(
        call.args[:2]
        == ("Ignoring error while closing client after %s", "connect_matrix setup")
        for call in mock_logger.debug.call_args_list
    )


@pytest.mark.asyncio
async def test_connect_matrix_sync_validation_error_retries_with_invite_safe_filter():
    """ValidationError from invite events triggers invite-safe sync retry."""
    import jsonschema

    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.sync = AsyncMock()
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_client.close = AsyncMock()

    # Set up two sync calls: first fails with ValidationError, second succeeds
    call_count = [0]
    sync_calls: list[dict] = []

    async def mock_sync(*_args, **kwargs):
        """Test helper that simulates a sync operation failing once with a ValidationError and succeeding thereafter.

        On each invocation this increments the enclosing `call_count[0]` counter and records the call's
        keyword arguments. The first call raises a jsonschema.exceptions.ValidationError to simulate an
        invite-safe filtering error; subsequent calls return a simple success sentinel.

        Raises:
            jsonschema.exceptions.ValidationError: on the first invocation.

        Returns:
            SimpleNamespace: A success sentinel object on invocations after the first.
        """
        sync_calls.append(kwargs)
        call_count[0] += 1
        if call_count[0] == 1:
            # First sync raises ValidationError (caught, triggers invite-safe filter)
            raise jsonschema.ValidationError(  # type: ignore[attr-defined]
                message="Invalid schema",
                path=(),
                schema_path=(),
            )
        # Second sync succeeds (with invite-safe filter)
        return SimpleNamespace()

    mock_client.sync = mock_sync

    # Set up mocks for connect_matrix
    def fake_async_client(*_args, **_kwargs):
        """Return the preconfigured mock Matrix client, ignoring all positional and keyword arguments.

        This helper supplies the shared mock client instance for tests that expect an async client factory.

        Returns:
            mock_client: The mock Matrix client instance used by the test suite.
        """
        return mock_client

    # Patch jsonschema.exceptions to simulate ImportError for ValidationError only
    with (
        patch("mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock()),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            AsyncMock(return_value=None),
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            lambda *_args, **_kwargs: None,
        ),
        patch("mmrelay.matrix_utils.AsyncClient", fake_async_client),
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status", return_value={"overall_status": "ok"}
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        config = {
            "matrix": {
                "homeserver": "https://example.org",
                "access_token": "token",
                "bot_user_id": "@bot:example.org",
            },
            "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
        }

        await connect_matrix(config)

    # Verify that sync was called twice (initial failed, retry with invite-safe filter)
    assert call_count[0] == 2

    # Both the initial sync and the invite-safe retry retain full room state,
    # and the retry carries the invite-safe filter.
    assert sync_calls[0]["full_state"] is True
    assert sync_calls[1]["full_state"] is True
    assert sync_calls[1]["sync_filter"] == {"room": {"invite": {"limit": 0}}}

    # Verify logging of retry behavior
    mock_logger.warning.assert_any_call(
        "Retrying initial sync without invites to tolerate invalid invite_state payloads."
    )

    # Verify invite-safe filter attributes were set explicitly on the client.
    assert "mmrelay_sync_filter" in mock_client.__dict__
    assert "mmrelay_first_sync_filter" in mock_client.__dict__


@contextlib.contextmanager
def _restore_connect_globals():
    """Restore every matrix_utils/config global a successful connect replaces.

    connect_matrix(config) rewrites config, matrix_rooms, bot_user_id,
    matrix_homeserver, matrix_access_token and config_module.relay_config in
    addition to matrix_client; clearing matrix_client alone leaves those
    values visible to later tests.
    """
    names = (
        "config",
        "matrix_client",
        "matrix_rooms",
        "bot_user_id",
        "matrix_homeserver",
        "matrix_access_token",
    )
    saved = {name: getattr(matrix_utils_module, name, None) for name in names}
    saved_relay_config = getattr(config_module, "relay_config", None)
    try:
        yield
    finally:
        for name, value in saved.items():
            setattr(matrix_utils_module, name, value)
        config_module.relay_config = saved_relay_config


@pytest.mark.asyncio
async def test_invite_safe_retry_paths_keep_full_state_with_saved_token(monkeypatch):
    """Both invite-safe retries keep full room state and never clear a saved sync token.

    Drives the real connect path with a recording fake client.sync across three
    scenarios: a loaded saved token (both retry sites), a no-token control, and a
    cancellation inside the invite-ignoring fallback (failure cleanup plus
    descriptor restoration).
    """
    import jsonschema

    invite_safe_filter = {"room": {"invite": {"limit": 0}}}
    config = {
        "matrix": {
            "homeserver": "https://example.org",
            "access_token": "token",
            "bot_user_id": "@bot:example.org",
        },
        "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
    }

    # The suite mocks the nio package without its responses submodule, so the
    # invite-ignoring fallback's `import nio.responses` needs a stub module
    # whose SyncResponse carries the descriptor the real SDK defines. The
    # mocked parent module auto-creates a MagicMock for any missing
    # attribute, and `import nio.responses as ...` binds the parent
    # attribute first, so the stub must be bound both in sys.modules and on
    # the parent module; otherwise the fallback patches a throwaway mock.
    stub_responses = types.ModuleType("nio.responses")

    def _sentinel_get_invite_state(parsed_dict):
        return []

    stub_sync_response = type(
        "SyncResponse",
        (),
        {"_get_invite_state": staticmethod(_sentinel_get_invite_state)},
    )
    stub_responses.SyncResponse = stub_sync_response
    monkeypatch.setitem(sys.modules, "nio.responses", stub_responses)
    monkeypatch.setattr(sys.modules["nio"], "responses", stub_responses, raising=False)
    original_descriptor = vars(stub_sync_response).get("_get_invite_state")

    def validation_error() -> jsonschema.exceptions.ValidationError:
        """Build a fresh ValidationError like a non-compliant sync response."""
        return jsonschema.ValidationError(  # type: ignore[attr-defined]
            message="Invalid schema",
            path=(),
            schema_path=(),
        )

    def make_client_with_recording_sync(outcomes, loaded_sync_token):
        """Build a mock client whose sync raises/returns outcomes in order and records kwargs."""
        sync_calls: list[dict] = []
        descriptor_snapshots: list[object] = []

        async def recording_sync(**kwargs):
            sync_calls.append(kwargs)
            # Snapshot the stub descriptor at each sync so the assertions can
            # prove the fallback patched this class instead of a mock.
            descriptor_snapshots.append(
                vars(stub_sync_response).get("_get_invite_state")
            )
            outcome = outcomes[len(sync_calls) - 1]
            if isinstance(outcome, BaseException):
                raise outcome
            return outcome

        mock_client = MagicMock()
        mock_client.rooms = {}
        mock_client.loaded_sync_token = loaded_sync_token
        mock_client.sync = recording_sync
        mock_client.should_upload_keys = False
        mock_client.get_displayname = AsyncMock(
            return_value=SimpleNamespace(displayname="Bot")
        )
        mock_client.close = AsyncMock()
        return mock_client, sync_calls, descriptor_snapshots

    with (
        _restore_connect_globals(),
        patch("mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock()),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
        patch(
            "mmrelay.matrix_utils._resolve_aliases_in_mapping",
            AsyncMock(return_value=None),
        ),
        patch(
            "mmrelay.matrix_utils._display_room_channel_mappings",
            lambda *_args, **_kwargs: None,
        ),
        patch(
            "mmrelay.e2ee_utils.get_e2ee_status",
            return_value={"overall_status": "ok"},
        ),
        patch("mmrelay.e2ee_utils.get_room_encryption_warnings", return_value=[]),
        patch("mmrelay.matrix_utils.logger"),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        # Scenario 1: saved token loaded; both retry sites keep full state and
        # the loaded cursor survives the retries (no clearing).
        mock_client, sync_calls, descriptor_during_sync = (
            make_client_with_recording_sync(
                [validation_error(), validation_error(), SimpleNamespace()],
                "saved-cursor",
            )
        )

        def fake_async_client(*_args, **_kwargs):
            return mock_client

        with patch("mmrelay.matrix_utils.AsyncClient", fake_async_client):
            await connect_matrix(config)

        assert len(sync_calls) == 3
        assert sync_calls[0]["full_state"] is True
        assert sync_calls[1]["full_state"] is True
        assert sync_calls[1]["sync_filter"] == invite_safe_filter
        assert sync_calls[2]["full_state"] is True
        assert sync_calls[2]["sync_filter"] == invite_safe_filter
        assert mock_client.loaded_sync_token == "saved-cursor"
        assert "mmrelay_sync_filter" in mock_client.__dict__
        assert "mmrelay_first_sync_filter" in mock_client.__dict__
        # The first two syncs ran unpatched; the fallback patched this class
        # during the third and restored it afterwards.
        assert descriptor_during_sync[:2] == [original_descriptor, original_descriptor]
        assert descriptor_during_sync[2] is not original_descriptor
        assert vars(stub_sync_response).get("_get_invite_state") is original_descriptor
        matrix_utils_module.matrix_client = None

        # Scenario 2 (no-token control): retries still keep full state when no
        # cursor was loaded, and nothing invents or clears one.
        mock_client_no_token, sync_calls_no_token, _ = make_client_with_recording_sync(
            [validation_error(), validation_error(), SimpleNamespace()],
            "",
        )

        def fake_async_client_no_token(*_args, **_kwargs):
            return mock_client_no_token

        with patch("mmrelay.matrix_utils.AsyncClient", fake_async_client_no_token):
            await connect_matrix(config)

        assert sync_calls_no_token[0]["full_state"] is True
        assert sync_calls_no_token[1]["full_state"] is True
        assert sync_calls_no_token[2]["full_state"] is True
        assert mock_client_no_token.loaded_sync_token == ""
        matrix_utils_module.matrix_client = None

        # Scenario 3: cancellation inside the invite-ignoring fallback must
        # propagate, close the client, restore the patched descriptor, and
        # leave the saved cursor untouched.
        mock_client_cancelled, _sync_calls_cancelled, descriptor_during_cancel = (
            make_client_with_recording_sync(
                [validation_error(), validation_error(), asyncio.CancelledError()],
                "saved-cursor",
            )
        )

        def fake_async_client_cancelled(*_args, **_kwargs):
            return mock_client_cancelled

        with patch("mmrelay.matrix_utils.AsyncClient", fake_async_client_cancelled):
            with pytest.raises(asyncio.CancelledError):
                await connect_matrix(config)

        assert mock_client_cancelled.close.await_count == 1
        assert mock_client_cancelled.loaded_sync_token == "saved-cursor"
        # Cancellation struck inside the patch window, yet the descriptor is
        # restored on the same class the fallback patched.
        assert descriptor_during_cancel[2] is not original_descriptor
        assert vars(stub_sync_response).get("_get_invite_state") is original_descriptor


@pytest.mark.asyncio
async def test_connect_matrix_sync_validation_error_retry_failure_closes_client():
    """Failed invite-safe retry should close the client and raise ConnectionError."""
    import jsonschema

    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.should_upload_keys = False
    mock_client.get_displayname = AsyncMock(
        return_value=SimpleNamespace(displayname="Bot")
    )
    mock_client.close = AsyncMock(side_effect=NioLocalTransportError("close failed"))

    call_count = {"count": 0}

    async def mock_sync(*_args, **_kwargs):
        """Simulate a sync operation that increments a shared call counter and fails with controlled exceptions.

        Increments call_count["count"] each invocation. On the first invocation raises jsonschema.exceptions.ValidationError with message "Invalid schema"; on every subsequent invocation raises NioLocalTransportError("retry failed"). Positional and keyword arguments are ignored.
        """
        call_count["count"] += 1
        if call_count["count"] == 1:
            raise jsonschema.ValidationError(  # type: ignore[attr-defined]
                message="Invalid schema",
                path=(),
                schema_path=(),
            )
        raise NioLocalTransportError("retry failed")

    mock_client.sync = mock_sync

    def fake_async_client(*_args, **_kwargs):
        """Return the preconfigured mock Matrix client, ignoring all positional and keyword arguments.

        This helper supplies the shared mock client instance for tests that expect an async client factory.

        Returns:
            mock_client: The mock Matrix client instance used by the test suite.
        """
        return mock_client

    config = {
        "matrix": {
            "homeserver": "https://example.org",
            "access_token": "token",
            "bot_user_id": "@bot:example.org",
        },
        "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.AsyncClient", fake_async_client),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.matrix_client", None),
        patch("mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock()),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
    ):
        with pytest.raises(ConnectionError):
            await connect_matrix(config)

    assert call_count["count"] == 2
    assert mock_client.close.await_count == 1


@pytest.mark.asyncio
async def test_connect_matrix_failure_does_not_publish_partial_shared_state(
    monkeypatch,
):
    """Failed setup should not publish new facade/config globals before success."""
    existing_config = {
        "matrix": {
            "homeserver": "https://old.example.org",
            "access_token": "old_token",
            "bot_user_id": "@old:example.org",
        },
        "matrix_rooms": [{"id": "!old:example.org", "meshtastic_channel": 7}],
    }
    new_config = {
        "matrix": {
            "homeserver": "https://new.example.org",
            "access_token": "new_token",
            "bot_user_id": "@new:example.org",
        },
        "matrix_rooms": [{"id": "!new:example.org", "meshtastic_channel": 1}],
    }

    mock_client = MagicMock()
    mock_client.close = AsyncMock()
    mock_client.user_id = "@resolved:example.org"
    mock_client.sync = AsyncMock(side_effect=RuntimeError("sync failed"))

    monkeypatch.setattr("mmrelay.matrix_utils.config", existing_config, raising=False)
    monkeypatch.setattr("mmrelay.config.relay_config", existing_config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_homeserver",
        "https://old.example.org",
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_access_token", "old_token", raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id", "@old:example.org", raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        existing_config["matrix_rooms"],
        raising=False,
    )
    monkeypatch.setattr("mmrelay.matrix_utils.matrix_client", None, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils._resolve_and_load_credentials",
        AsyncMock(
            return_value=matrix_utils_module.MatrixAuthInfo(
                homeserver="https://new.example.org",
                access_token="new_token",
                user_id="@new:example.org",
                device_id=None,
                credentials=None,
                credentials_path=None,
            )
        ),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._configure_e2ee",
        AsyncMock(return_value=(False, None)),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._initialize_matrix_client",
        lambda **_kwargs: mock_client,
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._perform_matrix_login",
        AsyncMock(return_value=None),
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock(), raising=False
    )

    with pytest.raises(RuntimeError, match="sync failed"):
        await connect_matrix(new_config)

    assert matrix_utils_module.config is existing_config
    assert config_module.relay_config is existing_config
    assert matrix_utils_module.matrix_homeserver == "https://old.example.org"
    assert matrix_utils_module.matrix_access_token == "old_token"
    assert matrix_utils_module.bot_user_id == "@old:example.org"
    assert matrix_utils_module.matrix_rooms == existing_config["matrix_rooms"]
    assert matrix_utils_module.matrix_client is None
    mock_client.close.assert_awaited_once()


class _FakeStoreDatabase:
    """Recorder standing in for the SDK's leased SQLite store database."""

    def __init__(self) -> None:
        self.closed = False

    def is_closed(self) -> bool:
        return self.closed

    def close(self) -> None:
        self.closed = True


def _client_with_store_database() -> tuple[MagicMock, _FakeStoreDatabase]:
    """Build a mock Matrix client carrying a recorder store database."""
    client = MagicMock()
    client.rooms = {}
    client.should_upload_keys = False
    client.close = AsyncMock()
    client.get_displayname = AsyncMock(return_value=SimpleNamespace(displayname="Bot"))
    database = _FakeStoreDatabase()
    client.store = SimpleNamespace(database=database)
    return client, database


_FAILED_CONNECT_CONFIG = {
    "matrix": {
        "homeserver": "https://example.org",
        "access_token": "token",
        "bot_user_id": "@bot:example.org",
    },
    "matrix_rooms": [{"id": "!room:example", "meshtastic_channel": 0}],
}


@pytest.mark.asyncio
async def test_failed_connect_closes_crypto_store():
    """Failed connect cleanup closes the crypto store database and leaves no retired client published."""
    mock_client, database = _client_with_store_database()
    mock_client.sync = AsyncMock(side_effect=RuntimeError("sync failed"))

    with (
        patch("mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock()),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
        patch(
            "mmrelay.matrix_utils._resolve_and_load_credentials",
            AsyncMock(
                return_value=matrix_utils_module.MatrixAuthInfo(
                    homeserver="https://example.org",
                    access_token="token",
                    user_id="@bot:example.org",
                    device_id=None,
                    credentials=None,
                    credentials_path=None,
                )
            ),
        ),
        patch(
            "mmrelay.matrix_utils._configure_e2ee",
            AsyncMock(return_value=(False, None)),
        ),
        patch(
            "mmrelay.matrix_utils._initialize_matrix_client",
            lambda **_kwargs: mock_client,
        ),
        patch(
            "mmrelay.matrix_utils._perform_matrix_login",
            AsyncMock(return_value=None),
        ),
        patch("mmrelay.matrix_utils.logger"),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        with pytest.raises(RuntimeError, match="sync failed"):
            await connect_matrix(_FAILED_CONNECT_CONFIG)

        assert database.closed
        assert mock_client.close.await_count == 1
        assert matrix_utils_module.matrix_client is None


@pytest.mark.asyncio
async def test_failed_connect_store_close_keeps_published_replacement():
    """A client published while connect cleanup runs must survive the retired client's teardown."""
    replacement = SimpleNamespace(name="replacement-client")
    mock_client, database = _client_with_store_database()

    async def publish_replacement_then_fail(**_kwargs):
        matrix_utils_module.matrix_client = replacement
        raise RuntimeError("sync failed")

    mock_client.sync = publish_replacement_then_fail

    with (
        patch("mmrelay.matrix_utils._create_ssl_context", lambda: MagicMock()),
        patch("mmrelay.matrix_utils.os.path.exists", return_value=False),
        patch("mmrelay.matrix_utils.os.path.isfile", return_value=False),
        patch(
            "mmrelay.matrix_utils._resolve_and_load_credentials",
            AsyncMock(
                return_value=matrix_utils_module.MatrixAuthInfo(
                    homeserver="https://example.org",
                    access_token="token",
                    user_id="@bot:example.org",
                    device_id=None,
                    credentials=None,
                    credentials_path=None,
                )
            ),
        ),
        patch(
            "mmrelay.matrix_utils._configure_e2ee",
            AsyncMock(return_value=(False, None)),
        ),
        patch(
            "mmrelay.matrix_utils._initialize_matrix_client",
            lambda **_kwargs: mock_client,
        ),
        patch(
            "mmrelay.matrix_utils._perform_matrix_login",
            AsyncMock(return_value=None),
        ),
        patch("mmrelay.matrix_utils.logger"),
        patch("mmrelay.matrix_utils.matrix_client", None),
    ):
        with pytest.raises(RuntimeError, match="sync failed"):
            await connect_matrix(_FAILED_CONNECT_CONFIG)

        assert database.closed
        assert matrix_utils_module.matrix_client is replacement
