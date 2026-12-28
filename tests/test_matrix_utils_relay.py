import asyncio
import contextlib
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import nio
import pytest

import mmrelay.matrix_utils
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
from mmrelay.matrix_utils import (
    NioLocalTransportError,
    _send_matrix_message_with_retry,
    matrix_relay,
    on_room_message,
)
from tests.constants import (
    TEST_BOT_USER_ID,
    TEST_ROOM_ID,
)
from tests.matrix_peer_fixtures import set_peer_content

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("reset_matrix_utils_globals"),
]


class RoomSendError(nio.RoomSendError):
    """The suite's room-send error double carrying the real SDK field set.

    The in-process nio mock defines ``RoomSendError`` with only ``message``
    and ``status_code``; this subclass adds the fields the installed SDK's
    ``ErrorResponse`` parses — ``retry_after_ms``, ``soft_logout``,
    ``room_id``, and the keyword-only ``http_status`` — so classification
    tests construct real response shapes. Real-SDK parsing evidence,
    including an integer ``retry_after_ms`` beyond float range arriving as
    a Python ``int``, is proven separately by
    tests/test_matrix_sdk_contracts.py::test_real_sdk_parse_of_beyond_float_retry_after_reaches_callback.
    """

    def __init__(
        self,
        message: str = "Room send error",
        status_code: str | None = None,
        retry_after_ms: int | None = None,
        soft_logout: bool = False,
        room_id: str = "",
        *,
        http_status: int | None = None,
    ) -> None:
        super().__init__(message, status_code=status_code)
        self.retry_after_ms = retry_after_ms
        self.soft_logout = soft_logout
        self.room_id = room_id
        self.http_status = http_status


@pytest.mark.asyncio
async def test_send_matrix_message_with_retry_api_error_then_success():
    """A typed 5xx error retries once, then an accepted send is returned."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    error_response = RoomSendError(
        "API error", status_code="M_UNKNOWN", http_status=503
    )
    success_response = _confirmed_send("$event123")
    call_count = 0

    async def _room_send_side_effect(**kwargs):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            return error_response
        return success_response

    mock_client.room_send = _room_send_side_effect

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock),
        patch("mmrelay.matrix_utils.logger"),
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
            max_retries=3,
            base_delay=0.01,
            max_delay=0.1,
        )

    assert result is not None
    assert result.event_id == "$event123"
    assert call_count == 2


@pytest.mark.asyncio
async def test_send_matrix_message_with_retry_api_error_all_attempts():
    """A persistent typed 5xx error exhausts all four bounded attempts."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(
        return_value=RoomSendError(
            "persistent error", status_code="M_UNKNOWN", http_status=503
        )
    )

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock),
        patch("mmrelay.matrix_utils.logger"),
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
            max_retries=3,
            base_delay=0.01,
            max_delay=0.1,
        )

    assert result is None
    assert mock_client.room_send.await_count == 4


@pytest.mark.asyncio
async def test_matrix_relay_missing_meshnet_name_safe():
    mock_client = MagicMock()
    mock_room = MagicMock(encrypted=False)
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))

    config = {
        "meshtastic": {},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch(
            "mmrelay.matrix_utils.connect_matrix",
            new_callable=AsyncMock,
            return_value=mock_client,
        ),
        patch("mmrelay.matrix_utils.config", config),
        patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock),
        patch("mmrelay.matrix_utils.logger"),
        patch(
            "mmrelay.matrix_utils.get_interaction_settings",
            return_value={"reactions": False, "replies": False},
        ),
        patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False),
        patch("mmrelay.matrix_utils._get_msgs_to_keep_config", return_value=0),
        patch(
            "mmrelay.matrix_utils._escape_leading_prefix_for_markdown",
            return_value=("test", False),
        ),
        patch("mmrelay.matrix_utils.join_matrix_room", new_callable=AsyncMock),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="test",
            longname="A",
            shortname="B",
            meshnet_name="",
            portnum=1,
            meshtastic_id=123,
        )


