#!/usr/bin/env python3
"""
Focused tests for the map plugin's fallback and failure notices.

Covers the two notice sites in the map plugin's room-message handler: the
no-location fallback notice sent through ``send_matrix_message`` and the
direct ``room_send`` notice after an image upload failure. Every notice is
best effort exactly once: a confirmed response stays silent, an unconfirmed
one logs a single sanitized warning with no retry, and a preflight refusal
keeps its existing single log without a duplicate. The cross-mark failure
reaction is unaffected either way and never reports delivery.
"""

import asyncio
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nio import RoomGetStateEventError, RoomSendError, RoomSendResponse

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import mmrelay.matrix_utils
from mmrelay.matrix_utils import ImageUploadError
from mmrelay.plugins.map_plugin import Plugin
from tests.constants import TEST_LAT_SF, TEST_LON_SF

pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")


def _confirm_plaintext(client, room_id):
    response = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    client.room_get_state_event = AsyncMock(return_value=response)


def _confirmed_send(event_id, room_id, status=200):
    """Build a typed, confirmed room-send response the SDK returns on 2xx."""
    response = RoomSendResponse(event_id, room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


def _map_nodes_with_location():
    return {
        "!nodeid": {
            "user": {"shortName": "Test"},
            "position": {
                "latitude": TEST_LAT_SF,
                "longitude": TEST_LON_SF,
                "precisionBits": 12,
            },
        }
    }


class TestMapPluginNotices:
    """Notice confirmation behavior for the map plugin."""

    def setup_method(self):
        self.plugin = Plugin()
        self.plugin.logger = MagicMock()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.config = {
            "zoom": 10,
            "image_width": 800,
            "image_height": 600,
            "anonymize": True,
            "radius": 2000,
        }

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_no_locations(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """A friendly notice is sent when no nodes contain location data."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {"node1": {"user": {"shortName": "n1"}}}
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            self.plugin.send_matrix_message = AsyncMock()

            with patch.dict(os.environ, {}, clear=True):
                with patch.object(self.plugin, "matches", return_value=True):
                    result = await self.plugin.handle_room_message(
                        mock_room, mock_event, "!map"
                    )

            assert result
            self.plugin.send_matrix_message.assert_awaited_once()
            mock_get_map.assert_not_called()
            _mock_send_image.assert_not_called()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_no_locations_notice_confirmed_response_stays_silent(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        _mock_get_map,
        _mock_send_image,
    ):
        """A confirmed fallback notice logs nothing and is sent exactly once."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_connect_matrix.return_value = MagicMock()

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {"node1": {"user": {"shortName": "n1"}}}
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            self.plugin.send_matrix_message = AsyncMock(
                return_value=_confirmed_send("$mapfallback", "!test:example.com")
            )

            with patch.dict(os.environ, {}, clear=True):
                with patch.object(self.plugin, "matches", return_value=True):
                    result = await self.plugin.handle_room_message(
                        mock_room, mock_event, "!map"
                    )

            assert result
            assert self.plugin.send_matrix_message.await_count == 1
            self.plugin.logger.warning.assert_not_called()
            self.plugin.logger.error.assert_not_called()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_no_locations_notice_unconfirmed_response_warns_once_without_retry(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        _mock_get_map,
        _mock_send_image,
    ):
        """An unconfirmed fallback notice logs one sanitized warning, no retry."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_connect_matrix.return_value = MagicMock()

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {"node1": {"user": {"shortName": "n1"}}}
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            self.plugin.send_matrix_message = AsyncMock(
                return_value=RoomSendError("unavailable", status_code="M_UNKNOWN")
            )

            with patch.dict(os.environ, {}, clear=True):
                with patch.object(self.plugin, "matches", return_value=True):
                    result = await self.plugin.handle_room_message(
                        mock_room, mock_event, "!map"
                    )

            assert result
            assert self.plugin.send_matrix_message.await_count == 1
            assert self.plugin.logger.warning.call_count == 1
            warning_args = str(self.plugin.logger.warning.call_args.args)
            assert "!test:example.com" in warning_args
            assert "location data" not in warning_args  # notice body stays out
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_no_locations_notice_refusal_adds_no_duplicate_log(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        _mock_get_map,
        _mock_send_image,
    ):
        """A preflight refusal is already logged once; the caller adds nothing."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_connect_matrix.return_value = MagicMock()

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {"node1": {"user": {"shortName": "n1"}}}
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            # None is the preflight-refusal contract of send_matrix_message.
            self.plugin.send_matrix_message = AsyncMock(return_value=None)

            with patch.dict(os.environ, {}, clear=True):
                with patch.object(self.plugin, "matches", return_value=True):
                    result = await self.plugin.handle_room_message(
                        mock_room, mock_event, "!map"
                    )

            assert result
            assert self.plugin.send_matrix_message.await_count == 1
            self.plugin.logger.warning.assert_not_called()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_image_upload_error(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        mock_send_image,
    ):
        """Image upload errors send a notice and return True."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            # The fallback notice now requires a proven plaintext room on the
            # active client before it may be sent.
            mock_matrix_client.rooms = {
                "!test:example.com": SimpleNamespace(encrypted=False)
            }
            _confirm_plaintext(mock_matrix_client, "!test:example.com")
            mmrelay.matrix_utils.matrix_client = mock_matrix_client
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = _map_nodes_with_location()
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client
            mock_get_map.return_value = MagicMock()
            mock_send_image.side_effect = ImageUploadError("upload failed")

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            assert mock_matrix_client.room_send.await_count >= 1
            calls = mock_matrix_client.room_send.call_args_list
            error_call = next(
                (
                    c
                    for c in calls
                    if "failed" in c.kwargs.get("content", {}).get("body", "").lower()
                ),
                None,
            )
            assert error_call is not None
            assert error_call.kwargs["room_id"] == mock_room.room_id
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_upload_failure_notice_confirmed_response_stays_silent(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        mock_send_image,
    ):
        """A confirmed upload-failure notice logs nothing and is sent once."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock(
                return_value=_confirmed_send("$mapnotice", "!test:example.com")
            )
            mock_matrix_client.rooms = {
                "!test:example.com": SimpleNamespace(encrypted=False)
            }
            _confirm_plaintext(mock_matrix_client, "!test:example.com")
            mmrelay.matrix_utils.matrix_client = mock_matrix_client
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = _map_nodes_with_location()
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client
            mock_get_map.return_value = MagicMock()
            mock_send_image.side_effect = ImageUploadError("upload failed")

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            assert mock_matrix_client.room_send.await_count == 1
            self.plugin.logger.warning.assert_not_called()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_upload_failure_notice_unconfirmed_response_warns_once_without_retry(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        mock_send_image,
    ):
        """An unconfirmed notice logs one sanitized warning and is never retried."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock(
                return_value=RoomSendError("unavailable", status_code="M_UNKNOWN")
            )
            mock_matrix_client.rooms = {
                "!test:example.com": SimpleNamespace(encrypted=False)
            }
            _confirm_plaintext(mock_matrix_client, "!test:example.com")
            mmrelay.matrix_utils.matrix_client = mock_matrix_client
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = _map_nodes_with_location()
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client
            mock_get_map.return_value = MagicMock()
            mock_send_image.side_effect = ImageUploadError("upload failed")

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            assert mock_matrix_client.room_send.await_count == 1
            assert self.plugin.logger.warning.call_count == 1
            warning_args = str(self.plugin.logger.warning.call_args.args)
            assert "!test:example.com" in warning_args
            assert "Image upload failed" not in warning_args  # body stays out
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_map_fallback_notice_fails_closed_without_olm(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        mock_send_image,
    ):
        """An encrypted room without working E2EE must not receive the plaintext failure notice."""

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.rooms = {
                "!test:example.com": SimpleNamespace(encrypted=True)
            }
            mock_matrix_client.e2ee_enabled = True
            mock_matrix_client.olm = None
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client
            mmrelay.matrix_utils.matrix_client = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = _map_nodes_with_location()
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client
            mock_get_map.return_value = MagicMock()
            mock_send_image.side_effect = ImageUploadError("upload failed")

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            mock_matrix_client.room_send.assert_not_awaited()
            self.plugin.send_matrix_reaction.assert_not_awaited()
            # The suppression keeps its single log; no unconfirmed warning
            # duplicates it because nothing was sent.
            self.plugin.logger.warning.assert_not_called()
            assert self.plugin.logger.error.call_count == 1
            assert "Suppressing map failure notice" in str(
                self.plugin.logger.error.call_args.args
            )

        asyncio.run(run_test())
