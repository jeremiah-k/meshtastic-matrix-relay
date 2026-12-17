#!/usr/bin/env python3
"""
Rendered-output regression guard for precision-circle scale and label order.

Pins the #918 fixes through the production caller and the real renderer:
staticmaps.Circle receives kilometers (not meters), and all circles are drawn
beneath every label. Complements tests/test_map_plugin.py, whose dateline
guard covers antimeridian centering; both share the same offline render seam
(synthetic tiles, no network, PNG captured at the send_image boundary).
"""

import math

import pytest

from mmrelay.plugins.map_plugin import precision_bits_to_meters
from tests.constants import TEST_LAT_SF, TEST_LON_SF
from tests.test_map_plugin import (
    _BALLOON_TEXT,
    _BALLOON_WHITE,
    _count_colors,
    _install_offline_render,
    _render_map_command,
)

pytestmark = pytest.mark.usefixtures("reset_matrix_utils_globals")

# Opaque white balloon interior blended by a later black 48-alpha circle.
_GRAYED_BALLOON = ((206, 206, 206), (207, 207, 207), (208, 208, 208))
# Synthetic tile colors under the same translucent circle fill.
_TILE_DARKENED = ((188, 180, 172), (175, 185, 174))


def _tolerant(colors, tol=1):
    """Expand exact colors with a small per-channel tolerance for AA rounding."""
    expanded = []
    for red, green, blue in colors:
        for d_red in (-tol, 0, tol):
            for d_green in (-tol, 0, tol):
                for d_blue in (-tol, 0, tol):
                    expanded.append((red + d_red, green + d_green, blue + d_blue))
    return tuple(expanded)


class TestPrecisionCircleRenderedOutput:
    """Rendered guard for #918: circle kilometers and circles-beneath-labels."""

    def test_circle_scale_and_label_order_rendered(self, monkeypatch):
        """A precisionBits circle renders at true scale without hiding labels.

        Nodes A1 (no precision) and B2 (precisionBits=14, ~900 m east) sit close
        enough that B2's circle overlaps A1's balloon. Shipped 1.5.1 passed
        meters as kilometers (circle ~1000x oversized, darkening the whole
        frame) and drew that circle after A1's label (graying its interior);
        both regressions fail these pixel assertions.
        """
        _install_offline_render(monkeypatch)
        nodes = {
            "alpha": {
                "position": {"latitude": TEST_LAT_SF, "longitude": TEST_LON_SF},
                "user": {"shortName": "A1"},
            },
            "bravo": {
                "position": {
                    "latitude": TEST_LAT_SF,
                    "longitude": -122.4091,
                    "precisionBits": 14,
                },
                "user": {"shortName": "B2"},
            },
        }

        result, captured = _render_map_command(monkeypatch, nodes, zoom=13)

        assert result is True
        assert captured["filename"] == "location.png"
        image = captured["image"]
        width, height = image.size
        visible_box = (0, 0, width, height - 80)

        radius_m = precision_bits_to_meters(14)
        meters_per_pixel = 156543.03392 * math.cos(math.radians(TEST_LAT_SF)) / (2**13)
        expected_area = math.pi * (radius_m / meters_per_pixel) ** 2

        darkened = _count_colors(image, visible_box, _tolerant(_TILE_DARKENED))
        assert darkened >= 0.35 * expected_area, "precision circle not drawn"
        assert darkened <= 1.5 * expected_area, "circle radius not in kilometers"

        # A handful of gray pixels near 207 also arise from text anti-aliasing
        # (black text on the white fill), but a circle painted OVER the opaque
        # balloon interior grays out hundreds of fill pixels at once.
        grayed = _count_colors(image, visible_box, _GRAYED_BALLOON)
        assert grayed <= 20, (
            f"a circle darkened an earlier label ({grayed} grayed pixels); "
            "circles must render beneath labels"
        )

        # Guard against passing because markers vanished: A1's balloon must be
        # present and opaque where B2's circle covers it.
        alpha_box = (430, 430, 510, 530)
        assert _count_colors(image, alpha_box, (_BALLOON_WHITE,)) >= 100
        assert _count_colors(image, alpha_box, (_BALLOON_TEXT,)) >= 8


if __name__ == "__main__":
    pytest.main([__file__])
