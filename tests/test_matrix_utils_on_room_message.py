"""on_room_message dispatch tests migrated from test_matrix_utils.py.

Split from tests/test_matrix_utils_relay.py per the testing guide's
2,000-line file cap; the section moved here verbatim.
"""

import asyncio
import contextlib
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from mmrelay.constants.formats import (
    MATRIX_SUPPRESS_KEY,
    TEXT_MESSAGE_APP,
)
from mmrelay.constants.network import (
    MATRIX_CLOCK_ROLLBACK_DISABLE_MS,
    MATRIX_STALE_STARTUP_EVENT_DROP_MS,
    MATRIX_STARTUP_STALE_FILTER_WINDOW_MS,
    MATRIX_STARTUP_TIMESTAMP_TOLERANCE_MS,
)
from mmrelay.matrix_utils import on_room_message
from tests.constants import (
    TEST_BOT_USER_ID,
    TEST_ROOM_ID,
)
from tests.matrix_peer_fixtures import set_peer_content

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("reset_matrix_utils_globals"),
]

# ============================================================================
# on_room_message tests migrated from test_matrix_utils.py
# ============================================================================


@contextlib.contextmanager
def _patch_on_room_message_time_context(
    test_config,
    bot_start_time,
    bot_start_monotonic_secs,
    current_time,
    current_monotonic,
):
    """
    Context manager that patches all time and module-level dependencies for on_room_message tests.

    Patches: load_plugins, get_user_display_name, get_message_queue, queue_message,
    connect_meshtastic, config, matrix_rooms, bot_user_id, bot_start_time,
    bot_start_monotonic_secs, time.time, and time.monotonic.

    Yields:
        MagicMock: The mock_queue_message mock for assertions.
    """
    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            AsyncMock(return_value="user"),
        ),
        patch("mmrelay.matrix_utils.get_message_queue") as mock_get_message_queue,
        patch(
            "mmrelay.matrix_utils.queue_message", return_value=True
        ) as mock_queue_message,
        patch("mmrelay.matrix_utils.connect_meshtastic", return_value=MagicMock()),
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
        patch("mmrelay.matrix_utils.bot_start_time", bot_start_time),
        patch(
            "mmrelay.matrix_utils.bot_start_monotonic_secs", bot_start_monotonic_secs
        ),
        patch("mmrelay.matrix_utils.time.time", return_value=current_time),
        patch("mmrelay.matrix_utils.time.monotonic", return_value=current_monotonic),
    ):
        mock_get_message_queue.return_value.get_queue_size.return_value = 0
        yield mock_queue_message


async def test_on_room_message_simple_text(
    mock_room,
    mock_event,
    test_config,
):
    """
    Test that a non-reaction text message event is processed and queued for Meshtastic relay.

    Ensures that when a user sends a simple text message, the message is correctly queued with the expected content for relaying.
    """

    # Create a proper async mock function
    async def mock_get_user_display_name_func(*args, **kwargs):
        """
        Provides an async test helper that always returns the fixed display name "user".

        Accepts any positional and keyword arguments and ignores them.

        Returns:
            str: The display name "user".
        """
        return "user"

    dummy_queue = MagicMock()
    dummy_queue.get_queue_size.return_value = 0

    real_loop = asyncio.get_running_loop()

    class DummyLoop:
        def __init__(self, loop):
            """
            Create an instance bound to the given asyncio event loop.

            Parameters:
                loop (asyncio.AbstractEventLoop): Event loop used to schedule and run the instance's asynchronous tasks.
            """
            self._loop = loop

        def is_running(self):
            """
            Indicates whether the component is running.

            Returns:
                `True` since this implementation always reports the component as running.
            """
            return True

        def create_task(self, coro):
            """
            Schedule an awaitable on this instance's event loop and return the created Task.

            Parameters:
                coro: An awaitable or coroutine to schedule on this object's event loop.

            Returns:
                asyncio.Task: The Task object wrapping the scheduled coroutine.
            """
            return self._loop.create_task(coro)

        async def run_in_executor(self, _executor, func, *args):
            """
            Invoke a callable synchronously and return its result.

            _executor is accepted for API compatibility but ignored.
            func is the callable to invoke; any positional args are forwarded to it.

            Returns:
                The value returned by `func(*args)`.
            """
            return func(*args)

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils.asyncio.get_running_loop",
            return_value=DummyLoop(real_loop),
        ),
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            side_effect=mock_get_user_display_name_func,
        ),
        patch("mmrelay.matrix_utils.get_message_queue", return_value=dummy_queue),
        patch(
            "mmrelay.matrix_utils.queue_message", return_value=True
        ) as mock_queue_message,
        patch("mmrelay.matrix_utils.connect_meshtastic", return_value=MagicMock()),
        patch("mmrelay.matrix_utils.bot_start_time", 1234567880),
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        await on_room_message(mock_room, mock_event)

        mock_queue_message.assert_called_once()
        queued_kwargs = mock_queue_message.call_args.kwargs
        assert "Hello, world!" in queued_kwargs["text"]


