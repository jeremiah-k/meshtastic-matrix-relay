import asyncio
import importlib
import math
import re
import sys
from typing import TYPE_CHECKING, Any, cast

import s2sphere
import staticmaps

# matrix-nio is not marked py.typed; keep import-untyped for strict mypy.
from nio import (
    MatrixRoom,
    ReactionEvent,
    RoomMessageEmote,
    RoomMessageNotice,
    RoomMessageText,
)
from PIL import Image as PILImage
from PIL import ImageFont

from mmrelay.constants.formats import (
    DEFAULT_LABEL_FONT_SIZE,
    DEFAULT_MAP_ZOOM,
    LABEL_ARROW_SIZE_PX,
    LABEL_MARGIN_PX,
    MAP_IMAGE_FILENAME,
    MAP_LABEL_FILL_COLOR,
    MAP_LABEL_FONT_FAMILY,
    MAP_LABEL_FONT_FILE,
    MAP_LABEL_FONT_SIZE,
    MAP_LABEL_OUTLINE_COLOR,
    MAP_LABEL_OUTLINE_WIDTH,
    MAP_LABEL_TEXT_COLOR,
    MAP_ZOOM_MAX,
    MAP_ZOOM_MIN,
    RGBA_CHANNEL_MAX,
)
from mmrelay.constants.domain import MATRIX_EVENT_TYPE_ROOM_MESSAGE
from mmrelay.constants.plugins import (
    MAX_MAP_IMAGE_SIZE,
    S2_PRECISION_BITS_TO_METERS_CONSTANT,
)
from mmrelay.log_utils import get_logger
from mmrelay.plugins.base_plugin import BasePlugin


def _normalize_rgba(
    color: tuple[int, int, int, int],
) -> tuple[float, float, float, float]:
    red, green, blue, alpha = color
    return (
        red / RGBA_CHANNEL_MAX,
        green / RGBA_CHANNEL_MAX,
        blue / RGBA_CHANNEL_MAX,
        alpha / RGBA_CHANNEL_MAX,
    )


# Cairo colors (normalized RGBA 0-1) derived from RGBA constants
CAIRO_LABEL_FILL_COLOR = _normalize_rgba(MAP_LABEL_FILL_COLOR)
CAIRO_LABEL_OUTLINE_COLOR = _normalize_rgba(MAP_LABEL_OUTLINE_COLOR)
CAIRO_LABEL_TEXT_COLOR = _normalize_rgba(MAP_LABEL_TEXT_COLOR)

# SVG colors (hex) and opacities derived from RGBA constants
SVG_LABEL_FILL_COLOR = f"#{MAP_LABEL_FILL_COLOR[0]:02x}{MAP_LABEL_FILL_COLOR[1]:02x}{MAP_LABEL_FILL_COLOR[2]:02x}"
SVG_LABEL_OUTLINE_COLOR = f"#{MAP_LABEL_OUTLINE_COLOR[0]:02x}{MAP_LABEL_OUTLINE_COLOR[1]:02x}{MAP_LABEL_OUTLINE_COLOR[2]:02x}"
SVG_LABEL_TEXT_COLOR = f"#{MAP_LABEL_TEXT_COLOR[0]:02x}{MAP_LABEL_TEXT_COLOR[1]:02x}{MAP_LABEL_TEXT_COLOR[2]:02x}"
SVG_LABEL_FILL_OPACITY = MAP_LABEL_FILL_COLOR[3] / float(RGBA_CHANNEL_MAX)
SVG_LABEL_OUTLINE_OPACITY = MAP_LABEL_OUTLINE_COLOR[3] / float(RGBA_CHANNEL_MAX)
SVG_LABEL_TEXT_OPACITY = MAP_LABEL_TEXT_COLOR[3] / float(RGBA_CHANNEL_MAX)