@patch("mmrelay.matrix_utils.config", {"meshtastic": {"meshnet_name": "TestMesh"}})
@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled")
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_simple_message(
    _mock_logger, mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Test that a plain text message is relayed with m.text semantics and metadata."""

    mock_get_interactions.return_value = {"reactions": False, "replies": False}
    mock_storage_enabled.return_value = False

    mock_matrix_client = MagicMock()
    mock_matrix_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_matrix_client.room_send = AsyncMock(
        return_value=MagicMock(event_id="$event123")
    )
    mock_matrix_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_matrix_client
    mock_connect_matrix.return_value = mock_matrix_client

    await matrix_relay(
        room_id="!room:matrix.org",
        message="Hello Matrix",
        longname="Alice",
        shortname="A",
        meshnet_name="TestMesh",
        portnum=1,
    )

    mock_matrix_client.room_send.assert_called_once()
    kwargs = mock_matrix_client.room_send.call_args.kwargs
    assert kwargs["room_id"] == "!room:matrix.org"
    content = kwargs["content"]
    assert content["msgtype"] == "m.text"
    assert content["body"] == "Hello Matrix"
    assert content["formatted_body"] == "Hello Matrix"
    assert content["medre"]["metadata"]["bridge_context"]["source"]["native_facts"] == {
        "namespace": "meshtastic",
        "fields": {"portnum": 1, "meshnet_label": "TestMesh"},
    }


@patch("mmrelay.matrix_utils.config", {"meshtastic": {"meshnet_name": "TestMesh"}})
@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled")
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_emote_message(
    _mock_logger, mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """
    Test that an emote message is relayed to Matrix with the correct message type.
    Verifies that when the `emote` flag is set, the relayed message is sent as an `m.emote` type event to the specified Matrix room.
    """
    mock_get_interactions.return_value = {"reactions": False, "replies": False}
    mock_storage_enabled.return_value = False

    mock_matrix_client = MagicMock()
    mock_matrix_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_matrix_client.room_send = AsyncMock()
    mock_matrix_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_matrix_client
    mock_connect_matrix.return_value = mock_matrix_client

    mock_response = MagicMock()
    mock_response.event_id = "$event123"
    mock_matrix_client.room_send.return_value = mock_response

    await matrix_relay(
        room_id="!room:matrix.org",
        message="waves",
        longname="Alice",
        shortname="A",
        meshnet_name="TestMesh",
        portnum=1,
        emote=True,
    )

    mock_matrix_client.room_send.assert_called_once()
    call_args = mock_matrix_client.room_send.call_args
    content = call_args[1]["content"]
    assert content["msgtype"] == "m.emote"


@patch("mmrelay.matrix_utils.config", {"meshtastic": {"meshnet_name": "TestMesh"}})
@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled")
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_client_none(
    _mock_logger, mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """
    Test that `matrix_relay` returns early and logs an error if the Matrix client cannot be initialized.
    """
    mock_get_interactions.return_value = {"reactions": False, "replies": False}
    mock_storage_enabled.return_value = False

    mock_connect_matrix.return_value = None

    await matrix_relay(
        room_id="!room:matrix.org",
        message="Hello world",
        longname="Alice",
        shortname="A",
        meshnet_name="TestMesh",
        portnum=1,
    )

    _mock_logger.error.assert_called_with(
        "Matrix client initialization failed after 3 attempts. Message to room !room:matrix.org may be lost."
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_no_config_returns(mock_logger, mock_connect_matrix):
    """matrix_relay should return if config is missing."""
    mock_client = MagicMock()
    mock_client.room_send = AsyncMock()
    mock_connect_matrix.return_value = mock_client

    with patch("mmrelay.matrix_utils.config", None):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    mock_logger.error.assert_any_call(
        "No configuration available. Cannot relay message to Matrix."
    )
    mock_client.room_send.assert_not_called()


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_legacy_msg_map_warning(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Legacy db.msg_map configuration should log a warning."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "db": {"msg_map": {"msgs_to_keep": 10}},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    assert any(
        "Using 'db.msg_map' configuration (legacy)" in call.args[0]
        for call in mock_logger.warning.call_args_list
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_markdown_processing(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Markdown content should be rendered and cleaned before sending."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    fake_markdown = SimpleNamespace(markdown=lambda _text: "<strong>bold</strong>")
    clean_kwargs: dict = {}

    def fake_clean(raw_html, **kwargs):
        clean_kwargs.update(kwargs)
        return raw_html

    fake_nh3 = SimpleNamespace(clean=fake_clean)

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch.dict("sys.modules", {"markdown": fake_markdown, "nh3": fake_nh3}),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="**bold**",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    content = mock_client.room_send.call_args.kwargs["content"]
    assert content["formatted_body"] == "<strong>bold</strong>"
    assert content["body"] == "**bold**"
    assert clean_kwargs["tags"] == {
        "a",
        "b",
        "blockquote",
        "br",
        "code",
        "em",
        "i",
        "li",
        "ol",
        "p",
        "pre",
        "strong",
        "ul",
    }
    assert clean_kwargs["attributes"] == {"a": {"href"}}


@pytest.mark.parametrize("missing_module", ["markdown", "nh3"])
@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_importerror_fallback(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix, missing_module
):
    """Import errors (either markdown or nh3) should fall back to escaped HTML."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    import builtins

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == missing_module:
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch("builtins.__import__", side_effect=fake_import),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="<b>hi</b>",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    content = mock_client.room_send.call_args.kwargs["content"]
    assert content["formatted_body"] == "&lt;b&gt;hi&lt;/b&gt;"
    assert content["body"] == "<b>hi</b>"


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_reply_formatting(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Replies should include m.in_reply_to and mx-reply formatting."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_room = MagicMock()
    mock_room.encrypted = False
    mock_room.display_name = "Room"

    mock_client = MagicMock()
    mock_client.user_id = "@bot:matrix.org"
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.get_message_map_by_matrix_event_id",
            return_value=("mesh_id", "!room:matrix.org", "original", "TestMesh"),
        ),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Reply text",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            reply_to_event_id="$orig",
        )

    content = mock_client.room_send.call_args.kwargs["content"]
    assert content["m.relates_to"]["m.in_reply_to"]["event_id"] == "$orig"
    assert content["formatted_body"].startswith("<mx-reply>")
    assert "In reply to" in content["formatted_body"]
    assert (
        "https://matrix.to/#/!room:matrix.org/$orig?via=matrix.org"
        in content["formatted_body"]
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_never_quotes_reply_mapping_from_another_room(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """A stored mapping from another room must not leak its text or become a reply."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}
    mock_room = MagicMock(encrypted=False)
    mock_client = MagicMock()
    mock_client.user_id = "@bot:matrix.org"
    mock_client.rooms = {"!public:matrix.org": mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$sent"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!public:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client
    config = {
        "meshtastic": {"meshnet_name": "PublicMesh"},
        "matrix_rooms": [{"id": "!public:matrix.org", "meshtastic_channel": 0}],
    }
    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.get_message_map_by_matrix_event_id",
            return_value=(
                42,
                "!private:matrix.org",
                "private reply text",
                "PrivateMesh",
            ),
        ),
    ):
        await matrix_relay(
            room_id="!public:matrix.org",
            message="Public radio message",
            longname="Alice",
            shortname="A",
            meshnet_name="PublicMesh",
            portnum=1,
            reply_to_event_id="$private",
        )

    content = mock_client.room_send.call_args.kwargs["content"]
    assert content["body"] == "Public radio message"
    assert "m.relates_to" not in content
    assert "private reply text" not in str(content)
    assert "PrivateMesh" not in str(content)


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_reply_permalink_routes_domain_less_rooms(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Reply permalinks must carry via parameters for v12+ domain-less room IDs."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_room = MagicMock()
    mock_room.encrypted = False
    mock_room.display_name = "Room"

    domain_less_room = "!Ah4tQ7vZn9WkP2mXrB6yJc8sLd3FgUeH5iK1oN0pRwz"
    mock_client = MagicMock()
    mock_client.user_id = "@bot:matrix.org"
    mock_client.rooms = {domain_less_room: mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event(domain_less_room)
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": domain_less_room, "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.get_message_map_by_matrix_event_id",
            return_value=("mesh_id", domain_less_room, "original", "TestMesh"),
        ),
    ):
        await matrix_relay(
            room_id=domain_less_room,
            message="Reply text",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            reply_to_event_id="$orig",
        )

    content = mock_client.room_send.call_args.kwargs["content"]
    assert (
        f"https://matrix.to/#/{domain_less_room}/$orig?via=matrix.org"
        in content["formatted_body"]
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_reply_plain_text_not_html_escaped(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Reply plain body should contain raw original text, not HTML-escaped entities."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_room = MagicMock()
    mock_room.encrypted = False
    mock_room.display_name = "Room"

    mock_client = MagicMock()
    mock_client.user_id = "@bot:matrix.org"
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.get_message_map_by_matrix_event_id",
            return_value=(
                "mesh_id",
                "!room:matrix.org",
                "<b>bold & stuff</b>",
                "TestMesh",
            ),
        ),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Reply text",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            reply_to_event_id="$orig",
        )

    content = mock_client.room_send.call_args.kwargs["content"]
    assert "<b>bold & stuff</b>" in content["body"]
    assert "&lt;b&gt;bold &amp; stuff&lt;/b&gt;" not in content["body"]
    assert "&lt;b&gt;bold &amp; stuff&lt;/b&gt;" in content["formatted_body"]


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_e2ee_blocked(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Encrypted rooms refuse the send with a safe diagnostic when E2EE is disabled."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_room = MagicMock()
    mock_room.encrypted = True
    mock_room.display_name = "Secret"

    mock_client = MagicMock()
    mock_client.e2ee_enabled = False
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.room_send = AsyncMock()
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    mock_client.room_send.assert_not_called()
    refusal_logs = [
        call
        for call in mock_logger.error.call_args_list
        if call.args and "Refusing to send message to room" in str(call.args[0])
    ]
    assert refusal_logs
    assert "e2ee_unavailable" in str(refusal_logs[0].args)


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=True)
async def test_matrix_relay_store_and_prune_message_map(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Stored message mappings should be pruned when configured."""
    mock_get_interactions.return_value = {"reactions": True, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    # Only an accepted event id may be stored, so the send must look confirmed.
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "database": {"msg_map": {"msgs_to_keep": 1}},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.async_store_message_map", new_callable=AsyncMock
        ) as mock_store,
        patch(
            "mmrelay.matrix_utils.async_prune_message_map", new_callable=AsyncMock
        ) as mock_prune,
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            meshtastic_id=123,
        )

    mock_store.assert_awaited_once()
    mock_prune.assert_awaited_once_with(1)


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=True)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_store_failure_logs(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Storage errors should be logged and not raise."""
    mock_get_interactions.return_value = {"reactions": True, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    # Storage runs only for an accepted event id, so the send must look confirmed.
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "database": {"msg_map": {"msgs_to_keep": 1}},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.async_store_message_map",
            new_callable=AsyncMock,
            side_effect=Exception("store fail"),
        ),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            meshtastic_id=123,
        )

    assert any(
        "Error storing message map" in call.args[0]
        for call in mock_logger.error.call_args_list
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_reply_missing_mapping_logs_warning(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Missing reply mappings should warn but still send."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_room = MagicMock()
    mock_room.encrypted = False
    mock_room.display_name = "Room"

    mock_client = MagicMock()
    mock_client.user_id = "@bot:matrix.org"
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.get_message_map_by_matrix_event_id",
            return_value=None,
        ),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Reply text",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            reply_to_event_id="$missing",
        )

    mock_client.room_send.assert_called_once()
    assert any(
        "Could not find original message for reply_to_event_id" in call.args[0]
        for call in mock_logger.warning.call_args_list
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_send_timeout_logs_and_returns(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Timeouts during room_send should be logged with retry information and return."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_send = AsyncMock(side_effect=asyncio.TimeoutError)
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    mock_logger.exception.assert_any_call(
        "Timeout sending message to Matrix room !room:matrix.org after 4 attempts"
    )


@patch("mmrelay.matrix_utils.logger")
async def test_send_matrix_message_with_retry_reuses_tx_id_across_retries(_mock_logger):
    """Retry attempts must reuse one Matrix transaction ID to avoid duplicate sends."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    success_response = _confirmed_send("$event123")
    mock_client.room_send = AsyncMock(
        side_effect=[asyncio.TimeoutError(), asyncio.TimeoutError(), success_response]
    )

    with patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock):
        response = await _send_matrix_message_with_retry(
            matrix_client=mock_client,
            room_id="!room:matrix.org",
            content={"msgtype": "m.text", "body": "Hello Matrix"},
            max_retries=3,
            base_delay=0.01,
            max_delay=0.1,
        )

    assert response is success_response
    assert mock_client.room_send.await_count == 3
    tx_ids = [
        call.kwargs.get("tx_id") for call in mock_client.room_send.await_args_list
    ]
    assert len(set(tx_ids)) == 1
    assert isinstance(tx_ids[0], str)
    assert tx_ids[0].startswith("mmrelay-")