async def test_on_room_message_never_relays_hidden_legacy_body(
    mock_room,
    mock_event,
    test_config,
):
    """Hidden flat metadata must never replace an empty canonical authored body."""
    mock_event.body = ""
    mock_event.source = {
        "content": {
            "body": "",
            "meshtastic_longname": "LoRa",
            "meshtastic_shortname": "Trak",
            "meshtastic_meshnet": "remote",
            "meshtastic_text": "Hello from remote mesh",
            "meshtastic_portnum": TEXT_MESSAGE_APP,
        }
    }

    # Remote mesh must differ from local meshnet_name to exercise relay path
    test_config["meshtastic"]["meshnet_name"] = "local_mesh"

    matrix_rooms = test_config["matrix_rooms"]
    dummy_queue = MagicMock()
    dummy_queue.get_queue_size.return_value = 0

    real_loop = asyncio.get_running_loop()

    class DummyLoop:
        def __init__(self, loop):
            """
            Create an instance bound to the given asyncio event loop.

            Parameters:
                loop (asyncio.AbstractEventLoop): Event loop used to schedule and run the instance's asynchronous tasks.
            """
            self._loop = loop

        def is_running(self):
            """
            Indicates whether the component is running.

            Returns:
                `True` since this implementation always reports the component as running.
            """
            return True

        def create_task(self, coro):
            """
            Schedule an awaitable on this instance's event loop and return the created Task.

            Parameters:
                coro: An awaitable or coroutine to schedule on this object's event loop.

            Returns:
                asyncio.Task: The Task object wrapping the scheduled coroutine.
            """
            return self._loop.create_task(coro)

        async def run_in_executor(self, _executor, func, *args):
            """
            Invoke a callable synchronously and return its result.

            _executor is accepted for API compatibility but ignored.
            func is the callable to invoke; any positional args are forwarded to it.

            Returns:
                The value returned by `func(*args)`.
            """
            return func(*args)

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils.asyncio.get_running_loop",
            return_value=DummyLoop(real_loop),
        ),
        patch("mmrelay.matrix_utils.get_message_queue", return_value=dummy_queue),
        patch(
            "mmrelay.matrix_utils.queue_message", return_value=True
        ) as mock_queue_message,
        patch("mmrelay.matrix_utils.connect_meshtastic", return_value=MagicMock()),
        patch("mmrelay.matrix_utils.bot_start_time", 1234567880),
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", matrix_rooms),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        await on_room_message(mock_room, mock_event)

        mock_queue_message.assert_not_called()


async def test_on_room_message_dict_keyed_matrix_rooms_uses_direct_room_lookup(
    mock_room,
    mock_event,
):
    """Dict-keyed room mappings should resolve room config by room_id."""
    test_config = {
        "meshtastic": {
            "message_interactions": {"reactions": False, "replies": False},
            "meshnet_name": "test_mesh",
        },
        "matrix_rooms": {mock_room.room_id: {"meshtastic_channel": 0}},
        "matrix": {"bot_user_id": TEST_BOT_USER_ID},
    }
    mock_event.source = {"content": {"body": "Hello, world!"}}

    with (
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", TEST_BOT_USER_ID),
        patch("mmrelay.matrix_utils.bot_start_time", 1000),
        patch("mmrelay.matrix_utils.bot_start_monotonic_secs", 10.0),
        patch("mmrelay.matrix_utils.time.time", return_value=2.0),
        patch("mmrelay.matrix_utils.time.monotonic", return_value=11.0),
        patch(
            "mmrelay.matrix_utils.get_interaction_settings",
            return_value={"reactions": False, "replies": False},
        ) as mock_get_interaction_settings,
        patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False),
        patch(
            "mmrelay.matrix_utils._get_meshtastic_interface_and_channel",
            return_value=(None, None),
        ) as get_radio,
    ):
        await on_room_message(mock_room, mock_event)

    mock_get_interaction_settings.assert_called_once_with(test_config)
    assert (
        get_radio.await_args.args[0] == test_config["matrix_rooms"][mock_room.room_id]
    )