def _mean_longitude(longitudes: list[float]) -> float:
    """
    Compute a mean longitude that stays meaningful across the antimeridian.

    A plain arithmetic mean places the center of a node set spanning the date
    line (e.g. 179.8 and -179.9) near longitude 0, pushing every node off the
    rendered map. Locations whose spread does not cross the antimeridian keep
    the plain mean; spanning sets use the circular mean, wrapped to [-180, 180).

    Parameters:
        longitudes (list[float]): Longitudes in degrees to average.

    Returns:
        float: Wrap-aware mean longitude in degrees in [-180, 180).
    """
    if not longitudes:
        return 0.0
    if max(longitudes) - min(longitudes) <= 180.0:
        return sum(longitudes) / len(longitudes)
    x = sum(math.cos(math.radians(lon)) for lon in longitudes)
    y = sum(math.sin(math.radians(lon)) for lon in longitudes)
    mean = math.degrees(math.atan2(y, x))
    if mean >= 180.0:
        mean -= 360.0
    return mean


def precision_bits_to_meters(bits: int) -> float | None:
    """
    Convert S2 precision bits to an approximate radius in meters.

    Parameters:
        bits (int): S2 precision bits; larger values represent finer precision.

    Returns:
        The approximate radius in meters corresponding to `bits`, or `None` if `bits` is less than or equal to 0.
    """
    if bits <= 0:
        return None
    return S2_PRECISION_BITS_TO_METERS_CONSTANT * 0.5**bits


if TYPE_CHECKING:
    import cairo as cairo  # type: ignore[import-not-found]

_cairo: Any | None
try:
    _cairo = importlib.import_module("cairo")
except ImportError:  # pragma: no cover - optional dependency
    _cairo = None

cairo: Any | None = _cairo  # type: ignore[no-redef]


logger = get_logger(__name__)


async def _connect_meshtastic_async() -> object | None:
    """
    Obtain a Meshtastic client connection without blocking the event loop.

    Returns:
        The Meshtastic client instance, or `None` if a connection could not be established.
    """
    from mmrelay.meshtastic_utils import connect_meshtastic

    return await asyncio.to_thread(connect_meshtastic)


