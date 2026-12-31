import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import aiohttp
import nio
import pytest

import mmrelay.matrix_utils
from mmrelay.matrix_utils import (
    NioLocalTransportError,
    _send_matrix_message_with_retry,
    matrix_relay,
)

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
async def test_relay_proves_missing_room_state_after_join_and_sends(
    mock_logger,
    mock_join_room,
    _mock_storage_enabled,
    mock_get_interactions,
    mock_connect_matrix,
):
    """A mapped room joined before the first sync is proven by state read and sent."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.e2ee_enabled = True
    mock_client.olm = object()
    mock_client.room_get_state_event = AsyncMock(
        return_value=_absent_encryption_event("!room:matrix.org")
    )
    mock_client.room_send = AsyncMock(return_value=_confirmed_send("$event123"))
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

    mock_join_room.assert_awaited_once()
    mock_client.room_get_state_event.assert_awaited_once_with(
        "!room:matrix.org", "m.room.encryption"
    )
    mock_client.room_send.assert_awaited_once()


@patch("mmrelay.matrix_utils.connect_matrix")
@patch("mmrelay.matrix_utils.get_interaction_settings")
@patch("mmrelay.matrix_utils.message_storage_enabled", return_value=False)
@patch("mmrelay.matrix_utils.join_matrix_room", new_callable=AsyncMock)
@patch("mmrelay.matrix_utils.logger")
async def test_relay_refuses_when_missing_room_state_is_unproven(
    mock_logger,
    mock_join_room,
    _mock_storage_enabled,
    mock_get_interactions,
    mock_connect_matrix,
):
    """A room the client cannot see still fails closed without typed state proof."""
    mock_get_interactions.return_value = {"reactions": False, "replies": False}

    mock_client = MagicMock()
    mock_client.rooms = {}
    mock_client.e2ee_enabled = True
    mock_client.olm = object()
    mock_client.room_get_state_event = AsyncMock(return_value=None)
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