async def test_on_room_message_ignore_bot(
    mock_room,
    mock_event,
    test_config,
):
    """
    Test that messages sent by the bot user are ignored and not relayed to Meshtastic.

    Ensures that when the event sender matches the configured bot user ID, the message is not queued for relay.
    """
    mock_event.sender = test_config["matrix"]["bot_user_id"]
    with (
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
        patch("mmrelay.matrix_utils.connect_meshtastic") as mock_connect_meshtastic,
        patch("mmrelay.matrix_utils.bot_start_time", 1234567880),
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        await on_room_message(mock_room, mock_event)

        mock_queue_message.assert_not_called()
        mock_connect_meshtastic.assert_not_called()


@patch("mmrelay.matrix_utils.bot_start_time", 1234567880)
@patch("mmrelay.matrix_utils.handle_matrix_reply", new_callable=AsyncMock)
async def test_on_room_message_reply_enabled(
    mock_handle_matrix_reply,
    mock_room,
    mock_event,
):
    """
    Test that reply messages are processed and queued when reply interactions are enabled.
    """
    test_config = {
        "meshtastic": {
            "message_interactions": {"replies": True},
            "meshnet_name": "test_mesh",
        },
        "matrix_rooms": [{"id": TEST_ROOM_ID, "meshtastic_channel": 0}],
        "matrix": {"bot_user_id": TEST_BOT_USER_ID},
    }
    mock_handle_matrix_reply.return_value = True
    mock_event.source = {
        "content": {
            "m.relates_to": {"m.in_reply_to": {"event_id": "original_event_id"}}
        }
    }

    with (
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        await on_room_message(mock_room, mock_event)
        mock_handle_matrix_reply.assert_called_once()


@patch("mmrelay.plugin_loader.load_plugins", return_value=[])
@patch("mmrelay.matrix_utils.connect_meshtastic")
@patch("mmrelay.matrix_utils.queue_message")
@patch("mmrelay.matrix_utils.bot_start_time", 1234567880)
@patch("mmrelay.matrix_utils.get_user_display_name")
async def test_on_room_message_reply_disabled(
    mock_get_user_display_name,
    mock_queue_message,
    _mock_connect_meshtastic,
    _mock_load_plugins,
    mock_room,
    mock_event,
    test_config,
):
    """
    Test that reply messages use the canonical body when reply interactions are disabled.

    The Matrix reply fallback quote is presentation metadata; the MEDRE canonical
    body carries the authored reply text. The reply relationship is not applied
    when reply interactions are disabled.
    """

    # Create a proper async mock function
    async def mock_get_user_display_name_func(*args, **kwargs):
        """
        Provides an async test helper that always returns the fixed display name "user".

        Accepts any positional and keyword arguments and ignores them.

        Returns:
            str: The display name "user".
        """
        return "user"

    mock_get_user_display_name.side_effect = mock_get_user_display_name_func
    test_config["meshtastic"]["message_interactions"]["replies"] = False
    mock_event.source = {
        "content": {
            "m.relates_to": {"m.in_reply_to": {"event_id": "original_event_id"}}
        }
    }
    mock_event.body = (
        "> <@original_user:matrix.org> original message\n\nThis is a reply"
    )

    with (
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        # Mock the matrix client - use MagicMock to prevent coroutine warnings
        mock_matrix_client = MagicMock()
        with patch("mmrelay.matrix_utils.matrix_client", mock_matrix_client):
            # Run the function
            await on_room_message(mock_room, mock_event)

            # Assert that the message was queued with the canonical authored body,
            # without the Matrix reply fallback quote.
            mock_queue_message.assert_called_once()
            call_args = mock_queue_message.call_args[1]
            assert "This is a reply" in call_args["text"]
            assert "original message" not in call_args["text"]


@patch("mmrelay.matrix_utils.connect_meshtastic")
@patch("mmrelay.matrix_utils.queue_message")
@patch("mmrelay.matrix_utils.bot_start_time", 1234567880)
async def test_on_room_message_unsupported_room(
    mock_queue_message, _mock_connect_meshtastic, mock_room, mock_event, test_config
):
    """
    Test that messages from unsupported Matrix rooms are ignored.

    Verifies that when a message event originates from a Matrix room not listed in the configuration, it is not queued for Meshtastic relay.
    """
    mock_room.room_id = "!unsupported:matrix.org"
    with (
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        # Mock the matrix client - use MagicMock to prevent coroutine warnings
        mock_matrix_client = MagicMock()
        with patch("mmrelay.matrix_utils.matrix_client", mock_matrix_client):
            # Run the function
            await on_room_message(mock_room, mock_event)

            # Assert that the message was not queued
            mock_queue_message.assert_not_called()


async def test_on_room_message_does_not_drop_old_timestamp_messages(
    mock_room, mock_event, test_config
):
    """Older event timestamps should still be processed after startup clock corrections."""
    base_ts = 1_700_000_000_000
    message_ts = base_ts
    startup_ts = message_ts + MATRIX_STARTUP_TIMESTAMP_TOLERANCE_MS - 1
    mock_event.server_timestamp = message_ts

    with _patch_on_room_message_time_context(
        test_config=test_config,
        bot_start_time=startup_ts,
        bot_start_monotonic_secs=10_000.0,
        current_time=(startup_ts / 1000) + 0.01,
        current_monotonic=10_000.01,
    ) as mock_queue_message:
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_called_once()


async def test_on_room_message_drops_clearly_stale_startup_backlog(
    mock_room, mock_event, test_config
):
    """Clearly stale pre-start events should be dropped when startup clock is stable."""
    base_ts = 1_700_000_000_000
    message_ts = base_ts
    bot_start_time = message_ts + MATRIX_STALE_STARTUP_EVENT_DROP_MS + 1000
    mock_event.server_timestamp = message_ts

    with _patch_on_room_message_time_context(
        test_config=test_config,
        bot_start_time=bot_start_time,
        bot_start_monotonic_secs=10_000.0,
        current_time=bot_start_time / 1000
        + MATRIX_STARTUP_STALE_FILTER_WINDOW_MS / 1000 / 4,
        current_monotonic=10_000.0 + MATRIX_STARTUP_STALE_FILTER_WINDOW_MS / 1000 / 4,
    ) as mock_queue_message:
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_not_called()


async def test_on_room_message_allows_old_timestamp_after_clock_rollback(
    mock_room, mock_event, test_config
):
    """Clock rollback after startup should not drop legitimate Matrix events."""
    base_ts = 1_700_000_000_000
    message_ts = base_ts
    startup_ts = message_ts + MATRIX_CLOCK_ROLLBACK_DISABLE_MS + 1000
    mock_event.server_timestamp = message_ts

    with _patch_on_room_message_time_context(
        test_config=test_config,
        bot_start_time=startup_ts,
        bot_start_monotonic_secs=10_000.0,
        current_time=message_ts / 1000,
        current_monotonic=10_000.0 + MATRIX_STARTUP_STALE_FILTER_WINDOW_MS / 1000 / 2,
    ) as mock_queue_message:
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_called_once()


async def test_on_room_message_allows_stale_timestamp_after_startup_window(
    mock_room, mock_event, test_config
):
    """Stale startup filtering should not drop old events after startup window elapses."""
    base_ts = 1_700_000_000_000
    message_ts = base_ts
    bot_start_time = message_ts + MATRIX_STALE_STARTUP_EVENT_DROP_MS + 1000
    mock_event.server_timestamp = message_ts

    with _patch_on_room_message_time_context(
        test_config=test_config,
        bot_start_time=bot_start_time,
        bot_start_monotonic_secs=10_000.0,
        current_time=bot_start_time / 1000
        + (MATRIX_STARTUP_STALE_FILTER_WINDOW_MS / 1000)
        + 100,
        current_monotonic=10_000.0
        + (MATRIX_STARTUP_STALE_FILTER_WINDOW_MS / 1000)
        + 100,
    ) as mock_queue_message:
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_called_once()


async def test_on_room_message_config_none_logs_and_returns(
    monkeypatch, mock_room, mock_event
):
    """Missing config should log errors and return without relaying."""
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms",
        [{"id": mock_room.room_id, "meshtastic_channel": 0}],
        raising=False,
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org", raising=False
    )
    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", None, raising=False)

    with (
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
    ):
        await on_room_message(mock_room, mock_event)

    mock_logger.error.assert_any_call(
        "No configuration available for Matrix message processing."
    )
    mock_queue_message.assert_not_called()


async def test_on_room_message_suppressed_message_returns(
    mock_room, mock_event, test_config
):
    """Suppressed messages should exit early without relaying."""
    mock_event.source = {
        "content": {"body": "Suppressed message", MATRIX_SUPPRESS_KEY: True}
    }

    with (
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
        patch("mmrelay.matrix_utils.bot_start_time", 0),
        patch("mmrelay.matrix_utils.config", test_config),
        patch("mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"]),
        patch("mmrelay.matrix_utils.bot_user_id", test_config["matrix"]["bot_user_id"]),
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_not_called()


async def test_on_room_message_reply_handled_short_circuits(
    monkeypatch, mock_room, mock_event
):
    """Handled replies should not be relayed as normal messages."""
    mock_event.source = {
        "content": {"m.relates_to": {"m.in_reply_to": {"event_id": "orig"}}}
    }

    config = {
        "meshtastic": {
            "meshnet_name": "local_mesh",
            "message_interactions": {"reactions": False, "replies": True},
        },
        "matrix_rooms": [{"id": mock_room.room_id, "meshtastic_channel": 0}],
        "matrix": {"bot_user_id": TEST_BOT_USER_ID},
    }

    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms", config["matrix_rooms"], raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id",
        config["matrix"]["bot_user_id"],
        raising=False,
    )

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch("mmrelay.matrix_utils.handle_matrix_reply", AsyncMock(return_value=True)),
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_not_called()


async def test_on_room_message_remote_meshnet_empty_after_prefix_skips(
    monkeypatch, mock_room, mock_event
):
    """Remote meshnet messages should be skipped if only a prefix remains."""
    prefix = "[RemoteUser/remote]:"
    mock_event.body = prefix
    mock_event.source = {
        "content": {
            "body": prefix,
            "meshtastic_longname": "RemoteUser",
            "meshtastic_meshnet": "remote",
        }
    }

    config = {
        "meshtastic": {
            "meshnet_name": "local_mesh",
            "message_interactions": {"reactions": False, "replies": False},
        },
        "matrix_rooms": [{"id": mock_room.room_id, "meshtastic_channel": 0}],
        "matrix": {"bot_user_id": "@bot:matrix.org"},
    }

    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms", config["matrix_rooms"], raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id",
        config["matrix"]["bot_user_id"],
        raising=False,
    )

    await set_peer_content(
        mock_event,
        mock_room,
        config,
        message=prefix,
        longname="RemoteUser",
        shortname="RU",
        meshnet_name="remote",
        portnum=1,
    )
    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch("mmrelay.matrix_utils.get_matrix_prefix", return_value=prefix),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_not_called()
    mock_logger.warning.assert_any_call(
        "Remote meshnet message from %s had empty text after formatting; skipping relay",
        "remote",
    )


async def test_on_room_message_portnum_string_digits(
    monkeypatch, mock_room, mock_event, test_config
):
    """Numeric string portnum values should be handled without errors."""
    mock_event.source = {"content": {"body": "Message", "meshtastic_portnum": "123"}}

    test_config["meshtastic"]["broadcast_enabled"] = True

    class DummyInterface:
        def __init__(self):
            self.sendText = MagicMock()

    class DummyQueue:
        def get_queue_size(self):
            return 1

    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", test_config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"], raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id",
        test_config["matrix"]["bot_user_id"],
        raising=False,
    )

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils._get_meshtastic_interface_and_channel",
            AsyncMock(return_value=(DummyInterface(), 0)),
        ),
        patch("mmrelay.matrix_utils.get_message_queue", return_value=DummyQueue()),
        patch("mmrelay.matrix_utils.queue_message", return_value=True) as mock_queue,
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            AsyncMock(return_value="User"),
        ),
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue.assert_called_once()