@pytest.mark.asyncio
async def test_send_matrix_message_with_retry_connection_error_then_success():
    """A raw dropped-connection error from room_send retries to an accepted send.

    With MMRelay's production ``max_timeouts=0`` the SDK re-raises the raw
    ``aiohttp.ClientConnectionError`` once its own retry limits are
    exhausted; the send loop must classify it as transient and redeliver
    under the same transaction id.
    """
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    success_response = _confirmed_send("$event123")
    mock_client.room_send = AsyncMock(
        side_effect=[
            aiohttp.ClientConnectionError("connection dropped"),
            success_response,
        ]
    )

    with patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock):
        response = await _send_matrix_message_with_retry(
            matrix_client=mock_client,
            room_id="!room:matrix.org",
            content={"msgtype": "m.text", "body": "Hello Matrix"},
            max_retries=3,
            base_delay=0.01,
            max_delay=0.1,
        )

    assert response is success_response
    assert mock_client.room_send.await_count == 2
    tx_ids = [
        call.kwargs.get("tx_id") for call in mock_client.room_send.await_args_list
    ]
    assert len(set(tx_ids)) == 1


@pytest.mark.asyncio
async def test_send_matrix_message_with_retry_server_disconnected_then_success():
    """The SDK's dropped-connection class retries to an accepted send.

    ``aiohttp.ServerDisconnectedError`` is the concrete error a closed
    connection surfaces as; it subclasses ``ClientConnectionError`` and
    must receive the same bounded retry under one transaction id.
    """
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    success_response = _confirmed_send("$event456")
    mock_client.room_send = AsyncMock(
        side_effect=[aiohttp.ServerDisconnectedError(), success_response]
    )

    with patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock):
        response = await _send_matrix_message_with_retry(
            matrix_client=mock_client,
            room_id="!room:matrix.org",
            content={"msgtype": "m.text", "body": "Hello Matrix"},
            max_retries=3,
            base_delay=0.01,
            max_delay=0.1,
        )

    assert response is success_response
    assert mock_client.room_send.await_count == 2
    tx_ids = [
        call.kwargs.get("tx_id") for call in mock_client.room_send.await_args_list
    ]
    assert len(set(tx_ids)) == 1


