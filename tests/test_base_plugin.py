#!/usr/bin/env python3
"""
Test suite for the MMRelay base plugin class.

Tests the core plugin functionality including:
- Plugin initialization and name validation
- Configuration management and validation
- Database operations (store, get, delete plugin data)
- Channel enablement checking
- Matrix message sending capabilities
- Response delay calculation
- Command matching and routing
- Scheduling support
"""

import asyncio
import logging
import os
import sqlite3
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import schedule

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from nio import RoomGetStateEventError

import mmrelay.matrix_utils
from mmrelay.constants.config import CONFIG_KEY_REQUIRE_BOT_MENTION
from mmrelay.constants.database import DEFAULT_MAX_DATA_ROWS_PER_NODE_BASE
from mmrelay.constants.domain import MATRIX_EVENT_TYPE_ROOM_MESSAGE
from mmrelay.constants.formats import MATRIX_SUPPRESS_KEY
from mmrelay.constants.network import MINIMUM_MESSAGE_DELAY
from mmrelay.constants.plugins import DEFAULT_PLUGIN_PRIORITY
from mmrelay.plugins.base_plugin import BasePlugin
from tests.conftest import reset_matrix_utils_globals_state

pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")


def _confirm_plaintext(client, room_id):
    """Register the client as active with a server-proven plaintext room."""
    response = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    client.rooms = {room_id: SimpleNamespace(encrypted=False)}
    client.room_get_state_event = AsyncMock(return_value=response)
    mmrelay.matrix_utils.matrix_client = client


class MockPlugin(BasePlugin):
    """Mock plugin implementation for testing BasePlugin functionality."""

    plugin_name = "test_plugin"
    is_core_plugin = False

    async def handle_meshtastic_message(
        self, packet, formatted_message, longname, meshnet_name
    ) -> bool:
        """
        Handle an incoming Meshtastic message.

        Returns:
            bool: Always returns False, indicating the message was not handled.
        """
        return False

    async def handle_room_message(self, _room, _event, _full_message) -> bool:
        """
        Handle a Matrix room message event without processing it.

        Parameters:
            _room: The Matrix room where the event occurred.
            _event: The Matrix event object.
            _full_message: The full message content.
        """
        return False


class CoreMockPlugin(MockPlugin):
    """Mock plugin with is_core_plugin=True for testing core plugin behavior."""

    is_core_plugin = True