class TextLabel(staticmaps.Object):  # type: ignore[misc]
    def __init__(
        self,
        latlng: s2sphere.LatLng,
        text: str,
        font_size: int = DEFAULT_LABEL_FONT_SIZE,
    ) -> None:
        """
        Initialize a TextLabel anchored at a geographic LatLng with the provided text and font size.

        Parameters:
            latlng (s2sphere.LatLng): Geographic anchor point for the label.
            text (str): Label text to render.
            font_size (int): Font size in pixels used for rendering (default DEFAULT_LABEL_FONT_SIZE).
        """
        staticmaps.Object.__init__(self)
        self._latlng = latlng
        self._text = text
        self._margin = LABEL_MARGIN_PX
        self._arrow = LABEL_ARROW_SIZE_PX
        self._font_size = font_size

    def latlng(self) -> s2sphere.LatLng:
        return self._latlng

    def bounds(self) -> s2sphere.LatLngRect:
        return s2sphere.LatLngRect.from_point(self._latlng)

    def extra_pixel_bounds(self) -> staticmaps.PixelBoundsT:
        # Guess text extents.
        """
        Estimate the pixel bounds occupied by the label (half-width and vertical extents) relative to its anchor.

        Returns:
                A 4-tuple of ints (left_px, top_px, right_px, bottom_px) representing pixel extents from the label anchor:
                - left_px: half the label width to the left,
                - top_px: total height above the anchor including margins and arrow,
                - right_px: half the label width to the right,
                - bottom_px: total extent below the anchor (always 0 for this label).
        """
        tw = len(self._text) * self._font_size * 0.5
        th = self._font_size * 1.2
        w = max(self._arrow, tw + 2.0 * self._margin)
        return (int(w / 2.0), int(th + 2.0 * self._margin + self._arrow), int(w / 2), 0)

    def render_pillow(self, renderer: staticmaps.PillowRenderer) -> None:
        """
        Render a balloon marker with an arrow and centered text at the object's geographic location using a Pillow renderer.

        Draws a balloon with colors from MAP_LABEL_FILL_COLOR, MAP_LABEL_OUTLINE_COLOR, and MAP_LABEL_TEXT_COLOR constants; the renderer converts the label's latitude/longitude to pixel coordinates and provides the drawing context, offsets used to position and paint the label.

        Parameters:
            renderer (staticmaps.PillowRenderer): Renderer that provides coordinate transformation, drawing surface, and offsets used to position and paint the label.
        """
        x, y = renderer.transformer().ll2pixel(self.latlng())
        x = x + renderer.offset_x()

        try:
            font: ImageFont.FreeTypeFont | ImageFont.ImageFont = ImageFont.truetype(
                MAP_LABEL_FONT_FILE, self._font_size
            )
        except OSError:
            logger.debug("Failed to load font %s, using default", MAP_LABEL_FONT_FILE)
            try:
                font = ImageFont.load_default(size=self._font_size)
            except TypeError:
                logger.warning(
                    "Pillow version does not support sized default font; "
                    "text may appear smaller than expected"
                )
                font = ImageFont.load_default()

        bbox = renderer.draw().textbbox((0, 0), self._text, font=font)
        tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
        w = max(self._arrow, tw + 2 * self._margin)
        h = th + 2 * self._margin

        path = [
            (x, y),
            (x + self._arrow / 2, y - self._arrow),
            (x + w / 2, y - self._arrow),
            (x + w / 2, y - self._arrow - h),
            (x - w / 2, y - self._arrow - h),
            (x - w / 2, y - self._arrow),
            (x - self._arrow / 2, y - self._arrow),
        ]

        closed_path = [*path, path[0]]
        renderer.draw().polygon(path, fill=MAP_LABEL_FILL_COLOR)
        renderer.draw().line(
            closed_path,
            fill=MAP_LABEL_OUTLINE_COLOR,
            width=MAP_LABEL_OUTLINE_WIDTH,
        )
        renderer.draw().text(
            (x - tw / 2, y - self._arrow - h / 2 - th / 2),
            self._text,
            fill=MAP_LABEL_TEXT_COLOR,
            font=font,
        )

    def render_cairo(self, renderer: staticmaps.CairoRenderer) -> None:
        """
        Render the label as a balloon with a tail and centered text using a Cairo renderer.

        Draws a balloon filled and outlined with the MAP_LABEL_* colors and text in MAP_LABEL_TEXT_COLOR, positioned at this object's latitude/longitude (as provided by latlng()) using the supplied Cairo renderer. If the module-level Cairo binding is unavailable, this method performs no drawing.

        Parameters:
            renderer (staticmaps.CairoRenderer): Cairo renderer used to transform geographic coordinates to pixels and to perform all drawing operations.
        """
        if cairo is None:
            logger.debug("Cairo not available; skipping Cairo label render path")
            return
        x, y = renderer.transformer().ll2pixel(self.latlng())

        ctx = renderer.context()
        ctx.select_font_face(
            MAP_LABEL_FONT_FAMILY,
            getattr(cairo, "FONT_SLANT_NORMAL", 0),
            getattr(cairo, "FONT_WEIGHT_NORMAL", 0),
        )

        ctx.set_font_size(self._font_size)
        x_bearing, y_bearing, tw, th, _, _ = ctx.text_extents(self._text)

        w = max(self._arrow, tw + 2 * self._margin)
        h = th + 2 * self._margin

        path = [
            (x, y),
            (x + self._arrow / 2, y - self._arrow),
            (x + w / 2, y - self._arrow),
            (x + w / 2, y - self._arrow - h),
            (x - w / 2, y - self._arrow - h),
            (x - w / 2, y - self._arrow),
            (x - self._arrow / 2, y - self._arrow),
        ]

        ctx.set_source_rgba(*CAIRO_LABEL_FILL_COLOR)
        ctx.new_path()
        for p in path:
            ctx.line_to(*p)
        ctx.close_path()
        ctx.fill()

        ctx.set_source_rgba(*CAIRO_LABEL_OUTLINE_COLOR)
        ctx.set_line_width(MAP_LABEL_OUTLINE_WIDTH)
        ctx.new_path()
        for p in path:
            ctx.line_to(*p)
        ctx.close_path()
        ctx.stroke()

        ctx.set_source_rgba(*CAIRO_LABEL_TEXT_COLOR)
        ctx.move_to(
            x - tw / 2 - x_bearing, y - self._arrow - h / 2 - y_bearing - th / 2
        )
        ctx.show_text(self._text)

    def render_svg(self, renderer: staticmaps.SvgRenderer) -> None:
        """
        Render this label as an SVG balloon with centered text at the object's latitude/longitude pixel position.

        Parameters:
            renderer (staticmaps.SvgRenderer): SVG renderer used to transform geographic coordinates to pixels and to emit SVG elements. The method adds a filled rounded balloon path and a centered text element to the renderer's current group.
        """
        x, y = renderer.transformer().ll2pixel(self.latlng())

        # guess text extents
        tw = len(self._text) * self._font_size * 0.5
        th = self._font_size * 1.2

        w = max(self._arrow, tw + 2 * self._margin)
        h = th + 2 * self._margin

        path = renderer.drawing().path(
            fill=SVG_LABEL_FILL_COLOR,
            fill_opacity=SVG_LABEL_FILL_OPACITY,
            stroke=SVG_LABEL_OUTLINE_COLOR,
            stroke_opacity=SVG_LABEL_OUTLINE_OPACITY,
            stroke_width=MAP_LABEL_OUTLINE_WIDTH,
        )
        path.push(f"M {x} {y}")
        path.push(f" l {self._arrow / 2} {-self._arrow}")
        path.push(f" l {w / 2 - self._arrow / 2} 0")
        path.push(f" l 0 {-h}")
        path.push(f" l {-w} 0")
        path.push(f" l 0 {h}")
        path.push(f" l {w / 2 - self._arrow / 2} 0")
        path.push("Z")
        renderer.group().add(path)

        renderer.group().add(
            renderer.drawing().text(
                self._text,
                text_anchor="middle",
                dominant_baseline="central",
                insert=(x, y - self._arrow - h / 2),
                font_family=MAP_LABEL_FONT_FAMILY,
                font_size=f"{self._font_size}px",
                fill=SVG_LABEL_TEXT_COLOR,
                fill_opacity=SVG_LABEL_TEXT_OPACITY,
            )
        )