@pytest.mark.asyncio
async def test_send_matrix_message_with_retry_connection_error_exhausts_to_none():
    """Persistent dropped connections exhaust the bounded budget and return None."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(
        side_effect=aiohttp.ClientConnectionError("connection dropped")
    )

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock),
        patch("mmrelay.matrix_utils.logger"),
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
            max_retries=3,
            base_delay=0.01,
            max_delay=0.1,
        )

    assert result is None
    assert mock_client.room_send.await_count == 4


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_send_nio_error_logs_and_returns(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """NIO send errors should be logged and return."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_send = AsyncMock(side_effect=NioLocalTransportError("fail"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    assert any(
        "Error sending message to Matrix room" in call.args[0]
        for call in mock_logger.exception.call_args_list
    )


@pytest.mark.asyncio
async def test_matrix_relay_logs_unexpected_exception():
    """Unexpected errors in matrix_relay should be logged and not raised."""
    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.room_send = AsyncMock()

    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch("mmrelay.matrix_utils.connect_matrix", return_value=mock_client),
        patch(
            "mmrelay.matrix_utils.get_interaction_settings",
            return_value={"reactions": False, "replies": False},
        ),
        patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False),
        patch(
            "mmrelay.matrix_utils.join_matrix_room",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
        )

    mock_logger.exception.assert_called_once_with(
        "Error sending radio message to matrix room !room:matrix.org"
    )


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


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
async def test_matrix_relay_reply_permalink_escapes_event_query_and_via_server(
    _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Opaque event IDs must not inject another via parameter or HTML attribute."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}
    mock_room = MagicMock()
    mock_room.encrypted = False
    mock_room.display_name = "Room"
    mock_client = MagicMock()
    mock_client.user_id = "@bot:matrix.org:8448"
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.room_send = AsyncMock(return_value=MagicMock(event_id="$event123"))
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client
    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }
    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.get_message_map_by_matrix_event_id",
            return_value=("mesh_id", "!room:matrix.org", "original", "TestMesh"),
        ),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Reply text",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            reply_to_event_id="$orig?via=untrusted&other=1",
        )
    content = mock_client.room_send.call_args.kwargs["content"]
    assert (
        "https://matrix.to/#/!room:matrix.org/"
        "$orig%3Fvia%3Duntrusted%26other%3D1?via=matrix.org%3A8448"
        in content["formatted_body"]
    )
    assert 'via="untrusted"' not in content["formatted_body"]