async def test_on_room_message_no_meshtastic_interface_returns(
    monkeypatch, mock_room, mock_event, test_config
):
    """If Meshtastic connection fails, messages should not be queued."""
    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", test_config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"], raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id",
        test_config["matrix"]["bot_user_id"],
        raising=False,
    )

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils._get_meshtastic_interface_and_channel",
            AsyncMock(return_value=(None, None)),
        ),
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            AsyncMock(return_value="User"),
        ),
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_not_called()


async def test_on_room_message_broadcast_disabled_no_queue(
    monkeypatch, mock_room, mock_event, test_config
):
    """broadcast_enabled=False should avoid queueing messages."""
    test_config["meshtastic"]["broadcast_enabled"] = False

    class DummyInterface:
        def __init__(self):
            self.sendText = MagicMock()

    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", test_config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"], raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id",
        test_config["matrix"]["bot_user_id"],
        raising=False,
    )

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils._get_meshtastic_interface_and_channel",
            AsyncMock(return_value=(DummyInterface(), 0)),
        ),
        patch("mmrelay.matrix_utils.queue_message") as mock_queue_message,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            AsyncMock(return_value="User"),
        ),
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue_message.assert_not_called()
    assert any(
        "broadcast_enabled is False" in call.args[0]
        for call in mock_logger.debug.call_args_list
    )