def get_map(
    locations: list[dict[str, float | int | str | None]],
    zoom: int | None = None,
    image_size: tuple[int, int] | None = None,
    _anonymize: bool = False,
    _radius: int = 10000,
) -> PILImage.Image:
    """
    Render a static map with labeled markers and optional precision-radius circles.

    Each entry in `locations` must include "lat", "lon", and "label"; if "precisionBits" is present and parseable it will be converted to an approximate radius (meters) and drawn as a lightly shaded circle around the marker. When one or more valid locations are provided, the map is centered on their average coordinates.

    Parameters:
        locations (list[dict[str, float | int | str | None]]): Sequence of location dictionaries. Required keys:
            - "lat": latitude (coercible to float).
            - "lon": longitude (coercible to float).
            - "label": text to render at the location.
            Optional key:
            - "precisionBits": integer (or string) used to compute an approximate precision radius in meters.
        zoom (int | None): Optional map zoom level; if None the context default is used.
        image_size (tuple[int, int] | None): Optional output size as (width, height) in pixels; if None a 1000x1000 image is produced.
        _anonymize (bool): Ignored (kept for compatibility).
        _radius (int): Ignored (kept for compatibility).

    Returns:
        PIL.Image.Image: Pillow Image containing the rendered map with markers and any precision circles.

    The map is rendered with Cairo when the optional pycairo binding is importable, and with Pillow otherwise; Cairo failures fall back to Pillow automatically.
    """
    context = staticmaps.Context()
    context.set_tile_provider(staticmaps.tile_provider_OSM)
    if zoom is not None:
        context.set_zoom(zoom)

    circle_cls = getattr(staticmaps, "Circle", None)
    color_cls = getattr(staticmaps, "Color", None)

    # Center the map on the average location so nodes are not pushed to the edge.
    # Skip entries missing coordinates to avoid centering on 0,0 by default.
    valid_locations: list[tuple[float, float, dict[str, float | int | str | None]]] = []
    for location in locations:
        lat = location.get("lat")
        lon = location.get("lon")
        if lat is None or lon is None:
            continue
        valid_locations.append((float(lat), float(lon), location))

    if valid_locations:
        avg_lat = sum(lat for lat, _, _ in valid_locations) / len(valid_locations)
        avg_lon = _mean_longitude([lon for _, lon, _ in valid_locations])
        context.set_center(staticmaps.create_latlng(avg_lat, avg_lon))

    circles: list[Any] = []
    labels: list[TextLabel] = []
    for lat, lon, location in valid_locations:
        radio = staticmaps.create_latlng(lat, lon)
        precision_bits = location.get("precisionBits")
        precision_radius_m = None
        if precision_bits is not None:
            try:
                precision_radius_m = precision_bits_to_meters(int(precision_bits))
            except (TypeError, ValueError):
                precision_radius_m = None
        if precision_radius_m is not None and circle_cls and color_cls:
            # staticmaps.Circle expects its radius in kilometers.
            circles.append(
                circle_cls(
                    radio,
                    precision_radius_m / 1000.0,
                    fill_color=color_cls(0, 0, 0, 48),
                    color=color_cls(0, 0, 0, 64),
                )
            )
        labels.append(
            TextLabel(radio, str(location["label"]), font_size=MAP_LABEL_FONT_SIZE)
        )

    # Draw precision circles beneath labels so fills cannot obscure node text.
    for circle in circles:
        context.add_object(circle)
    for label in labels:
        context.add_object(label)

    return _render_map_image(
        context,
        image_size[0] if image_size else 1000,
        image_size[1] if image_size else 1000,
    )


