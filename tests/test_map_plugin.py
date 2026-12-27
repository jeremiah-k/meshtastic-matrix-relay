#!/usr/bin/env python3
"""
Test suite for map plugin functionality.

Tests the map generation plugin including:
- Map generation with various parameters
- Location anonymization
- Image upload and sending
- Command parsing and validation
- Configuration handling
"""

import asyncio
import importlib
import io
import os
import subprocess  # nosec B404 - runs a static conversion driver, not untrusted input
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import s2sphere
from nio import RoomGetStateEventError, RoomSendResponse, UploadResponse

# Add src to path for imports
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import mmrelay.matrix_utils
import mmrelay.plugins.map_plugin
from mmrelay.constants.domain import MATRIX_EVENT_TYPE_ROOM_MESSAGE
from mmrelay.matrix_utils import (
    ImageUploadError,
    send_image,
    send_room_image,
    upload_image,
)
from mmrelay.plugins.map_plugin import (
    DEFAULT_MAP_ZOOM,
    Plugin,
    TextLabel,
    _cairo_surface_to_pillow,
    get_map,
    precision_bits_to_meters,
)
from tests.constants import TEST_LAT_SF, TEST_LON_SF


def _confirm_plaintext(client, room_id):
    response = RoomGetStateEventError.from_dict(
        {"errcode": "M_NOT_FOUND", "error": "Event not found"}, room_id
    )
    response.http_status = 404
    client.room_get_state_event = AsyncMock(return_value=response)


def upload_with(content_uri, status):
    """Build an upload response carrying the SDK's transport-reply evidence."""
    response = UploadResponse(content_uri)
    response.transport_response = SimpleNamespace(status=status)
    return response


pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")


class TestTextLabel(unittest.TestCase):
    """Test cases for TextLabel class."""

    def setUp(self):
        """
        Initialize a TextLabel instance with a San Francisco coordinate and label for use in tests.
        """
        self.latlng = s2sphere.LatLng.from_degrees(TEST_LAT_SF, TEST_LON_SF)
        self.text_label = TextLabel(self.latlng, "Test Label", font_size=12)

    def test_init(self):
        """Test TextLabel initialization."""
        self.assertEqual(self.text_label._latlng, self.latlng)
        self.assertEqual(self.text_label._text, "Test Label")
        self.assertEqual(self.text_label._font_size, 12)
        self.assertEqual(self.text_label._margin, 4)
        self.assertEqual(self.text_label._arrow, 16)

    def test_latlng(self):
        """
        Verify that the latlng property of the TextLabel instance returns the correct coordinate.
        """
        self.assertEqual(self.text_label.latlng(), self.latlng)

    def test_bounds(self):
        """
        Test that the bounds() method returns an s2sphere.LatLngRect instance for the TextLabel.
        """
        bounds = self.text_label.bounds()
        self.assertIsInstance(bounds, s2sphere.LatLngRect)

    def test_extra_pixel_bounds(self):
        """
        Test that extra_pixel_bounds returns a 4-tuple of positive values representing the label's pixel bounds.
        """
        bounds = self.text_label.extra_pixel_bounds()
        self.assertIsInstance(bounds, tuple)
        self.assertEqual(len(bounds), 4)
        # Check that bounds are reasonable
        self.assertGreater(bounds[0], 0)  # left
        self.assertGreater(bounds[1], 0)  # top
        self.assertGreater(bounds[2], 0)  # right

    @patch("staticmaps.PillowRenderer")
    def test_render_pillow(self, mock_renderer_class):
        """
        Tests that the TextLabel's Pillow rendering method calls the expected drawing operations for polygon, line, and text.
        """
        mock_renderer = MagicMock()
        mock_transformer = MagicMock()
        mock_transformer.ll2pixel.return_value = (100, 100)
        mock_renderer.transformer.return_value = mock_transformer
        mock_renderer.offset_x.return_value = 0

        mock_draw = MagicMock()
        mock_draw.textbbox.return_value = (0, 0, 50, 12)
        mock_renderer.draw.return_value = mock_draw

        self.text_label.render_pillow(mock_renderer)

        # Verify drawing methods were called
        mock_draw.polygon.assert_called_once()
        mock_draw.line.assert_called_once()
        mock_draw.text.assert_called_once()

    @patch("mmrelay.plugins.map_plugin.ImageFont.load_default")
    @patch("mmrelay.plugins.map_plugin.ImageFont.truetype")
    def test_render_pillow_falls_back_to_default_font(
        self, mock_truetype, mock_load_default
    ):
        """TextLabel should fall back to ImageFont.load_default when truetype fails."""
        mock_truetype.side_effect = OSError("missing font")
        fallback_font = MagicMock()
        mock_load_default.return_value = fallback_font

        mock_renderer = MagicMock()
        mock_renderer.transformer.return_value.ll2pixel.return_value = (100, 100)
        mock_renderer.offset_x.return_value = 0
        mock_renderer.draw.return_value.textbbox.return_value = (0, 0, 50, 12)

        self.text_label.render_pillow(mock_renderer)

        mock_load_default.assert_called_once_with(size=self.text_label._font_size)

    @patch("staticmaps.SvgRenderer")
    def test_render_svg(self, mock_renderer_class):
        """
        Tests that the SVG rendering of a TextLabel creates the expected SVG path and text elements and adds them to the group.
        """
        mock_renderer = MagicMock()
        mock_transformer = MagicMock()
        mock_transformer.ll2pixel.return_value = (100, 100)
        mock_renderer.transformer.return_value = mock_transformer

        mock_drawing = MagicMock()
        mock_path = MagicMock()
        mock_drawing.path.return_value = mock_path
        mock_drawing.text.return_value = MagicMock()
        mock_renderer.drawing.return_value = mock_drawing

        mock_group = MagicMock()
        mock_renderer.group.return_value = mock_group

        self.text_label.render_svg(mock_renderer)

        # Verify SVG elements were created
        mock_drawing.path.assert_called_once()
        mock_drawing.text.assert_called_once()
        self.assertEqual(mock_group.add.call_count, 2)


