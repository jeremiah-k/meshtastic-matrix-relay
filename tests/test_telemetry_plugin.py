#!/usr/bin/env python3
"""
Test suite for the MMRelay telemetry plugin.

Tests the telemetry data collection and graphing functionality including:
- Telemetry data processing and storage
- Time period generation
- Matrix command handling
- Graph generation and image upload
- Device metrics parsing
"""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from nio import RoomGetStateEventError

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import mmrelay.matrix_utils
from mmrelay.constants.formats import TEXT_MESSAGE_APP
from mmrelay.plugins.telemetry_plugin import Plugin


def _confirm_plaintext(client, room_id):
    response = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    client.room_get_state_event = AsyncMock(return_value=response)


pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")


class TestTelemetryPlugin:
    """Test cases for the telemetry plugin."""

    def setup_method(self):
        """
        Initializes the test environment by creating a Plugin instance and mocking its logger, database operations, and Matrix client methods.
        """
        self.plugin = Plugin()
        self.plugin.logger = MagicMock()

        # Mock database operations
        self.plugin.get_node_data = MagicMock(return_value=[])
        self.plugin.set_node_data = MagicMock()
        self.plugin.get_data = MagicMock(return_value=[])

        # Mock Matrix client methods
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.send_room_image = AsyncMock()
        self.plugin.upload_image = AsyncMock()
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)

    def test_plugin_name(self):
        """
        Test that the plugin's name attribute is set to "telemetry".
        """
        assert self.plugin.plugin_name == "telemetry"

    def test_max_data_rows_per_node(self):
        """
        Verify that the plugin's maximum number of data rows per node is set to 50.
        """
        assert self.plugin.max_data_rows_per_node == 50

    def test_commands(self):
        """
        Test that the plugin's commands method returns the expected list of telemetry commands.
        """
        commands = self.plugin.commands()
        expected = ["batteryLevel", "voltage", "airUtilTx"]
        assert commands == expected

    def test_description(self):
        """
        Verify that the plugin's description method returns the expected summary string.
        """
        description = self.plugin.description
        assert description == "Graph of avg Mesh telemetry value for last 12 hours"

    def test_get_matrix_commands(self):
        """
        Test that the plugin's get_matrix_commands method returns the expected list of Matrix commands.
        """
        commands = self.plugin.get_matrix_commands()
        expected = ["batteryLevel", "voltage", "airUtilTx"]
        assert commands == expected

    def test_get_mesh_commands(self):
        """
        Test that the plugin's get_mesh_commands method returns an empty list.
        """
        commands = self.plugin.get_mesh_commands()
        assert commands == []

    def test_generate_timeperiods_default(self):
        """
        Test that the default time period generation produces 13 hourly intervals spanning the last 12 hours.

        Verifies that the intervals start 12 hours before the mocked current time, end at the current time, and are spaced one hour apart.
        """
        with patch("mmrelay.plugins.telemetry_plugin.datetime") as mock_datetime:
            # Mock current time
            mock_now = datetime(2024, 1, 15, 12, 0, 0)
            mock_datetime.now.return_value = mock_now
            mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)

            intervals = self.plugin._generate_timeperiods()

            # Should have 13 intervals (12 hours + 1 for end time)
            assert len(intervals) == 13

            # First interval should be 12 hours ago
            expected_start = mock_now - timedelta(hours=12)
            assert intervals[0] == expected_start

            # Last interval should be current time
            assert intervals[-1] == mock_now

            # Each interval should be 1 hour apart
            for i in range(len(intervals) - 1):
                diff = intervals[i + 1] - intervals[i]
                assert diff == timedelta(hours=1)

    def test_generate_timeperiods_custom_hours(self):
        """
        Test that custom hour intervals are correctly generated for time period calculations.

        Verifies that the plugin's `_generate_timeperiods` method produces the expected number of intervals and correct start time when a custom hour range is specified.
        """
        with patch("mmrelay.plugins.telemetry_plugin.datetime") as mock_datetime:
            mock_now = datetime(2024, 1, 15, 12, 0, 0)
            mock_datetime.now.return_value = mock_now
            mock_datetime.side_effect = lambda *args, **kw: datetime(*args, **kw)

            intervals = self.plugin._generate_timeperiods(hours=6)

            # Should have 7 intervals (6 hours + 1 for end time)
            assert len(intervals) == 7

            # First interval should be 6 hours ago
            expected_start = mock_now - timedelta(hours=6)
            assert intervals[0] == expected_start

    def test_handle_meshtastic_message_valid_telemetry(self):
        """
        Test that a valid telemetry Meshtastic message is processed and stored correctly.

        Verifies that the plugin extracts telemetry metrics from a properly formatted message, stores the data with expected fields and values, and does not relay the message to Matrix.
        """
        packet = {
            "fromId": "!12345678",
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": 1642248000,  # Unix timestamp
                    "deviceMetrics": {
                        "batteryLevel": 85,
                        "voltage": 4.2,
                        "airUtilTx": 12.5,
                    },
                },
            },
        }

        async def run_test() -> None:
            """
            Asynchronously tests that a valid telemetry message is processed and stored correctly by the plugin.

            Verifies that the plugin does not relay the message to Matrix, stores telemetry data with the expected structure and values, and associates the data with the correct node.
            """
            result = await self.plugin.handle_meshtastic_message(
                packet, "formatted_message", "longname", "meshnet_name"
            )

            # Should return False (doesn't relay to Matrix)
            assert not result

            # Should store telemetry data
            self.plugin.set_node_data.assert_called_once()
            call_args = self.plugin.set_node_data.call_args
            assert call_args.kwargs["meshtastic_id"] == "!12345678"

            # Check stored data structure
            stored_data = call_args.kwargs["node_data"]
            assert len(stored_data) == 1
            assert stored_data[0]["time"] == 1642248000
            assert stored_data[0]["batteryLevel"] == 85
            assert stored_data[0]["voltage"] == 4.2
            assert stored_data[0]["airUtilTx"] == 12.5

        import asyncio

        asyncio.run(run_test())

    def test_handle_meshtastic_message_partial_metrics(self):
        """
        Validate handling of a Meshtastic telemetry packet with partial deviceMetrics.

        Asserts that handle_meshtastic_message does not trigger a Matrix relay, calls set_node_data with the node's telemetry list, stores present metric values (e.g., `batteryLevel`), and records missing metrics (`voltage`, `airUtilTx`) as `None` to preserve data integrity.
        """
        packet = {
            "fromId": "!12345678",
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": 1642248000,
                    "deviceMetrics": {
                        "batteryLevel": 75
                        # Missing voltage and airUtilTx
                    },
                },
            },
        }

        async def run_test() -> None:
            """
            Asynchronously tests handling of a Meshtastic telemetry message with partial device metrics, verifying that missing metrics are stored as None to preserve data integrity.
            """
            result = await self.plugin.handle_meshtastic_message(
                packet, "formatted_message", "longname", "meshnet_name"
            )

            assert not result

            # Check stored data has None for missing metrics (data integrity fix)
            call_args = self.plugin.set_node_data.call_args
            stored_data = call_args.kwargs["node_data"]
            assert stored_data[0]["batteryLevel"] == 75
            assert stored_data[0]["voltage"] is None  # Missing field stored as None
            assert stored_data[0]["airUtilTx"] is None  # Missing field stored as None

        import asyncio

        asyncio.run(run_test())

    def test_handle_meshtastic_message_non_telemetry(self):
        """
        Tests that a non-telemetry Meshtastic message is ignored by the plugin and does not result in data storage.
        """
        packet = {
            "fromId": "!12345678",
            "decoded": {"portnum": TEXT_MESSAGE_APP, "text": "Hello world"},
        }

        async def run_test() -> None:
            """
            Verify the plugin ignores a non-telemetry Meshtastic packet.

            Asserts that handle_meshtastic_message returns False and that no node data is stored (set_node_data is not called).
            """
            result = await self.plugin.handle_meshtastic_message(
                packet, "formatted_message", "longname", "meshnet_name"
            )

            # Should return False (not processed)
            assert not result

            # Should not store any data
            self.plugin.set_node_data.assert_not_called()

        import asyncio

        asyncio.run(run_test())

    def test_handle_meshtastic_message_missing_device_metrics(self):
        """
        Test that a telemetry message missing device metrics is ignored and no data is stored.
        """
        packet = {
            "fromId": "!12345678",
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": 1642248000
                    # Missing deviceMetrics
                },
            },
        }

        async def run_test() -> None:
            """
            Verify that a telemetry packet missing deviceMetrics is ignored by the plugin.

            Calls handle_meshtastic_message with a telemetry packet lacking deviceMetrics and asserts it returns False and does not call set_node_data.
            """
            result = await self.plugin.handle_meshtastic_message(
                packet, "formatted_message", "longname", "meshnet_name"
            )

            # Should return False (not processed)
            assert not result

            # Should not store any data
            self.plugin.set_node_data.assert_not_called()

        import asyncio

        asyncio.run(run_test())

    def test_handle_meshtastic_message_missing_from_id(self):
        """Telemetry packets without fromId should be ignored without raising."""
        packet = {
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": 1642248000,
                    "deviceMetrics": {"batteryLevel": 80},
                },
            }
        }

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message(
                packet, "formatted_message", "longname", "meshnet_name"
            )

            assert not result
            self.plugin.get_node_data.assert_not_called()
            self.plugin.set_node_data.assert_not_called()

        import asyncio

        asyncio.run(run_test())

    def test_handle_meshtastic_message_non_dict_decoded(self):
        """Non-dict decoded should return False immediately."""

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message(
                {"decoded": "not_a_dict"}, "f", "l", "m"
            )
            assert not result

        asyncio.run(run_test())

    def test_handle_meshtastic_message_no_decoded(self):
        """Packet with no decoded key should return False."""

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message({}, "f", "l", "m")
            assert not result

        asyncio.run(run_test())

    def test_handle_meshtastic_message_non_finite_time(self):
        """Non-finite telemetry time should fall back to rxTime."""
        packet = {
            "fromId": "!node1",
            "rxTime": 9999,
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": float("inf"),
                    "deviceMetrics": {"batteryLevel": 50},
                },
            },
        }

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message(packet, "f", "l", "m")
            assert not result
            stored = self.plugin.set_node_data.call_args.kwargs["node_data"]
            assert stored[0]["time"] == 9999

        asyncio.run(run_test())

    def test_handle_meshtastic_message_string_time(self):
        """String telemetry time should fall back to rxTime."""
        packet = {
            "fromId": "!node1",
            "rxTime": 5555,
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": "not_a_number",
                    "deviceMetrics": {"batteryLevel": 60},
                },
            },
        }

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message(packet, "f", "l", "m")
            assert not result
            stored = self.plugin.set_node_data.call_args.kwargs["node_data"]
            assert stored[0]["time"] == 5555

        asyncio.run(run_test())

    def test_handle_meshtastic_message_existing_data_list(self):
        """Should append to existing list of telemetry data."""
        self.plugin.get_node_data.return_value = [{"time": 100, "batteryLevel": 70}]

        packet = {
            "fromId": "!node1",
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": 200,
                    "deviceMetrics": {"batteryLevel": 80},
                },
            },
        }

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message(packet, "f", "l", "m")
            assert not result
            stored = self.plugin.set_node_data.call_args.kwargs["node_data"]
            assert len(stored) == 2

        asyncio.run(run_test())

    def test_handle_meshtastic_message_existing_data_non_list(self):
        """Should wrap non-list existing data into a list and append."""
        self.plugin.get_node_data.return_value = {"time": 100, "batteryLevel": 70}

        packet = {
            "fromId": "!node1",
            "decoded": {
                "portnum": "TELEMETRY_APP",
                "telemetry": {
                    "time": 200,
                    "deviceMetrics": {"batteryLevel": 80},
                },
            },
        }

        async def run_test() -> None:
            result = await self.plugin.handle_meshtastic_message(packet, "f", "l", "m")
            assert not result
            stored = self.plugin.set_node_data.call_args.kwargs["node_data"]
            assert len(stored) == 2

        asyncio.run(run_test())

    def test_matches_with_valid_command(self):
        """
        Test that the matches method returns True when a valid telemetry command is present in the event.

        Verifies that a valid leading telemetry command matches.
        """
        event = MagicMock()
        event.body = "!batteryLevel"
        event.source = {"content": {"formatted_body": ""}}
        result = self.plugin.matches(event)

        assert result

    def test_matches_with_no_command(self):
        """
        Test that the matches method returns False when no commands match the event.

        Verifies that non-command text does not match.
        """
        event = MagicMock()
        event.body = "hello there"
        event.source = {"content": {"formatted_body": ""}}
        result = self.plugin.matches(event)

        assert not result

    def test_handle_room_message_no_match(self):
        """
        Test that handle_room_message returns False when the event does not match any command.

        Verifies that the matches method is called once with the event and that no further processing occurs when there is no command match.
        """
        self.plugin.matches = MagicMock(return_value=False)

        room = MagicMock()
        event = MagicMock()

        async def run_test() -> None:
            """
            Asynchronously tests that handling a room message returns False and verifies that the matches method is called once with the event.
            """
            result = await self.plugin.handle_room_message(room, event, "full_message")
            assert not result
            self.plugin.matches.assert_called_once_with(event)

        import asyncio

        asyncio.run(run_test())

    def test_handle_room_message_invalid_regex(self):
        """
        Test that handle_room_message returns False when given a message with an invalid command format.
        """
        self.plugin.matches = MagicMock(return_value=True)

        room = MagicMock()
        event = MagicMock()
        full_message = "some invalid message format"
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestBot"),
        ):

            async def run_test() -> None:
                """
                Runs the test for handling a Matrix room message and asserts that the result is False.
                """
                result = await self.plugin.handle_room_message(
                    room, event, full_message
                )
                assert not result

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    @patch("mmrelay.plugins.telemetry_plugin.plt.xticks")
    @patch("mmrelay.plugins.telemetry_plugin.plt.subplots")
    def test_handle_room_message_valid_command_no_node(
        self, mock_subplots, _mock_xticks, mock_send_image, mock_upload, mock_connect
    ):
        """
        Test that handle_room_message processes a valid command without a specified node, generates a plot, uploads the image, and sends it to the Matrix room.

        This test mocks plotting, image handling, and Matrix client operations to verify that the plugin creates and sends a graph in response to a valid command when no node is specified.
        """
        self.plugin.matches = MagicMock(return_value=True)

        # Mock matplotlib
        mock_fig = MagicMock()
        mock_ax = MagicMock()
        mock_subplots.return_value = (mock_fig, mock_ax)

        # Mock canvas and image operations
        mock_canvas = MagicMock()
        mock_fig.canvas = mock_canvas

        # Mock PIL Image operations
        with patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class:
            mock_image = MagicMock()
            mock_image.size = (800, 600)
            mock_image.tobytes.return_value = b"fake_image_data"
            mock_image_class.open.return_value = mock_image
            mock_image_class.frombytes.return_value = mock_image

            # Mock Matrix operations
            mock_matrix_client = AsyncMock()
            mock_matrix_client.rooms = {
                "!test:matrix.org": SimpleNamespace(encrypted=False)
            }
            _confirm_plaintext(mock_matrix_client, "!test:matrix.org")
            mock_connect.return_value = mock_matrix_client
            mmrelay.matrix_utils.matrix_client = mock_matrix_client
            mock_upload.return_value = {"content_uri": "mxc://example.com/image"}

            room = MagicMock()
            room.room_id = "!test:matrix.org"
            event = MagicMock()
            full_message = "!batteryLevel"
            event.body = full_message
            event.source = {"content": {"formatted_body": ""}}

            async def run_test() -> None:
                """
                Run the async test that verifies handle_room_message processes a room message to produce and send a plot image.

                Verifies the handler returns a truthy result, creates a plot with expected labels ("Hour" x-axis, "batteryLevel" y-axis), and calls image upload and send operations.
                """
                result = await self.plugin.handle_room_message(
                    room, event, full_message
                )

                assert result

                # Should create plot
                mock_subplots.assert_called_once()
                mock_ax.plot.assert_called_once()
                mock_ax.set_title.assert_called_once()
                mock_ax.set_xlabel.assert_called_once_with("Hour")
                mock_ax.set_ylabel.assert_called_once_with("batteryLevel")

                # Should send success reaction
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!test:matrix.org", event.event_id, "✅"
                )

                # Should upload and send image
                mock_upload.assert_called_once()
                mock_send_image.assert_called_once()

            import asyncio

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    @patch("mmrelay.plugins.telemetry_plugin.plt.xticks")
    @patch("mmrelay.plugins.telemetry_plugin.plt.subplots")
    def test_handle_room_message_encrypted_room_uploads_encrypted_graph(
        self, mock_subplots, _mock_xticks, mock_send_image, mock_upload, mock_connect
    ):
        """
        Test that the telemetry graph is uploaded as an encrypted attachment in an encrypted room.

        Mocks plotting, image handling, and Matrix client operations for a room that reports encryption, and verifies the upload is requested with encryption, the send carries the decryption metadata, and the success reaction fires.
        """
        self.plugin.matches = MagicMock(return_value=True)

        # Mock matplotlib
        mock_fig = MagicMock()
        mock_ax = MagicMock()
        mock_subplots.return_value = (mock_fig, mock_ax)

        # Mock canvas and image operations
        mock_canvas = MagicMock()
        mock_fig.canvas = mock_canvas

        # Mock PIL Image operations
        with patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class:
            mock_image = MagicMock()
            mock_image.size = (800, 600)
            mock_image.tobytes.return_value = b"fake_image_data"
            mock_image_class.open.return_value = mock_image
            mock_image_class.frombytes.return_value = mock_image

            # Mock Matrix operations
            mock_matrix_client = AsyncMock()
            mock_matrix_client.rooms = {
                "!test:matrix.org": SimpleNamespace(encrypted=True)
            }
            mock_matrix_client.e2ee_enabled = True
            mock_matrix_client.olm = object()
            mock_connect.return_value = mock_matrix_client
            mmrelay.matrix_utils.matrix_client = mock_matrix_client

            encryption_info = {
                "v": "v2",
                "key": {
                    "k": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA",
                    "ext": True,
                    "kty": "oct",
                    "alg": "A256CTR",
                    "key_ops": ["encrypt", "decrypt"],
                },
                "iv": "AAAAAAAAAAAAAAAAAAAAAA",
                "hashes": {"sha256": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"},
            }
            mock_upload.return_value = SimpleNamespace(
                content_uri="mxc://example.com/encrypted",
                encryption_info=dict(encryption_info),
            )

            room = MagicMock()
            room.room_id = "!test:matrix.org"
            event = MagicMock()
            full_message = "!batteryLevel"
            event.body = full_message
            event.source = {"content": {"formatted_body": ""}}

            async def run_test() -> None:
                result = await self.plugin.handle_room_message(
                    room, event, full_message
                )

                assert result

                # Upload must be requested encrypted and carry decryption metadata
                mock_upload.assert_awaited_once()
                assert mock_upload.await_args.kwargs["encrypt"] is True
                mock_send_image.assert_awaited_once()
                assert (
                    mock_send_image.await_args.kwargs["encryption_info"]
                    == encryption_info
                )

                # Should send success reaction
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!test:matrix.org", event.event_id, "✅"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    @patch("mmrelay.plugins.telemetry_plugin.plt.xticks")
    @patch("mmrelay.plugins.telemetry_plugin.plt.subplots")
    def test_handle_room_message_with_specific_node(
        self, mock_subplots, _mock_xticks, _mock_send_image, _mock_upload, _mock_connect
    ):
        """
        Test that handle_room_message processes a valid command with a specific node parameter, generates a voltage graph for the node, uploads the image, and sends it to the Matrix room.

        This test mocks node data retrieval, matplotlib plotting, image creation, and Matrix client operations to verify that the correct data is used, the plot title includes the node name and metric, and the method returns True.
        """
        self.plugin.matches = MagicMock(return_value=True)
        _mock_upload.return_value = SimpleNamespace(
            content_uri="mxc://example.org/graph"
        )

        # Mock node data
        mock_node_data = [
            {"time": 1642248000, "voltage": 4.2},
            {"time": 1642251600, "voltage": 4.1},
        ]
        self.plugin.get_node_data.return_value = mock_node_data

        # Mock matplotlib
        mock_fig = MagicMock()
        mock_ax = MagicMock()
        mock_subplots.return_value = (mock_fig, mock_ax)
        mock_canvas = MagicMock()
        mock_fig.canvas = mock_canvas

        # Mock PIL Image operations
        with patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class:
            mock_image = MagicMock()
            mock_image.size = (800, 600)
            mock_image.tobytes.return_value = b"fake_image_data"
            mock_image_class.open.return_value = mock_image
            mock_image_class.frombytes.return_value = mock_image

            _mock_connect.return_value.rooms = {
                "!test:matrix.org": SimpleNamespace(encrypted=False)
            }
            _confirm_plaintext(_mock_connect.return_value, "!test:matrix.org")
            mmrelay.matrix_utils.matrix_client = _mock_connect.return_value

            room = MagicMock()
            room.room_id = "!test:matrix.org"
            event = MagicMock()
            full_message = "!voltage NodeABC"
            event.body = full_message
            event.source = {"content": {"formatted_body": ""}}

            with (
                patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
                patch("mmrelay.matrix_utils.bot_user_name", "TestBot"),
            ):

                async def run_test() -> None:
                    """
                    Verify that handling a room message for a specific node requests that node's data and includes the node and metric in the plot title.

                    Asserts that handle_room_message invokes get_node_data with the given node identifier and that the plot title contains both the node name ("NodeABC") and the requested metric ("voltage").
                    """
                    result = await self.plugin.handle_room_message(
                        room, event, full_message
                    )

                    assert result

                    # Should get data for specific node
                    self.plugin.get_node_data.assert_called_with("NodeABC")

                    # Should set title with node name
                    title_call = mock_ax.set_title.call_args[0][0]
                    assert "NodeABC" in title_call
                    assert "voltage" in title_call

                    self.plugin.send_matrix_reaction.assert_called_once_with(
                        "!test:matrix.org", event.event_id, "✅"
                    )

                asyncio.run(run_test())

    def test_handle_room_message_matrix_unavailable(self):
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
            patch("mmrelay.matrix_utils.connect_matrix", return_value=None),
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
                self.plugin.send_matrix_reaction.assert_not_called()

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_handle_room_message_node_no_data(self, _mock_send, mock_connect):
        self.plugin.matches = MagicMock(return_value=True)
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
    def test_handle_room_message_all_nodes_data(self, _mock_send, mock_connect):
        import json

        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )
        now_ts = datetime.now(timezone.utc).timestamp()
        self.plugin.get_data.return_value = [
            (json.dumps([{"time": now_ts, "batteryLevel": 80}]),)
        ]

        mock_matrix_client = AsyncMock()
        mock_connect.return_value = mock_matrix_client

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
            patch("mmrelay.plugins.telemetry_plugin.plt.xticks"),
            patch("mmrelay.plugins.telemetry_plugin.plt.subplots") as mock_subplots,
            patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class,
        ):
            mock_fig = MagicMock()
            mock_ax = MagicMock()
            mock_subplots.return_value = (mock_fig, mock_ax)
            mock_img = MagicMock()
            mock_img.mode = "RGBA"
            mock_image_class.open.return_value.__enter__ = MagicMock(
                return_value=mock_img
            )
            mock_image_class.open.return_value.__exit__ = MagicMock(return_value=False)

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
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "✅"
                )

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_handle_room_message_image_upload_error(self, mock_send, mock_connect):
        from mmrelay.matrix_utils import ImageUploadError

        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )
        self.plugin.get_data.return_value = []

        mock_matrix_client = MagicMock()
        mock_matrix_client.room_send = AsyncMock()
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=False)}
        _confirm_plaintext(mock_matrix_client, "!r")
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_connect.return_value = mock_matrix_client
        mock_send.side_effect = ImageUploadError("fail")

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
            patch("mmrelay.plugins.telemetry_plugin.plt.xticks"),
            patch("mmrelay.plugins.telemetry_plugin.plt.subplots") as mock_subplots,
            patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class,
        ):
            mock_fig = MagicMock()
            mock_ax = MagicMock()
            mock_subplots.return_value = (mock_fig, mock_ax)
            mock_img = MagicMock()
            mock_img.mode = "RGBA"
            mock_image_class.open.return_value.__enter__ = MagicMock(
                return_value=mock_img
            )
            mock_image_class.open.return_value.__exit__ = MagicMock(return_value=False)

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
    def test_telemetry_fallback_notice_fails_closed_without_olm(
        self, mock_send, mock_connect
    ):
        """An encrypted room without working E2EE must not receive the plaintext failure notice."""
        from mmrelay.matrix_utils import ImageUploadError

        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )
        self.plugin.get_data.return_value = []

        mock_matrix_client = MagicMock()
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=True)}
        mock_matrix_client.e2ee_enabled = True
        mock_matrix_client.olm = None
        mock_matrix_client.room_send = AsyncMock()
        mock_connect.return_value = mock_matrix_client
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_send.side_effect = ImageUploadError("fail")

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
            patch("mmrelay.plugins.telemetry_plugin.plt.xticks"),
            patch("mmrelay.plugins.telemetry_plugin.plt.subplots") as mock_subplots,
            patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class,
        ):
            mock_fig = MagicMock()
            mock_ax = MagicMock()
            mock_subplots.return_value = (mock_fig, mock_ax)
            mock_img = MagicMock()
            mock_img.mode = "RGBA"
            mock_image_class.open.return_value.__enter__ = MagicMock(
                return_value=mock_img
            )
            mock_image_class.open.return_value.__exit__ = MagicMock(return_value=False)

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

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    @patch("mmrelay.plugins.telemetry_plugin.plt.xticks")
    @patch("mmrelay.plugins.telemetry_plugin.plt.subplots")
    def test_handle_room_message_calculate_averages_non_dict_record(
        self, mock_subplots, _mock_xticks, _mock_send_image, _mock_upload, mock_connect
    ):
        import json

        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )

        now_ts = datetime.now(timezone.utc).timestamp()
        self.plugin.get_data.return_value = [
            (json.dumps(["not_a_dict", {"time": now_ts, "batteryLevel": 80}]),)
        ]

        mock_matrix_client = AsyncMock()
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=False)}
        _confirm_plaintext(mock_matrix_client, "!r")
        mock_connect.return_value = mock_matrix_client
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_fig = MagicMock()
        mock_ax = MagicMock()
        mock_subplots.return_value = (mock_fig, mock_ax)
        mock_canvas = MagicMock()
        mock_fig.canvas = mock_canvas

        with (
            patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class,
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
        ):
            mock_img = MagicMock()
            mock_img.mode = "RGBA"
            mock_image_class.open.return_value.__enter__ = MagicMock(
                return_value=mock_img
            )
            mock_image_class.open.return_value.__exit__ = MagicMock(return_value=False)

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
                mock_ax.plot.assert_called_once()

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    @patch("mmrelay.plugins.telemetry_plugin.plt.xticks")
    @patch("mmrelay.plugins.telemetry_plugin.plt.subplots")
    def test_handle_room_message_calculate_averages_none_timestamp_and_value(
        self, mock_subplots, _mock_xticks, _mock_send_image, _mock_upload, mock_connect
    ):
        import json

        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )

        self.plugin.get_data.return_value = [
            (
                json.dumps(
                    [
                        {"time": None, "batteryLevel": 80},
                        {"time": 12345, "batteryLevel": None},
                        {"time": None, "batteryLevel": None},
                        {"time": "not_a_number", "batteryLevel": 80},
                        {"time": float("inf"), "batteryLevel": 50},
                    ]
                ),
            )
        ]

        mock_matrix_client = AsyncMock()
        mock_matrix_client.rooms = {"!r": SimpleNamespace(encrypted=False)}
        _confirm_plaintext(mock_matrix_client, "!r")
        mock_connect.return_value = mock_matrix_client
        mmrelay.matrix_utils.matrix_client = mock_matrix_client
        mock_fig = MagicMock()
        mock_ax = MagicMock()
        mock_subplots.return_value = (mock_fig, mock_ax)

        with (
            patch("mmrelay.plugins.telemetry_plugin.Image") as mock_image_class,
            patch("mmrelay.matrix_utils.bot_user_id", "@bot:matrix.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "Bot"),
        ):
            mock_img = MagicMock()
            mock_img.mode = "RGBA"
            mock_image_class.open.return_value.__enter__ = MagicMock(
                return_value=mock_img
            )
            mock_image_class.open.return_value.__exit__ = MagicMock(return_value=False)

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
                mock_ax.plot.assert_called_once()

            asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    @patch("mmrelay.matrix_utils.send_image")
    def test_handle_room_message_generic_exception(self, _mock_send, mock_connect):
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("batteryLevel", "")
        )
        self.plugin.get_data.side_effect = RuntimeError("unexpected error")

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
                event.body = "!batteryLevel"
                event.source = {"content": {"formatted_body": ""}}
                result = await self.plugin.handle_room_message(
                    room, event, "!batteryLevel"
                )
                assert result
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!r", event.event_id, "❌"
                )
                self.plugin.logger.exception.assert_called_once_with(
                    "Error handling telemetry command"
                )

            asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