def _cairo_surface_to_pillow(surface: Any) -> PILImage.Image:
    """
    Convert a rendered cairo ARGB32 image surface to a PIL RGBA image in memory.

    Parameters:
        surface (Any): cairo.ImageSurface produced by the staticmaps Cairo renderer.

    Returns:
        PIL.Image.Image: RGBA copy of the surface contents; the surface is released after conversion.
    """
    try:
        width, height = int(surface.get_width()), int(surface.get_height())
        surface.flush()
        # ARGB32 uses premultiplied alpha in native byte order. Decode into
        # Pillow's premultiplied RGBa mode, then recover straight RGBA. The
        # explicit copy keeps the image independent of the Cairo surface.
        raw_mode = "BGRa" if sys.byteorder == "little" else "aRGB"
        return PILImage.frombytes(
            "RGBa",
            (width, height),
            bytes(surface.get_data()),
            "raw",
            raw_mode,
            int(surface.get_stride()),
            1,
        ).convert("RGBA")
    finally:
        surface.finish()


def _render_map_image(
    context: staticmaps.Context, width: int, height: int
) -> PILImage.Image:
    """
    Render a prepared staticmaps context, preferring Cairo and falling back to Pillow.

    Cairo rendering requires the optional pycairo binding; when it is missing, or
    when Cairo rendering or the surface conversion fails, the Pillow renderer
    produces the image instead.

    Parameters:
        context (staticmaps.Context): Context with tile provider, center/zoom, and objects already set.
        width (int): Output image width in pixels.
        height (int): Output image height in pixels.

    Returns:
        PIL.Image.Image: The rendered map.
    """
    if cairo is not None:
        try:
            surface = context.render_cairo(width, height)
            return _cairo_surface_to_pillow(surface)
        except Exception as exc:
            logger.warning(
                "Cairo map rendering failed (%s); falling back to Pillow",
                exc,
            )
    else:
        logger.debug("Cairo module not available; rendering map with Pillow")
    # render non-anti-aliased png
    # staticmaps is untyped but returns PIL images in practice; cast for type checker.
    return cast(PILImage.Image, context.render_pillow(width, height))


