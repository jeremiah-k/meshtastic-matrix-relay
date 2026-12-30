#!/usr/bin/env python3
"""
Test suite for the MMRelay weather plugin.

Tests the weather forecast functionality including:
- Weather API integration with Open-Meteo
- Temperature unit conversion (metric/imperial)
- Weather code to text/emoji mapping
- GPS location-based weather requests
- Direct message vs broadcast handling
- Channel enablement checking
- Error handling for API failures
"""

import asyncio
import copy
import os
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from meshtastic import BROADCAST_NUM
from nio import RoomSendError, RoomSendResponse

from mmrelay.constants.messages import PORTNUM_TEXT_MESSAGE_APP
from mmrelay.constants.plugins import WEATHER_UNITS_IMPERIAL, WEATHER_UNITS_METRIC
from mmrelay.plugins.weather_plugin import Plugin
from tests.constants import (
    TEST_LAT_NYC,
    TEST_LON_NYC,
    TEST_MESHTASTIC_ID,
    TEST_NODE_NUM,
)


def _send_response(room_id: str, status: int = 200) -> RoomSendResponse:
    response = RoomSendResponse("$sent", room_id)
    response.transport_response = SimpleNamespace(status=status)
    return response


def _accepted_send(room_id: str, *_args: object, **_kwargs: object) -> RoomSendResponse:
    return _send_response(room_id)


def _normalize_emoji(s: str) -> str:
    """
    Normalize emoji/text by removing Unicode variation selectors U+FE0F and U+FE0E.

    This removes common emoji/text variation selector characters so comparisons of strings
    containing emoji are not affected by platform-dependent presentation differences.

    Parameters:
        s (str): Input string that may contain variation selector characters.

    Returns:
        str: The input string with U+FE0F and U+FE0E removed.
    """
    return s.replace("\ufe0f", "").replace("\ufe0e", "")


def _make_ok_response(payload):
    """
    Create a unittest-friendly mock HTTP response that returns a fixed JSON payload.

    The returned object is a MagicMock configured so:
    - .json() returns the provided payload.
    - .raise_for_status() does nothing (simulates a 2xx response).
    - .status_code is set to 200.

    Parameters:
        payload: The Python object that should be returned by the mock's .json() method.

    Returns:
        A MagicMock configured as described above.
    """
    r = MagicMock()
    r.json.return_value = payload
    r.raise_for_status.return_value = None
    r.status_code = 200
    return r