def _absent_encryption_event(room_id):
    """Build the room-specific typed 404 the SDK returns for absent state."""
    response = nio.RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    return response


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_relay_fails_closed_without_olm_or_known_encryption(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Without olm and without a provable plaintext state, nothing is sent."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.e2ee_enabled = True
    mock_client.olm = None
    mock_client.room_send = AsyncMock()
    # A response that is not the typed 404 cannot authorize plaintext.
    mock_client.room_get_state_event = AsyncMock(
        return_value=SimpleNamespace(
            room_id="!room:matrix.org",
            status_code="M_UNKNOWN",
            http_status=503,
        )
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "mesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }
    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            "!room:matrix.org",
            "radio",
            "Long",
            "Short",
            "mesh",
            0,
        )

    mock_client.room_send.assert_not_awaited()


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.join_matrix_room", new_callable=AsyncMock)
@patch("mmrelay.matrix_utils.logger")
async def test_relay_fails_closed_when_room_unknown_after_join(
    mock_logger,
    mock_join_room,
    _mock_storage_enabled,
    mock_get_interactions,
    mock_connect_matrix,
):
    """A room the client cannot see, even right after joining, is never sent to."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.e2ee_enabled = True
    mock_client.olm = object()
    mock_client.room_send = AsyncMock()
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "mesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }
    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            "!room:matrix.org",
            "radio",
            "Long",
            "Short",
            "mesh",
            0,
        )

    mock_client.room_send.assert_not_awaited()
    mock_join_room.assert_awaited_once()


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_relay_fails_closed_when_server_contradicts_cached_plaintext(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """A cached plaintext flag contradicted by a server encryption event stops the send."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.e2ee_enabled = True
    mock_client.olm = object()
    mock_client.room_send = AsyncMock()
    mock_client.room_get_state_event = AsyncMock(
        return_value=SimpleNamespace(content={"algorithm": "m.megolm.v1.aes-sha2"})
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "mesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }
    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            "!room:matrix.org",
            "radio",
            "Long",
            "Short",
            "mesh",
            0,
        )

    mock_client.room_send.assert_not_awaited()


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=True)
@patch("mmrelay.matrix_utils.logger")
async def test_relay_refusal_returns_none_without_map_or_success_log(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """A preflight refusal returns None with no message map and no success log."""
    mock_get_interactions.return_value = {"reactions": True, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=True)}
    mock_client.e2ee_enabled = True
    mock_client.olm = None
    mock_client.room_send = AsyncMock()
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "mesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }
    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.async_store_message_map", new_callable=AsyncMock
        ) as mock_store,
        patch("mmrelay.matrix_utils.async_prune_message_map", new_callable=AsyncMock),
    ):
        result = await matrix_relay(
            "!room:matrix.org",
            "radio",
            "Long",
            "Short",
            "mesh",
            0,
            meshtastic_id=123,
        )

    assert result is None
    mock_client.room_send.assert_not_awaited()
    mock_store.assert_not_awaited()
    success_logs = [
        call
        for call in mock_logger.info.call_args_list
        if call.args and "Sent inbound radio message" in str(call.args[0])
    ]
    assert not success_logs