class Plugin(BasePlugin):
    """Static map generation plugin for mesh node locations.

    Generates static maps showing positions of mesh nodes with labeled markers.
    Supports customizable zoom levels, image sizes, and renders firmware-provided precision as shaded circles.

    Commands:
        !map: Generate map with default settings
        !map zoom=N: Set zoom level
        !map size=W,H: Set image dimensions (max 1000x1000)

    Configuration:
        zoom (int): Default zoom level (default: 12)
        image_width/image_height (int): Default image size (default: 1000x1000)
        anonymize (bool): Deprecated; coordinates are not altered by this plugin.
        radius (int): Deprecated; retained for backward compatibility.

    Uploads generated maps as images to Matrix rooms.
    """

    is_core_plugin = True
    plugin_name = "map"

    def __init__(self) -> None:
        """
        Create a Plugin instance and perform BasePlugin initialization.
        """
        super().__init__()

    @property
    def description(self) -> str:
        """
        Provide a brief human-readable description of the plugin for listings and help.

        Returns:
            str: One-line description mentioning map generation and supported `zoom` and `size` options.
        """
        return (
            "Map of mesh radio nodes. Supports `zoom` and `size` options to customize"
        )

    async def handle_meshtastic_message(
        self,
        packet: dict[str, Any],
        formatted_message: str,
        longname: str,
        meshnet_name: str,
    ) -> bool:
        """
        Decide whether this plugin consumes an incoming Meshtastic packet.

        Parameters:
            packet (dict[str, Any]): Raw Meshtastic packet received from the mesh network.
            formatted_message (str): Human-readable, pre-formatted message derived from the packet.
            longname (str): Sender's long name or identifier.
            meshnet_name (str): Name of the mesh network the packet originated from.

        Returns:
            True if the plugin handled the message and further processing should stop, False otherwise.
        """
        # Keep parameter names for compatibility with keyword calls in tests.
        _ = packet, formatted_message, longname, meshnet_name
        return False

    def get_matrix_commands(self) -> list[str]:
        """
        List the Matrix command names registered by this plugin.

        Returns:
            list[str]: Command names the plugin handles; empty list if the plugin has no configured name.
        """
        if self.plugin_name is None:
            return []
        return [self.plugin_name]

    def get_mesh_commands(self) -> list[str]:
        """
        List mesh-specific command names handled by this plugin.

        Returns:
            list[str]: Command name strings handled by the plugin; empty list if the plugin does not handle any mesh commands.
        """
        return []

    async def handle_room_message(
        self,
        room: MatrixRoom,
        event: RoomMessageText | RoomMessageNotice | ReactionEvent | RoomMessageEmote,
        full_message: str,
    ) -> bool:
        # Pass the whole event to matches() for compatibility w/ updated base_plugin.py
        """
        Generate a static map of known mesh node locations for a received "!map" command and send it to the Matrix room.

        Parses optional `zoom=N` and `size=W,H` tokens from the message, collects node positions (including `precisionBits` when available), renders a map image, and uploads it to the room as "location.png".

        Parameters:
            room: The Matrix room where the message was received; used to send responses and the resulting image.
            event: The full Matrix event object; passed to plugin matching logic.
            full_message: The raw message text retained for API compatibility.

        Returns:
            `True` if the command was handled and the map image was generated and sent; `False` otherwise.
        """
        if not self.matches(event):
            return False

        parsed = self.get_matching_matrix_command_with_args(event)
        if not parsed:
            return False
        _command, args = parsed

        token_pattern = r"(?:\s*(?:zoom=\d+|size=\d+,\s*\d+))*\s*$"
        if args and not re.fullmatch(token_pattern, args, flags=re.IGNORECASE):
            return False

        zoom_match = re.search(r"zoom=(\d+)", args, flags=re.IGNORECASE)
        size_match = re.search(r"size=(\d+),\s*(\d+)", args, flags=re.IGNORECASE)

        zoom = zoom_match.group(1) if zoom_match else None
        image_size = size_match.groups() if size_match else (None, None)

        try:
            configured_zoom = int(self.config.get("zoom", DEFAULT_MAP_ZOOM))
        except (TypeError, ValueError):
            configured_zoom = DEFAULT_MAP_ZOOM
        if not MAP_ZOOM_MIN <= configured_zoom <= MAP_ZOOM_MAX:
            configured_zoom = DEFAULT_MAP_ZOOM

        try:
            zoom = int(zoom)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            zoom = configured_zoom

        if not MAP_ZOOM_MIN <= zoom <= MAP_ZOOM_MAX:
            zoom = configured_zoom

        try:
            image_size = (int(image_size[0]), int(image_size[1]))  # type: ignore[arg-type]
        except (TypeError, ValueError):
            width, height = 1000, 1000
            try:
                width = int(self.config.get("image_width", 1000))
            except (TypeError, ValueError):
                pass
            try:
                height = int(self.config.get("image_height", 1000))
            except (TypeError, ValueError):
                pass
            image_size = (width, height)

        width = max(1, min(image_size[0], MAX_MAP_IMAGE_SIZE))
        height = max(1, min(image_size[1], MAX_MAP_IMAGE_SIZE))
        image_size = (width, height)

        from mmrelay.matrix_utils import (
            ImageUploadError,
            connect_matrix,
            send_image,
        )

        try:
            matrix_client = await connect_matrix()
            if matrix_client is None:
                logger.error("Failed to connect to Matrix client; cannot generate map")
                return True
            meshtastic_client = await _connect_meshtastic_async()

            has_nodes = getattr(meshtastic_client, "nodes", None) is not None

            if not meshtastic_client or not has_nodes:
                self.logger.error("Meshtastic client unavailable; cannot generate map")
                await self.send_matrix_message(
                    room.room_id,
                    "Cannot generate map: Meshtastic client unavailable.",
                    formatted=False,
                )
                await self.send_matrix_reaction(room.room_id, event.event_id, "❌")
                return True

            locations = []
            for _node, info in meshtastic_client.nodes.items():  # type: ignore[attr-defined]
                pos = info.get("position") if isinstance(info, dict) else None
                user = info.get("user") if isinstance(info, dict) else None
                if (
                    isinstance(pos, dict)
                    and "latitude" in pos
                    and "longitude" in pos
                    and isinstance(user, dict)
                    and "shortName" in user
                ):
                    locations.append(
                        {
                            "lat": pos["latitude"],
                            "lon": pos["longitude"],
                            "precisionBits": pos.get("precisionBits"),
                            "label": user["shortName"],
                        }
                    )

            if not locations:
                from mmrelay.matrix.outbound import accepted_event_id

                notice_response = await self.send_matrix_message(
                    room.room_id,
                    "Cannot generate map: No nodes with location data found.",
                    formatted=False,
                )
                if notice_response is not None and not accepted_event_id(
                    notice_response, room.room_id
                ):
                    # Best effort exactly once: report the unconfirmed notice
                    # and never retry or claim delivery.
                    self.logger.warning(
                        "Map fallback notice for room %s was not confirmed "
                        "by the response; not retrying",
                        room.room_id,
                    )
                await self.send_matrix_reaction(room.room_id, event.event_id, "❌")
                return True

            pillow_image = await asyncio.to_thread(
                get_map,
                locations=locations,
                zoom=zoom,
                image_size=image_size,
                _anonymize=False,
                _radius=0,
            )

            try:
                await send_image(
                    matrix_client, room.room_id, pillow_image, MAP_IMAGE_FILENAME
                )
            except ImageUploadError:
                self.logger.exception("Failed to send map image")
                from mmrelay.matrix.outbound import (
                    OutboundPolicyError,
                    accepted_event_id,
                    confirmed_room_encryption,
                )

                try:
                    await confirmed_room_encryption(matrix_client, room.room_id)
                except OutboundPolicyError as exc:
                    self.logger.error(
                        "Suppressing map failure notice for room %s: %s",
                        room.room_id,
                        exc.reason,
                    )
                    return True
                notice_response = await matrix_client.room_send(
                    room_id=room.room_id,
                    message_type=MATRIX_EVENT_TYPE_ROOM_MESSAGE,
                    content={
                        "msgtype": "m.notice",
                        "body": "Failed to generate map: Image upload failed.",
                    },
                    ignore_unverified_devices=True,
                )
                if not accepted_event_id(notice_response, room.room_id):
                    self.logger.warning(
                        "Map failure notice for room %s was not confirmed "
                        "by the response; not retrying",
                        room.room_id,
                    )
                await self.send_matrix_reaction(room.room_id, event.event_id, "❌")
                return True
            await self.send_matrix_reaction(room.room_id, event.event_id, "✅")
            return True
        except Exception:
            self.logger.exception("Error handling map command")
            await self.send_matrix_reaction(room.room_id, event.event_id, "❌")
            return True
