#!/usr/bin/env python3
"""
Focused tests for the telemetry plugin's fallback and failure notices.

Covers the two notice sites in the telemetry plugin's room-message handler:
the no-data fallback notice sent through ``send_matrix_message`` and the
direct ``room_send`` notice after a graph upload failure. Every notice is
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
from mmrelay.constants.messages import MSG_GRAPH_UPLOAD_FAILED
from mmrelay.matrix_utils import ImageUploadError
from mmrelay.plugins.telemetry_plugin import Plugin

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


class TestTelemetryPluginNotices:
    """Notice confirmation behavior for the telemetry plugin."""

    def setup_method(self):
        self.plugin = Plugin()
        self.plugin.logger = MagicMock()
        self.plugin.get_node_data = MagicMock(return_value=[])
        self.plugin.set_node_data = MagicMock()
        self.plugin.get_data = MagicMock(return_value=[])
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.send_room_image = AsyncMock()
        self.plugin.upload_image = AsyncMock()
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )

    def _graph_patches(self):
        """Patch the plotting stack so the graph path renders without deps."""
        mock_fig = MagicMock()
        mock_ax = MagicMock()
        mock_img = MagicMock()
        mock_img.mode = "RGBA"
        image_class = MagicMock()
        image_class.open.return_value.__enter__ = MagicMock(return_value=mock_img)
        image_class.open.return_value.__exit__ = MagicMock(return_value=False)
        return (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
            patch("mmrelay.plugins.telemetry_plugin.plt.xticks"),
            patch(
                "mmrelay.plugins.telemetry_plugin.plt.subplots",
                return_value=(mock_fig, mock_ax),
            ),
            patch("mmrelay.plugins.telemetry_plugin.Image", image_class),
        )

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_handle_room_message_node_no_data(self, _mock_send, mock_connect):
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "NodeX")
        )
        self.plugin.get_node_data.return_value = None
        self.plugin.send_matrix_message = AsyncMock()

        mock_matrix_client = MagicMock()
        mock_connect.return_value = mock_matrix_client

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel NodeX"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel NodeX"
                )
                assert result
                self.plugin.send_matrix_message.assert_awaited_once()
                assert (
                    "No telemetry data"
                    in self.plugin.send_matrix_message.call_args.args[1]
                )
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_node_no_data_notice_confirmed_response_stays_silent(
        self, _mock_send, mock_connect
    ):
        """A confirmed fallback notice logs nothing and is sent exactly once."""

        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "NodeX")
        )
        self.plugin.get_node_data.return_value = None
        self.plugin.send_matrix_message = AsyncMock(
            return_value=_confirmed_send("$telnotice", "!r")
        )
        mock_connect.return_value = MagicMock()

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel NodeX"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel NodeX"
                )
                assert result
                self.plugin.send_matrix_message.assert_awaited_once_with(
                    "!r",
                    "No telemetry data found for node 'NodeX'.",
                    formatted=False,
                )
                self.plugin.logger.warning.assert_not_called()
                self.plugin.logger.error.assert_not_called()
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_node_no_data_notice_unconfirmed_response_warns_once_without_retry(
        self, _mock_send, mock_connect
    ):
        """An unconfirmed fallback notice logs one sanitized warning, no retry."""

        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "NodeX")
        )
        self.plugin.get_node_data.return_value = None
        self.plugin.send_matrix_message = AsyncMock(
            return_value=RoomSendError("unavailable", status_code="M_UNKNOWN")
        )
        mock_connect.return_value = MagicMock()

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel NodeX"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel NodeX"
                )
                assert result
                self.plugin.send_matrix_message.assert_awaited_once_with(
                    "!r",
                    "No telemetry data found for node 'NodeX'.",
                    formatted=False,
                )
                assert self.plugin.logger.warning.call_count == 1
                warning_args = str(self.plugin.logger.warning.call_args.args)
                assert "!r" in warning_args
                assert "NodeX" not in warning_args  # notice body stays out
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_node_no_data_notice_refusal_adds_no_duplicate_log(
        self, _mock_send, mock_connect
    ):
        """A preflight refusal is already logged once; the caller adds nothing."""

        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "NodeX")
        )
        self.plugin.get_node_data.return_value = None
        # None is the preflight-refusal contract of send_matrix_message.
        self.plugin.send_matrix_message = AsyncMock(return_value=None)
        mock_connect.return_value = MagicMock()

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel NodeX"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel NodeX"
                )
                assert result
                self.plugin.send_matrix_message.assert_awaited_once_with(
                    "!r",
                    "No telemetry data found for node 'NodeX'.",
                    formatted=False,
                )
                self.plugin.logger.warning.assert_not_called()
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_handle_room_message_image_upload_error(self, mock_send, mock_connect):
        self.plugin.get_data.return_value = []

        mock_matrix_client = MagicMock()
        mock_matrix_client.room_send = AsyncMock()
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=False)}
        _confirm_plaintext(mock_matrix_client, "!r")
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_connect.return_value = mock_matrix_client
        mock_send.side_effect = ImageUploadError("fail")

        (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ) = self._graph_patches()

        with (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel"
                )
                assert result
                assert mock_matrix_client.room_send.await_count >= 1
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_upload_failure_notice_confirmed_response_stays_silent(
        self, mock_send, mock_connect
    ):
        """A confirmed upload-failure notice logs nothing and is sent once."""

        self.plugin.get_data.return_value = []

        mock_matrix_client = MagicMock()
        mock_matrix_client.room_send = AsyncMock(
            return_value=_confirmed_send("$telnotice", "!r")
        )
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=False)}
        _confirm_plaintext(mock_matrix_client, "!r")
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_connect.return_value = mock_matrix_client
        mock_send.side_effect = ImageUploadError("fail")

        (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ) = self._graph_patches()

        with (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel"
                )
                assert result
                assert mock_matrix_client.room_send.await_count == 1
                mock_matrix_client.room_send.assert_awaited_once_with(
                    room_id="!r",
                    message_type="m.room.message",
                    content={
                        "msgtype": "m.notice",
                        "body": MSG_GRAPH_UPLOAD_FAILED,
                    },
                    ignore_unverified_devices=True,
                )
                self.plugin.logger.warning.assert_not_called()
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_upload_failure_notice_unconfirmed_response_warns_once_without_retry(
        self, mock_send, mock_connect
    ):
        """An unconfirmed notice logs one sanitized warning and is never retried."""

        self.plugin.get_data.return_value = []

        mock_matrix_client = MagicMock()
        mock_matrix_client.room_send = AsyncMock(
            return_value=RoomSendError("unavailable", status_code="M_UNKNOWN")
        )
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=False)}
        _confirm_plaintext(mock_matrix_client, "!r")
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_connect.return_value = mock_matrix_client
        mock_send.side_effect = ImageUploadError("fail")

        (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ) = self._graph_patches()

        with (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel"
                )
                assert result
                assert mock_matrix_client.room_send.await_count == 1
                mock_matrix_client.room_send.assert_awaited_once_with(
                    room_id="!r",
                    message_type="m.room.message",
                    content={
                        "msgtype": "m.notice",
                        "body": MSG_GRAPH_UPLOAD_FAILED,
                    },
                    ignore_unverified_devices=True,
                )
                assert self.plugin.logger.warning.call_count == 1
                warning_args = str(self.plugin.logger.warning.call_args.args)
                assert "!r" in warning_args
                assert "upload failed" not in warning_args  # body stays out
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_telemetry_fallback_notice_fails_closed_without_olm(
        self, mock_send, mock_connect
    ):
        """An encrypted room without working E2EE must not receive the plaintext failure notice."""

        self.plugin.get_data.return_value = []

        mock_matrix_client = MagicMock()
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=True)}
        mock_matrix_client.e2ee_enabled = True
        mock_matrix_client.olm = None
        mock_matrix_client.room_send = AsyncMock()
        mock_connect.return_value = mock_matrix_client
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_send.side_effect = ImageUploadError("fail")

        (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ) = self._graph_patches()

        with (
            bot_id_patch,
            bot_name_patch,
            xticks_patch,
            subplots_patch,
            image_patch,
        ):

            async def run_test() -> None:
                room = MagicMock()
                room.room_id = "!r"
                event = MagicMock()
                event.body = "!batteryLevel"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel"
                )
                assert result
                mock_matrix_client.room_send.assert_not_awaited()
                self.plugin.send_matrix_reaction.assert_not_awaited()
                # The suppression keeps its single log; no unconfirmed warning
                # duplicates it because nothing was sent.
                self.plugin.logger.warning.assert_not_called()
                assert self.plugin.logger.error.call_count == 1
                assert "Suppressing telemetry failure notice" in str(
                    self.plugin.logger.error.call_args.args
                )

            asyncio.run(run_test())