async def test_send_matrix_message_with_retry_returns_raw_sdk_response_after_proof():
    """When the proof passes, the raw SDK response object is returned unchanged."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.e2ee_enabled = True
    mock_client.olm = object()
    raw_response = _confirmed_send("$event123")
    mock_client.room_send = AsyncMock(return_value=raw_response)
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client

    result = await _send_matrix_message_with_retry(
        mock_client,
        "!room:matrix.org",
        {"msgtype": "m.text", "body": "hi"},
        max_retries=1,
        base_delay=0.01,
        max_delay=0.1,
    )

    assert result is raw_response
    assert mock_client.room_send.await_args.kwargs["ignore_unverified_devices"] is True


async def test_send_matrix_message_with_retry_refusal_returns_none():
    """An encrypted room without working E2EE refuses before any room_send."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=True)}
    mock_client.e2ee_enabled = True
    mock_client.olm = None
    mock_client.room_send = AsyncMock()
    mmrelay.matrix_utils.matrix_client = mock_client

    result = await _send_matrix_message_with_retry(
        mock_client,
        "!room:matrix.org",
        {"msgtype": "m.text", "body": "hi"},
        max_retries=1,
        base_delay=0.01,
        max_delay=0.1,
    )

    assert result is None
    mock_client.room_send.assert_not_awaited()