class TestGetMap:
    """Test cases for map generation."""

    def setup_method(self):
        """
        Initialize test locations for use in map-related test cases.
        """
        self.test_locations = [
            {
                "lat": TEST_LAT_SF,
                "lon": TEST_LON_SF,
                "label": "SF",
                "precisionBits": 14,
            },
            {"lat": 37.7849, "lon": -122.4094, "label": "Oakland"},
        ]

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_default_params(self, mock_context_class):
        """
        Test that get_map generates a map with default zoom and image size, and adds all provided locations.
        """
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(self.test_locations)

        mock_context.set_tile_provider.assert_called_once()
        mock_context.set_zoom.assert_not_called()  # Should not be called when zoom is None
        assert mock_context.add_object.call_count == 3
        mock_context.render_pillow.assert_called_once_with(1000, 1000)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_custom_params(self, mock_context_class):
        """
        Tests that get_map generates a map image using custom zoom, image size, anonymization, and radius parameters.
        """
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(
            self.test_locations,
            zoom=10,
            image_size=(800, 600),
            _anonymize=False,
            _radius=2000,
        )

        mock_context.set_zoom.assert_called_once_with(10)
        mock_context.render_pillow.assert_called_once_with(800, 600)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_precision_circle_radius_uses_kilometers(self, mock_context_class):
        """Precision circles pass a radius in kilometers to staticmaps.Circle."""
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        with patch("staticmaps.Circle") as mock_circle_cls:
            get_map(
                [
                    {
                        "lat": TEST_LAT_SF,
                        "lon": TEST_LON_SF,
                        "label": "SF",
                        "precisionBits": 12,
                    }
                ],
                zoom=10,
                image_size=(400, 300),
            )

        mock_circle_cls.assert_called_once()
        _center, radius_km = mock_circle_cls.call_args.args
        # Fixed oracle, independent of the helper: staticmaps S2 constant
        # 23905787.925008 m * 0.5**12 / 1000.
        assert radius_km == pytest.approx(5.836374005128906)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_adds_precision_circles_before_labels(self, mock_context_class):
        """All precision circles render before any label so fills cannot hide text."""
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        with patch("staticmaps.Circle") as mock_circle_cls:
            get_map(
                [
                    {
                        "lat": TEST_LAT_SF,
                        "lon": TEST_LON_SF,
                        "label": "SF",
                        "precisionBits": 12,
                    },
                    {"lat": 37.7849, "lon": -122.4094, "label": "Oakland"},
                    {
                        "lat": 37.8044,
                        "lon": -122.2712,
                        "label": "Berkeley",
                        "precisionBits": 13,
                    },
                    {
                        "lat": 37.8144,
                        "lon": -122.2812,
                        "label": "Bad",
                        "precisionBits": "abc",
                    },
                    {
                        "lat": 37.8244,
                        "lon": -122.2912,
                        "label": "Zero",
                        "precisionBits": 0,
                    },
                ],
                zoom=10,
                image_size=(400, 300),
            )

        objects = [call.args[0] for call in mock_context.add_object.call_args_list]
        circle_instance = mock_circle_cls.return_value
        assert objects[:2] == [circle_instance, circle_instance]
        labels = objects[2:]
        assert len(labels) == 5
        assert all(isinstance(label, TextLabel) for label in labels)
        assert [label._text for label in labels] == [
            "SF",
            "Oakland",
            "Berkeley",
            "Bad",
            "Zero",
        ]

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_centers_antimeridian_spanning_locations(self, mock_context_class):
        """Locations spanning the antimeridian center near the date line, not near longitude 0."""
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(
            [
                {"lat": 10.0, "lon": 179.8, "label": "West"},
                {"lat": 10.0, "lon": -179.9, "label": "East"},
            ],
            zoom=10,
            image_size=(400, 300),
        )

        (latlng,) = mock_context.set_center.call_args.args
        assert latlng.lng().degrees == pytest.approx(179.95, abs=0.01)
        assert latlng.lat().degrees == pytest.approx(10.0)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_centers_antimeridian_opposite_locations(self, mock_context_class):
        """Exactly opposite antimeridian locations center on the date line (wrapped to -180)."""
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(
            [
                {"lat": 0.0, "lon": 179.9, "label": "West"},
                {"lat": 0.0, "lon": -179.9, "label": "East"},
            ],
            zoom=10,
            image_size=(400, 300),
        )

        (latlng,) = mock_context.set_center.call_args.args
        assert latlng.lng().degrees == pytest.approx(-180.0, abs=0.01)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_centers_same_hemisphere_locations_unchanged(
        self, mock_context_class
    ):
        """Locations that do not span the antimeridian keep the plain coordinate mean."""
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(
            [
                {"lat": TEST_LAT_SF, "lon": -122.4194, "label": "SF"},
                {"lat": 37.8044, "lon": -122.2712, "label": "Berkeley"},
            ],
            zoom=10,
            image_size=(400, 300),
        )

        (latlng,) = mock_context.set_center.call_args.args
        assert latlng.lng().degrees == pytest.approx(-122.3453, abs=0.0001)
        assert latlng.lat().degrees == pytest.approx(37.78965, abs=0.0001)


