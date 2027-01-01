#!/usr/bin/env python3
"""
Test suite for the MMRelay help plugin.

Tests the help command functionality including:
- General help command listing all available commands
- Specific help command for individual plugins
- Command discovery from loaded plugins
- Matrix room message handling
- Plugin description retrieval
"""

import asyncio
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from nio import RoomSendError, RoomSendResponse

from mmrelay.constants.messages import (
    MSG_AVAILABLE_COMMANDS_PREFIX,
    MSG_COMMAND_HELP,
    MSG_NO_SUCH_COMMAND,
)
from mmrelay.plugins.help_plugin import Plugin


def _send_response(room_id: str, status: int = 200) -> RoomSendResponse:
    response = RoomSendResponse("$sent", room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


def _accepted_send(room_id: str, *_args: object, **_kwargs: object) -> RoomSendResponse:
    return _send_response(room_id)


class TestHelpPlugin(unittest.TestCase):
    """Test cases for the help plugin."""

    def setUp(self):
        """
        Set up the test fixture by creating a Plugin instance and configuring its mocked collaborators.

        Configures:
        - plugin: instantiated Plugin with a mocked logger and get_require_bot_mention returning False.
        - send_matrix_message: asynchronous mock for sending Matrix messages.
        - mock_plugin1: provides matrix commands ["nodes", "health"] and description "Show mesh nodes and health".
        - mock_plugin2: provides matrix commands ["weather"] and description "Show weather forecast".
        - mock_plugin3: provides matrix commands ["help"] and description "List supported relay commands".
        """
        self.plugin = Plugin()
        self.plugin.logger = MagicMock()
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)

        # Mock Matrix client methods
        self.plugin.send_matrix_message = AsyncMock(side_effect=_accepted_send)
        self.plugin.send_matrix_reaction = AsyncMock()

        # Create mock plugins for testing
        self.mock_plugin1 = MagicMock()
        self.mock_plugin1.get_matrix_commands.return_value = ["nodes", "health"]
        self.mock_plugin1.description = "Show mesh nodes and health"

        self.mock_plugin2 = MagicMock()
        self.mock_plugin2.get_matrix_commands.return_value = ["weather"]
        self.mock_plugin2.description = "Show weather forecast"

        self.mock_plugin3 = MagicMock()
        self.mock_plugin3.get_matrix_commands.return_value = ["help"]
        self.mock_plugin3.description = "List supported relay commands"

    def test_plugin_name(self):
        """
        Verify that the plugin's name is set to "help".
        """
        self.assertEqual(self.plugin.plugin_name, "help")

    def test_description_property(self):
        """
        Test that the help plugin's description property returns the expected string.
        """
        description = self.plugin.description
        self.assertEqual(description, "List supported relay commands")

    def test_get_matrix_commands(self):
        """
        Test that the help plugin reports 'help' as its supported Matrix command.
        """
        commands = self.plugin.get_matrix_commands()
        self.assertEqual(commands, ["help"])

    def test_get_mesh_commands(self):
        """
        Test that the help plugin reports no supported Meshtastic commands.
        """
        commands = self.plugin.get_mesh_commands()
        self.assertEqual(commands, [])

    def test_handle_meshtastic_message_always_false(self):
        """
        Test that handle_meshtastic_message always returns False, regardless of input.
        """

        async def run_test() -> None:
            """
            Asynchronously tests that handle_meshtastic_message always returns False for the help plugin.
            """
            result = await self.plugin.handle_meshtastic_message(
                {}, "formatted_message", "longname", "meshnet_name"
            )
            self.assertFalse(result)

        asyncio.run(run_test())

    def test_handle_room_message_no_match(self):
        """
        Test that handle_room_message returns False and does not send a message when the event does not match the help command.
        """
        self.plugin.matches = MagicMock(return_value=False)

        room = MagicMock()
        event = MagicMock()
        event.body = "full_message"
        event.source = {"content": {"formatted_body": ""}}

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestRelay"),
        ):

            async def run_test() -> None:
                """
                Verify that handle_room_message returns False and does not send a Matrix message when the event does not match the help command.

                Asserts that:
                - The call result is False.
                - send_matrix_message was not called.
                """
                result = await self.plugin.handle_room_message(
                    room, event, "full_message"
                )
                self.assertFalse(result)
                self.plugin.send_matrix_message.assert_not_called()
                self.plugin.send_matrix_reaction.assert_not_called()

            asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_accepts_supported_mxid_mention_end_to_end(
        self, mock_load_plugins
    ):
        """Supported MXID mention form should be parsed and handled end-to-end."""
        mock_load_plugins.return_value = [self.mock_plugin3]
        self.plugin.get_require_bot_mention = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:example.org"
        event = MagicMock()
        event.event_id = "$evt1"
        event.body = "@testbot:example.org: !help"
        event.source = {"content": {"formatted_body": ""}}

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestRelay"),
        ):

            async def run_test() -> None:
                result = await self.plugin.handle_room_message(room, event, event.body)
                self.assertTrue(result)
                self.plugin.send_matrix_message.assert_called_once()
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!test:example.org", "$evt1", "✅"
                )

            asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_accepts_formatted_mention_pill_with_display_text(
        self, mock_load_plugins
    ):
        """
        Formatted mention pills should match by MXID href even when visible text is a display name.
        """
        mock_load_plugins.return_value = [self.mock_plugin2, self.mock_plugin3]
        self.plugin.get_require_bot_mention = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:example.org"
        event = MagicMock()
        event.event_id = "$evt-pill"
        event.body = "not a command"
        event.source = {
            "content": {
                "formatted_body": (
                    '<a href="https://matrix.to/#/%40testbot%3Aexample.org">'
                    "TestRelay</a>: !help weather"
                )
            }
        }

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestRelay"),
        ):

            async def run_test() -> None:
                result = await self.plugin.handle_room_message(room, event, event.body)
                self.assertTrue(result)
                self.plugin.send_matrix_message.assert_called_once()
                sent = self.plugin.send_matrix_message.call_args.args[1]
                self.assertEqual(
                    sent,
                    MSG_COMMAND_HELP.format(
                        command="weather", description=self.mock_plugin2.description
                    ),
                )
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!test:example.org", "$evt-pill", "✅"
                )

            asyncio.run(run_test())

    def test_handle_room_message_rejects_formatted_link_without_bot_mxid_target(self):
        """Formatted links that do not target the bot MXID should not be claimed."""
        self.plugin.get_require_bot_mention = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:example.org"
        event = MagicMock()
        event.body = "not a command"
        event.source = {
            "content": {
                "formatted_body": (
                    '<a href="https://matrix.to/#/%40relay%3Aexample.com">'
                    "TestRelay</a>: !help"
                )
            }
        }

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestRelay"),
        ):

            async def run_test() -> None:
                result = await self.plugin.handle_room_message(room, event, event.body)
                self.assertFalse(result)
                self.plugin.send_matrix_message.assert_not_called()
                self.plugin.send_matrix_reaction.assert_not_called()

            asyncio.run(run_test())

    def test_handle_room_message_rejects_non_matching_display_name_prefix_when_mentions_required(
        self,
    ):
        """Mismatched display-name prefixes should not be claimed when mentions are required."""
        self.plugin.get_require_bot_mention = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:example.org"
        event = MagicMock()
        event.body = "OtherRelay: !help"
        event.source = {"content": {"formatted_body": ""}}

        with (
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
            patch("mmrelay.matrix_utils.bot_user_name", "TestRelay"),
        ):

            async def run_test() -> None:
                result = await self.plugin.handle_room_message(room, event, event.body)
                self.assertFalse(result)
                self.plugin.send_matrix_message.assert_not_called()
                self.plugin.send_matrix_reaction.assert_not_called()

            asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_general_help(self, mock_load_plugins):
        """
        Test that a general help command triggers a message listing all available commands from loaded plugins.

        Verifies that when the help command is invoked, the plugin responds with a message containing all supported commands, and that the message is sent to the correct Matrix room.
        """
        mock_load_plugins.return_value = [
            self.mock_plugin1,
            self.mock_plugin2,
            self.mock_plugin3,
        ]

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            """
            Run assertions that handling a general "!help" room message results in a command list being sent.

            Verifies that handle_room_message reports success, that send_matrix_message() is called once for the target room, and that the sent message contains "Available commands:" and the expected commands "nodes", "health", "weather", and "help".
            """
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            self.plugin.send_matrix_message.assert_called_once()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "✅"
            )

            # Check the call arguments
            call_args = self.plugin.send_matrix_message.call_args
            self.assertEqual(call_args[0][0], "!test:matrix.org")  # room_id

            # Should contain all available commands
            message = call_args[0][1]
            self.assertIn(MSG_AVAILABLE_COMMANDS_PREFIX, message)
            self.assertIn("nodes", message)
            self.assertIn("health", message)
            self.assertIn("weather", message)
            self.assertIn("help", message)

        asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_specific_help_found(self, mock_load_plugins):
        """
        Test that handle_room_message sends specific help information when a known command is requested.

        Verifies that when a help request for an existing command is received, the plugin responds with the correct command description.
        """
        mock_load_plugins.return_value = [
            self.mock_plugin1,
            self.mock_plugin2,
            self.mock_plugin3,
        ]
        self.plugin.matches = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help weather"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            """
            Run the test that requesting help for a specific command results in a single sent message containing the command and its description.

            Asserts that handle_room_message returns True, send_matrix_message was called once, and the sent message includes the command token (e.g. `!weather`) and its human-readable description.
            """
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            self.plugin.send_matrix_message.assert_called_once()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "✅"
            )

            # Check the call arguments
            call_args = self.plugin.send_matrix_message.call_args
            message = call_args[0][1]

            # Should contain specific help for weather command
            self.assertIn(
                MSG_COMMAND_HELP.format(
                    command="weather", description="Show weather forecast"
                ),
                message,
            )

        asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_specific_help_not_found(self, mock_load_plugins):
        """
        Verify the help plugin responds with a "command not found" message when a specific nonexistent command is requested.

        Asserts that handle_room_message returns True, that send_matrix_message is called once, and that the sent message equals "No such command: nonexistent".
        """
        mock_load_plugins.return_value = [
            self.mock_plugin1,
            self.mock_plugin2,
            self.mock_plugin3,
        ]
        self.plugin.matches = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help nonexistent"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            """
            Asynchronously tests that requesting help for a nonexistent command returns an appropriate error message.

            Verifies that the help plugin responds with "No such command: nonexistent" and sends a Matrix message when a nonexistent command is queried.
            """
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            self.plugin.send_matrix_message.assert_called_once()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "✅"
            )

            # Check the call arguments
            call_args = self.plugin.send_matrix_message.call_args
            message = call_args[0][1]

            # Should contain error message
            self.assertEqual(message, MSG_NO_SUCH_COMMAND.format(command="nonexistent"))

        asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_multiple_commands_per_plugin(self, mock_load_plugins):
        """
        Test that handle_room_message lists all commands from plugins with multiple commands.

        Verifies that when the help command is invoked and plugins provide multiple commands, the help message includes all commands from all loaded plugins.
        """
        # Plugin with multiple commands
        multi_command_plugin = MagicMock()
        multi_command_plugin.get_matrix_commands.return_value = ["cmd1", "cmd2", "cmd3"]
        multi_command_plugin.description = "Multi-command plugin"

        mock_load_plugins.return_value = [multi_command_plugin, self.mock_plugin2]
        self.plugin.matches = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            """
            Asynchronously tests that the help plugin's room message handler returns True and sends a message containing all available commands from loaded plugins.
            """
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            call_args = self.plugin.send_matrix_message.call_args
            message = call_args[0][1]

            # Should contain all commands from all plugins
            self.assertIn("cmd1", message)
            self.assertIn("cmd2", message)
            self.assertIn("cmd3", message)
            self.assertIn("weather", message)

            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "✅"
            )

        asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_specific_help_multi_command_plugin(
        self, mock_load_plugins
    ):
        """
        Test that requesting help for a specific command from a plugin with multiple commands returns the correct help message.

        Verifies that the help message includes the requested command and the plugin's description when a multi-command plugin is loaded.
        """
        # Plugin with multiple commands
        multi_command_plugin = MagicMock()
        multi_command_plugin.get_matrix_commands.return_value = ["cmd1", "cmd2", "cmd3"]
        multi_command_plugin.description = "Multi-command plugin"

        mock_load_plugins.return_value = [multi_command_plugin]
        self.plugin.matches = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help cmd2"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            """
            Runs an asynchronous test to verify that requesting help for a specific command returns the correct help message, including the command and its plugin description.
            """
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            call_args = self.plugin.send_matrix_message.call_args
            message = call_args[0][1]

            # Should show help for cmd2
            self.assertIn(
                MSG_COMMAND_HELP.format(
                    command="cmd2", description="Multi-command plugin"
                ),
                message,
            )

            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "✅"
            )

        asyncio.run(run_test())

    def test_get_matrix_commands_none_name(self):
        """get_matrix_commands returns [] when plugin_name is None (line 75)."""
        self.plugin.plugin_name = None
        self.assertEqual(self.plugin.get_matrix_commands(), [])

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_no_plugins(self, mock_load_plugins):
        """
        Test that handle_room_message sends an empty command list message when no plugins are loaded.

        Verifies that when the help command is invoked and no plugins are available, the plugin responds with a message indicating no commands are present.
        """
        mock_load_plugins.return_value = []
        self.plugin.matches = MagicMock(return_value=True)

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            """
            Run the asynchronous test that verifies the help plugin reports no commands when no plugins are loaded.

            Asserts that handle_room_message returns True and that the sent Matrix message equals "Available commands: ".
            """
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            call_args = self.plugin.send_matrix_message.call_args
            message = call_args[0][1]

            # Should show empty command list
            self.assertEqual(message, MSG_AVAILABLE_COMMANDS_PREFIX)

            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "✅"
            )

        asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_send_exception(self, mock_load_plugins):
        """Test exception handler in handle_room_message (lines 132-135)."""
        mock_load_plugins.return_value = []
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.send_matrix_message.side_effect = RuntimeError("send failed")

        room = MagicMock()
        room.room_id = "!test:matrix.org"
        full_message = "!help"
        event = MagicMock()
        event.body = full_message
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            result = await self.plugin.handle_room_message(room, event, full_message)

            self.assertTrue(result)
            self.plugin.logger.exception.assert_called_once_with(
                "Error handling help command"
            )
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:matrix.org", event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.plugins.help_plugin.load_plugins")
    def test_handle_room_message_unaccepted_reply_is_consumed_without_success(
        self, mock_load_plugins
    ):
        mock_load_plugins.return_value = []
        self.plugin.matches = MagicMock(return_value=True)
        room = MagicMock()
        room.room_id = "!test:matrix.org"
        event = MagicMock()
        event.body = "!help"
        event.source = {"content": {"formatted_body": ""}}

        async def run_test() -> None:
            for response in (
                None,
                RoomSendError(message="denied", status_code="M_FORBIDDEN"),
                _send_response(room.room_id, status=503),
                _send_response("!other:matrix.org", status=200),
            ):
                self.plugin.send_matrix_message = AsyncMock(return_value=response)
                self.plugin.send_matrix_reaction = AsyncMock()
                result = await self.plugin.handle_room_message(room, event, "!help")
                self.assertTrue(result)
                self.plugin.send_matrix_reaction.assert_not_called()

        asyncio.run(run_test())


if __name__ == "__main__":
    unittest.main()