def _confirmed_send(event_id, room_id="!room:matrix.org", status=200):
    """Build a typed, confirmed room-send response the SDK returns on 2xx."""
    response = nio.RoomSendResponse(event_id, room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=True)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_maps_only_accepted_event_id_once(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """Only an accepted event id is logged as sent, mapped, and pruned — once."""
    mock_get_interactions.return_value = {"reactions": True, "replies": False}
    config = {
        "meshtastic": {"meshnet_name": "TestMesh"},
        "database": {"msg_map": {"msgs_to_keep": 1}},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }

    # A send whose first attempt timed out but whose retry carried the
    # accepted event id stores exactly one mapping row.
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_send = AsyncMock(
        side_effect=[asyncio.TimeoutError(), _confirmed_send("$retried-once")]
    )
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.async_store_message_map", new_callable=AsyncMock
        ) as mock_store,
        patch(
            "mmrelay.matrix_utils.async_prune_message_map", new_callable=AsyncMock
        ) as mock_prune,
        patch("mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock),
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            meshtastic_id=123,
        )

    mock_store.assert_awaited_once()
    assert mock_store.await_args.args[1] == "$retried-once"
    mock_prune.assert_awaited_once_with(1)

    # A success-shaped non-2xx body is unconfirmed: no map, no prune, and no
    # success log.
    phantom = _confirmed_send("$phantom", status=503)
    unconfirmed_client = MagicMock()
    unconfirmed_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    unconfirmed_client.room_send = AsyncMock(return_value=phantom)
    unconfirmed_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = unconfirmed_client
    mock_connect_matrix.return_value = unconfirmed_client
    mock_logger.reset_mock()

    with (
        patch("mmrelay.matrix_utils.config", config),
        patch(
            "mmrelay.matrix_utils.async_store_message_map", new_callable=AsyncMock
        ) as mock_store,
        patch(
            "mmrelay.matrix_utils.async_prune_message_map", new_callable=AsyncMock
        ) as mock_prune,
    ):
        await matrix_relay(
            room_id="!room:matrix.org",
            message="Hello Matrix",
            longname="Alice",
            shortname="A",
            meshnet_name="TestMesh",
            portnum=1,
            meshtastic_id=123,
        )

    mock_store.assert_not_awaited()
    mock_prune.assert_not_awaited()
    assert not any(
        "Sent inbound radio message" in str(call.args)
        for call in mock_logger.info.call_args_list
    )


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.logger")
async def test_matrix_relay_policy_refusal_logs_one_diagnostic_without_retry_claim(
    mock_logger, _mock_storage_enabled, mock_get_interactions, mock_connect_matrix
):
    """A policy refusal yields one refusal diagnostic and no retry-attempts claim."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=True)}
    mock_client.e2ee_enabled = True
    mock_client.olm = None
    mock_client.room_send = AsyncMock()
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_connect_matrix.return_value = mock_client

    config = {
        "meshtastic": {"meshnet_name": "mesh"},
        "matrix_rooms": [{"id": "!room:matrix.org", "meshtastic_channel": 0}],
    }
    with patch("mmrelay.matrix_utils.config", config):
        await matrix_relay(
            "!room:matrix.org",
            "radio",
            "Long",
            "Short",
            "mesh",
            0,
        )

    refusal_logs = [
        call
        for call in mock_logger.error.call_args_list
        if call.args and "Refusing to send message to room" in str(call.args[0])
    ]
    assert len(refusal_logs) == 1
    retry_claims = [
        call
        for call in mock_logger.error.call_args_list
        if call.args and "retry attempts" in str(call.args)
    ]
    assert not retry_claims
    mock_client.room_send.assert_not_awaited()


# ============================================================================
# Send retry classification, server cooldowns, and per-attempt authorization
# ============================================================================


sleep_calls: list[float] = []


async def _record_sleep(seconds: float = 0.0) -> None:
    """Stand in for asyncio.sleep, recording each requested delay."""
    sleep_calls.append(seconds)


async def sent_attempts(error: object) -> int:
    """Run one retry-loop call whose first attempt fails with ``error``.

    Any later attempt returns a confirmed send. The return value is the
    number of ``room_send`` awaits, and every retry sleep is recorded in
    ``sleep_calls``, which is cleared at the start of each call.
    """
    sleep_calls.clear()
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    responses = [error, _confirmed_send("$sent"), _confirmed_send("$sent")]

    async def _first_error_then_confirmed(**kwargs):
        return responses.pop(0) if responses else _confirmed_send("$sent")

    mock_client.room_send = AsyncMock(side_effect=_first_error_then_confirmed)
    with patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep):
        await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )
    return mock_client.room_send.await_count


async def test_definitive_and_unknown_stop_without_retry():
    assert (
        await sent_attempts(
            RoomSendError("denied", status_code="M_FORBIDDEN", http_status=403)
        )
        == 1
    )
    assert await sent_attempts(RoomSendError("unknown")) == 1


async def test_retry_after_is_honored_or_stopped():
    assert (
        await sent_attempts(
            RoomSendError(
                "slow",
                status_code="M_LIMIT_EXCEEDED",
                http_status=429,
                retry_after_ms=2500,
            )
        )
        == 2
    )
    assert sleep_calls == [2.5]
    assert (
        await sent_attempts(
            RoomSendError(
                "too long",
                status_code="M_LIMIT_EXCEEDED",
                http_status=429,
                retry_after_ms=40000,
            )
        )
        == 1
    )


async def test_typed_503_retries_reuses_tx_id_across_attempts():
    """A typed 503 retries to exhaustion on one stable transaction id."""
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(
        return_value=RoomSendError(
            "unavailable", status_code="M_UNKNOWN", http_status=503
        )
    )

    with patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 4
    tx_ids = [
        call.kwargs.get("tx_id") for call in mock_client.room_send.await_args_list
    ]
    assert len(set(tx_ids)) == 1
    assert isinstance(tx_ids[0], str)
    assert tx_ids[0].startswith("mmrelay-")


@pytest.mark.parametrize(
    "response",
    [
        _confirmed_send("$bad id"),
        _confirmed_send("$"),
        _confirmed_send("$event123", room_id="!foreign:matrix.org"),
        _confirmed_send("$event123", status=503),
    ],
    ids=["malformed-id-space", "bare-$", "foreign-room", "success-over-503"],
)
async def test_unconfirmed_success_shapes_stop_without_retry(response):
    """Invalid success-shaped results stop unconfirmed without replay.

    A 2xx response with a malformed event id, a response for a foreign
    room, and a success-shaped response over a 503 transport status are
    not `RoomSendError`, so none of them is retried as transient: the
    loop stops on the first attempt with one unconfirmed diagnostic.
    """
    sleep_calls.clear()
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(return_value=response)

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 1
    assert sleep_calls == []
    diagnostics = [
        call
        for call in mock_logger.error.call_args_list
        if call.args
        and "was not confirmed by the response; not retrying" in str(call.args[0])
    ]
    assert len(diagnostics) == 1
    assert "!room:matrix.org" in str(diagnostics[0].args)


async def test_retry_after_beyond_float_range_stops_without_sleep():
    """A non-negative integer cooldown without a float representation is over-cap."""
    huge = int("9" * 400)
    error = RoomSendError(
        "huge", status_code="M_LIMIT_EXCEEDED", http_status=429, retry_after_ms=huge
    )
    assert await sent_attempts(error) == 1
    assert sleep_calls == []


async def test_over_cap_cooldown_on_final_attempt_logs_diagnostic():
    """The over-cap cooldown diagnostic fires on the last attempt too.

    Attempts one to three return a 429 with a cooldown inside the retry
    cap and are honored exactly; the fourth attempt returns a 429 whose
    cooldown exceeds the cap, so the loop stops with the cap diagnostic,
    no sleep after it, and `None`.
    """
    sleep_calls.clear()
    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    honored = RoomSendError(
        "slow",
        status_code="M_LIMIT_EXCEEDED",
        http_status=429,
        retry_after_ms=2500,
    )
    over_cap = RoomSendError(
        "too long",
        status_code="M_LIMIT_EXCEEDED",
        http_status=429,
        retry_after_ms=40000,
    )
    responses = [honored, honored, honored, over_cap]

    async def _cooldown_sequence(**kwargs):
        return responses.pop(0)

    mock_client.room_send = AsyncMock(side_effect=_cooldown_sequence)

    with (
        patch("mmrelay.matrix_utils.asyncio.sleep", _record_sleep),
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 4
    assert sleep_calls == [2.5, 2.5, 2.5]
    cap_diagnostics = [
        call
        for call in mock_logger.error.call_args_list
        if call.args and "retry cap; not retrying" in str(call.args[0])
    ]
    assert len(cap_diagnostics) == 1
    assert "!room:matrix.org" in str(cap_diagnostics[0].args)


async def test_finite_retry_after_seconds_handles_beyond_float_int():
    """The helper is total for every retry_after_ms the SDK can produce.

    The error schema types ``retry_after_ms`` as an unbounded integer and
    ``ErrorResponse.from_dict`` passes it through unvalidated, so an
    integer literal beyond float range arrives as a Python ``int``. The
    helper must classify it as an over-cap delay without raising, and must
    decline negative, bool, and absent values. The real-SDK parse is
    proven by
    tests/test_matrix_sdk_contracts.py::test_real_sdk_parse_of_beyond_float_retry_after_reaches_callback.
    """
    from mmrelay.matrix.relay import _finite_retry_after_seconds

    huge = int("9" * 400)
    beyond_float = RoomSendError(
        "huge", status_code="M_LIMIT_EXCEEDED", http_status=429, retry_after_ms=huge
    )
    delay = _finite_retry_after_seconds(beyond_float)
    assert delay is not None
    assert delay > 30.0
    assert _finite_retry_after_seconds(RoomSendError("plain")) is None
    assert (
        _finite_retry_after_seconds(
            RoomSendError("neg", status_code="M_LIMIT_EXCEEDED", retry_after_ms=-1)
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError("flag", status_code="M_LIMIT_EXCEEDED", retry_after_ms=True)
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError(
                "nan", status_code="M_LIMIT_EXCEEDED", retry_after_ms=float("nan")
            )
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError(
                "inf", status_code="M_LIMIT_EXCEEDED", retry_after_ms=float("inf")
            )
        )
        is None
    )
    assert (
        _finite_retry_after_seconds(
            RoomSendError("zero", status_code="M_LIMIT_EXCEEDED", retry_after_ms=0)
        )
        == 0.0
    )


async def test_room_send_failure_kind_maps_status_and_errcode_evidence():
    """Hard status evidence classifies first; errcode only without a status."""
    from mmrelay.matrix.relay import _room_send_failure_kind

    assert (
        _room_send_failure_kind(
            RoomSendError("slow", status_code="M_LIMIT_EXCEEDED", http_status=429)
        )
        == "transient"
    )
    assert (
        _room_send_failure_kind(
            RoomSendError("down", status_code="M_UNKNOWN", http_status=503)
        )
        == "transient"
    )
    assert (
        _room_send_failure_kind(
            RoomSendError("denied", status_code="M_FORBIDDEN", http_status=403)
        )
        == "definitive"
    )
    assert (
        _room_send_failure_kind(RoomSendError("denied", status_code="M_FORBIDDEN"))
        == "definitive"
    )
    assert _room_send_failure_kind(RoomSendError("mystery")) == "unknown"

    conflicting = RoomSendError(
        "conflict", status_code="M_LIMIT_EXCEEDED", http_status=429
    )
    conflicting.transport_response = SimpleNamespace(status=503)
    assert _room_send_failure_kind(conflicting) != "transient"


async def test_protocol_error_stops_without_retry_or_sleep():
    """A pre-handoff protocol error can never succeed on retry."""

    class _FakeLocalProtocolError(Exception):
        pass

    mock_client = MagicMock()
    mock_client.rooms = {"!room:matrix.org": MagicMock(encrypted=False)}
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client
    mock_client.room_send = AsyncMock(
        side_effect=_FakeLocalProtocolError("bug in request")
    )

    with (
        patch("mmrelay.matrix_utils.NioLocalProtocolError", _FakeLocalProtocolError),
        patch(
            "mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock
        ) as mock_sleep,
        patch("mmrelay.matrix_utils.logger") as mock_logger,
    ):
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 1
    mock_sleep.assert_not_awaited()
    diagnostics = " | ".join(
        str(call.args) for call in mock_logger.error.call_args_list
    )
    assert "!room:matrix.org" in diagnostics
    assert "_FakeLocalProtocolError" in diagnostics
    assert "bug in request" not in diagnostics


async def test_state_change_between_attempts_stops_before_next_send():
    """A B1 state flip between attempts stops the loop before the next send.

    The first attempt times out and the room flips to encrypted while E2EE
    is unavailable, so the recheck before the second attempt refuses: the
    loop stops with exactly one ``room_send`` await and no sleep beyond the
    single backoff that separated the attempts.
    """
    mock_client = MagicMock()
    mock_room = MagicMock(encrypted=False)
    mock_client.rooms = {"!room:matrix.org": mock_room}
    mock_client.e2ee_enabled = False
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mmrelay.matrix_utils.matrix_client = mock_client

    async def _timeout_then_flip(**kwargs):
        mock_room.encrypted = True
        raise asyncio.TimeoutError()

    mock_client.room_send = AsyncMock(side_effect=_timeout_then_flip)

    with patch(
        "mmrelay.matrix_utils.asyncio.sleep", new_callable=AsyncMock
    ) as mock_sleep:
        result = await _send_matrix_message_with_retry(
            mock_client,
            "!room:matrix.org",
            {"msgtype": "m.text", "body": "hi"},
        )

    assert result is None
    assert mock_client.room_send.await_count == 1
    assert mock_sleep.await_count == 1