async def test_on_room_message_queue_failure_logs_error(
    monkeypatch, mock_room, mock_event, test_config
):
    """Queue failures should log and stop processing."""
    test_config["meshtastic"]["broadcast_enabled"] = True

    class DummyInterface:
        def __init__(self):
            self.sendText = MagicMock()

    monkeypatch.setattr("mmrelay.matrix_utils.bot_start_time", 0, raising=False)
    monkeypatch.setattr("mmrelay.matrix_utils.config", test_config, raising=False)
    monkeypatch.setattr(
        "mmrelay.matrix_utils.matrix_rooms", test_config["matrix_rooms"], raising=False
    )
    monkeypatch.setattr(
        "mmrelay.matrix_utils.bot_user_id",
        test_config["matrix"]["bot_user_id"],
        raising=False,
    )

    with (
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils._get_meshtastic_interface_and_channel",
            AsyncMock(return_value=(DummyInterface(), 0)),
        ),
        patch("mmrelay.matrix_utils.queue_message", return_value=False) as mock_queue,
        patch("mmrelay.meshtastic_utils.logger") as mock_meshtastic_logger,
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            AsyncMock(return_value="User"),
        ),
    ):
        await on_room_message(mock_room, mock_event)

    mock_queue.assert_called_once()
    mock_meshtastic_logger.error.assert_any_call(
        "Failed to relay message to Meshtastic"
    )