class TestBasePlugin(unittest.TestCase):
    """Test cases for the BasePlugin class."""

    def setUp(self):
        """
        Prepare the test environment for BasePlugin unit tests.

        Resets BasePlugin global warning state, installs a mocked global configuration, patches plugin database helper functions, clears any scheduled jobs, and registers cleanup handlers so patches and schedule state are restored after each test. Also stores a reference to the shared warned-delay values set for use by tests.
        """
        # The module-level usefixtures mark does not reach this unittest
        # class (pytest ignores usefixtures on TestCase), so apply the same
        # matrix_utils reset here explicitly.
        self.enterContext(reset_matrix_utils_globals_state())

        # Reset global warning state for clean test isolation between test cases
        import mmrelay.plugins.base_plugin as base_plugin_module
        from mmrelay.plugins.base_plugin import _warned_delay_values

        base_plugin_module._plugins_low_delay_warned = False
        _warned_delay_values.clear()

        # Store reference for test methods
        self._warned_delay_values = _warned_delay_values

        # Mock the global config
        self.mock_config = {
            "plugins": {"test_plugin": {"active": True, "channels": [0, 1]}},
            "meshtastic": {"message_delay": 3.0},
            "matrix": {
                "rooms": [
                    {"id": "!room1:matrix.org", "meshtastic_channel": 0},
                    {"id": "!room2:matrix.org", "meshtastic_channel": 1},
                ]
            },
        }

        # Patch the global config
        patcher = patch("mmrelay.plugins.base_plugin.config", self.mock_config)
        patcher.start()
        self.addCleanup(patcher.stop)

        # Mock database functions
        self.mock_store_plugin_data = patch(
            "mmrelay.plugins.base_plugin.store_plugin_data"
        ).start()
        self.mock_get_plugin_data = patch(
            "mmrelay.plugins.base_plugin.get_plugin_data"
        ).start()
        self.mock_get_plugin_data_for_node = patch(
            "mmrelay.plugins.base_plugin.get_plugin_data_for_node"
        ).start()
        self.mock_delete_plugin_data = patch(
            "mmrelay.plugins.base_plugin.delete_plugin_data"
        ).start()

        schedule.clear()
        self.addCleanup(schedule.clear)

        self.addCleanup(patch.stopall)

    def test_plugin_initialization_with_class_name(self):
        """Test plugin initialization using class-level plugin_name."""
        plugin = CoreMockPlugin()

        self.assertEqual(plugin.plugin_name, "test_plugin")
        self.assertEqual(
            plugin.max_data_rows_per_node, DEFAULT_MAX_DATA_ROWS_PER_NODE_BASE
        )
        self.assertEqual(plugin.priority, DEFAULT_PLUGIN_PRIORITY)
        self.assertTrue(plugin.config["active"])

    def test_plugin_initialization_with_parameter_name(self):
        """
        Test that a plugin can be initialized with a custom plugin_name parameter.

        Verifies that the plugin_name attribute is set to the provided value during initialization.
        """
        plugin = MockPlugin(plugin_name="custom_name")

        self.assertEqual(plugin.plugin_name, "custom_name")

    def test_plugin_initialization_no_name_raises_error(self):
        """
        Test that initializing a plugin without a plugin name raises a ValueError.

        Ensures that a subclass of BasePlugin without a defined plugin_name triggers a ValueError during instantiation.
        """

        class NoNamePlugin(BasePlugin):
            async def handle_meshtastic_message(
                self, packet, formatted_message, longname, meshnet_name
            ) -> bool:
                """
                Handle an incoming Meshtastic message.

                Returns:
                    bool: Always returns False, indicating the message was not handled.
                """
                return False

            async def handle_room_message(self, _room, _event, _full_message) -> bool:
                """
                Handle a Matrix room message event.

                Parameters:
                        _room: The Matrix room where the event occurred.
                        _event: The Matrix event object.
                        _full_message: The full message content.

                Returns:
                        bool: Always returns False, indicating the message was not handled.
                """
                return False

        with self.assertRaises(ValueError) as context:
            NoNamePlugin()

        self.assertIn("missing plugin_name definition", str(context.exception))

    def test_description_property_default(self):
        """Test that description property returns empty string by default."""
        plugin = MockPlugin()
        self.assertEqual(plugin.description, "")

    def test_config_loading_with_plugin_config(self):
        """
        Test that the plugin loads configuration values correctly when a plugin config is present.

        Verifies that the plugin is active, the response delay is set to 3.0 seconds, and the enabled channels are [0, 1] when these values are provided in the configuration.
        """
        plugin = CoreMockPlugin()

        self.assertTrue(plugin.config["active"])
        self.assertEqual(plugin.response_delay, 3.0)
        self.assertEqual(plugin.channels, [0, 1])

    def test_config_loading_without_plugin_config(self):
        """
        Test that the plugin uses default settings when no plugin-specific configuration is provided.

        Verifies that the plugin is inactive, sets the response delay to 2.5 seconds, and has no enabled channels if its configuration is missing.
        """
        # Remove plugin config
        config_without_plugin = {"plugins": {}}

        with patch("mmrelay.plugins.base_plugin.config", config_without_plugin):
            plugin = MockPlugin()

            self.assertFalse(plugin.config["active"])
            self.assertEqual(plugin.response_delay, 2.5)  # DEFAULT_MESSAGE_DELAY
            self.assertEqual(plugin.channels, [])

    def test_non_core_plugin_preserves_inferred_type_with_legacy_plugins_config(self):
        """Legacy 'plugins' config should not demote inferred custom/community plugin type."""
        legacy_config = {"plugins": {"test_plugin": {"active": True}}}
        class_file = "/tmp/custom_plugins/test_plugin.py"  # nosec B108

        with (
            patch("mmrelay.plugins.base_plugin.config", legacy_config),
            patch(
                "mmrelay.plugins.base_plugin.inspect.getfile", return_value=class_file
            ),
            patch(
                "mmrelay.plugin_loader.get_custom_plugin_dirs",
                return_value=["/tmp/custom_plugins"],  # nosec B108
            ),
            patch("mmrelay.plugin_loader.get_community_plugin_dirs", return_value=[]),
        ):
            plugin = MockPlugin()

        self.assertEqual(plugin.plugin_type, "custom")
        self.assertTrue(plugin.config["active"])

    def test_non_core_plugin_uses_legacy_plugins_global_require_mention_fallback(self):
        """Non-core plugins should honor legacy plugins.require_bot_mention fallback."""
        legacy_global = {
            "plugins": {"require_bot_mention": True},
            "custom-plugins": {"test_plugin": {"active": True}},
        }
        class_file = "/tmp/custom_plugins/test_plugin.py"  # nosec B108

        with (
            patch("mmrelay.plugins.base_plugin.config", legacy_global),
            patch(
                "mmrelay.plugins.base_plugin.inspect.getfile", return_value=class_file
            ),
            patch(
                "mmrelay.plugin_loader.get_custom_plugin_dirs",
                return_value=["/tmp/custom_plugins"],  # nosec B108
            ),
            patch("mmrelay.plugin_loader.get_community_plugin_dirs", return_value=[]),
        ):
            plugin = MockPlugin()

        self.assertTrue(plugin.get_require_bot_mention())

    def test_non_core_plugin_prefers_own_section_global_require_mention(self):
        """Non-core plugins should prioritize section-local global over legacy fallback."""
        section_precedence = {
            "plugins": {"require_bot_mention": True},
            "custom-plugins": {
                "require_bot_mention": False,
                "test_plugin": {"active": True},
            },
        }
        class_file = "/tmp/custom_plugins/test_plugin.py"  # nosec B108

        with (
            patch("mmrelay.plugins.base_plugin.config", section_precedence),
            patch(
                "mmrelay.plugins.base_plugin.inspect.getfile", return_value=class_file
            ),
            patch(
                "mmrelay.plugin_loader.get_custom_plugin_dirs",
                return_value=["/tmp/custom_plugins"],  # nosec B108
            ),
            patch("mmrelay.plugin_loader.get_community_plugin_dirs", return_value=[]),
        ):
            plugin = MockPlugin()

        self.assertFalse(plugin.get_require_bot_mention())

    def test_non_core_plugin_with_legacy_plugin_stanza_keeps_inferred_global_precedence(
        self,
    ):
        """Inferred non-core tier globals should outrank legacy plugins fallback."""
        mixed_precedence = {
            "plugins": {
                "require_bot_mention": True,
                "test_plugin": {"active": True},
            },
            "custom-plugins": {"require_bot_mention": False},
        }
        class_file = "/tmp/custom_plugins/test_plugin.py"  # nosec B108

        with (
            patch("mmrelay.plugins.base_plugin.config", mixed_precedence),
            patch(
                "mmrelay.plugins.base_plugin.inspect.getfile", return_value=class_file
            ),
            patch(
                "mmrelay.plugin_loader.get_custom_plugin_dirs",
                return_value=["/tmp/custom_plugins"],  # nosec B108
            ),
            patch("mmrelay.plugin_loader.get_community_plugin_dirs", return_value=[]),
        ):
            plugin = MockPlugin()

        self.assertEqual(plugin.plugin_type, "custom")
        self.assertTrue(plugin.config["active"])
        self.assertFalse(plugin.get_require_bot_mention())

    def test_start_stop_schedule_thread(self):
        """Plugins should register and clear scheduled jobs via start/stop."""
        with (
            patch("mmrelay.plugins.base_plugin.schedule_job") as mock_schedule_job,
            patch("schedule.clear") as mock_clear,
        ):
            plugin = MockPlugin()
            plugin.config["schedule"] = {"minutes": 1}

            plugin.start()
            mock_schedule_job.assert_called_once_with("test_plugin", 1)

            plugin.stop()
            mock_clear.assert_called_with(plugin.plugin_name)

    def test_response_delay_minimum_enforcement(self):
        """
        Test that the plugin enforces a minimum response delay when configured with a lower value.
        """
        config_low_delay = {
            "plugins": {"test_plugin": {"active": True}},
            "meshtastic": {"message_delay": 0.5},  # Below minimum
        }

        with patch("mmrelay.plugins.base_plugin.config", config_low_delay):
            plugin = MockPlugin()
            self.assertEqual(
                plugin.response_delay, MINIMUM_MESSAGE_DELAY
            )  # Should be enforced to minimum

    def test_response_delay_smart_logging(self):
        """
        Test that the plugin uses smart logging for delay enforcement warnings.

        First occurrence of a low delay should log at WARNING level,
        subsequent occurrences should not log additional warnings.
        """
        config_low_delay = {
            "plugins": {"test_plugin": {"active": True}},
            "meshtastic": {"message_delay": 0.5},  # Below minimum
        }

        with patch("mmrelay.plugins.base_plugin.config", config_low_delay):
            # First plugin instance - should log WARNING (generic + specific)
            with self.assertLogs("Plugins", level="WARNING") as cm1:
                plugin1 = MockPlugin()
                self.assertEqual(plugin1.response_delay, MINIMUM_MESSAGE_DELAY)

                # Should have two warnings: generic + specific
                self.assertEqual(len(cm1.output), 2)
                self.assertIn(
                    f"One or more plugins have message_delay below {MINIMUM_MESSAGE_DELAY}s",
                    cm1.output[0],
                )
                self.assertIn(
                    f"below minimum of {MINIMUM_MESSAGE_DELAY}s", cm1.output[1]
                )

            # Second plugin instance with same delay - should NOT log additional warnings
            # but should log a debug message for troubleshooting.
            logger = logging.getLogger("Plugin:test_plugin")

            with patch.object(logger, "warning") as mock_warning:
                with patch.object(logger, "debug") as mock_debug:
                    plugin2 = MockPlugin()
                    self.assertEqual(plugin2.response_delay, MINIMUM_MESSAGE_DELAY)

                    # Warning should not be called the second time
                    mock_warning.assert_not_called()

                    # A debug message should be logged for subsequent occurrences
                    mock_debug.assert_called_once()
                    debug_call_args = mock_debug.call_args[0][0]
                    self.assertIn(
                        f"below minimum of {MINIMUM_MESSAGE_DELAY}s", debug_call_args
                    )

                    # Verify the delay value is tracked in the global set
                    self.assertIn(0.5, self._warned_delay_values)

    def test_response_delay_generic_plugins_warning(self):
        """
        Test that a generic plugins warning is shown once when multiple plugins have low delay.
        """
        # Global state is reset in setUp() method

        config_low_delay = {
            "plugins": {"test_plugin": {"active": True}},
            "meshtastic": {"message_delay": 0.5},  # Below minimum
        }

        with patch("mmrelay.plugins.base_plugin.config", config_low_delay):
            # First plugin with low delay - should show generic + specific warning
            with self.assertLogs("Plugins", level="WARNING") as cm1:
                plugin1 = MockPlugin()
                self.assertEqual(plugin1.response_delay, MINIMUM_MESSAGE_DELAY)

                # Should have two warnings: generic + specific
                self.assertEqual(len(cm1.output), 2)
                self.assertIn(
                    f"One or more plugins have message_delay below {MINIMUM_MESSAGE_DELAY}s",
                    cm1.output[0],
                )
                self.assertIn("message_delay of 0.5s is below minimum", cm1.output[1])

            # Second plugin with same low delay - should only show debug, no warnings
            logger = logging.getLogger("Plugin:test_plugin")
            with patch.object(logger, "warning") as mock_warning:
                with patch.object(logger, "debug") as mock_debug:
                    plugin2 = MockPlugin()
                    self.assertEqual(plugin2.response_delay, MINIMUM_MESSAGE_DELAY)

                    mock_warning.assert_not_called()
                    mock_debug.assert_called_once()

            # Third plugin with different low delay - should only show specific warning (generic already shown)
            config_different_delay = {
                "plugins": {"test_plugin": {"active": True}},
                "meshtastic": {"message_delay": 1.0},  # Different below minimum
            }
            with patch("mmrelay.plugins.base_plugin.config", config_different_delay):
                with self.assertLogs("Plugins", level="WARNING") as cm3:
                    plugin3 = MockPlugin()
                    self.assertEqual(plugin3.response_delay, MINIMUM_MESSAGE_DELAY)

                    # Should have only 1 warning: specific (generic already shown)
                    self.assertEqual(len(cm3.output), 1)
                    self.assertIn(
                        "message_delay of 1.0s is below minimum", cm3.output[0]
                    )

    def test_response_delay_different_values_log_warning(self):
        """
        Test that different low delay values each trigger a warning.
        """
        # Global state is reset in setUp() method

        # Test with first low delay value
        config_low_delay_1 = {
            "plugins": {"test_plugin": {"active": True}},
            "meshtastic": {"message_delay": 0.5},  # Below minimum
        }

        # Test with second low delay value
        config_low_delay_2 = {
            "plugins": {"test_plugin": {"active": True}},
            "meshtastic": {"message_delay": 1.0},  # Also below minimum
        }

        with patch("mmrelay.plugins.base_plugin.config", config_low_delay_1):
            with self.assertLogs("Plugins", level="WARNING") as cm_generic:
                plugin1 = MockPlugin()
                self.assertEqual(plugin1.response_delay, MINIMUM_MESSAGE_DELAY)

                # Should have two warnings in Plugins logger: generic + specific delay
                self.assertEqual(len(cm_generic.output), 2)
                self.assertIn(
                    f"One or more plugins have message_delay below {MINIMUM_MESSAGE_DELAY}s",
                    cm_generic.output[0],
                )
                self.assertIn("0.5s is below minimum", cm_generic.output[1])

        with patch("mmrelay.plugins.base_plugin.config", config_low_delay_2):
            with self.assertLogs("Plugins", level="WARNING") as cm2:
                plugin2 = MockPlugin()
                self.assertEqual(plugin2.response_delay, MINIMUM_MESSAGE_DELAY)

                # Should have one warning for 1.0s delay (different value, generic already shown)
                self.assertEqual(len(cm2.output), 1)
                self.assertIn("1.0s is below minimum", cm2.output[0])

        # Both delay values should be tracked
        self.assertIn(0.5, self._warned_delay_values)
        self.assertIn(1.0, self._warned_delay_values)

    def test_get_response_delay(self):
        """
        Test that the get_response_delay method returns the configured response delay value.
        """
        plugin = MockPlugin()
        self.assertEqual(plugin.get_response_delay(), 3.0)

    def test_store_node_data(self):
        """
        Tests that the store_node_data method appends new data to a node's existing plugin data by first retrieving current data.
        """
        plugin = MockPlugin()
        test_data = {"key": "value", "timestamp": 1234567890}

        plugin.store_node_data("!node123", test_data)

        # store_node_data appends to existing data, so it calls get first
        self.mock_get_plugin_data_for_node.assert_called_once_with(
            "test_plugin", "!node123"
        )

    def test_get_node_data(self):
        """
        Tests that the get_node_data method retrieves the correct data for a given node from the plugin database.
        """
        plugin = MockPlugin()
        expected_data = [{"key": "value"}]
        self.mock_get_plugin_data_for_node.return_value = expected_data

        result = plugin.get_node_data("!node123")

        self.assertEqual(result, expected_data)
        self.mock_get_plugin_data_for_node.assert_called_once_with(
            "test_plugin", "!node123"
        )

    def test_set_node_data(self):
        """
        Test that set_node_data correctly replaces the data for a specific node.

        Verifies that calling set_node_data stores the provided data for the given node, replacing any existing data.
        """
        plugin = MockPlugin()
        test_data = [{"key": "value"}]

        plugin.set_node_data("!node123", test_data)

        self.mock_store_plugin_data.assert_called_once_with(
            "test_plugin", "!node123", test_data
        )

    def test_set_node_data_sequence_and_iterable(self):
        """set_node_data should normalize sequences and iterables to lists."""
        plugin = MockPlugin()

        self.mock_store_plugin_data.reset_mock()
        plugin.set_node_data("node1", (1, 2, 3))
        self.mock_store_plugin_data.assert_called_with(
            "test_plugin", "node1", [1, 2, 3]
        )

        self.mock_store_plugin_data.reset_mock()
        plugin.max_data_rows_per_node = 2
        plugin.set_node_data("node2", (i for i in range(3)))
        self.mock_store_plugin_data.assert_called_with("test_plugin", "node2", [1, 2])

    def test_set_node_data_dict_normalizes(self):
        """set_node_data should wrap dict input into a list before storing."""
        plugin = MockPlugin()
        test_data = {"key": "value"}

        plugin.set_node_data("node3", test_data)

        self.mock_store_plugin_data.assert_called_with(
            "test_plugin", "node3", [test_data]
        )

    def test_get_data(self):
        """
        Tests that the get_data method retrieves all plugin data using the correct plugin name.
        """
        plugin = MockPlugin()
        expected_data = [{"node": "!node123", "data": {"key": "value"}}]
        self.mock_get_plugin_data.return_value = expected_data

        result = plugin.get_data()

        self.assertEqual(result, expected_data)
        self.mock_get_plugin_data.assert_called_once_with("test_plugin")

    def test_delete_node_data(self):
        """
        Tests that the delete_node_data method removes plugin data for a specific node by calling the appropriate database function.
        """
        plugin = MockPlugin()

        plugin.delete_node_data("!node123")

        self.mock_delete_plugin_data.assert_called_once_with("test_plugin", "!node123")

    def test_is_channel_enabled_with_enabled_channel(self):
        """
        Test that is_channel_enabled returns True for a channel that is enabled in the plugin configuration.
        """
        plugin = CoreMockPlugin()

        result = plugin.is_channel_enabled(0)
        self.assertTrue(result)

    def test_is_channel_enabled_with_disabled_channel(self):
        """
        Test that is_channel_enabled returns False for a channel not listed as enabled in the plugin configuration.
        """
        plugin = MockPlugin()

        result = plugin.is_channel_enabled(2)  # Not in channels list
        self.assertFalse(result)

    def test_is_channel_enabled_with_direct_message(self):
        """
        Test that is_channel_enabled returns True for direct messages, regardless of channel configuration.
        """
        plugin = MockPlugin()

        # Even disabled channel should be enabled for direct messages
        result = plugin.is_channel_enabled(2, is_direct_message=True)
        self.assertTrue(result)

    def test_is_channel_enabled_no_channels_configured(self):
        """
        Verifies that is_channel_enabled returns False for all channels when no channels are configured, except for direct messages which remain enabled.
        """
        config_no_channels = {
            "plugins": {
                "test_plugin": {
                    "active": True
                    # No channels configured
                }
            }
        }

        with patch("mmrelay.plugins.base_plugin.config", config_no_channels):
            plugin = MockPlugin()

            # Should return False for any channel when none configured
            result = plugin.is_channel_enabled(0)
            self.assertFalse(result)

            # But should still allow direct messages
            result = plugin.is_channel_enabled(0, is_direct_message=True)
            self.assertTrue(result)

    def test_matches_method_accepts_supported_mxid_mention(self):
        """matches() should accept MXID mention + command when mentions are required."""
        plugin = CoreMockPlugin()
        event = MagicMock()
        event.body = "@testbot:example.org: !test_plugin"
        event.source = {"content": {"formatted_body": ""}}

        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.matches(event)
            self.assertTrue(result)

    def test_matches_method_rejects_non_matching_display_name_prefix_when_mentions_required(
        self,
    ):
        """matches() should reject display-name prefixes that do not match the configured name."""
        plugin = CoreMockPlugin()
        event = MagicMock()
        event.body = "TestRelay: !test_plugin"
        event.source = {"content": {"formatted_body": ""}}

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "OtherBot"),
        ):
            result = plugin.matches(event)
            self.assertFalse(result)

    def test_matches_method_accepts_matching_display_name_prefix_when_mentions_required(
        self,
    ):
        """matches() should accept display-name prefix that matches the configured name."""
        plugin = CoreMockPlugin()
        event = MagicMock()
        event.body = "TestBot: !test_plugin"
        event.source = {"content": {"formatted_body": ""}}

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestBot"),
        ):
            result = plugin.matches(event)
            self.assertTrue(result)

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message(self, mock_connect_matrix):
        """
        Test that the send_matrix_message method sends a message to the specified Matrix room using the Matrix client.

        Verifies that the Matrix client's room_send method is called with the correct room ID and message type, and that the existing per-device trust flag is preserved after the encryption proof.
        """
        plugin = MockPlugin()
        mock_matrix_client = AsyncMock()
        _confirm_plaintext(mock_matrix_client, "!room:matrix.org")
        mock_connect_matrix.return_value = mock_matrix_client

        async def run_test() -> None:
            """
            Asynchronously tests that sending a Matrix message via the plugin calls the Matrix client's room_send method with the correct parameters.
            """
            await plugin.send_matrix_message(
                "!room:matrix.org", "Test message", formatted=True
            )

            # Should call room_send on the matrix client
            mock_matrix_client.room_send.assert_called_once()
            call_args = mock_matrix_client.room_send.call_args
            self.assertEqual(call_args.kwargs["room_id"], "!room:matrix.org")
            self.assertEqual(
                call_args.kwargs["message_type"], MATRIX_EVENT_TYPE_ROOM_MESSAGE
            )
            self.assertIs(call_args.kwargs["ignore_unverified_devices"], True)
            self.assertNotIn("tx_id", call_args.kwargs)

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_refusal_returns_none_without_send(
        self, mock_connect_matrix
    ):
        """A room whose encryption state cannot be proven is never sent to."""
        plugin = MockPlugin()
        plugin.logger = MagicMock()
        mock_matrix_client = AsyncMock()
        mock_matrix_client.rooms = {"!room:matrix.org": SimpleNamespace(encrypted=True)}
        mock_matrix_client.e2ee_enabled = True
        mock_matrix_client.olm = None
        mock_connect_matrix.return_value = mock_matrix_client
        mmrelay.matrix_utils.matrix_client = mock_matrix_client

        async def run_test() -> None:
            result = await plugin.send_matrix_message(
                "!room:matrix.org", "Test message"
            )

            self.assertIsNone(result)
            mock_matrix_client.room_send.assert_not_awaited()
            plugin.logger.error.assert_called()

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_forwards_transaction_id(self, mock_connect_matrix):
        """An explicit transaction id is forwarded to the SDK as tx_id."""
        plugin = MockPlugin()
        mock_matrix_client = AsyncMock()
        raw_response = MagicMock(event_id="$sent")
        mock_matrix_client.room_send = AsyncMock(return_value=raw_response)
        _confirm_plaintext(mock_matrix_client, "!room:matrix.org")
        mock_connect_matrix.return_value = mock_matrix_client

        async def run_test() -> None:
            result = await plugin.send_matrix_message(
                "!room:matrix.org",
                "Test",
                transaction_id="mmrelay-beacon-test",
            )

            self.assertIs(result, raw_response)
            call_kwargs = mock_matrix_client.room_send.await_args.kwargs
            self.assertEqual(call_kwargs["tx_id"], "mmrelay-beacon-test")

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_returns_raw_sdk_response(self, mock_connect_matrix):
        """On a send, the plugin returns the SDK response object itself."""
        plugin = MockPlugin()
        plugin.logger = MagicMock()
        mock_matrix_client = AsyncMock()
        raw_response = MagicMock(event_id="$sent")
        mock_matrix_client.room_send = AsyncMock(return_value=raw_response)
        _confirm_plaintext(mock_matrix_client, "!room:matrix.org")
        mock_connect_matrix.return_value = mock_matrix_client

        async def run_test() -> None:
            result = await plugin.send_matrix_message("!room:matrix.org", "Test")

            self.assertIs(result, raw_response)

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_preserves_raw_response(self, mock_connect_matrix):
        """An attempted send returns the raw response even when unconfirmed.

        The public contract returns whatever the SDK produced — including a
        success-shaped non-2xx body or an error — so callers can classify the
        result themselves; the plugin must not swallow it into ``None``.
        """
        plugin = MockPlugin()
        plugin.logger = MagicMock()
        mock_matrix_client = AsyncMock()
        raw_response = MagicMock(
            event_id="$maybe",
            transport_response=SimpleNamespace(status=503),
        )
        mock_matrix_client.room_send = AsyncMock(return_value=raw_response)
        _confirm_plaintext(mock_matrix_client, "!room:matrix.org")
        mock_connect_matrix.return_value = mock_matrix_client

        async def run_test() -> None:
            result = await plugin.send_matrix_message("!room:matrix.org", "Test")

            self.assertIs(result, raw_response)
            mock_matrix_client.room_send.assert_awaited_once()

        asyncio.run(run_test())

    def test_strip_raw_method(self):
        """
        Test that the strip_raw method removes the 'raw' field from a packet dictionary if present.
        """
        plugin = MockPlugin()

        # Test with packet containing raw data
        packet_with_raw = {"decoded": {"text": "hello"}, "raw": "binary_data_here"}

        result = plugin.strip_raw(packet_with_raw)

        expected = {"decoded": {"text": "hello"}}
        self.assertEqual(result, expected)

    def test_strip_raw_method_no_raw_data(self):
        """
        Test that the strip_raw method returns the packet unchanged when no raw data is present.
        """
        plugin = MockPlugin()

        packet_without_raw = {"decoded": {"text": "hello"}}
        result = plugin.strip_raw(packet_without_raw)

        # Should return unchanged
        self.assertEqual(result, packet_without_raw)

    def test_strip_raw_list_entries(self):
        """Test that strip_raw removes raw keys inside list items."""
        plugin = MockPlugin()

        data = [{"raw": b"data", "value": 1}, "keep", {"nested": {"raw": b"x"}}]
        result = plugin.strip_raw(data)

        self.assertEqual(result[0], {"value": 1})
        self.assertEqual(result[1], "keep")
        self.assertEqual(result[2], {"nested": {}})

    @patch("mmrelay.plugins.base_plugin.queue_message")
    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_send_message(self, mock_connect_meshtastic, mock_queue_message):
        """
        Test that the plugin's send_message method queues a Meshtastic message with the correct parameters.

        Verifies that the message is sent using the mocked Meshtastic client and that the queue_message function is called with the expected arguments.
        """
        plugin = MockPlugin()

        # Mock meshtastic client
        mock_client = MagicMock()
        mock_connect_meshtastic.return_value = mock_client
        mock_queue_message.return_value = True

        plugin.send_message("Test message", channel=1, destination_id="!node123")

        # Should queue the message (result depends on queue state, but call should happen)
        mock_queue_message.assert_called_once()
        call_args = mock_queue_message.call_args
        self.assertEqual(
            call_args[0][0], mock_client.sendText
        )  # First arg is the function
        self.assertIn("text", call_args[1])  # kwargs should contain text
        self.assertEqual(call_args[1]["text"], "Test message")

    @patch("mmrelay.plugins.base_plugin.queue_message")
    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_send_message_reply_uses_send_text_reply(
        self, mock_connect_meshtastic, mock_queue_message
    ):
        """send_message should route reply messages through send_text_reply."""
        plugin = MockPlugin()
        mock_client = MagicMock()
        mock_connect_meshtastic.return_value = mock_client
        mock_queue_message.return_value = True

        result = plugin.send_message("Reply text", channel=2, reply_id=12345)

        self.assertTrue(result)
        mock_queue_message.assert_called_once()
        call_args = mock_queue_message.call_args
        self.assertEqual(call_args.kwargs["reply_id"], 12345)
        self.assertEqual(call_args.kwargs["channelIndex"], 2)
        self.assertIn("destinationId", call_args.kwargs)
        self.assertEqual(call_args.args[0].__name__, "send_text_reply")

    def test_get_matrix_commands_default(self):
        """
        Test that get_matrix_commands returns a list containing the plugin name by default.
        """
        plugin = MockPlugin()
        self.assertEqual(plugin.get_matrix_commands(), ["test_plugin"])

    def test_get_matrix_commands_without_plugin_name(self):
        """get_matrix_commands should return empty list when plugin_name is None."""
        plugin = MockPlugin()
        plugin.plugin_name = None

        self.assertEqual(plugin.get_matrix_commands(), [])

    def test_require_plugin_name_raises_when_missing(self):
        """_require_plugin_name should raise when plugin_name is unset."""
        plugin = MockPlugin()
        plugin.plugin_name = None

        with self.assertRaises(ValueError):
            plugin._require_plugin_name()

    def test_get_mesh_commands_default(self):
        """
        Test that the default get_mesh_commands method returns an empty list.
        """
        plugin = MockPlugin()
        self.assertEqual(plugin.get_mesh_commands(), [])

    def test_get_plugin_data_dir(self):
        """
        Tests that the get_plugin_data_dir method returns the correct plugin data directory path using the patched utility function.
        """
        plugin = CoreMockPlugin()

        with patch("mmrelay.plugins.base_plugin.get_plugin_data_dir") as mock_get_dir:
            mock_get_dir.return_value = "/path/to/plugin/data"

            result = plugin.get_plugin_data_dir()

            self.assertEqual(result, "/path/to/plugin/data")
            mock_get_dir.assert_called_once_with("test_plugin", plugin_type="core")

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_get_my_node_id_success(self, mock_connect_meshtastic):
        """Test that get_my_node_id returns the correct node ID when available."""
        plugin = MockPlugin()

        # Mock meshtastic client with node info
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = 123456789
        mock_connect_meshtastic.return_value = mock_client

        result = plugin.get_my_node_id()

        self.assertEqual(result, 123456789)
        mock_connect_meshtastic.assert_called_once()

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_get_my_node_id_follows_session_replacement(self, mock_connect_meshtastic):
        """A plugin must not use the old radio's address after reconnect."""
        plugin = MockPlugin()
        first = MagicMock()
        first.myInfo.my_node_num = 123456789
        replacement = MagicMock()
        replacement.myInfo.my_node_num = 987654321
        mock_connect_meshtastic.side_effect = [first, None, replacement, replacement]

        self.assertTrue(plugin.is_direct_message({"to": 123456789}))
        self.assertIsNone(plugin.get_my_node_id())
        self.assertFalse(plugin.is_direct_message({"to": 123456789}))
        self.assertTrue(plugin.is_direct_message({"to": 987654321}))
        self.assertEqual(mock_connect_meshtastic.call_count, 4)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_get_my_node_id_no_client(self, mock_connect_meshtastic):
        """Test that get_my_node_id returns None when no client is available."""
        plugin = MockPlugin()

        mock_connect_meshtastic.return_value = None

        result = plugin.get_my_node_id()

        self.assertIsNone(result)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_get_my_node_id_no_myinfo(self, mock_connect_meshtastic):
        """Test that get_my_node_id returns None when client has no myInfo."""
        plugin = MockPlugin()

        # Mock client without myInfo
        mock_client = MagicMock()
        mock_client.myInfo = None
        mock_connect_meshtastic.return_value = mock_client

        result = plugin.get_my_node_id()

        self.assertIsNone(result)

    @patch.object(MockPlugin, "get_my_node_id")
    def test_is_direct_message_true(self, mock_get_my_node_id):
        """Test that is_direct_message returns True for direct messages."""
        plugin = MockPlugin()
        mock_get_my_node_id.return_value = 123456789

        packet = {"to": 123456789}

        result = plugin.is_direct_message(packet)

        self.assertTrue(result)

    @patch.object(MockPlugin, "get_my_node_id")
    def test_is_direct_message_false(self, mock_get_my_node_id):
        """Test that is_direct_message returns False for broadcast messages."""
        plugin = MockPlugin()
        mock_get_my_node_id.return_value = 123456789

        packet = {"to": 987654321}  # Different node ID

        result = plugin.is_direct_message(packet)

        self.assertFalse(result)

    @patch.object(MockPlugin, "get_my_node_id")
    def test_is_direct_message_no_to_field(self, mock_get_my_node_id):
        """Test that is_direct_message returns False when packet has no 'to' field."""
        plugin = MockPlugin()
        mock_get_my_node_id.return_value = 123456789

        packet = {}  # No 'to' field

        result = plugin.is_direct_message(packet)

        self.assertFalse(result)

    @patch.object(MockPlugin, "get_my_node_id")
    def test_is_direct_message_no_node_id(self, mock_get_my_node_id):
        """Test that is_direct_message returns False when node ID is unavailable."""
        plugin = MockPlugin()
        mock_get_my_node_id.return_value = None

        packet = {"to": 123456789}

        result = plugin.is_direct_message(packet)

        self.assertFalse(result)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    def test_is_direct_message_with_none_node_id(self, mock_connect_meshtastic):
        """Test is_direct_message when get_my_node_id returns None."""
        plugin = MockPlugin()

        # Mock connect_meshtastic to return None (no client)
        mock_connect_meshtastic.return_value = None

        packet = {"to": 123456789}

        result = plugin.is_direct_message(packet)

        self.assertFalse(result)

    @patch("mmrelay.plugins.base_plugin.delete_plugin_data")
    def test_delete_node_data_database_error(self, mock_delete_plugin_data):
        """Test that the `delete_node_data` wrapper propagates exceptions from `db_utils`.

        This test ensures that if the underlying `db_utils.delete_plugin_data`
        function were to raise an exception, the `BasePlugin` wrapper would not
        suppress it. This is a test of the wrapper's behavior, not the current
        implementation of the `db_utils` function.
        """
        plugin = MockPlugin()
        mock_delete_plugin_data.side_effect = sqlite3.Error(
            "Database connection failed"
        )

        # Should raise the database error from the mocked db_utils function
        with self.assertRaisesRegex(sqlite3.Error, "Database connection failed"):
            plugin.delete_node_data(123456789)
        # Ensure it attempted the delete
        mock_delete_plugin_data.assert_called_once_with("test_plugin", 123456789)

    @patch("mmrelay.plugins.base_plugin.store_plugin_data")
    def test_set_node_data_database_error(self, mock_store):
        """Test that the `set_node_data` wrapper propagates exceptions from `db_utils`.

        This test ensures that if the underlying `db_utils.store_plugin_data`
        function were to raise an exception, the `BasePlugin` wrapper would not
        suppress it. This is a test of the wrapper's behavior, not the current
        implementation of the `db_utils` function.
        """
        plugin = MockPlugin()
        mock_store.side_effect = sqlite3.Error("Database connection failed")

        # Should raise the database error from the mocked db_utils function
        with self.assertRaisesRegex(sqlite3.Error, "Database connection failed"):
            plugin.set_node_data(123, "test_value")

    @patch("mmrelay.plugins.base_plugin.get_plugin_data")
    def test_get_plugin_data_database_error(self, mock_get):
        """Test get_data propagates database errors from get_plugin_data (actual behavior - get_plugin_data doesn't catch exceptions)."""
        plugin = MockPlugin()
        mock_get.side_effect = sqlite3.Error("Database connection failed")

        with self.assertRaisesRegex(sqlite3.Error, "Database connection failed"):
            plugin.get_data()

    @patch("mmrelay.plugins.base_plugin.get_plugin_data_for_node")
    def test_get_node_data_database_error(self, mock_get):
        """Test that the `get_node_data` wrapper propagates exceptions from `db_utils`.

        This test ensures that if the underlying `db_utils.get_plugin_data_for_node`
        function were to raise an exception, the `BasePlugin` wrapper would not
        suppress it. This is a test of the wrapper's behavior, not the current
        implementation of the `db_utils` function.
        """
        plugin = MockPlugin()
        mock_get.side_effect = sqlite3.Error("Database connection failed")

        # Should raise the database error from the mocked db_utils function
        with self.assertRaisesRegex(sqlite3.Error, "Database connection failed"):
            plugin.get_node_data(123456789)

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_connection_error(self, mock_connect_matrix):
        """Test send_matrix_message handles connection errors."""
        plugin = MockPlugin()
        mock_connect_matrix.side_effect = RuntimeError("Connection failed")

        async def run_test() -> None:
            with self.assertRaises(RuntimeError):
                await plugin.send_matrix_message("!room:matrix.org", "Test message")

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_send_error(self, mock_connect_matrix):
        """Test send_matrix_message handles send errors."""
        plugin = MockPlugin()
        mock_client = AsyncMock()
        mock_client.room_send.side_effect = RuntimeError("Send failed")
        _confirm_plaintext(mock_client, "!room:matrix.org")
        mock_connect_matrix.return_value = mock_client

        async def run_test() -> None:
            # Should raise an exception due to send failure
            with self.assertRaises(RuntimeError):
                await plugin.send_matrix_message("!room:matrix.org", "Test message")

        asyncio.run(run_test())

    def test_store_node_data_json_serialization_error(self):
        """Test store_node_data handles JSON serialization errors gracefully."""
        plugin = MockPlugin()
        unserializable_data = {"key": set([1, 2, 3])}  # sets are not JSON serializable

        with patch("mmrelay.plugins.base_plugin.get_plugin_data_for_node") as mock_get:
            mock_get.return_value = []
            # Should not raise - error handling is in db_utils
            plugin.store_node_data("!node123", unserializable_data)

    @patch("mmrelay.plugins.base_plugin.store_plugin_data")
    def test_store_node_data_database_error(self, mock_store):
        """Test store_node_data propagates database errors (line 143)."""
        plugin = MockPlugin()
        test_data = {"key": "value"}

        # Mock get_plugin_data_for_node to return existing data
        with patch("mmrelay.plugins.base_plugin.get_plugin_data_for_node") as mock_get:
            mock_get.return_value = []

            # Mock store_plugin_data to raise database error
            mock_store.side_effect = sqlite3.Error("Database connection failed")

            # Should propagate the database error
            with self.assertRaisesRegex(sqlite3.Error, "Database connection failed"):
                plugin.store_node_data("!node123", test_data)

    def test_store_node_data_max_data_rows_enforcement(self):
        """Test store_node_data enforces max_data_rows_per_node limit."""
        plugin = MockPlugin()
        plugin.max_data_rows_per_node = 2  # Set low limit for testing

        # Mock existing data at the limit
        existing_data = [{"data": "item1"}, {"data": "item2"}]

        with patch("mmrelay.plugins.base_plugin.get_plugin_data_for_node") as mock_get:
            with patch("mmrelay.plugins.base_plugin.store_plugin_data") as mock_store:
                mock_get.return_value = existing_data

                # Adding new data should trigger truncation
                new_data = {"data": "item3"}
                plugin.store_node_data("!node123", new_data)

                # The logic is: append new data first, then truncate to max_data_rows_per_node
                # So existing_data + [new_data], then take last 2 items
                expected_data = [{"data": "item2"}, {"data": "item3"}]
                mock_store.assert_called_once_with(
                    "test_plugin", "!node123", expected_data
                )

    def test_store_node_data_circular_reference_handling(self) -> None:
        """Test store_node_data handles circular references gracefully."""
        plugin = MockPlugin()
        circular_data: dict = {"key": "value"}
        circular_data["self_ref"] = circular_data

        with patch("mmrelay.plugins.base_plugin.get_plugin_data_for_node") as mock_get:
            mock_get.return_value = []
            # Should not raise - JSON error handling is in db_utils
            plugin.store_node_data("!node123", circular_data)

    def test_plugin_initialization_class_level_fallback(self):
        """Test plugin initialization using class-level plugin_name fallback (line 118)."""

        # Create a plugin class without instance-level plugin_name
        class TestClassLevelPlugin(BasePlugin):
            plugin_name = "class_level_plugin"

            async def handle_meshtastic_message(
                self, packet, formatted_message, longname, meshnet_name
            ) -> bool:
                return False

            async def handle_room_message(self, _room, _event, _full_message) -> bool:
                return False

        plugin = TestClassLevelPlugin()
        self.assertEqual(plugin.plugin_name, "class_level_plugin")

    @patch(
        "mmrelay.plugins.base_plugin.config",
        {
            "matrix_rooms": {
                "room1": {"id": "!room1:matrix.org", "meshtastic_channel": 0},
                "room2": {"id": "!room2:matrix.org", "meshtastic_channel": 1},
            }
        },
    )
    def test_plugin_initialization_dict_matrix_rooms(self):
        """Test plugin initialization with dict format matrix_rooms (line 143)."""
        plugin = MockPlugin()
        self.assertEqual(plugin.mapped_channels, [0, 1])

    @patch(
        "mmrelay.plugins.base_plugin.config",
        {
            "matrix_rooms": [
                {"id": "!room1:matrix.org", "meshtastic_channel": 0},
                {"id": "!room2:matrix.org", "meshtastic_channel": 1},
            ]
        },
    )
    def test_plugin_initialization_list_matrix_rooms(self):
        """Test plugin initialization with list format matrix_rooms (line 163)."""
        plugin = MockPlugin()
        self.assertEqual(plugin.mapped_channels, [0, 1])

    @patch(
        "mmrelay.plugins.base_plugin.config",
        {"meshtastic": {"plugin_response_delay": 0.5}},  # Below minimum
    )
    @patch("mmrelay.plugins.base_plugin.plugins_logger")
    def test_response_delay_deprecated_warning(self, mock_plugins_logger):
        """Test deprecated plugin_response_delay warning (lines 186-195)."""
        # Reset global warning flag
        import mmrelay.plugins.base_plugin as bp

        bp._deprecated_warning_shown = False

        plugin = MockPlugin()
        self.assertEqual(plugin.response_delay, bp.MINIMUM_MESSAGE_DELAY)
        mock_plugins_logger.warning.assert_called()

    @patch(
        "mmrelay.plugins.base_plugin.config",
        {"meshtastic": {"message_delay": 0.3}},  # Below minimum
    )
    @patch("mmrelay.plugins.base_plugin.plugins_logger")
    def test_response_delay_minimum_enforcement_with_warning(self, mock_plugins_logger):
        """Test minimum delay enforcement with warning (lines 200-221)."""
        # Reset global warning flags
        import mmrelay.plugins.base_plugin as bp

        bp._warned_delay_values.clear()
        bp._plugins_low_delay_warned = False

        plugin = MockPlugin()
        self.assertEqual(plugin.response_delay, bp.MINIMUM_MESSAGE_DELAY)
        mock_plugins_logger.warning.assert_called()

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_config_not_dict(self, mock_clear, mock_schedule):
        """Test start with non-dict schedule config (line 231)."""
        plugin = MockPlugin()
        plugin.config = {"schedule": "invalid"}  # String instead of dict

        plugin.start()
        # clear_plugin_jobs SHOULD be called to ensure clean restart
        mock_clear.assert_called_once_with("test_plugin")

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_no_schedule_config(self, mock_clear, mock_schedule):
        """Test start with no schedule configuration (lines 239-240)."""
        plugin = MockPlugin()
        plugin.config = {"schedule": {}}  # Empty dict

        plugin.start()
        # clear_plugin_jobs SHOULD be called to ensure clean restart even with no schedule
        mock_clear.assert_called_once_with("test_plugin")

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_no_plugin_name_error(self, mock_clear, mock_schedule):
        """Test start error when plugin_name is missing (lines 244-245)."""

        # Create a plugin without a name
        class NoNamePlugin(BasePlugin):
            plugin_name = None  # Explicitly set to None

            async def handle_meshtastic_message(
                self, packet, formatted_message, longname, meshnet_name
            ) -> bool:
                return False

            async def handle_room_message(self, _room, _event, _full_message) -> bool:
                return False

        with self.assertRaises(ValueError) as cm:
            NoNamePlugin()

        self.assertIn("missing plugin_name definition", str(cm.exception))

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_with_hours_and_at(self, mock_clear, mock_schedule):
        """Test start schedule with hours and at configuration (lines 258-260)."""
        mock_job_obj = MagicMock()
        mock_schedule.return_value = mock_job_obj

        plugin = MockPlugin()
        plugin.config = {"schedule": {"hours": 2, "at": "10:30"}}

        plugin.start()
        mock_schedule.assert_called_once_with("test_plugin", 2)
        mock_job_obj.hours.at.assert_called_once_with("10:30")

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_with_minutes_and_at(self, mock_clear, mock_schedule):
        """Test start schedule with minutes and at configuration (lines 264-266)."""
        mock_job_obj = MagicMock()
        mock_schedule.return_value = mock_job_obj

        plugin = MockPlugin()
        plugin.config = {"schedule": {"minutes": 15, "at": "30"}}

        plugin.start()
        mock_schedule.assert_called_once_with("test_plugin", 15)
        mock_job_obj.minutes.at.assert_called_once_with("30")

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_with_hours_only(self, mock_clear, mock_schedule):
        """Test start schedule with hours only (lines 270-272)."""
        mock_job_obj = MagicMock()
        mock_schedule.return_value = mock_job_obj

        plugin = MockPlugin()
        plugin.config = {"schedule": {"hours": 3}}

        plugin.start()
        mock_schedule.assert_called_once_with("test_plugin", 3)
        mock_job_obj.hours.do.assert_called_once()

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_with_minutes_only(self, mock_clear, mock_schedule):
        """Test start schedule with minutes only (lines 274-276)."""
        mock_job_obj = MagicMock()
        mock_schedule.return_value = mock_job_obj

        plugin = MockPlugin()
        plugin.config = {"schedule": {"minutes": 30}}

        plugin.start()
        mock_schedule.assert_called_once_with("test_plugin", 30)
        mock_job_obj.minutes.do.assert_called_once()

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_with_seconds_only(self, mock_clear, mock_schedule):
        """Test start schedule with seconds only (lines 278-280)."""
        mock_job_obj = MagicMock()
        mock_schedule.return_value = mock_job_obj

        plugin = MockPlugin()
        plugin.config = {"schedule": {"seconds": 45}}

        plugin.start()
        mock_schedule.assert_called_once_with("test_plugin", 45)
        mock_job_obj.seconds.do.assert_called_once()

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_invalid_config(self, mock_clear, mock_schedule):
        """Test start with invalid schedule configuration (lines 281-287)."""
        mock_schedule.side_effect = ValueError("Invalid schedule")

        plugin = MockPlugin()
        plugin.config = {"schedule": {"hours": "invalid"}}

        plugin.start()
        # Should log warning but not raise exception

    @patch("mmrelay.plugins.base_plugin.schedule_job")
    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_start_schedule_job_none(self, mock_clear, mock_schedule):
        """Test start when schedule_job returns None (lines 289-295)."""
        mock_schedule.return_value = None

        plugin = MockPlugin()
        plugin.config = {"schedule": {"hours": 1}}

        plugin.start()
        # Should log warning about unable to set up scheduled job

    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_stop_with_stop_event(self, mock_clear):
        """Test stop method with existing stop event (lines 306-309)."""
        plugin = MockPlugin()
        plugin._stop_event = MagicMock()

        plugin.stop()

        plugin._stop_event.set.assert_called_once()
        mock_clear.assert_called_once_with("test_plugin")

    @patch("mmrelay.plugins.base_plugin.clear_plugin_jobs")
    def test_stop_on_stop_exception(self, mock_clear):
        """Test stop method when on_stop raises exception (lines 312-314)."""
        plugin = MockPlugin()

        # Override on_stop to raise exception
        def failing_on_stop():
            raise RuntimeError("Stop failed")

        plugin.on_stop = failing_on_stop

        with patch.object(plugin.logger, "exception") as mock_logger_exception:
            plugin.stop()
            mock_logger_exception.assert_called_once()

    def test_background_job_default_implementation(self):
        """Test background_job default implementation (line 336)."""
        plugin = MockPlugin()
        # Should not raise and should do nothing
        result = plugin.background_job()
        self.assertIsNone(result)

    def test_strip_raw_comprehensive(self):
        """Test strip_raw method functionality (line 355)."""
        plugin = MockPlugin()

        # Test dict with raw key
        data_with_raw = {"key": "value", "raw": b"binary_data"}
        result = plugin.strip_raw(data_with_raw)
        self.assertEqual(result, {"key": "value"})

        # Test nested structure
        nested_data = {"data": {"raw": b"binary", "other": "value"}, "normal": "data"}
        result = plugin.strip_raw(nested_data)
        self.assertEqual(result, {"data": {"other": "value"}, "normal": "data"})

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.base_plugin.queue_message")
    def test_send_message_no_client(self, mock_queue, mock_connect):
        """Test send_message when no meshtastic client available (lines 431-432)."""
        mock_connect.return_value = None

        plugin = MockPlugin()
        result = plugin.send_message("test", channel=0)

        self.assertFalse(result)
        mock_connect.assert_called_once()

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.base_plugin.queue_message")
    def test_send_message_with_destination(self, mock_queue, mock_connect):
        """Test send_message with destination_id (lines 440-443)."""
        mock_client = MagicMock()
        mock_connect.return_value = mock_client
        mock_queue.return_value = True

        plugin = MockPlugin()
        result = plugin.send_message("test", channel=0, destination_id="!node123")

        self.assertTrue(result)
        # Check that destinationId was included in the call
        call_args = mock_queue.call_args[1]
        self.assertEqual(call_args["destinationId"], "!node123")

    @patch("mmrelay.plugins.base_plugin.get_plugin_data_for_node")
    @patch("mmrelay.plugins.base_plugin.store_plugin_data")
    def test_store_node_data_with_list(self, mock_store, mock_get):
        """Test store_node_data with list input (line 532)."""
        mock_get.return_value = [{"existing": "data"}]

        plugin = MockPlugin()
        plugin.store_node_data("!node123", [{"new": "data1"}, {"new": "data2"}])

        # Should extend existing data with list
        expected_data = [{"existing": "data"}, {"new": "data1"}, {"new": "data2"}]
        mock_store.assert_called_once_with("test_plugin", "!node123", expected_data)

    @patch("mmrelay.plugins.base_plugin.get_plugin_data_dir")
    def test_get_plugin_data_dir_with_subdir(self, mock_get_dir):
        """Test get_plugin_data_dir with subdirectory (lines 607-609)."""
        mock_get_dir.return_value = "/base/plugin/dir/subdir"

        plugin = CoreMockPlugin()
        result = plugin.get_plugin_data_dir("subdir")

        expected_path = "/base/plugin/dir/subdir"
        self.assertEqual(result, expected_path)
        mock_get_dir.assert_called_once_with(
            "test_plugin", subdir="subdir", plugin_type="core"
        )

    def test_is_core_plugin_inferred_from_type_error(self):
        """Test is_core_plugin inference when inspect.getfile raises TypeError."""

        class DynamicPlugin(BasePlugin):
            plugin_name = "dynamic"
            is_core_plugin = None

            async def handle_meshtastic_message(
                self, packet, formatted_message, longname, meshnet_name
            ) -> bool:
                return False

            async def handle_room_message(self, _room, _event, _full_message) -> bool:
                return False

        with (
            patch("mmrelay.plugins.base_plugin.config", {"plugins": {}}),
            patch("mmrelay.plugins.base_plugin.inspect.getfile", side_effect=TypeError),
        ):
            plugin = DynamicPlugin()
            self.assertFalse(plugin.is_core_plugin)

    def test_config_plugin_none_treated_as_empty(self):
        """Plugin config that is None should be treated as empty dict."""
        config = {"plugins": {"test_plugin": None}}

        with patch("mmrelay.plugins.base_plugin.config", config):
            plugin = MockPlugin()
            self.assertEqual(plugin.config, {})

    def test_config_plugin_non_dict_logs_warning(self):
        """Plugin config that is non-dict should log warning and use empty dict."""

        class NonDictPlugin(BasePlugin):
            plugin_name = "test_plugin"
            is_core_plugin = True

            async def handle_meshtastic_message(
                self, packet, formatted_message, longname, meshnet_name
            ) -> bool:
                return False

            async def handle_room_message(self, _room, _event, _full_message) -> bool:
                return False

        config = {"plugins": {"test_plugin": "invalid"}}
        with patch("mmrelay.plugins.base_plugin.config", config):
            plugin = NonDictPlugin()
            self.assertIsInstance(plugin.config, dict)

    def test_channels_not_list_wrapped(self):
        """channels config as non-list should be wrapped in a list."""
        config = {
            "plugins": {"test_plugin": {"active": True, "channels": 0}},
            "matrix": {"rooms": [{"id": "!r:matrix.org", "meshtastic_channel": 0}]},
        }

        with patch("mmrelay.plugins.base_plugin.config", config):
            plugin = CoreMockPlugin()
            self.assertEqual(plugin.channels, [0])

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_none_client(self, mock_connect):
        """send_matrix_message should return None when Matrix client is unavailable."""
        mock_connect.return_value = None

        async def run_test() -> None:
            result = await MockPlugin().send_matrix_message("!room:matrix.org", "test")
            self.assertIsNone(result)

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_formatted(self, mock_connect):
        """send_matrix_message with formatted=True should include HTML content."""
        mock_client = AsyncMock()
        _confirm_plaintext(mock_client, "!room:matrix.org")
        mock_connect.return_value = mock_client

        async def run_test() -> None:
            plugin = MockPlugin()
            await plugin.send_matrix_message(
                "!room:matrix.org", "**bold**", formatted=True
            )
            call_kwargs = mock_client.room_send.call_args.kwargs
            self.assertIn("formatted_body", call_kwargs["content"])
            self.assertIn("format", call_kwargs["content"])

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_message_includes_reply_relation(self, mock_connect):
        """send_matrix_message should attach m.relates_to when replying."""
        mock_client = AsyncMock()
        _confirm_plaintext(mock_client, "!room:matrix.org")
        mock_connect.return_value = mock_client

        async def run_test() -> None:
            plugin = MockPlugin()
            await plugin.send_matrix_message(
                "!room:matrix.org",
                "reply body",
                formatted=False,
                reply_to_event_id="$event123",
            )
            content = mock_client.room_send.call_args.kwargs["content"]
            self.assertEqual(
                content["m.relates_to"]["m.in_reply_to"]["event_id"], "$event123"
            )

        asyncio.run(run_test())

    def test_get_matching_matrix_command_with_match(self):
        """get_matching_matrix_command should return the matching command."""

        class MultiCmdPlugin(BasePlugin):
            plugin_name = "multi"
            is_core_plugin = True

            async def handle_meshtastic_message(
                self,
                _packet: object,
                _formatted_message: object,
                _longname: object,
                _meshnet_name: object,
            ) -> bool:
                return False

            async def handle_room_message(
                self, _room: object, _event: object, _full_message: object
            ) -> bool:
                return False

            def get_matrix_commands(self) -> list[str]:
                return ["cmd1", "cmd2"]

        with patch("mmrelay.plugins.base_plugin.config", {"plugins": {}}):
            plugin = MultiCmdPlugin()

        mock_event = MagicMock()
        mock_event.body = "@testbot:example.org: !cmd2 value"
        mock_event.source = {"content": {"formatted_body": ""}}
        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.get_matching_matrix_command(mock_event)
            self.assertEqual(result, "cmd2")

    def test_get_matching_matrix_command_with_args_matches_formatted_mention_pill(self):
        """get_matching_matrix_command_with_args should parse command+args from formatted mention pills."""

        class MultiCmdPlugin(BasePlugin):
            plugin_name = "multi"
            is_core_plugin = True

            async def handle_meshtastic_message(
                self,
                _packet: object,
                _formatted_message: object,
                _longname: object,
                _meshnet_name: object,
            ) -> bool:
                return False

            async def handle_room_message(
                self, _room: object, _event: object, _full_message: object
            ) -> bool:
                return False

            def get_matrix_commands(self) -> list[str]:
                return ["cmd1", "cmd2"]

        with patch("mmrelay.plugins.base_plugin.config", {"plugins": {}}):
            plugin = MultiCmdPlugin()

        mock_event = MagicMock()
        mock_event.body = "not a command"
        mock_event.source = {
            "content": {
                "formatted_body": (
                    '<a href="https://matrix.to/#/%40testbot%3Aexample.org">'
                    "TestRelay</a>: !cmd2 value"
                )
            }
        }

        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.get_matching_matrix_command_with_args(mock_event)
            self.assertEqual(result, ("cmd2", "value"))

    def test_get_matching_matrix_command_no_match(self):
        """get_matching_matrix_command should return None when nothing matches."""

        class MultiCmdPlugin2(BasePlugin):
            plugin_name = "multi2"
            is_core_plugin = True

            async def handle_meshtastic_message(
                self,
                _packet: object,
                _formatted_message: object,
                _longname: object,
                _meshnet_name: object,
            ) -> bool:
                return False

            async def handle_room_message(
                self, _room: object, _event: object, _full_message: object
            ) -> bool:
                return False

            def get_matrix_commands(self) -> list[str]:
                return ["cmd1"]

        with patch("mmrelay.plugins.base_plugin.config", {"plugins": {}}):
            plugin = MultiCmdPlugin2()

        mock_event = MagicMock()
        mock_event.body = "!cmd1"
        mock_event.source = {"content": {"formatted_body": ""}}
        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.get_matching_matrix_command(mock_event)
            self.assertIsNone(result)

    def test_extract_command_args_with_match(self):
        """extract_command_args should use shared parser semantics for args extraction."""
        plugin = CoreMockPlugin()
        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.extract_command_args(
                "test_plugin",
                "@testbot:example.org: !test_plugin arg1 arg2",
            )
            self.assertEqual(result, "arg1 arg2")

    def test_extract_command_args_from_event_uses_shared_parse_result(self):
        """event-based extraction should reuse shared parsing when plain body is not command text."""
        plugin = CoreMockPlugin()
        event = MagicMock()
        event.body = "not a command"
        event.source = {
            "content": {
                "formatted_body": (
                    '<a href="https://matrix.to/#/%40testbot%3Aexample.org">'
                    "TestRelay</a>: !test_plugin alpha beta"
                )
            }
        }

        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.extract_command_args("test_plugin", event=event)
            self.assertEqual(result, "alpha beta")

    def test_extract_command_args_no_match(self):
        """extract_command_args should return None when command doesn't match."""
        plugin = CoreMockPlugin()
        with patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"):
            result = plugin.extract_command_args(
                "test_plugin", "TestRelay: !test_plugin"
            )
            self.assertIsNone(result)

    def test_extract_command_args_allows_bare_command_when_mentions_disabled(self):
        """Non-core plugins should keep bare-command parsing when mentions are disabled."""
        plugin = MockPlugin()
        plugin.config[CONFIG_KEY_REQUIRE_BOT_MENTION] = False
        result = plugin.extract_command_args("test_plugin", "!test_plugin alpha beta")
        self.assertEqual(result, "alpha beta")

    def test_parse_mesh_bang_command_with_args(self):
        """parse_mesh_bang_command should parse command and trailing args."""
        plugin = MockPlugin()
        result = plugin.parse_mesh_bang_command(
            "   !weather  90210  ", ("weather", "hourly")
        )
        self.assertEqual(result, ("weather", "90210"))

    def test_parse_mesh_bang_command_case_insensitive_and_canonical(self):
        """parse_mesh_bang_command should return canonical command spelling."""
        plugin = MockPlugin()
        result = plugin.parse_mesh_bang_command(
            "!BATTERYLEVEL node123", ("batteryLevel", "voltage")
        )
        self.assertEqual(result, ("batteryLevel", "node123"))

    def test_parse_mesh_bang_command_no_match(self):
        """parse_mesh_bang_command should return None when no command matches."""
        plugin = MockPlugin()
        self.assertIsNone(
            plugin.parse_mesh_bang_command("please use !weather 90210", ("weather",))
        )

    def test_parse_mesh_bang_command_allow_anywhere(self):
        """parse_mesh_bang_command should support embedded matching when requested."""
        plugin = MockPlugin()
        result = plugin.parse_mesh_bang_command(
            "please use !weather 90210", ("weather",), allow_anywhere=True
        )
        self.assertEqual(result, ("weather", "90210"))

    def test_parse_mesh_bang_command_non_string_or_empty_commands(self):
        """parse_mesh_bang_command should return None for invalid inputs."""
        plugin = MockPlugin()
        self.assertIsNone(plugin.parse_mesh_bang_command(12345, ("weather",)))
        self.assertIsNone(plugin.parse_mesh_bang_command("!weather", ()))

    def test_get_matching_matrix_command_display_name_fallback(self):
        """get_matching_matrix_command should match display-name prefix as fallback."""
        plugin = CoreMockPlugin()
        mock_event = MagicMock()
        mock_event.body = "TestBot: !test_plugin"
        mock_event.source = {"content": {"formatted_body": ""}}
        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestBot"),
        ):
            result = plugin.get_matching_matrix_command(mock_event)
        self.assertEqual(result, "test_plugin")

    def test_get_matching_matrix_command_display_name_whitespace_separator(self):
        """get_matching_matrix_command should match display-name with whitespace separator."""
        plugin = CoreMockPlugin()
        mock_event = MagicMock()
        mock_event.body = "TestBot !test_plugin"
        mock_event.source = {"content": {"formatted_body": ""}}
        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestBot"),
        ):
            result = plugin.get_matching_matrix_command_with_args(mock_event)
        self.assertEqual(result, ("test_plugin", ""))

    def test_get_matching_matrix_command_mxid_takes_precedence_over_display_name(self):
        """MXID mention should take precedence over display-name fallback."""
        plugin = CoreMockPlugin()
        mock_event = MagicMock()
        mock_event.body = "@testbot:example.org: !test_plugin"
        mock_event.source = {"content": {"formatted_body": ""}}
        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestBot"),
        ):
            result = plugin.get_matching_matrix_command_with_args(mock_event)
        self.assertEqual(result, ("test_plugin", ""))

    def test_extract_command_args_display_name_no_match_without_name_configured(self):
        """extract_command_args should not match display name when bot_user_name is None."""
        plugin = CoreMockPlugin()
        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", None),
        ):
            result = plugin.extract_command_args("test_plugin", "TestBot: !test_plugin")
        self.assertIsNone(result)

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_reaction_success(self, mock_connect):
        """Test send_matrix_reaction sends reaction when client available (lines 768-785)."""
        plugin = MockPlugin()
        plugin.logger = MagicMock()
        mock_client = AsyncMock()
        mock_connect.return_value = mock_client

        async def run_test() -> None:
            await plugin.send_matrix_reaction("!room:matrix.org", "$event_id", "✅")
            mock_client.room_send.assert_called_once()
            call_kwargs = mock_client.room_send.call_args.kwargs
            self.assertEqual(call_kwargs["room_id"], "!room:matrix.org")
            self.assertEqual(call_kwargs["message_type"], "m.reaction")
            self.assertEqual(
                call_kwargs["content"]["m.relates_to"]["event_id"], "$event_id"
            )
            self.assertEqual(call_kwargs["content"]["m.relates_to"]["key"], "✅")
            self.assertTrue(call_kwargs["content"][MATRIX_SUPPRESS_KEY])

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_reaction_no_client(self, mock_connect):
        """Test send_matrix_reaction logs error when client is None (lines 768-770)."""
        plugin = MockPlugin()
        plugin.logger = MagicMock()
        mock_connect.return_value = None

        async def run_test() -> None:
            await plugin.send_matrix_reaction("!room", "$event", "✅")
            plugin.logger.error.assert_called_once_with(
                "Failed to connect to Matrix client"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_send_matrix_reaction_send_exception(self, mock_connect):
        """Test send_matrix_reaction catches send exception (lines 786-787)."""
        plugin = MockPlugin()
        plugin.logger = MagicMock()
        mock_client = AsyncMock()
        mock_client.room_send.side_effect = RuntimeError("send failed")
        mock_connect.return_value = mock_client

        async def run_test() -> None:
            await plugin.send_matrix_reaction("!room", "$event", "✅")
            plugin.logger.warning.assert_called_once_with(
                "Failed to send reaction", exc_info=True
            )

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