@pytest.mark.usefixtures("mock_to_thread")
class TestWeatherPlugin(unittest.IsolatedAsyncioTestCase):
    """Test cases for the weather plugin."""

    def setUp(self):
        """
        Prepare the test fixture by creating a Plugin instance with mocked dependencies and a reusable two-day sample weather payload.

        Sets plugin.logger to a MagicMock, plugin.config to {"units": "metric"}, plugin.is_channel_enabled to a MagicMock(return_value=True), and plugin.get_response_delay to a MagicMock(return_value=1.0). Also provides self.sample_weather_data: an Open-Meteo-like 48-hour payload whose current_weather.time is "2023-08-20T10:00" and whose hourly arrays (time, temperature_2m, precipitation_probability, weathercode, is_day, relativehumidity_2m, windspeed_10m, winddirection_10m) are structured so tests can reference the current hour (10:00), the +2h forecast (12:00), and the +5h forecast (15:00).
        """
        self.plugin = Plugin()
        self.plugin.logger = MagicMock()
        self.plugin.config = {"units": WEATHER_UNITS_METRIC}

        # Mock the is_channel_enabled method
        self.plugin.is_channel_enabled = MagicMock(return_value=True)

        # Mock the get_response_delay method
        self.plugin.get_response_delay = MagicMock(return_value=1.0)

        # Default: marine returns no data (land coordinates)
        self.plugin.generate_marine_forecast = MagicMock(return_value=None)

        self.plugin.send_matrix_reaction = AsyncMock()

        # Sample weather API response for 2 days (48 hours)
        # Current time is set to 10:00
        self.sample_weather_data = {
            "current_weather": {
                "temperature": 22.5,
                "weathercode": 1,
                "is_day": 1,
                "time": "2023-08-20T10:00",
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)]
                + [f"2023-08-21T{h:02d}:00" for h in range(24)],
                "temperature_2m": [
                    15.0,  # 00:00
                    14.5,  # 01:00
                    14.0,  # 02:00
                    13.5,  # 03:00
                    13.0,  # 04:00
                    12.5,  # 05:00
                    12.0,  # 06:00
                    11.5,  # 07:00
                    11.0,  # 08:00
                    12.0,  # 09:00
                    18.0,  # 10:00 (current time)
                    20.0,  # 11:00
                    21.0,  # 12:00 (+2h from current)
                    22.0,  # 13:00
                    22.5,  # 14:00
                    23.0,  # 15:00 (+5h from current)
                    23.5,  # 16:00
                    23.0,  # 17:00
                    22.0,  # 18:00
                    21.0,  # 19:00
                    20.0,  # 20:00
                    19.0,  # 21:00
                    18.0,  # 22:00
                    17.0,  # 23:00
                ]
                + [15.0] * 24,  # Next day data
                "precipitation_probability": [
                    0,  # 00:00
                    0,  # 01:00
                    0,  # 02:00
                    5,  # 03:00
                    5,  # 04:00
                    10,  # 05:00
                    10,  # 06:00
                    15,  # 07:00
                    15,  # 08:00
                    10,  # 09:00
                    10,  # 10:00 (current time)
                    5,  # 11:00
                    5,  # 12:00 (+2h from current)
                    10,  # 13:00
                    15,  # 14:00
                    20,  # 15:00 (+5h from current)
                    25,  # 16:00
                    30,  # 17:00
                    25,  # 18:00
                    20,  # 19:00
                    15,  # 20:00
                    10,  # 21:00
                    5,  # 22:00
                    5,  # 23:00
                ]
                + [0] * 24,  # Next day data
                "weathercode": [
                    1,  # 00:00
                    1,  # 01:00
                    2,  # 02:00
                    2,  # 03:00
                    3,  # 04:00
                    3,  # 05:00
                    45,  # 06:00
                    45,  # 07:00
                    51,  # 08:00
                    51,  # 09:00
                    61,  # 10:00 (current time)
                    61,  # 11:00
                    63,  # 12:00 (+2h from current)
                    63,  # 13:00
                    65,  # 14:00
                    65,  # 15:00 (+5h from current)
                    80,  # 16:00
                    80,  # 17:00
                    81,  # 18:00
                    81,  # 19:00
                    82,  # 20:00
                    82,  # 21:00
                    95,  # 22:00
                    95,  # 23:00
                ]
                + [1] * 24,  # Next day data
                "is_day": [
                    0,  # 00:00 - night
                    0,  # 01:00 - night
                    0,  # 02:00 - night
                    0,  # 03:00 - night
                    0,  # 04:00 - night
                    0,  # 05:00 - night
                    1,  # 06:00 - day
                    1,  # 07:00 - day
                    1,  # 08:00 - day
                    1,  # 09:00 - day
                    1,  # 10:00 (current time) - day
                    1,  # 11:00 - day
                    1,  # 12:00 (+2h from current) - day
                    1,  # 13:00 - day
                    1,  # 14:00 - day
                    1,  # 15:00 (+5h from current) - day
                    1,  # 16:00 - day
                    1,  # 17:00 - day
                    1,  # 18:00 - day
                    0,  # 19:00 - night
                    0,  # 20:00 - night
                    0,  # 21:00 - night
                    0,  # 22:00 - night
                    0,  # 23:00 - night
                ]
                + [1] * 24,  # Next day data (all day)
                "relativehumidity_2m": [
                    70,
                    69,
                    68,
                    67,
                    66,
                    65,
                    64,
                    63,
                    62,
                    61,
                    60,
                    59,
                    58,
                    57,
                    56,
                    55,
                    54,
                    53,
                    52,
                    51,
                    50,
                    49,
                    48,
                    47,
                ]
                + [65] * 24,
                "windspeed_10m": [
                    5,
                    5.5,
                    6,
                    6.5,
                    7,
                    7.5,
                    8,
                    8.5,
                    9,
                    10,
                    12,
                    13,
                    14,
                    15,
                    16,
                    17,
                    18,
                    17,
                    16,
                    15,
                    14,
                    13,
                    12,
                    11,
                ]
                + [10] * 24,
                "winddirection_10m": [180] * 48,
            },
        }

    def test_plugin_name(self):
        """
        Verify that the plugin's name is set to "weather".
        """
        self.assertEqual(self.plugin.plugin_name, "weather")

    def test_description_property(self):
        """
        Test that the plugin's description property returns the expected string.
        """
        description = self.plugin.description
        self.assertEqual(
            description, "Show weather forecast for a radio node using GPS location"
        )

    def test_get_matrix_commands(self):
        """
        Test that the plugin's get_matrix_commands method returns the expected list of matrix commands.
        """
        commands = self.plugin.get_matrix_commands()
        self.assertEqual(commands, ["weather", "hourly", "daily"])

    def test_get_mesh_commands(self):
        """
        Test that the plugin's get_mesh_commands method returns the expected list of mesh commands commands.
        """
        commands = self.plugin.get_mesh_commands()
        self.assertEqual(commands, ["weather", "hourly", "daily"])

    def test_parse_mesh_command_requires_prefix(self):
        """
        Ensure commands must start at the beginning of the message.
        """
        # Should parse when command is at the start
        cmd, args = self.plugin._parse_mesh_command("!weather 90210")
        self.assertEqual(cmd, "weather")
        self.assertEqual(args, "90210")

        # Should not parse when command appears later in text
        cmd, args = self.plugin._parse_mesh_command("please use !weather 90210")
        self.assertIsNone(cmd)
        self.assertIsNone(args)

    def test_normalize_mode_falls_back_to_weather(self):
        """Unknown forecast mode should normalize to the default weather command."""
        self.assertEqual(self.plugin._normalize_mode("hourly"), "hourly")
        self.assertEqual(self.plugin._normalize_mode("daily"), "daily")
        self.assertEqual(self.plugin._normalize_mode("unsupported-mode"), "weather")
        self.assertEqual(self.plugin._normalize_mode(""), "weather")

    def test_command_aliases_valid(self):
        """Valid alias pointing to a known command should be stored and resolved."""
        self.plugin.config = {
            "units": WEATHER_UNITS_METRIC,
            "command_aliases": {"meteo": "daily"},
        }
        self.plugin._load_command_aliases()
        self.assertIn("meteo", self.plugin._command_aliases)
        self.assertEqual(self.plugin._command_aliases["meteo"], "daily")
        self.assertIn("meteo", self.plugin.get_matrix_commands())
        self.assertIn("meteo", self.plugin.get_mesh_commands())

    def test_command_aliases_invalid_target_warns(self):
        """Alias pointing to an unknown command should be ignored with a warning."""
        self.plugin.config = {
            "units": WEATHER_UNITS_METRIC,
            "command_aliases": {"foo": "nonexistent"},
        }
        self.plugin._load_command_aliases()
        self.assertNotIn("foo", self.plugin._command_aliases)
        self.plugin.logger.warning.assert_called()

    def test_command_aliases_case_insensitive(self):
        """Alias keys and targets should be normalized to lowercase."""
        self.plugin.config = {
            "units": WEATHER_UNITS_METRIC,
            "command_aliases": {"METEO": "DAILY"},
        }
        self.plugin._load_command_aliases()
        self.assertIn("meteo", self.plugin._command_aliases)
        self.assertEqual(self.plugin._command_aliases["meteo"], "daily")

    def test_normalize_mode_resolves_alias(self):
        """_normalize_mode should resolve a configured alias to its canonical target."""
        self.plugin.config = {
            "units": WEATHER_UNITS_METRIC,
            "command_aliases": {"meteo": "daily"},
        }
        self.plugin._load_command_aliases()
        self.assertEqual(self.plugin._normalize_mode("meteo"), "daily")

    def test_parse_mesh_command_resolves_alias(self):
        """_parse_mesh_command should resolve a mesh alias to the canonical command."""
        self.plugin.config = {
            "units": WEATHER_UNITS_METRIC,
            "command_aliases": {"meteo": "daily"},
        }
        self.plugin._load_command_aliases()
        cmd, args = self.plugin._parse_mesh_command("!meteo 10.0 20.0")
        self.assertEqual(cmd, "daily")
        self.assertEqual(args, "10.0 20.0")

    async def test_handle_room_message_with_override(self):
        """
        Matrix-side weather command should parse coordinates and send a forecast.
        """
        self.plugin.matches = MagicMock(return_value=True)
        # Provide a realistic Matrix event with string fields so bot_command parsing works
        mock_event = MagicMock()
        mock_event.body = "!weather 10.0 20.0"
        mock_event.source = {"content": {"formatted_body": ""}}
        # Disable mention requirement for this Matrix command
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.generate_forecast = MagicMock(return_value="OK")
        self.plugin.send_matrix_message = AsyncMock()

        result = await self.plugin.handle_room_message(
            MagicMock(room_id="!room"), mock_event, "!weather 10.0 20.0"
        )
        self.assertTrue(result)
        self.plugin.generate_forecast.assert_called_once()
        call_args = self.plugin.generate_forecast.call_args
        self.assertAlmostEqual(
            call_args.kwargs.get(
                "latitude", call_args.args[0] if call_args.args else None
            ),
            10.0,
        )
        self.assertAlmostEqual(
            call_args.kwargs.get(
                "longitude", call_args.args[1] if len(call_args.args) > 1 else None
            ),
            20.0,
        )
        self.plugin.send_matrix_message.assert_called_once()

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_metric_units(self, mock_get):
        """
        Test that the weather forecast is generated correctly using metric units.

        Verifies that the plugin requests weather data with the correct API parameters, parses the response, and formats the forecast string with Celsius temperatures, weather descriptions, emojis, and precipitation probabilities.
        """
        mock_response = _make_ok_response(self.sample_weather_data)
        mock_get.return_value = mock_response

        self.plugin.config = {"units": WEATHER_UNITS_METRIC}

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)

        # Should make one API request for weather data
        self.assertEqual(mock_get.call_count, 1)
        # Ensure HTTP errors would surface (called once per request)
        self.assertEqual(mock_response.raise_for_status.call_count, 1)

        # First call must be to the main Open-Meteo forecast API
        first_call_args, first_call_kwargs = mock_get.call_args_list[0]
        url = first_call_args[0]
        params = first_call_kwargs.get("params")
        self.assertIn("api.open-meteo.com", url)
        if params:
            self.assertEqual(float(params.get("latitude")), TEST_LAT_NYC)
            # Longitude formatting may vary; compare numerically (allow slight rounding)
            self.assertAlmostEqual(
                float(params.get("longitude")), TEST_LON_NYC, places=3
            )
            self.assertEqual(int(params.get("forecast_days")), 3)
            self.assertEqual(params.get("timezone"), "auto")
            hourly = params.get("hourly") or ""
            for field in (
                "temperature_2m",
                "precipitation_probability",
                "weathercode",
                "is_day",
            ):
                self.assertIn(field, hourly)
        else:
            self.assertIn(f"latitude={TEST_LAT_NYC}", url)
            # May be formatted without trailing zero
            self.assertIn(f"longitude={TEST_LON_NYC}", url)
            self.assertIn("forecast_days=3", url)
            self.assertIn("timezone=auto", url)
            for field in (
                "temperature_2m",
                "precipitation_probability",
                "weathercode",
                "is_day",
            ):
                self.assertIn("hourly=", url)  # ensure param present
                self.assertIn(field, url)

        # Verify timeout is set on the first (forecast) call
        self.assertEqual(first_call_kwargs.get("timeout"), 10)

        # Should contain current weather details only
        self.assertIn(
            _normalize_emoji("Now: 🌤️ Mainly clear"), _normalize_emoji(forecast)
        )
        self.assertIn("22.5°C", forecast)
        self.assertIn("Humidity", forecast)
        self.assertIn("Wind", forecast)
        self.assertIn("Precip 10%", forecast)
        self.assertNotIn("+1h", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_imperial_units(self, mock_get):
        """
        Test that the weather forecast is generated with temperatures converted to Fahrenheit when imperial units are configured.

        Verifies that the forecast output includes correctly converted and rounded Fahrenheit temperatures based on sample weather data.
        """
        mock_get.return_value = _make_ok_response(self.sample_weather_data)

        self.plugin.config = {"units": WEATHER_UNITS_IMPERIAL}

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)

        # Should convert temperatures to Fahrenheit
        # 22.5°C = 72.5°F
        self.assertIn("72.5°F", forecast)
        self.assertIn("Wind", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_time_based_indexing_early_morning(self, mock_get):
        """Test time-based indexing when current time is early morning (2:00 AM)."""
        # Create weather data for early morning scenario
        early_morning_data = {
            "current_weather": {
                "temperature": 15.0,
                "weathercode": 1,
                "is_day": 0,
                "time": "2023-08-20T02:00",  # 2:00 AM
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],
                "temperature_2m": [
                    10.0 + h for h in range(24)
                ],  # 10.0, 11.0, 12.0, ...
                "precipitation_probability": [h * 2 for h in range(24)],  # 0, 2, 4, ...
                "weathercode": [1] * 24,
                "is_day": [
                    0 if h < 6 or h > 18 else 1 for h in range(24)
                ],  # Night before 6am and after 6pm
            },
        }

        mock_get.return_value = _make_ok_response(early_morning_data)

        # Current time is 2:00 AM (index 2); near-term forecasts use hourly mode
        forecast = self.plugin.generate_forecast(
            TEST_LAT_NYC, TEST_LON_NYC, mode="hourly"
        )
        self.assertIn("+3h", forecast)
        self.assertIn("+6h", forecast)
        self.assertIn("+12h", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_time_based_indexing_late_evening(self, mock_get):
        """Test time-based indexing when current time is late evening (22:00)."""
        # Create weather data for late evening scenario
        late_evening_data = {
            "current_weather": {
                "temperature": 25.0,
                "weathercode": 2,
                "is_day": 0,
                "time": "2023-08-20T22:00",  # 10:00 PM
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)]
                + [f"2023-08-21T{h:02d}:00" for h in range(24)],
                "temperature_2m": [15.0 + (h % 12) for h in range(48)],  # Varying temps
                "precipitation_probability": [h for h in range(48)],
                "weathercode": [2] * 48,
                "is_day": [
                    0 if h % 24 < 6 or h % 24 > 18 else 1 for h in range(48)
                ],  # Day/night cycle
            },
        }

        mock_get.return_value = _make_ok_response(late_evening_data)

        # Current time is 22:00 (index 22); near-term forecasts use hourly mode
        forecast = self.plugin.generate_forecast(
            TEST_LAT_NYC, TEST_LON_NYC, mode="hourly"
        )
        self.assertIn("+3h", forecast)
        self.assertIn("+6h", forecast)
        self.assertIn("+12h", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_bounds_checking(self, mock_get):
        """Test that forecast indices are properly bounded to prevent array overflow."""
        # Create weather data with limited hours (only 24 hours)
        limited_data = {
            "current_weather": {
                "temperature": 20.0,
                "weathercode": 1,
                "is_day": 1,
                "time": "2023-08-20T21:00",  # 9:00 PM
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],  # Only 24 hours
                "temperature_2m": [20.0] * 23 + [25.0],
                "precipitation_probability": [10] * 23 + [15],
                "weathercode": [1] * 24,
                "is_day": [
                    0 if h < 6 or h > 18 else 1 for h in range(24)
                ],  # Day/night cycle
            },
        }

        mock_get.return_value = _make_ok_response(limited_data)

        # Current time is 21:00 (index 21); near-term forecasts use hourly mode
        forecast = self.plugin.generate_forecast(
            TEST_LAT_NYC, TEST_LON_NYC, mode="hourly"
        )
        self.assertIn("+3h", forecast)
        self.assertIn("+6h", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_datetime_parsing_with_timezone(self, mock_get):
        """Test datetime parsing with different timezone formats."""
        timezone_data = {
            "current_weather": {
                "temperature": 25.0,
                "weathercode": 0,
                "is_day": 1,
                "time": "2023-08-20T14:30:00Z",  # UTC timezone format
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],
                "temperature_2m": [25.0] * 24,
                "precipitation_probability": [5] * 24,
                "weathercode": [0] * 24,
                "is_day": [
                    0 if h < 6 or h > 18 else 1 for h in range(24)
                ],  # Day/night cycle
            },
        }

        mock_get.return_value = _make_ok_response(timezone_data)

        # Should not raise an exception and should parse correctly
        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        self.assertIn("25.0°C", forecast)
        self.assertIn("☀️ Clear sky", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_timezone_offset_parsing(self, mock_get):
        """Test datetime parsing with timezone offset format."""
        offset_data = {
            "current_weather": {
                "temperature": 22.0,
                "weathercode": 2,
                "is_day": 1,
                "time": "2023-08-20T16:30:00+02:30",  # Timezone offset format
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],
                "temperature_2m": [22.0] * 24,
                "precipitation_probability": [8] * 24,
                "weathercode": [2] * 24,
                "is_day": [
                    0 if h < 6 or h > 18 else 1 for h in range(24)
                ],  # Day/night cycle
            },
        }

        mock_get.return_value = _make_ok_response(offset_data)

        # Should parse timezone offset correctly (16:30 -> hour 16)
        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        self.assertIn("22.0°C", forecast)
        self.assertIn("⛅️ Partly cloudy", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_invalid_time_defaults_to_zero(self, mock_get):
        """Test that malformed timestamps default to hour=0 without raising exceptions."""
        invalid_time_data = {
            "current_weather": {
                "temperature": 20.0,
                "weathercode": 1,
                "is_day": 1,
                "time": "not-a-time",  # Invalid timestamp
            },
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],
                "temperature_2m": [h for h in range(24)],  # 0, 1, 2, ...
                "precipitation_probability": [h for h in range(24)],  # 0, 1, 2, ...
                "weathercode": [1] * 24,
                "is_day": [1] * 24,
            },
        }

        mock_get.return_value = _make_ok_response(invalid_time_data)

        # Should not raise; falls back to hour=0
        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        self.assertIn("Now:", forecast)
        self.assertIn("20.0°C", forecast)  # Current temp

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_http_error(self, mock_get):
        """Test that HTTP errors are handled gracefully."""
        import requests

        # Mock the requests.get to raise an HTTPError
        mock_get.side_effect = requests.exceptions.HTTPError("500 Server Error")

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        # HTTP errors are caught and handled gracefully
        # The test should pass with either error message since both indicate proper error handling
        self.assertIn("Error", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_malformed_data_returns_parse_error(self, mock_get):
        """Malformed payloads should be caught by the parse-error handler."""
        malformed_payload = {
            "current_weather": None,
            "hourly": {},
        }
        mock_get.return_value = _make_ok_response(malformed_payload)

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        self.assertEqual(forecast, "Error parsing weather data.")

    def test_build_daily_forecast_imperial_converts_temperatures(self):
        """Daily forecast builder should convert temperatures in imperial mode."""
        daily_data = {
            "daily": {
                "weathercode": [1],
                "temperature_2m_max": [10.0],
                "temperature_2m_min": [0.0],
                "time": ["2026-03-26"],
            }
        }
        output = self.plugin._build_daily_forecast(
            daily_data,
            units="imperial",
            temperature_unit="°F",
            daily_days=1,
        )
        self.assertIn("50.0°F/32.0°F", output)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_empty_hourly_data(self, mock_get):
        """Test that empty hourly data is handled gracefully."""
        empty_hourly_data = {
            "current_weather": {
                "temperature": 20.0,
                "weathercode": 1,
                "is_day": 1,
                "time": "2023-08-20T14:00",
            },
            "hourly": {
                "time": [],
                "temperature_2m": [],  # Empty array
                "precipitation_probability": [],
                "weathercode": [],
                "is_day": [],
            },
        }

        mock_response = MagicMock()
        mock_response.json.return_value = empty_hourly_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        self.assertEqual(forecast, "Weather data temporarily unavailable.")

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_timestamp_anchoring(self, mock_get):
        """Test that forecast indexing uses timestamp anchoring when available."""
        # Create data where timestamp anchoring would give different results than hour-of-day
        anchoring_data = {
            "current_weather": {
                "temperature": 20.0,
                "weathercode": 1,
                "is_day": 1,
                "time": "2023-08-20T14:00:00",  # 2:00 PM
            },
            "hourly": {
                # Start timestamps at 12:00 instead of 00:00 to test anchoring
                "time": [f"2023-08-20T{h:02d}:00" for h in range(12, 24)],
                "temperature_2m": [
                    15.0 + h for h in range(12)
                ],  # 15.0, 16.0, 17.0, ...
                "precipitation_probability": [h * 3 for h in range(12)],  # 0, 3, 6, ...
                "weathercode": [1] * 12,
                "is_day": [1] * 12,
            },
        }

        mock_response = MagicMock()
        mock_response.json.return_value = anchoring_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        forecast = self.plugin.generate_forecast(
            TEST_LAT_NYC, TEST_LON_NYC, mode="hourly"
        )
        self.assertIn("+3h", forecast)
        self.assertIn("+6h", forecast)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_night_weather_codes(self, mock_get):
        """
        Test that the forecast generation uses night-specific weather descriptions and emojis when night weather codes are present in the API response.
        """
        night_weather_data = copy.deepcopy(self.sample_weather_data)
        night_weather_data["current_weather"]["is_day"] = 0  # Night time

        mock_response = MagicMock()
        mock_response.json.return_value = night_weather_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)

        # Should use night weather descriptions
        self.assertIn(_normalize_emoji("🌙🌤️ Mainly clear"), _normalize_emoji(forecast))

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_unknown_weather_code(self, mock_get):
        """
        Test that the forecast generation handles unknown weather codes gracefully.

        Mocks the weather API response to include an unrecognized weather code and verifies that the generated forecast string indicates an unknown weather condition.
        """
        unknown_weather_data = copy.deepcopy(self.sample_weather_data)
        unknown_weather_data["current_weather"]["weathercode"] = 999  # Unknown code

        mock_response = MagicMock()
        mock_response.json.return_value = unknown_weather_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        forecast = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)

        # Should handle unknown weather codes gracefully
        self.assertIn("❓ Unknown", forecast)

    async def test_handle_meshtastic_message_not_text_message(self):
        """
        Test that the plugin ignores Meshtastic messages that are not text messages.

        Verifies that handling a Meshtastic packet with a non-text port number results in the handler returning False.
        """
        packet = {
            "decoded": {
                "portnum": "TELEMETRY_APP",  # Not TEXT_MESSAGE_APP
                "data": "some data",
            }
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )
        self.assertFalse(result)

    def test_parse_location_override_validates_format_and_bounds(self):
        """Location override parser should accept valid coords and reject invalid input."""
        self.assertEqual(
            self.plugin._parse_location_override(f"{TEST_LAT_NYC},{TEST_LON_NYC}"),
            (TEST_LAT_NYC, TEST_LON_NYC),
        )
        self.assertIsNone(self.plugin._parse_location_override("40.7"))
        self.assertIsNone(self.plugin._parse_location_override("95,10"))
        self.assertIsNone(
            self.plugin._parse_location_override("40,-200")
        )  # longitude out of bounds
        self.assertIsNone(self.plugin._parse_location_override("abc,def"))

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_geocode_location_request_error_returns_none(self, mock_get):
        """Request failures during geocoding should return None."""
        import requests

        mock_get.side_effect = requests.exceptions.RequestException("network down")
        self.assertIsNone(self.plugin._geocode_location("Chicago"))
        self.plugin.logger.exception.assert_called_with("Error geocoding location")

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_no_weather_command(self, mock_connect):
        """
        Test that a Meshtastic text message without the "!weather" command is ignored by the plugin.

        Verifies that the plugin's message handler returns False when processing a text message that does not contain the weather command.
        """
        mock_client = MagicMock()
        mock_connect.return_value = mock_client

        packet = {
            "decoded": {
                "portnum": PORTNUM_TEXT_MESSAGE_APP,
                "text": "Hello world",  # No !weather command
            },
            "channel": 0,
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )
        self.assertFalse(result)
        mock_connect.assert_not_called()

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_channel_not_enabled(self, mock_connect):
        """
        Test that a "!weather" message on a disabled channel is not processed.

        Verifies that the plugin checks channel enablement, does not handle the message, and returns False when the channel is disabled.
        """
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_connect.return_value = mock_client

        self.plugin.is_channel_enabled = MagicMock(return_value=False)

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )
        self.assertFalse(result)
        self.plugin.is_channel_enabled.assert_called_once_with(
            0, is_direct_message=False
        )

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.weather_plugin.requests.get")
    async def test_handle_meshtastic_message_direct_message_with_location(
        self, mock_get, mock_connect
    ):
        """
        Tests that a direct Meshtastic message containing the "!weather" command from a node with location data triggers a weather forecast response sent directly to the sender.

        Verifies that the plugin retrieves the node's GPS location, fetches weather data, generates a forecast, and sends a direct message reply. Also checks that channel enablement is validated for direct messages and that the correct recipient and forecast content are used in the response.
        """
        # Mock weather API response
        mock_response = MagicMock()
        mock_response.json.return_value = self.sample_weather_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        # Mock meshtastic client
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {
                "position": {"latitude": TEST_LAT_NYC, "longitude": TEST_LON_NYC}
            }
        }
        mock_connect.return_value = mock_client

        # Mock send_message method
        self.plugin.send_message = MagicMock()

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": TEST_NODE_NUM,  # Direct message to relay
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)

        # Should send direct message response
        self.plugin.send_message.assert_called_once()
        call_args = self.plugin.send_message.call_args
        self.assertEqual(call_args.kwargs["destination_id"], TEST_MESHTASTIC_ID)
        self.assertEqual(call_args.kwargs["channel"], 0)
        self.assertIn(
            _normalize_emoji("Now: 🌤️ Mainly clear"),
            _normalize_emoji(call_args.kwargs["text"]),
        )

        # Should check if channel is enabled for direct message
        self.plugin.is_channel_enabled.assert_called_once_with(
            0, is_direct_message=True
        )

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_broadcast_no_location(self, mock_connect):
        """
        Test that a broadcast "!weather" message from a node without location data results in an error response.

        Verifies that the plugin sends a broadcast message indicating it cannot determine the location and checks channel enablement for broadcast messages.
        """
        # Mock meshtastic client
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {
                # No position data
            }
        }
        mock_connect.return_value = mock_client

        # Mock send_message method
        self.plugin.send_message = MagicMock()

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,  # BROADCAST_NUM
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)

        # Should send broadcast response with error message
        self.plugin.send_message.assert_called_once()
        call_args = self.plugin.send_message.call_args
        self.assertEqual(call_args.kwargs["channel"], 0)
        self.assertEqual(
            call_args.kwargs["text"],
            "Cannot determine location; share GPS or use !weather LAT,LON.",
        )

        # Should check if channel is enabled for broadcast
        self.plugin.is_channel_enabled.assert_called_once_with(
            0, is_direct_message=False
        )

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_latlon_override(self, mock_connect):
        """
        Commands with an explicit lat/lon should use the override even if the node lacks position data.
        """
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {TEST_MESHTASTIC_ID: {}}
        mock_connect.return_value = mock_client

        self.plugin.generate_forecast = MagicMock(return_value="OK")

        packet = {
            "decoded": {
                "portnum": PORTNUM_TEXT_MESSAGE_APP,
                "text": "!weather 37.77,-122.42",
            },
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,  # BROADCAST_NUM
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)
        self.plugin.generate_forecast.assert_called_once()
        call_args = self.plugin.generate_forecast.call_args
        self.assertAlmostEqual(call_args.kwargs["latitude"], 37.77)
        self.assertAlmostEqual(call_args.kwargs["longitude"], -122.42)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_geocode_fallback(self, mock_connect):
        """
        Free-form location strings should be geocoded when coordinates are not available.
        """
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {TEST_MESHTASTIC_ID: {}}
        mock_connect.return_value = mock_client

        self.plugin._geocode_location = MagicMock(return_value=(10.0, 20.0))
        self.plugin.generate_forecast = MagicMock(return_value="OK")

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather Boston"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,  # BROADCAST_NUM
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)
        self.plugin._geocode_location.assert_called_once_with("Boston")
        self.plugin.generate_forecast.assert_called_once()
        call_args = self.plugin.generate_forecast.call_args
        self.assertAlmostEqual(call_args.kwargs["latitude"], 10.0)
        self.assertAlmostEqual(call_args.kwargs["longitude"], 20.0)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_mesh_average_location(self, mock_connect):
        """
        When the requesting node lacks a position, the mesh-average location should be used.
        """
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            "!requester": {},
            "!node1": {"position": {"latitude": 10.0, "longitude": 10.0}},
            "!node2": {"position": {"latitude": 20.0, "longitude": 30.0}},
        }
        mock_connect.return_value = mock_client

        self.plugin.generate_forecast = MagicMock(return_value="OK")

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": "!requester",
            "to": BROADCAST_NUM,
        }

        await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )
        self.plugin.generate_forecast.assert_called_once()
        call_args = self.plugin.generate_forecast.call_args
        # Average of (10,10) and (20,30) => (15,20)
        self.assertAlmostEqual(call_args.kwargs["latitude"], 15.0)
        self.assertAlmostEqual(call_args.kwargs["longitude"], 20.0)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.weather_plugin.requests.get")
    async def test_handle_meshtastic_message_broadcast_with_location(
        self, mock_get, mock_connect
    ):
        """
        Tests that a broadcast "!weather" message from a node with location data triggers a weather API request and sends a broadcast response with the forecast.

        Verifies that the plugin correctly retrieves the node's location, fetches weather data, formats the forecast, and sends it as a broadcast message on the appropriate channel. Also checks that channel enablement is respected for broadcast messages.
        """
        # Mock weather API response
        mock_response = MagicMock()
        mock_response.json.return_value = self.sample_weather_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        # Mock meshtastic client
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {
                "position": {"latitude": TEST_LAT_NYC, "longitude": TEST_LON_NYC}
            }
        }
        mock_connect.return_value = mock_client

        # Mock send_message method
        self.plugin.send_message = MagicMock()

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,  # BROADCAST_NUM
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)

        # Should send broadcast response with weather data
        self.plugin.send_message.assert_called_once()
        call_args = self.plugin.send_message.call_args
        self.assertEqual(call_args.kwargs["channel"], 0)
        self.assertIn(
            _normalize_emoji("Now: 🌤️ Mainly clear"),
            _normalize_emoji(call_args.kwargs["text"]),
        )

        # Should check if channel is enabled for broadcast
        self.plugin.is_channel_enabled.assert_called_once_with(
            0, is_direct_message=False
        )

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_unknown_node(self, mock_connect):
        """
        Test that an unknown sender receives actionable location guidance.
        """
        # Mock meshtastic client with no nodes
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {}  # No nodes
        mock_connect.return_value = mock_client
        self.plugin.send_message = MagicMock()

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": "!unknown",
            "to": BROADCAST_NUM,
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)
        self.plugin.send_message.assert_called_once()
        self.assertIn("!weather", self.plugin.send_message.call_args.kwargs["text"])

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_missing_channel(self, mock_connect):
        """
        Test that handling a Meshtastic message without a channel field defaults to channel 0 and checks channel enablement accordingly.
        """
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_connect.return_value = mock_client

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "fromId": TEST_MESHTASTIC_ID,
            # No channel field - should default to 0
        }

        await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        # Should use default channel 0
        self.plugin.is_channel_enabled.assert_called_once_with(
            0, is_direct_message=False
        )

    def test_generate_forecast_timestamp_fallback_warning(self):
        """Test that warning is logged when current time can't be found in hourly timestamps."""
        # Mock response with hourly data that doesn't include current time
        mock_response_data = {
            "current_weather": {
                "temperature": 15.0,
                "weathercode": 0,
                "is_day": 1,
                "time": "2023-10-15T14:00",  # Current time
            },
            "hourly": {
                "time": [
                    "2023-10-15T10:00",  # Missing 14:00 timestamp
                    "2023-10-15T11:00",
                    "2023-10-15T12:00",
                    "2023-10-15T13:00",
                    "2023-10-15T15:00",  # Skip 14:00
                    "2023-10-15T16:00",
                    "2023-10-15T17:00",
                    "2023-10-15T18:00",
                    "2023-10-15T19:00",
                ],
                "temperature_2m": [
                    10.0,
                    11.0,
                    12.0,
                    13.0,
                    15.0,
                    16.0,
                    17.0,
                    18.0,
                    19.0,
                ],
                "precipitation_probability": [0, 5, 10, 15, 20, 25, 30, 35, 40],
                "weathercode": [0, 1, 2, 3, 0, 1, 2, 3, 0],
                "is_day": [1, 1, 1, 1, 1, 1, 1, 0, 0],
            },
        }

        with patch("requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(mock_response_data)

            # Mock logger to capture warning
            with patch.object(self.plugin, "logger") as mock_logger:
                result = self.plugin.generate_forecast(
                    TEST_LAT_NYC, TEST_LON_NYC, mode="hourly"
                )

                # Should still return a forecast (using fallback indexing)
                self.assertIn("Now:", result)
                self.assertIn("+3h:", result)
                self.assertIn("+6h:", result)

                # Should log warning about timestamp fallback
                mock_logger.warning.assert_called_once_with(
                    "Could not find current time in hourly timestamps. "
                    "Falling back to hour-of-day indexing, which may be inaccurate."
                )

    def test_generate_forecast_unexpected_exception_reraise(self):
        """Test that unexpected exceptions are re-raised."""
        with patch("requests.get") as mock_get:
            # Simulate an unexpected exception (not requests-related or data parsing)
            mock_get.side_effect = RuntimeError("Unexpected error")

            # Should re-raise the exception
            with self.assertRaises(RuntimeError):
                self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)

    async def test_handle_meshtastic_message_broadcast_message_detection(self):
        """Test that broadcast messages are properly detected."""

        # Mock packet for broadcast message
        packet = {
            "decoded": {
                "portnum": PORTNUM_TEXT_MESSAGE_APP,
                "text": "!weather",  # Use "text" not "payload"
            },
            "fromId": TEST_NODE_NUM,
            "to": BROADCAST_NUM,  # Broadcast message
            "channel": 0,
        }

        # Mock the plugin methods and meshtastic connection
        self.plugin.is_channel_enabled = MagicMock(return_value=True)
        self.plugin.get_node_location = MagicMock(
            return_value=(TEST_LAT_NYC, TEST_LON_NYC)
        )
        self.plugin.generate_forecast = MagicMock(return_value="Test forecast")
        self.plugin.send_message = MagicMock()

        # Mock the meshtastic connection
        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = 987654321  # Different from sender

        with patch(
            "mmrelay.meshtastic_utils.connect_meshtastic", return_value=mock_client
        ):
            # Call the method
            await self.plugin.handle_meshtastic_message(
                packet, "!weather", "TestNode", "TestMesh"
            )

            # Should check if channel is enabled for broadcast (is_direct_message=False)
            self.plugin.is_channel_enabled.assert_called_once_with(
                0, is_direct_message=False
            )

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_requests_exception(self, mock_get):
        """Test generate_forecast handles requests.RequestException."""
        import requests

        # Mock requests.get itself to raise a real RequestException subclass
        mock_get.side_effect = requests.exceptions.RequestException("Network error")

        plugin = Plugin()

        result = plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)

        self.assertEqual(result, "Error fetching weather data.")

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    async def test_handle_meshtastic_message_missing_myinfo(self, mock_connect):
        """
        Ensure handle_meshtastic_message returns True when myInfo is missing.
        """

        mock_packet = {
            "decoded": {
                "portnum": PORTNUM_TEXT_MESSAGE_APP,
                "text": "!weather",
            },
            "channel": 0,
            "to": "abc",
            "fromId": "node1",
        }

        client = MagicMock()
        client.myInfo = None
        client.nodes = {"node1": {"position": {"latitude": 1.0, "longitude": 1.0}}}
        mock_connect.return_value = client

        plugin = Plugin()

        result = await plugin.handle_meshtastic_message(
            mock_packet, "!weather", "Tester", "mesh"
        )
        self.assertTrue(result)

    def test_generate_forecast_daily_mode(self):
        """Test daily forecast mode generates multi-day output."""
        daily_data = {
            "current_weather": {
                "temperature": 20.0,
                "weathercode": 0,
                "is_day": 1,
                "time": "2023-08-20T10:00",
            },
            "hourly": {
                "time": [],
                "temperature_2m": [],
                "precipitation_probability": [],
            },
            "daily": {
                "weathercode": [0, 1, 2],
                "temperature_2m_max": [25.0, 27.0, 22.0],
                "temperature_2m_min": [15.0, 17.0, 12.0],
                "time": ["2023-08-20", "2023-08-21", "2023-08-22"],
            },
        }

        with patch("requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(daily_data)
            result = self.plugin.generate_forecast(
                TEST_LAT_NYC, TEST_LON_NYC, mode="daily"
            )
            self.assertIn("25.0°C/15.0°C", result)
            self.assertIn("|", result)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_invalid_units_fallback(self, mock_get):
        """Invalid units in config should fall back to metric."""
        mock_get.return_value = _make_ok_response(self.sample_weather_data)
        self.plugin.config = {"units": "kelvin"}
        result = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC)
        self.assertIn("°C", result)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_daily_no_data(self, mock_get):
        """Daily forecast with no data returns unavailable message."""
        daily_data = {
            "current_weather": {
                "temperature": 20,
                "weathercode": 0,
                "is_day": 1,
                "time": "2023-08-20T10:00",
            },
            "hourly": {
                "time": [],
                "temperature_2m": [],
                "precipitation_probability": [],
            },
            "daily": {
                "weathercode": [],
                "temperature_2m_max": [],
                "temperature_2m_min": [],
                "time": [],
            },
        }
        mock_get.return_value = _make_ok_response(daily_data)
        result = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC, mode="daily")
        self.assertEqual(result, "Weather data temporarily unavailable.")

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_generate_forecast_daily_with_none_data(self, mock_get):
        """Daily forecast with None values shows Data unavailable."""
        daily_data = {
            "current_weather": {
                "temperature": 20,
                "weathercode": 0,
                "is_day": 1,
                "time": "2023-08-20T10:00",
            },
            "hourly": {
                "time": [],
                "temperature_2m": [],
                "precipitation_probability": [],
            },
            "daily": {
                "weathercode": [None],
                "temperature_2m_max": [None],
                "temperature_2m_min": [None],
                "time": ["2023-08-20"],
            },
        }
        mock_get.return_value = _make_ok_response(daily_data)
        result = self.plugin.generate_forecast(TEST_LAT_NYC, TEST_LON_NYC, mode="daily")
        self.assertIn("Data unavailable", result)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_geocode_location_success(self, mock_get):
        """Successful geocoding should return coordinates."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [{"latitude": 41.8781, "longitude": -87.6298}]
        }
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = self.plugin._geocode_location("Chicago")
        self.assertAlmostEqual(result[0], 41.8781)
        self.assertAlmostEqual(result[1], -87.6298)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_geocode_location_empty_results(self, mock_get):
        """Geocoding with empty results should return None."""
        mock_response = MagicMock()
        mock_response.json.return_value = {"results": []}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = self.plugin._geocode_location("NowhereXYZ")
        self.assertIsNone(result)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_geocode_location_malformed_response(self, mock_get):
        """Geocoding with malformed response should return None."""
        mock_response = MagicMock()
        mock_response.json.return_value = {}
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = self.plugin._geocode_location("Chicago")
        self.assertIsNone(result)

    def test_geocode_location_empty_query(self):
        """Empty query should return None."""
        result = self.plugin._geocode_location("")
        self.assertIsNone(result)

    def test_parse_mesh_command_non_string(self):
        """Non-string message should return None."""
        cmd, args = self.plugin._parse_mesh_command(12345)
        self.assertIsNone(cmd)
        self.assertIsNone(args)

    def test_parse_location_override_empty(self):
        """Empty arg_text should return None."""
        self.assertIsNone(self.plugin._parse_location_override(""))

    def test_determine_mesh_location_no_positions(self):
        """Should return None when no nodes have positions."""
        mock_client = MagicMock()
        mock_client.nodes = {"n1": {}, "n2": {"position": {}}}
        self.assertIsNone(self.plugin._determine_mesh_location(mock_client))

    def test_determine_mesh_location_with_positions(self):
        """Should return average position from nodes."""
        mock_client = MagicMock()
        mock_client.nodes = {
            "n1": {"position": {"latitude": 10.0, "longitude": 10.0}},
            "n2": {"position": {"latitude": 20.0, "longitude": 20.0}},
        }
        result = self.plugin._determine_mesh_location(mock_client)
        self.assertAlmostEqual(result[0], 15.0)

    def test_resolve_location_from_args_empty(self):
        """Empty arg_text returns None."""
        result = asyncio.run(self.plugin._resolve_location_from_args(""))
        self.assertIsNone(result)

    def test_resolve_location_from_args_none(self):
        """None arg_text returns None."""
        result = asyncio.run(self.plugin._resolve_location_from_args(None))
        self.assertIsNone(result)

    @patch("mmrelay.plugins.weather_plugin.requests.get")
    def test_resolve_location_from_args_geocode(self, mock_get):
        """Should geocode free-form text."""
        mock_response = MagicMock()
        mock_response.json.return_value = {
            "results": [{"latitude": 40.7, "longitude": -74.0}]
        }
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        result = asyncio.run(self.plugin._resolve_location_from_args("NYC"))
        self.assertAlmostEqual(result[0], 40.7)

    def test_trim_to_max_bytes(self):
        """Short strings should pass through unchanged."""
        result = Plugin._trim_to_max_bytes("hello")
        self.assertEqual(result, "hello")

    def test_weather_code_day_prefix(self):
        """DAY: prefix should return day text when is_day=True."""
        result = Plugin._weather_code_to_text(1, 1)
        self.assertIn("Mainly clear", _normalize_emoji(result))

    def test_weather_code_both_prefix(self):
        """BOTH: prefix should return text regardless of is_day."""
        result = Plugin._weather_code_to_text(51, 0)
        self.assertIn("Light drizzle", _normalize_emoji(result))

    def test_weather_code_day_night_fallback(self):
        """DAY-only entry without NIGHT part should fall back to day text at night."""
        from mmrelay.constants.plugins import WEATHER_CODE_TEXT_MAPPING

        for code, text in WEATHER_CODE_TEXT_MAPPING.items():
            if text.startswith("DAY:") and "|NIGHT:" not in text:
                result = Plugin._weather_code_to_text(code, 0)
                self.assertNotIn("DAY:", result)
                break

    async def test_handle_room_message_no_match(self):
        """Should return False when event doesn't match."""
        self.plugin.matches = MagicMock(return_value=False)
        result = await self.plugin.handle_room_message(
            MagicMock(room_id="!r"), MagicMock(), "!help"
        )
        self.assertFalse(result)

    async def test_handle_room_message_no_coords_no_mesh(self):
        """Should send 'Cannot determine location' when no coords available."""
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.send_matrix_reaction = AsyncMock()

        mock_event = MagicMock()
        mock_event.body = "!weather"
        mock_event.source = {"content": {"formatted_body": ""}}

        with patch("mmrelay.meshtastic_utils.connect_meshtastic", return_value=None):
            result = await self.plugin.handle_room_message(
                MagicMock(room_id="!r"), mock_event, mock_event.body
            )
        self.assertTrue(result)
        self.assertIn(
            "Cannot determine location",
            self.plugin.send_matrix_message.call_args.args[1],
        )

    async def test_handle_room_message_mesh_location_fallback(self):
        """Should use mesh location when no coords in args."""
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.generate_forecast = MagicMock(return_value="Sunny 25°C")

        mock_client = MagicMock()
        mock_client.nodes = {
            "n1": {"position": {"latitude": 10.0, "longitude": 20.0}},
        }

        mock_event = MagicMock()
        mock_event.body = "!weather"
        mock_event.source = {"content": {"formatted_body": ""}}

        with patch(
            "mmrelay.meshtastic_utils.connect_meshtastic", return_value=mock_client
        ):
            result = await self.plugin.handle_room_message(
                MagicMock(room_id="!r"), mock_event, mock_event.body
            )
        self.assertTrue(result)
        self.plugin.generate_forecast.assert_called_once()

    async def test_handle_meshtastic_meshtastic_unavailable(self):
        """Should return True when meshtastic client is unavailable."""
        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
        }

        with patch("mmrelay.meshtastic_utils.connect_meshtastic", return_value=None):
            result = await self.plugin.handle_meshtastic_message(packet, "f", "l", "m")
        self.assertTrue(result)

    # ------------------------------------------------------------------
    # Reply support tests
    # ------------------------------------------------------------------

    async def test_handle_room_message_replies_to_event(self):
        """handle_room_message should send a reaction and not use reply_to_event_id."""
        self.plugin.get_require_bot_mention = MagicMock(return_value=True)
        self.plugin.send_matrix_message = AsyncMock(side_effect=_accepted_send)
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.generate_forecast = MagicMock(return_value="Sunny 25°C")

        mock_client = MagicMock()
        mock_client.nodes = {
            "n1": {"position": {"latitude": 10.0, "longitude": 20.0}},
        }

        mock_event = MagicMock()
        mock_event.event_id = "$test_event_123"
        mock_event.body = "not a command"
        mock_event.source = {
            "content": {
                "formatted_body": (
                    '<a href="https://matrix.to/#/%40testbot%3Aexample.org">'
                    "TestRelay</a>: !weather"
                )
            }
        }

        with (
            patch(
                "mmrelay.meshtastic_utils.connect_meshtastic", return_value=mock_client
            ),
            patch("mmrelay.matrix_utils.bot_user_id", "@testbot:example.org"),
        ):
            result = await self.plugin.handle_room_message(
                MagicMock(room_id="!r"), mock_event, mock_event.body
            )

        self.assertTrue(result)
        self.plugin.send_matrix_reaction.assert_called_once_with(
            "!r", "$test_event_123", "✅"
        )
        call_kwargs = self.plugin.send_matrix_message.call_args.kwargs
        self.assertIsNone(call_kwargs.get("reply_to_event_id"))

    async def test_handle_room_message_unaccepted_reply_is_consumed_without_success(
        self,
    ):
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("weather", "")
        )
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.generate_forecast = MagicMock(return_value="Sunny 25°C")
        self.plugin.generate_marine_forecast = MagicMock(return_value=None)
        mock_client = MagicMock()
        mock_client.nodes = {
            "n1": {"position": {"latitude": 10.0, "longitude": 20.0}},
        }
        mock_event = MagicMock()
        mock_event.body = "!weather"
        mock_event.source = {"content": {"formatted_body": ""}}

        with patch(
            "mmrelay.meshtastic_utils.connect_meshtastic", return_value=mock_client
        ):
            for response in (
                None,
                RoomSendError(message="denied", status_code="M_FORBIDDEN"),
                _send_response("!r", status=503),
                _send_response("!other", status=200),
            ):
                self.plugin.send_matrix_message = AsyncMock(return_value=response)
                self.plugin.send_matrix_reaction = AsyncMock()
                result = await self.plugin.handle_room_message(
                    MagicMock(room_id="!r"), mock_event, "!weather"
                )
                self.assertTrue(result)
                self.plugin.send_matrix_message.assert_awaited_once_with(
                    "!r", "Sunny 25°C", formatted=False
                )
                self.plugin.send_matrix_reaction.assert_not_called()

    async def test_handle_room_message_no_parsed_command_returns_false(self):
        """Should return False when command/args parsing yields no match."""
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)

        mock_event = MagicMock()
        mock_event.body = "hello there"
        mock_event.source = {"content": {"formatted_body": ""}}

        result = await self.plugin.handle_room_message(
            MagicMock(room_id="!r"), mock_event, mock_event.body
        )
        self.assertFalse(result)

    async def test_handle_room_message_invalid_units_fallback_to_metric(self):
        """Invalid units in config should fall back to metric (lines 953-954)."""
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("weather", "")
        )
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.generate_forecast = MagicMock(return_value="Sunny 25°C")
        self.plugin.generate_marine_forecast = MagicMock(return_value=None)
        self.plugin.config = {"units": "bogus"}

        mock_client = MagicMock()
        mock_client.nodes = {
            "n1": {"position": {"latitude": 10.0, "longitude": 20.0}},
        }

        mock_event = MagicMock()
        mock_event.body = "!weather"
        mock_event.source = {"content": {"formatted_body": ""}}

        with patch(
            "mmrelay.meshtastic_utils.connect_meshtastic", return_value=mock_client
        ):
            result = await self.plugin.handle_room_message(
                MagicMock(room_id="!r"), mock_event, "!weather"
            )

        self.assertTrue(result)
        marine_call = self.plugin.generate_marine_forecast.call_args
        self.assertEqual(marine_call.args[3], "metric")

    async def test_handle_room_message_exception_handler(self):
        """Exception in handle_room_message should log and send reaction (lines 973-975)."""
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("weather", "")
        )
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin._resolve_location_from_args = AsyncMock(
            side_effect=RuntimeError("boom")
        )

        mock_event = MagicMock()
        mock_event.event_id = "$err_event"
        mock_event.body = "!weather"
        mock_event.source = {"content": {"formatted_body": ""}}

        result = await self.plugin.handle_room_message(
            MagicMock(room_id="!r"), mock_event, "!weather"
        )
        self.assertTrue(result)
        self.plugin.logger.exception.assert_called_once_with(
            "Error handling weather command"
        )
        self.plugin.send_matrix_reaction.assert_called_once_with(
            "!r", "$err_event", "❌"
        )

    async def test_handle_room_message_no_location_sends_reaction(self):
        """'Cannot determine location' should still send a reaction."""
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("weather", "")
        )
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.send_matrix_reaction = AsyncMock()

        mock_event = MagicMock()
        mock_event.event_id = "$no_loc_event"
        mock_event.body = "!weather"
        mock_event.source = {"content": {"formatted_body": ""}}

        with patch("mmrelay.meshtastic_utils.connect_meshtastic", return_value=None):
            await self.plugin.handle_room_message(
                MagicMock(room_id="!r"), mock_event, "!weather"
            )

        self.plugin.send_matrix_reaction.assert_called_once_with(
            "!r", "$no_loc_event", "❌"
        )
        call_kwargs = self.plugin.send_matrix_message.call_args.kwargs
        self.assertIsNone(call_kwargs.get("reply_to_event_id"))

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.weather_plugin.requests.get")
    async def test_handle_meshtastic_message_reply_id_passed(
        self, mock_get, mock_connect
    ):
        """handle_meshtastic_message should pass packet['id'] as reply_id to send_message."""
        mock_response = MagicMock()
        mock_response.json.return_value = self.sample_weather_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {
                "position": {"latitude": TEST_LAT_NYC, "longitude": TEST_LON_NYC}
            }
        }
        mock_connect.return_value = mock_client

        self.plugin.send_message = MagicMock()

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,
            "id": 42,
        }

        await self.plugin.handle_meshtastic_message(packet, "f", "longname", "mesh")

        call_kwargs = self.plugin.send_message.call_args.kwargs
        self.assertEqual(call_kwargs.get("reply_id"), 42)
        self.assertEqual(call_kwargs.get("channel"), 0)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.weather_plugin.requests.get")
    async def test_handle_meshtastic_dm_reply_id_and_channel(
        self, mock_get, mock_connect
    ):
        """DM weather responses should propagate reply_id, channel, and destination_id."""
        mock_response = MagicMock()
        mock_response.json.return_value = self.sample_weather_data
        mock_response.raise_for_status.return_value = None
        mock_get.return_value = mock_response

        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {
                "position": {"latitude": TEST_LAT_NYC, "longitude": TEST_LON_NYC}
            }
        }
        mock_connect.return_value = mock_client

        self.plugin.send_message = MagicMock()

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 2,
            "fromId": TEST_MESHTASTIC_ID,
            "to": TEST_NODE_NUM,
            "id": 99,
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted_message", "longname", "meshnet_name"
        )

        self.assertTrue(result)
        self.plugin.send_message.assert_called_once()
        call_kwargs = self.plugin.send_message.call_args.kwargs
        self.assertEqual(call_kwargs["reply_id"], 99)
        self.assertEqual(call_kwargs["channel"], 2)
        self.assertEqual(call_kwargs["destination_id"], TEST_MESHTASTIC_ID)
        self.plugin.is_channel_enabled.assert_called_once_with(
            2, is_direct_message=True
        )

    # ------------------------------------------------------------------
    # Marine forecast tests
    # ------------------------------------------------------------------

    def test_generate_marine_forecast_returns_formatted_string(self):
        """Marine API with valid data should return a formatted sea-state string."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        marine_payload = {
            "current": {
                "wave_height": 1.5,
                "wave_direction": 185.0,
                "wave_period": 8.0,
            }
        }
        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(marine_payload)
            result = self.plugin.generate_marine_forecast(40.0, -10.0)
        self.assertIsNotNone(result)
        self.assertIn("🌊", result)
        self.assertIn("1.5m", result)
        self.assertIn("8.0s", result)
        self.assertIn("185°", result)

    def test_generate_marine_forecast_returns_none_for_land(self):
        """Marine API returning null wave_height (land coords) should yield None."""
        marine_payload = {
            "current": {
                "wave_height": None,
                "wave_direction": None,
                "wave_period": None,
            }
        }
        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(marine_payload)
            result = self.plugin.generate_marine_forecast(40.7128, -74.006)
        self.assertIsNone(result)

    def test_generate_marine_forecast_returns_none_on_request_error(self):
        """A network error fetching marine data should return None, not raise."""
        import requests as req

        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.side_effect = req.exceptions.ConnectionError("timeout")
            result = self.plugin.generate_marine_forecast(40.0, -10.0)
        self.assertIsNone(result)

    def test_generate_marine_forecast_hourly_invalid_current_time_uses_now_hour(self):
        """Hourly marine forecast should fall back to datetime.now().hour on parse errors."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        marine_payload = {
            "current": {"time": "not-an-iso-time"},
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],
                "wave_height": [1.0 + i * 0.1 for i in range(24)],
                "wave_direction": [180.0] * 24,
                "wave_period": [7.0] * 24,
            },
        }

        with (
            patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get,
            patch("mmrelay.plugins.weather_plugin.datetime") as mock_datetime,
            patch.object(
                self.plugin, "_format_hourly_marine", return_value="🌊 fallback"
            ) as mock_format,
        ):
            mock_get.return_value = _make_ok_response(marine_payload)
            mock_datetime.fromisoformat.side_effect = ValueError("bad current time")
            mock_datetime.now.return_value = MagicMock(hour=7)

            result = self.plugin.generate_marine_forecast(40.0, -10.0, mode="hourly")

        self.assertEqual(result, "🌊 fallback")
        self.assertEqual(mock_format.call_args.args[1], 7)

    def test_generate_marine_forecast_returns_none_on_unexpected_error(self):
        """Unexpected processing errors should be logged and return None."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        self.plugin._normalize_mode = MagicMock(side_effect=RuntimeError("boom"))

        result = self.plugin.generate_marine_forecast(40.0, -10.0, mode="hourly")

        self.assertIsNone(result)
        self.plugin.logger.exception.assert_called_once()

    def test_generate_marine_forecast_without_period_and_direction(self):
        """Marine forecast with only wave_height should omit period and direction."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        marine_payload = {
            "current": {
                "wave_height": 2.3,
                "wave_direction": None,
                "wave_period": None,
            }
        }
        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(marine_payload)
            result = self.plugin.generate_marine_forecast(40.0, -10.0)
        self.assertIsNotNone(result)
        self.assertIn("2.3m", result)
        self.assertNotIn("(", result)  # no period
        self.assertNotIn("°", result)  # no direction

    def test_generate_marine_forecast_daily_mode_uses_daily_endpoint(self):
        """Daily mode should request daily marine fields, not current."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        marine_payload = {
            "daily": {
                "wave_height_max": [1.0, 1.5],
                "wave_direction_dominant": [180.0, 200.0],
                "wave_period_max": [7.0, 8.0],
                "time": ["2023-08-20", "2023-08-21"],
            }
        }
        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(marine_payload)
            result = self.plugin.generate_marine_forecast(40.0, -10.0, mode="daily")
            called_url = mock_get.call_args.args[0]

        self.assertIn("daily=", called_url)
        self.assertNotIn("current=", called_url)
        self.assertIsNotNone(result)
        self.assertIn("🌊", result)
        self.assertIn("1.0m", result)

    def test_generate_marine_forecast_current_mode_uses_current_endpoint(self):
        """Current (default) mode should request current marine fields."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        marine_payload = {
            "current": {"wave_height": 1.0, "wave_direction": 90.0, "wave_period": 6.0}
        }
        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(marine_payload)
            self.plugin.generate_marine_forecast(40.0, -10.0, mode="weather")
            called_url = mock_get.call_args.args[0]

        self.assertIn("current=", called_url)
        self.assertNotIn("daily=", called_url)
        self.assertNotIn("hourly=", called_url)

    def test_generate_marine_forecast_hourly_mode_uses_hourly_endpoint(self):
        """Hourly mode should request hourly marine fields and current=wave_height for anchoring."""
        del (
            self.plugin.generate_marine_forecast
        )  # restore real method for direct testing
        hourly_times = [f"2023-08-20T{h:02d}:00" for h in range(24)]
        marine_payload = {
            "current": {"time": "2023-08-20T10:00"},
            "hourly": {
                "time": hourly_times,
                "wave_height": [1.0 + i * 0.1 for i in range(24)],
                "wave_direction": [180.0] * 24,
                "wave_period": [7.0] * 24,
            },
        }
        with patch("mmrelay.plugins.weather_plugin.requests.get") as mock_get:
            mock_get.return_value = _make_ok_response(marine_payload)
            result = self.plugin.generate_marine_forecast(40.0, -10.0, mode="hourly")
            called_url = mock_get.call_args.args[0]

        self.assertIn("hourly=", called_url)
        self.assertIn("current=wave_height", called_url)
        self.assertNotIn("daily=", called_url)
        self.assertIsNotNone(result)
        self.assertIn("🌊", result)
        self.assertIn("Now", result)

    def test_format_hourly_marine_returns_none_when_no_heights(self):
        """_format_hourly_marine returns None when hourly array is empty."""
        data = {"hourly": {"time": [], "wave_height": []}}
        result = self.plugin._format_hourly_marine(
            data, base_index=0, offsets=[3, 6, 12]
        )
        self.assertIsNone(result)

    def test_format_hourly_marine_returns_none_when_all_slots_none(self):
        """_format_hourly_marine returns None when every slot resolves to None (line 306-307)."""
        times = [f"2023-08-20T{h:02d}:00" for h in range(24)]
        data = {
            "hourly": {
                "time": times,
                "wave_height": [None] * 24,
                "wave_direction": [None] * 24,
                "wave_period": [None] * 24,
            }
        }
        result = self.plugin._format_hourly_marine(
            data, base_index=10, offsets=[3, 6, 12]
        )
        self.assertIsNone(result)

    def test_format_hourly_marine_returns_none_when_base_height_is_none(self):
        """_format_hourly_marine returns None when height at base_index is None."""
        data = {
            "hourly": {
                "time": [f"2023-08-20T{h:02d}:00" for h in range(24)],
                "wave_height": [None] * 24,
            }
        }
        result = self.plugin._format_hourly_marine(
            data, base_index=0, offsets=[3, 6, 12]
        )
        self.assertIsNone(result)

    def test_format_daily_marine_returns_none_when_no_data(self):
        """_format_daily_marine should return None when daily heights are empty."""
        result = self.plugin._format_daily_marine({"daily": {"wave_height_max": []}})
        self.assertIsNone(result)

    def test_format_daily_marine_skips_none_heights(self):
        """_format_daily_marine should skip days with None wave height."""
        data = {
            "daily": {
                "wave_height_max": [None, 1.5],
                "wave_direction_dominant": [90.0, 180.0],
                "wave_period_max": [5.0, 7.0],
                "time": ["2023-08-20", "2023-08-21"],
            }
        }
        result = self.plugin._format_daily_marine(data)
        self.assertIsNotNone(result)
        self.assertNotIn("None", result)
        self.assertIn("1.5m", result)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.weather_plugin.requests.get")
    async def test_handle_meshtastic_message_combines_marine_when_fits(
        self, mock_get, mock_connect
    ):
        """When terrestrial + marine combined fits in 200 bytes, send as one message."""
        mock_get.return_value = _make_ok_response(self.sample_weather_data)

        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {"position": {"latitude": 40.0, "longitude": -10.0}}
        }
        mock_connect.return_value = mock_client

        self.plugin.send_message = MagicMock()
        self.plugin.generate_marine_forecast = MagicMock(
            return_value="🌊 Waves: 1.2m 7.5s 270°"
        )

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted", "longname", "meshnet"
        )
        self.assertTrue(result)
        # Combined fits in 200 bytes → single message containing both
        self.assertEqual(self.plugin.send_message.call_count, 1)
        sent_text = self.plugin.send_message.call_args.kwargs["text"]
        self.assertIn("🌊", sent_text)
        self.assertIn("Now:", sent_text)

    @patch("mmrelay.meshtastic_utils.connect_meshtastic")
    @patch("mmrelay.plugins.weather_plugin.requests.get")
    async def test_handle_meshtastic_message_sends_marine_separately_when_too_long(
        self, mock_get, mock_connect
    ):
        """When combined message exceeds 200 bytes, marine is sent as a second message."""
        mock_get.return_value = _make_ok_response(self.sample_weather_data)

        mock_client = MagicMock()
        mock_client.myInfo.my_node_num = TEST_NODE_NUM
        mock_client.nodes = {
            TEST_MESHTASTIC_ID: {"position": {"latitude": 40.0, "longitude": -10.0}}
        }
        mock_connect.return_value = mock_client

        self.plugin.send_message = MagicMock()
        # Marine string long enough to push combined over 200 bytes
        self.plugin.generate_marine_forecast = MagicMock(
            return_value="🌊 "
            + "W" * 200  # 205 bytes alone, guaranteed to exceed limit combined
        )

        packet = {
            "decoded": {"portnum": PORTNUM_TEXT_MESSAGE_APP, "text": "!weather"},
            "channel": 0,
            "fromId": TEST_MESHTASTIC_ID,
            "to": BROADCAST_NUM,
        }

        result = await self.plugin.handle_meshtastic_message(
            packet, "formatted", "longname", "meshnet"
        )
        self.assertTrue(result)
        # Combined exceeds 200 bytes → two separate messages
        self.assertEqual(self.plugin.send_message.call_count, 2)
        call_texts = [c.kwargs["text"] for c in self.plugin.send_message.call_args_list]
        self.assertTrue(any("🌊" in t for t in call_texts))
        self.assertTrue(any("Now:" in t for t in call_texts))

    async def test_handle_room_message_appends_marine_data(self):
        """Matrix handler combines terrestrial and marine forecasts in one message."""
        self.plugin.matches = MagicMock(return_value=True)
        self.plugin.get_matching_matrix_command_with_args = MagicMock(
            return_value=("weather", "40.0 -10.0")
        )
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.send_matrix_message = AsyncMock()
        self.plugin.generate_forecast = MagicMock(return_value="Now: ☀️ Clear - 22°C")
        self.plugin.generate_marine_forecast = MagicMock(
            return_value="🌊 Waves: 1.5m 8s 180°"
        )

        mock_event = MagicMock()
        mock_event.body = "!weather 40.0 -10.0"
        mock_event.source = {"content": {"formatted_body": ""}}

        result = await self.plugin.handle_room_message(
            MagicMock(room_id="!r"), mock_event, "!weather 40.0 -10.0"
        )
        self.assertTrue(result)
        self.plugin.send_matrix_message.assert_called_once()
        sent_text = self.plugin.send_matrix_message.call_args.args[1]
        self.assertIn("Now:", sent_text)
        self.assertIn("🌊", sent_text)
        self.assertIn("|", sent_text)


if __name__ == "__main__":
    unittest.main()