async def test_on_room_message_creates_mapping_info():
    """on_room_message should build mapping info when storage is enabled."""
    room = MagicMock()
    room.room_id = "!room:matrix.org"

    event = MagicMock()
    event.sender = "@user:matrix.org"
    event.server_timestamp = 1234
    event.event_id = "$event123"
    event.body = "Hello"
    event.source = {"content": {"body": "Hello", "meshtastic_portnum": 1}}

    config = {
        "meshtastic": {"meshnet_name": "LocalMesh", "broadcast_enabled": True},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    mock_queue = MagicMock()
    mock_queue.get_queue_size.return_value = 1

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.matrix_rooms",
            [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
        ),
        patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
        patch("mmrelay.matrix_utils.bot_start_time", 0),
        patch(
            "mmrelay.matrix_utils.get_interaction_settings",
            return_value={"reactions": True, "replies": False},
        ),
        patch(
            "mmrelay.matrix_utils.get_user_display_name",
            new_callable=AsyncMock,
            return_value="User",
        ),
        patch("mmrelay.matrix_utils.message_storage_enabled", return_value=True),
        patch("mmrelay.plugin_loader.load_plugins", return_value=[]),
        patch(
            "mmrelay.matrix_utils._get_meshtastic_interface_and_channel",
            new_callable=AsyncMock,
            return_value=(MagicMock(), 0),
        ),
        patch("mmrelay.matrix_utils._get_msgs_to_keep_config", return_value=5),
        patch(
            "mmrelay.matrix_utils._create_mapping_info",
            return_value={"matrix_event_id": "$event123"},
        ) as mock_mapping,
        patch("mmrelay.matrix_utils.queue_message", return_value=True),
        patch("mmrelay.matrix_utils.get_message_queue", return_value=mock_queue),
    ):
        await on_room_message(room, event)

    mock_mapping.assert_called_once()
    args, _ = mock_mapping.call_args
    assert args[0] == "$event123"