class TestGetMapCairoRendering:
    """Test cases for Cairo-first map rendering with automatic Pillow fallback."""

    def setup_method(self):
        """
        Initialize a single labeled location for rendering tests.
        """
        self.test_locations = [
            {"lat": TEST_LAT_SF, "lon": TEST_LON_SF, "label": "SF"},
        ]

    @patch("mmrelay.plugins.map_plugin._cairo_surface_to_pillow")
    @patch("mmrelay.plugins.map_plugin.cairo", MagicMock())
    @patch("staticmaps.Context")
    def test_get_map_renders_with_cairo_when_available(
        self, mock_context_class, mock_surface_to_pillow
    ):
        """
        Test that get_map renders through Cairo and converts the surface when pycairo is importable.
        """
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_surface = MagicMock()
        mock_context.render_cairo.return_value = mock_surface
        mock_image = MagicMock()
        mock_surface_to_pillow.return_value = mock_image

        result = get_map(self.test_locations, zoom=12, image_size=(640, 480))

        assert result is mock_image
        mock_context.render_cairo.assert_called_once_with(640, 480)
        mock_surface_to_pillow.assert_called_once_with(mock_surface)
        mock_context.render_pillow.assert_not_called()

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_falls_back_to_pillow_without_cairo(self, mock_context_class):
        """
        Test that get_map skips Cairo and renders with Pillow when pycairo is missing.
        """
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_image = MagicMock()
        mock_context.render_pillow.return_value = mock_image

        result = get_map(self.test_locations, image_size=(500, 400))

        assert result is mock_image
        mock_context.render_cairo.assert_not_called()
        mock_context.render_pillow.assert_called_once_with(500, 400)

    @patch("mmrelay.plugins.map_plugin.cairo", MagicMock())
    @patch("staticmaps.Context")
    def test_get_map_falls_back_to_pillow_when_cairo_render_raises(
        self, mock_context_class
    ):
        """
        Test that get_map falls back to Pillow and logs a warning when Cairo rendering raises.
        """
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_cairo.side_effect = RuntimeError("cairo exploded")
        mock_image = MagicMock()
        mock_context.render_pillow.return_value = mock_image

        with patch("mmrelay.plugins.map_plugin.logger.warning") as warning:
            result = get_map(self.test_locations, image_size=(500, 400))

        assert result is mock_image
        mock_context.render_pillow.assert_called_once_with(500, 400)
        warning.assert_called_once()
        assert "falling back to Pillow" in warning.call_args.args[0]

    @patch("mmrelay.plugins.map_plugin.cairo", MagicMock())
    @patch("mmrelay.plugins.map_plugin._cairo_surface_to_pillow")
    @patch("staticmaps.Context")
    def test_get_map_falls_back_to_pillow_when_surface_conversion_raises(
        self, mock_context_class, mock_surface_to_pillow
    ):
        """
        Test that get_map falls back to Pillow and logs a warning when the Cairo surface cannot be converted.
        """
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_surface_to_pillow.side_effect = ValueError("bad surface")
        mock_image = MagicMock()
        mock_context.render_pillow.return_value = mock_image

        with patch("mmrelay.plugins.map_plugin.logger.warning") as warning:
            result = get_map(self.test_locations, image_size=(500, 400))

        assert result is mock_image
        mock_context.render_pillow.assert_called_once_with(500, 400)
        warning.assert_called_once()
        assert "falling back to Pillow" in warning.call_args.args[0]

    def test_cairo_surface_conversion_passes_native_byte_order_to_pillow(self):
        """
        Test that _cairo_surface_to_pillow hands the surface to Pillow as RGBA with the platform's raw byte order, flushing before the read and finishing after.

        Uses a mocked surface and a mocked PIL module so the contract is pinned deterministically in environments without pycairo.
        """
        mock_surface = MagicMock()
        mock_surface.get_width.return_value = 7
        mock_surface.get_height.return_value = 4
        mock_surface.get_stride.return_value = 32
        mock_surface.get_data.return_value = b"\x00" * (32 * 4)

        with patch("mmrelay.plugins.map_plugin.PILImage") as mock_pil:
            image = _cairo_surface_to_pillow(mock_surface)

        raw_mode = "BGRa" if sys.byteorder == "little" else "aRGB"
        mock_pil.frombytes.assert_called_once_with(
            "RGBa", (7, 4), b"\x00" * 128, "raw", raw_mode, 32, 1
        )
        mock_pil.frombytes.return_value.convert.assert_called_once_with("RGBA")
        assert image is mock_pil.frombytes.return_value.convert.return_value
        calls = [name for name, _args, _kwargs in mock_surface.mock_calls]
        assert "flush" in calls
        assert "finish" in calls
        assert calls.index("flush") < calls.index("finish")

    def test_cairo_surface_is_finished_when_conversion_fails(self):
        surface = MagicMock()
        surface.get_width.return_value = 1
        surface.get_height.return_value = 1
        surface.get_stride.return_value = 4
        surface.get_data.return_value = b"\x00" * 4
        with patch("mmrelay.plugins.map_plugin.PILImage") as mock_pil:
            mock_pil.frombytes.side_effect = ValueError("conversion failed")
            with pytest.raises(ValueError):
                _cairo_surface_to_pillow(surface)
        surface.finish.assert_called_once_with()

    def test_cairo_surface_to_pillow_preserves_pixels(self):
        """
        Test that _cairo_surface_to_pillow converts an ARGB32 surface into an RGBA PIL image with matching pixels.

        Runs the conversion in a clean interpreter so real Pillow and real
        pycairo perform the work, bypassing the suite's global PIL mock.
        Skipped when pycairo is unavailable.
        """
        if mmrelay.plugins.map_plugin.cairo is None:
            pytest.skip("pycairo not installed")
        src_dir = str(Path(__file__).resolve().parent.parent / "src")
        driver = "\n".join(
            [
                "import sys",
                f"sys.path.insert(0, {src_dir!r})",
                "import cairo",
                "from mmrelay.plugins.map_plugin import _cairo_surface_to_pillow",
                "surface = cairo.ImageSurface(cairo.FORMAT_ARGB32, 3, 1)",
                "context = cairo.Context(surface)",
                "context.set_source_rgba(1, 0, 0, 1)",
                "context.rectangle(0, 0, 1, 1)",
                "context.fill()",
                "context.set_source_rgba(0, 1, 0, 1)",
                "context.rectangle(1, 0, 1, 1)",
                "context.fill()",
                "context.set_source_rgba(1, 0, 0, 0.5)",
                "context.rectangle(2, 0, 1, 1)",
                "context.fill()",
                "image = _cairo_surface_to_pillow(surface)",
                "assert image.size == (3, 1), image.size",
                "assert image.mode == 'RGBA', image.mode",
                "assert image.getpixel((0, 0)) == (255, 0, 0, 255), image.getpixel((0, 0))",
                "assert image.getpixel((1, 0)) == (0, 255, 0, 255), image.getpixel((1, 0))",
                "assert image.getpixel((2, 0)) == (255, 0, 0, 128), image.getpixel((2, 0))",
            ]
        )
        result = subprocess.run(  # nosec B603 - driver text is a static string
            [sys.executable, "-c", driver],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, f"conversion driver failed:\n{result.stderr}"


class TestImageUploadAndSend:
    """Test cases for image upload and sending functionality."""

    def setup_method(self):
        """
        Prepare MagicMock and AsyncMock instances for client, image, and upload response used in image upload and send tests.
        """
        # Use MagicMock instead of AsyncMock to prevent coroutine warnings
        self.mock_client = MagicMock()
        self.mock_client.upload = AsyncMock()
        self.mock_client.room_send = AsyncMock()
        self.mock_image = MagicMock()
        self.mock_upload_response = upload_with("mxc://example.com/test123", 200)
        self.mock_upload_response.encryption_info = None

    def teardown_method(self):
        """
        Reset mocks and clear references to prevent cross-test contamination and coroutine warnings after each test.
        """
        # Reset AsyncMock instances to prevent test pollution
        # Don't call .close() as it creates coroutines that need to be awaited
        if hasattr(self, "mock_client") and self.mock_client:
            self.mock_client.upload.reset_mock()
            self.mock_client.room_send.reset_mock()

    def test_upload_image(self):
        """
        Asynchronously tests that the image upload function saves an image to a buffer, uploads it via the client, and returns the correct upload response.
        """

        async def run_test() -> None:
            # Mock image save
            """
            Execute an asynchronous test that verifies upload_image uploads image bytes and returns the upload response.

            The test mocks an in-memory image buffer and the Matrix client's upload method, calls upload_image with the mocked client and image, and asserts that the returned value equals the mocked upload response and that client.upload was awaited exactly once.
            """
            mock_buffer = MagicMock()
            mock_buffer.getvalue.return_value = b"fake_image_data"

            with patch("io.BytesIO", return_value=mock_buffer):
                self.mock_client.upload.return_value = (self.mock_upload_response, None)

                result = await upload_image(
                    self.mock_client, self.mock_image, "test.png"
                )

                assert result == self.mock_upload_response
                self.mock_client.upload.assert_awaited_once()

        asyncio.run(run_test())

    def test_send_room_image(self):
        """
        Asynchronously verifies that an image message is sent to the specified Matrix room with the correct content using the client.
        """

        async def run_test() -> None:
            room_id = "!test:example.com"
            self.mock_client.rooms = {room_id: SimpleNamespace(encrypted=False)}
            _confirm_plaintext(self.mock_client, room_id)
            mmrelay.matrix_utils.matrix_client = self.mock_client
            response = RoomSendResponse("$sent", room_id)
            response.transport_response = SimpleNamespace(status=200)
            self.mock_client.room_send.return_value = response

            await send_room_image(
                self.mock_client, room_id, self.mock_upload_response, "test.png"
            )

            self.mock_client.room_send.assert_awaited_once_with(
                room_id=room_id,
                message_type=MATRIX_EVENT_TYPE_ROOM_MESSAGE,
                content={
                    "msgtype": "m.image",
                    "url": "mxc://example.com/test123",
                    "body": "test.png",
                    "info": {"mimetype": "image/png"},
                },
                ignore_unverified_devices=True,
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    def test_send_image(self, mock_send_room_image, mock_upload_image):
        """
        Ensure send_image uploads the image and sends it to the specified room using the provided filename.

        Calls send_image with a mock client, room ID, image, and filename; asserts that upload_image is awaited with the client, image, filename, and plaintext flag for the unencrypted room, and that send_room_image is awaited with the client, room ID, upload response, and filename.
        """

        async def run_test() -> None:
            """
            Verify that send_image uploads the provided image and then sends the resulting upload response to the specified Matrix room.

            The test calls send_image with a mock client whose target room is unencrypted, a room ID, image, and filename, then asserts that:
            - upload_image was awaited once with the client, image, filename, and encrypt=False.
            - send_room_image was awaited once with the client, room ID, upload response, filename, and no encryption metadata.
            """
            room_id = "!test:example.com"
            self.mock_client.rooms = {room_id: SimpleNamespace(encrypted=False)}
            _confirm_plaintext(self.mock_client, room_id)
            mmrelay.matrix_utils.matrix_client = self.mock_client
            mock_upload_image.return_value = self.mock_upload_response

            await send_image(self.mock_client, room_id, self.mock_image, "test.png")

            mock_upload_image.assert_awaited_once_with(
                client=self.mock_client,
                image=self.mock_image,
                filename="test.png",
                encrypt=False,
            )
            mock_send_room_image.assert_awaited_once_with(
                self.mock_client,
                room_id,
                upload_response=self.mock_upload_response,
                filename="test.png",
                reply_to_event_id=None,
                encryption_info=None,
            )

        asyncio.run(run_test())


class TestMapPlugin:
    """Test cases for the map Plugin class."""

    def setup_method(self):
        """
        Set up a Plugin instance with predefined configuration for testing.

        Initializes the Plugin and assigns test-specific configuration values for zoom, image size, anonymization, and radius.
        """
        self.plugin = Plugin()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.config = {
            "zoom": 10,
            "image_width": 800,
            "image_height": 600,
            "anonymize": True,
            "radius": 2000,
        }

    def teardown_method(self):
        """
        Clean up test fixtures after each test to prevent cross-test contamination.

        Resets the plugin instance to ensure that no lingering references or mocks persist between tests.
        """
        # Clean up any references that might hold AsyncMock instances
        pass  # No need to set to None, just let it be cleaned up naturally

    def test_plugin_name(self):
        """
        Verify that the plugin_name property returns "map".
        """
        assert self.plugin.plugin_name == "map"

    def test_description(self):
        """
        Verifies that the plugin's description contains expected keywords related to map functionality.
        """
        description = self.plugin.description
        assert "Map of mesh radio nodes" in description
        assert "zoom" in description
        assert "size" in description

    def test_handle_meshtastic_message(self):
        """
        Tests that handle_meshtastic_message returns False when called with a Meshtastic message.
        """

        async def run_test() -> None:
            """
            Asynchronously tests that the plugin's `handle_meshtastic_message` method returns False when invoked with a sample message.
            """
            result = await self.plugin.handle_meshtastic_message(
                packet=MagicMock(),
                formatted_message="test",
                longname="Test User",
                meshnet_name="TestNet",
            )
            assert not result

        asyncio.run(run_test())

    def test_get_matrix_commands(self):
        """
        Test that the plugin returns the correct list of Matrix commands.
        """
        commands = self.plugin.get_matrix_commands()
        assert commands == ["map"]

    def test_get_mesh_commands(self):
        """
        Test that the plugin's get_mesh_commands method returns an empty list.
        """
        commands = self.plugin.get_mesh_commands()
        assert commands == []

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_basic_map(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """
        Verify that receiving a "!map" Matrix room message causes the plugin to generate a map and send it to the room as "location.png".

        Asserts that when the plugin matches a "!map" command it calls get_map once and calls send_image with the Matrix client, the originating room ID, the generated image, and the filename "location.png".
        """

        async def run_test() -> None:
            # Setup mocks
            """
            Asynchronously tests that the plugin processes a "!map" room message by generating a map image and sending it to the Matrix room.

            This test ensures that when a "!map" command is received, the plugin matches the command, generates a map using node positions, and sends the resulting image to the correct Matrix room.
            """
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            # Use MagicMock instead of AsyncMock to prevent coroutine warnings
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {
                "node1": {
                    "position": {"latitude": TEST_LAT_SF, "longitude": TEST_LON_SF},
                    "user": {"shortName": "SF"},
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            mock_image = MagicMock()
            mock_get_map.return_value = mock_image

            # Mock the matches method to return True
            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            mock_get_map.assert_called_once()
            _mock_send_image.assert_called_once_with(
                mock_matrix_client,
                mock_room.room_id,
                mock_image,
                "location.png",
            )
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "✅"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.upload_image")
    @patch("mmrelay.matrix_utils.send_room_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_encrypted_room_uploads_encrypted_map(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        mock_send_room_image,
        mock_upload_image,
    ):
        """
        Verify the map command uploads an encrypted attachment in an encrypted room.

        Asserts upload_image is invoked with encryption enabled for the encrypted room, send_room_image receives the decryption metadata, and the success reaction fires.
        """

        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_matrix_client.rooms = {
                mock_room.room_id: SimpleNamespace(encrypted=True)
            }
            mock_matrix_client.e2ee_enabled = True
            mock_matrix_client.olm = object()
            mock_connect_matrix.return_value = mock_matrix_client
            mmrelay.matrix_utils.matrix_client = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {
                "node1": {
                    "position": {"latitude": TEST_LAT_SF, "longitude": TEST_LON_SF},
                    "user": {"shortName": "SF"},
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            mock_image = MagicMock()
            mock_get_map.return_value = mock_image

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
            mock_upload_image.return_value = SimpleNamespace(
                content_uri="mxc://example.com/encrypted",
                encryption_info=dict(encryption_info),
            )

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            mock_upload_image.assert_awaited_once()
            assert mock_upload_image.await_args.kwargs["encrypt"] is True
            mock_send_room_image.assert_awaited_once()
            assert (
                mock_send_room_image.await_args.kwargs["encryption_info"]
                == encryption_info
            )
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "✅"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_with_zoom(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """
        Verify that handling a room command "!map zoom=15" triggers map generation with zoom=15 and that the handler returns True.

        Mocks Matrix and Meshtastic clients and a map image; asserts get_map was called with zoom=15 and the plugin handler returned True.
        """

        async def run_test() -> None:
            """
            Verify the plugin handles a "!map zoom=15" room message and forwards zoom=15 to the map generator.

            Mocks Matrix and Meshtastic clients, simulates a room message event, and asserts the handler returns True and that get_map was called with zoom=15.
            """
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map zoom=15"

            # Use MagicMock instead of AsyncMock to prevent coroutine warnings
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            # Add mock node with location data
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            mock_image = MagicMock()
            mock_get_map.return_value = mock_image

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map zoom=15"
                )

            assert result
            # Check that get_map was called with zoom=15
            call_args = mock_get_map.call_args
            assert call_args is not None, "get_map should have been called"
            assert call_args[1]["zoom"] == 15

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_with_size(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """
        Tests that the plugin processes a "!map" command with a custom image size, ensuring the generated map uses the specified dimensions.

        This test verifies that when a user specifies an image size (e.g., "!map size=500,400"), the map generation function receives the correct `image_size` parameter and the plugin returns True.
        """

        async def run_test() -> None:
            """
            Verify that a "!map size=500,400" room command produces a map request using the specified image size.

            Asserts the plugin handler returns True and that get_map was called with image_size set to (500, 400). The test configures mock Matrix and Meshtastic clients and a single node with location data to exercise the handler's parsing of the size parameter.
            """
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map size=500,400"

            # Use MagicMock instead of AsyncMock to prevent coroutine warnings
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            # Add mock node with location data
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            mock_image = MagicMock()
            mock_get_map.return_value = mock_image

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map size=500,400"
                )

            assert result
            # Check that get_map was called with correct image_size
            call_args = mock_get_map.call_args
            assert call_args[1]["image_size"] == (500, 400)

        asyncio.run(run_test())

    def test_handle_room_message_no_match(self):
        """
        Test that handle_room_message returns False when the message does not match the map command.

        Verifies that the plugin's handle_room_message method returns False if the incoming message does not correspond to the map command.
        """

        async def run_test() -> None:
            """
            Asynchronously tests that the plugin's handle_room_message method returns False when the message does not match the plugin command.
            """
            mock_room = MagicMock()
            mock_event = MagicMock()
            mock_event.body = "!help"

            with patch.object(self.plugin, "matches", return_value=False):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!help"
                )

            assert not result

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_invalid_zoom(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """
        Verify that handling "!map zoom=<invalid>" uses configured zoom fallback.

        Simulates receiving "!map zoom=50", asserts the handler returns True,
        and verifies get_map was invoked with zoom set to configured value 10.
        """

        async def run_test() -> None:
            """
            Verify invalid zoom input falls back to plugin-configured zoom.

            Simulates receiving "!map zoom=50" and asserts get_map uses
            plugin config zoom value (10) instead of the invalid provided value.
            """
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map zoom=50"  # Invalid zoom > 30

            # Use MagicMock instead of AsyncMock to prevent coroutine warnings
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            # Add mock node with location data
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            mock_image = MagicMock()
            mock_get_map.return_value = mock_image

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map zoom=50"
                )

            assert result
            # Out-of-range numeric zoom should use configured fallback first.
            call_args = mock_get_map.call_args
            assert call_args[1]["zoom"] == 10

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_invalid_config_zoom_falls_back_to_default(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """Invalid configured zoom should fall back to default when no zoom arg is provided."""

        async def run_test() -> None:
            self.plugin.config["zoom"] = "bad-zoom"

            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client
            mock_get_map.return_value = MagicMock()

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            assert result
            assert mock_get_map.call_args.kwargs["zoom"] == DEFAULT_MAP_ZOOM

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_oversized_image(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        _mock_send_image,
    ):
        """
        Verify that oversized image size parameters in a "!map" room command are capped to 1000x1000 pixels.

        Asserts that the plugin processes the command successfully and calls get_map with image_size set to (1000, 1000).
        """

        async def run_test() -> None:
            """
            Verify that handling a room "!map" command caps oversized image size parameters to the configured maximum.

            Simulates a room message with "size=2000,1500", sets up mocked Matrix and Meshtastic clients and a mocked map image, and asserts the plugin returns success and calls get_map with image_size (1000, 1000).
            """
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map size=2000,1500"  # Oversized

            # Use MagicMock instead of AsyncMock to prevent coroutine warnings
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_meshtastic_client = MagicMock()
            # Add mock node with location data
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
            mock_connect_meshtastic_async.return_value = mock_meshtastic_client

            mock_image = MagicMock()
            mock_get_map.return_value = mock_image

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map size=2000,1500"
                )

            assert result
            # Check that image size was capped at 1000x1000
            call_args = mock_get_map.call_args
            assert call_args[1]["image_size"] == (1000, 1000)

        asyncio.run(run_test())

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
        """
        Ensure a friendly notice is sent when no nodes contain location data.
        """

        async def run_test() -> None:
            """
            Execute the plugin's room-message handler for a "!map" command when no node locations are available.

            Runs handle_room_message with a mocked Matrix room/event and a Meshtastic client that has nodes without location data, then verifies that the handler returns True, that a user-facing matrix message is sent, and that no map generation or image-sending functions are invoked.
            """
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
    def test_handle_room_message_image_upload_error(
        self,
        mock_connect_matrix,
        mock_connect_meshtastic_async,
        mock_get_map,
        mock_send_image,
    ):
        """Image upload errors should send a notice and return True."""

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
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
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
            mock_meshtastic_client.nodes = {
                "!nodeid": {
                    "user": {"shortName": "Test"},
                    "position": {
                        "latitude": TEST_LAT_SF,
                        "longitude": TEST_LON_SF,
                        "precisionBits": 12,
                    },
                }
            }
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

        asyncio.run(run_test())


class TestPrecisionBitsToMeters(unittest.TestCase):
    def test_returns_none_for_zero(self):
        self.assertIsNone(precision_bits_to_meters(0))

    def test_returns_none_for_negative(self):
        self.assertIsNone(precision_bits_to_meters(-5))

    def test_returns_value_for_positive(self):
        result = precision_bits_to_meters(12)
        self.assertIsInstance(result, float)
        self.assertGreater(result, 0)


def _precision_circle_render_driver(*, force_pillow: bool) -> str:
    src_dir = str(Path(__file__).resolve().parent.parent / "src")
    lines = [
        "import io",
        "import sys",
        f"sys.path.insert(0, {src_dir!r})",
        "from PIL import Image, ImageChops",
        "import staticmaps",
        "import mmrelay.plugins.map_plugin as map_plugin",
        "tile = Image.new('RGB', (256, 256), (240, 235, 228))",
        "buffer = io.BytesIO()",
        "tile.save(buffer, format='PNG')",
        "tile_bytes = buffer.getvalue()",
        "staticmaps.Context._fetch_tile = lambda self, z, x, y: tile_bytes",
    ]
    if force_pillow:
        lines.append("map_plugin.cairo = None")
    lines.extend(
        [
            "locations = [",
            "    {'lat': 37.7749, 'lon': -122.4194, 'label': 'SF', 'precisionBits': 12},",
            "    {'lat': 37.7790, 'lon': -122.4140, 'label': 'N1', 'precisionBits': 13},",
            "    {'lat': 37.7820, 'lon': -122.4080, 'label': 'N2', 'precisionBits': 14},",
            "    {'lat': 37.7849, 'lon': -122.4094, 'label': 'Oakland', 'precisionBits': 16},",
            "    {'lat': 37.7880, 'lon': -122.4120, 'label': 'N3', 'precisionBits': 19},",
            "    {'lat': 37.7900, 'lon': -122.4050, 'label': 'NoPrecision'},",
            "    {'lat': 37.7950, 'lon': -122.4000, 'label': 'Bad', 'precisionBits': 'abc'},",
            "    {'lat': 37.8000, 'lon': -122.3950, 'label': 'Zero', 'precisionBits': 0},",
            "]",
            "image = map_plugin.get_map(",
            "    locations, zoom=10, image_size=(400, 300)",
            ").convert('RGB')",
            "baseline = [",
            "    {k: v for k, v in loc.items() if k != 'precisionBits'}",
            "    for loc in locations",
            "]",
            "baseline_image = map_plugin.get_map(",
            "    baseline, zoom=10, image_size=(400, 300)",
            ").convert('RGB')",
            "diff = ImageChops.difference(image, baseline_image)",
            "darkened = sum(1 for pixel in diff.getdata() if max(pixel) >= 20)",
            "assert darkened >= 300, (",
            "    f'precision circles missing from render: {darkened} darkened pixels'",
            ")",
            "histogram = image.histogram()",
            "channel_totals = [",
            "    sum(value * count for value, count in enumerate(histogram[offset:offset + 256]))",
            "    for offset in (0, 256, 512)",
            "]",
            "mean_brightness = sum(channel_totals) / (3 * image.width * image.height)",
            "assert mean_brightness >= 200.0, (",
            "    f'map darkened by precision circles: mean brightness {mean_brightness:.1f}'",
            ")",
        ]
    )
    return "\n".join(lines)


def test_get_map_pillow_precision_circle_rendering_stays_bright():
    """
    Render a dense mesh of precision circles through real Pillow rendering.

    Precision circles must reach the rendered context, proven against an
    identical precision-free baseline, and oversized circles fail the
    mean-brightness guard: their translucent black fills stack across
    synthetic bright tiles and pull the image mean well below the tile color.
    """
    driver = _precision_circle_render_driver(force_pillow=True)
    result = subprocess.run(  # nosec B603 - driver text is a static string
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"Pillow rendering driver failed:\n{result.stderr}"


def test_get_map_cairo_precision_circle_rendering_stays_bright():
    """Render the same dense mesh through real Cairo rendering when available."""
    if mmrelay.plugins.map_plugin.cairo is None:
        pytest.skip("pycairo not installed")
    driver = _precision_circle_render_driver(force_pillow=False)
    result = subprocess.run(  # nosec B603 - driver text is a static string
        [sys.executable, "-c", driver],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, f"Cairo rendering driver failed:\n{result.stderr}"


class TestGetMapEdgeCases:
    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_no_valid_locations(self, mock_context_class):
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map([{"lat": None, "lon": None, "label": "X"}])

        mock_context.set_center.assert_not_called()

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_empty_locations(self, mock_context_class):
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map([])

        mock_context.set_center.assert_not_called()
        mock_context.render_pillow.assert_called_once_with(1000, 1000)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_precision_bits_non_numeric(self, mock_context_class):
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(
            [
                {
                    "lat": TEST_LAT_SF,
                    "lon": TEST_LON_SF,
                    "label": "X",
                    "precisionBits": "abc",
                }
            ]
        )

        mock_context.add_object.assert_called_once()

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_precision_bits_zero(self, mock_context_class):
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map(
            [{"lat": TEST_LAT_SF, "lon": TEST_LON_SF, "label": "X", "precisionBits": 0}]
        )

        mock_context.add_object.assert_called_once()

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_with_custom_zoom(self, mock_context_class):
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map([], zoom=15)

        mock_context.set_zoom.assert_called_once_with(15)

    @patch("mmrelay.plugins.map_plugin.cairo", None)
    @patch("staticmaps.Context")
    def test_get_map_with_custom_image_size(self, mock_context_class):
        mock_context = MagicMock()
        mock_context_class.return_value = mock_context
        mock_context.render_pillow.return_value = MagicMock()

        get_map([], image_size=(500, 400))

        mock_context.render_pillow.assert_called_once_with(500, 400)


class TestMapPluginHandleRoomMessage(unittest.TestCase):
    def setUp(self):
        self.plugin = Plugin()
        self.plugin.send_matrix_reaction = AsyncMock()
        self.plugin.get_require_bot_mention = MagicMock(return_value=False)
        self.plugin.config = {
            "zoom": 10,
            "image_width": 800,
            "image_height": 600,
        }

    def test_get_matrix_commands_none_name(self):
        self.plugin.plugin_name = None
        self.assertEqual(self.plugin.get_matrix_commands(), [])

    def test_handle_room_message_invalid_args(self):
        async def run_test() -> None:
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map bogus=xyz"

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map bogus=xyz"
                )
            self.assertFalse(result)

        asyncio.run(run_test())

    def test_handle_room_message_no_parsed_command_returns_false(self):
        """Should return False when no command/args tuple is parsed."""

        async def run_test() -> None:
            self.plugin.matches = MagicMock(return_value=True)
            self.plugin.get_matching_matrix_command_with_args = MagicMock(
                return_value=None
            )

            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            result = await self.plugin.handle_room_message(
                mock_room, mock_event, "!map"
            )
            self.assertFalse(result)

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_config_zoom_out_of_range(
        self, mock_connect_matrix, mock_connect_mesh, mock_get_map, mock_send_image
    ):
        async def run_test() -> None:
            self.plugin.config["zoom"] = 50
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_mesh = MagicMock()
            mock_mesh.nodes = {
                "n1": {
                    "position": {"latitude": TEST_LAT_SF, "longitude": TEST_LON_SF},
                    "user": {"shortName": "T"},
                }
            }
            mock_connect_mesh.return_value = mock_mesh
            mock_get_map.return_value = MagicMock()

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            self.assertTrue(result)
            self.assertEqual(mock_get_map.call_args.kwargs["zoom"], DEFAULT_MAP_ZOOM)

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_image_size_config_fallback(
        self, mock_connect_matrix, mock_connect_mesh, mock_get_map, mock_send_image
    ):
        async def run_test() -> None:
            self.plugin.config["image_width"] = "bad"
            self.plugin.config["image_height"] = "bad"
            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_mesh = MagicMock()
            mock_mesh.nodes = {
                "n1": {
                    "position": {"latitude": TEST_LAT_SF, "longitude": TEST_LON_SF},
                    "user": {"shortName": "T"},
                }
            }
            mock_connect_mesh.return_value = mock_mesh
            mock_get_map.return_value = MagicMock()

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            self.assertTrue(result)
            call_args = mock_get_map.call_args
            self.assertEqual(call_args[1]["image_size"], (1000, 1000))

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_matrix_unavailable(
        self, mock_connect_matrix, mock_connect_mesh, mock_get_map, mock_send_image
    ):
        async def run_test() -> None:
            mock_connect_matrix.return_value = None
            self.plugin.send_matrix_message = AsyncMock()

            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            self.assertTrue(result)
            self.plugin.send_matrix_message.assert_not_awaited()
            self.plugin.send_matrix_reaction.assert_not_called()
            mock_get_map.assert_not_called()

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_meshtastic_unavailable(
        self, mock_connect_matrix, mock_connect_mesh, mock_get_map, mock_send_image
    ):
        async def run_test() -> None:
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_connect_mesh.return_value = None
            self.plugin.send_matrix_message = AsyncMock()

            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            self.assertTrue(result)
            self.plugin.send_matrix_message.assert_awaited_once()
            mock_get_map.assert_not_called()
            self.plugin.send_matrix_reaction.assert_called_once_with(
                "!test:example.com", mock_event.event_id, "❌"
            )

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_meshtastic_no_nodes(
        self, mock_connect_matrix, mock_connect_mesh, mock_get_map, mock_send_image
    ):
        async def run_test() -> None:
            mock_matrix_client = MagicMock()
            mock_matrix_client.room_send = AsyncMock()
            mock_connect_matrix.return_value = mock_matrix_client

            mock_mesh = MagicMock()
            mock_mesh.nodes = None
            mock_connect_mesh.return_value = mock_mesh
            self.plugin.send_matrix_message = AsyncMock()

            mock_room = MagicMock()
            mock_room.room_id = "!test:example.com"
            mock_event = MagicMock()
            mock_event.body = "!map"

            with patch.object(self.plugin, "matches", return_value=True):
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )

            self.assertTrue(result)
            self.plugin.send_matrix_message.assert_awaited_once()

        asyncio.run(run_test())

    @patch("mmrelay.matrix_utils.send_image")
    @patch("mmrelay.plugins.map_plugin.get_map")
    @patch("mmrelay.plugins.map_plugin._connect_meshtastic_async")
    @patch("mmrelay.matrix_utils.connect_matrix")
    def test_handle_room_message_generic_exception(
        self, mock_connect_matrix, mock_connect_mesh, mock_get_map, mock_send_image
    ):
        """Test generic exception handler in handle_room_message (lines 664-669)."""
        mock_connect_matrix.side_effect = RuntimeError("unexpected boom")

        mock_room = MagicMock()
        mock_room.room_id = "!test:example.com"
        mock_event = MagicMock()
        mock_event.body = "!map"

        with patch.object(self.plugin, "matches", return_value=True):

            async def run_test() -> None:
                result = await self.plugin.handle_room_message(
                    mock_room, mock_event, "!map"
                )
                self.assertTrue(result)
                self.plugin.send_matrix_reaction.assert_called_once_with(
                    "!test:example.com", mock_event.event_id, "❌"
                )

            asyncio.run(run_test())


_MAP_TILE_COLORS = ((232, 222, 212), (216, 228, 214))
_BALLOON_WHITE = (255, 255, 255)
_BALLOON_TEXT = (0, 0, 0)

# Real render stack, imported once with the suite mocks out of sys.modules.
_real_render_stack: dict[str, object] | None = None


class _OfflineTileDownloader:
    """Serve deterministic solid-color tiles without touching the network.

    Duck-typed against ``staticmaps.TileDownloader`` (only ``get`` is called),
    because tests.mocks replaces the ``staticmaps`` module at collection time.
    Tile colors are chosen so they never equal the opaque marker colors
    (pure white fill, pure black text), keeping rendered-marker detection
    independent of tile content.
    """

    def __init__(self, image_module):
        self._image = image_module

    def get(self, provider, cache_dir, z, x, y):
        if y < 0 or y >= 2**z:
            return None
        image = self._image.new("RGB", (256, 256), _MAP_TILE_COLORS[(x + y) % 2])
        buffer = io.BytesIO()
        image.save(buffer, format="PNG")
        return buffer.getvalue()


def _install_offline_render(monkeypatch):
    """Swap in the real render stack and serve it synthetic offline tiles.

    tests.mocks replaces ``staticmaps``, ``s2sphere``, and ``PIL`` in
    sys.modules for the whole suite, and mmrelay binds those mocks at import
    time. These tests need the real renderer and real Pillow pixels, so the
    module entries and the plugin's bindings are pointed at the real packages
    for the test's duration; tile fetches go through a synthetic downloader,
    so the render never touches the network.

    Returns the real ``PIL.Image`` module for tile generation.
    """
    global _real_render_stack

    if _real_render_stack is None:
        mocked_names = (
            "PIL",
            "PIL.Image",
            "PIL.ImageDraw",
            "PIL.ImageFont",
            "s2sphere",
            "staticmaps",
        )
        for name in mocked_names:
            # delitem (unlike pop) records the suite mock so monkeypatch's
            # teardown puts it back in sys.modules after the real modules.
            monkeypatch.delitem(sys.modules, name, raising=False)
        _real_render_stack = {
            name: importlib.import_module(name) for name in mocked_names
        }

    # Point the mocked sys.modules entries at the real modules for this test;
    # monkeypatch restores the suite mocks afterwards.
    for name, module in _real_render_stack.items():
        monkeypatch.setitem(sys.modules, name, module)

    real_image = _real_render_stack["PIL.Image"]
    real_staticmaps = _real_render_stack["staticmaps"]

    plugin_module = mmrelay.plugins.map_plugin
    monkeypatch.setattr(plugin_module, "staticmaps", real_staticmaps)
    monkeypatch.setattr(plugin_module, "PILImage", real_image)
    monkeypatch.setattr(plugin_module, "ImageFont", _real_render_stack["PIL.ImageFont"])

    original_init = real_staticmaps.Context.__init__

    def offline_init(self):
        original_init(self)
        self.set_tile_downloader(_OfflineTileDownloader(real_image))

    monkeypatch.setattr(real_staticmaps.Context, "__init__", offline_init)
    return real_image


def _render_map_command(monkeypatch, nodes, zoom=12):
    """Drive a !map command through the production caller; capture the sent image."""
    plugin = Plugin()
    plugin.config = {"zoom": zoom, "active": True, "require_bot_mention": False}
    event = MagicMock()
    event.body = "!map"
    event.event_id = "$render-e2e"
    room = MagicMock()
    room.room_id = "!render:lab.test"
    captured = {}
    matrix_client = MagicMock()
    matrix_client.room_send = AsyncMock(return_value=MagicMock())

    async def fake_connect_matrix():
        return matrix_client

    async def fake_send_image(client, room_id, image, filename):
        captured["filename"] = filename
        captured["image"] = image
        return MagicMock()

    async def fake_meshtastic_async():
        return SimpleNamespace(nodes=nodes)

    monkeypatch.setattr(mmrelay.matrix_utils, "connect_matrix", fake_connect_matrix)
    monkeypatch.setattr(mmrelay.matrix_utils, "send_image", fake_send_image)
    monkeypatch.setattr(
        mmrelay.plugins.map_plugin, "_connect_meshtastic_async", fake_meshtastic_async
    )
    result = asyncio.run(plugin.handle_room_message(room, event, "!map"))
    return result, captured


def _count_colors(image, box, colors):
    """Count pixels of the given exact colors inside the crop box."""
    region = image.convert("RGB").crop(box)
    counts = {color: n for n, color in region.getcolors(maxcolors=1 << 20) or []}
    return sum(counts.get(color, 0) for color in colors)


class TestMapPluginRenderedOutput:
    """End-to-end render guards: production caller through the real get_map.

    Existing handle_room_message tests patch get_map, so renderer-visible
    regressions pass CI; these tests control only external seams (offline
    tiles, participants, PNG capture) and assert on the rendered pixels the
    user actually receives.
    """

    def test_handle_room_message_renders_markers_for_antimeridian_nodes(
        self, monkeypatch
    ):
        """!map across the date line sends a map with both markers visible.

        Nodes at 179.8E and 179.9W must land in opposite halves of the image.
        The shipped plain-mean center pushed both anchors off-canvas, so the
        shipped code renders zero marker pixels and this assertion fails.
        """
        _install_offline_render(monkeypatch)
        nodes = {
            "west": {
                "position": {"latitude": 10.0, "longitude": 179.8},
                "user": {"shortName": "W1"},
            },
            "east": {
                "position": {"latitude": 10.0, "longitude": -179.9},
                "user": {"shortName": "E2"},
            },
        }

        result, captured = _render_map_command(monkeypatch, nodes)

        assert result is True
        assert captured["filename"] == "location.png"
        image = captured["image"]
        assert image.size == (1000, 1000)
        width, height = image.size
        # Excluding the bottom rows removes the attribution strip, the only
        # non-marker source of white/black pixels.
        visible_box = (0, 0, width, height - 80)
        assert _count_colors(image, visible_box, (_BALLOON_WHITE,)) >= 100
        assert _count_colors(image, visible_box, (_BALLOON_TEXT,)) >= 20
        left_box = (0, 0, width // 2, height - 80)
        right_box = (width // 2, 0, width, height - 80)
        assert _count_colors(image, left_box, (_BALLOON_WHITE,)) >= 100
        assert _count_colors(image, right_box, (_BALLOON_WHITE,)) >= 100
        assert _count_colors(image, left_box, (_BALLOON_TEXT,)) >= 8
        assert _count_colors(image, right_box, (_BALLOON_TEXT,)) >= 8


if __name__ == "__main__":
    unittest.main()
