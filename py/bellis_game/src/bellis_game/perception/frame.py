"""Pixel transforms and deterministic Pillow operators for BGRA8 ring frames."""

import base64
import math
from collections.abc import Sequence
from dataclasses import dataclass
from io import BytesIO
from typing import Literal

from PIL import Image, ImageChops, ImageDraw, ImageStat

from bellis_game.io.frame_ring import RingFrame
from bellis_game.io.protocol import NormRect


@dataclass(frozen=True, slots=True)
class PixelRect:
    left: int
    top: int
    right: int
    bottom: int

    def __post_init__(self) -> None:
        if not all(type(v) is int for v in (self.left, self.top, self.right, self.bottom)):
            raise ValueError("pixel bounds must be integers")
        if not (0 <= self.left < self.right and 0 <= self.top < self.bottom):
            raise ValueError("invalid pixel bounds")


def _unit(v: float) -> bool:
    return type(v) in (int, float) and 0 <= v <= 1


def valid_norm_rect(rect: NormRect) -> bool:
    bounds = (rect.left, rect.top, rect.right, rect.bottom)
    return all(map(_unit, bounds)) and rect.left < rect.right and rect.top < rect.bottom


def _positive(v: int) -> bool:
    return type(v) is int and v >= 1


def norm_rect_to_pixels(rect: NormRect, width: int, height: int) -> PixelRect:
    """Round outward to cover every pixel touched by the normalized rectangle."""
    if not (_positive(width) and _positive(height) and valid_norm_rect(rect)):
        raise ValueError("invalid rectangle or source dimensions")
    left, top = math.floor(rect.left * width), math.floor(rect.top * height)
    return PixelRect(left, top, math.ceil(rect.right * width), math.ceil(rect.bottom * height))


@dataclass(frozen=True, slots=True)
class FrameTransform:
    frame_number: int
    capture_ns: int
    transform_version: int
    source_width: int
    source_height: int
    crop: PixelRect
    encoded_width: int
    encoded_height: int

    def __post_init__(self) -> None:
        dims = (self.source_width, self.source_height, self.encoded_width, self.encoded_height)
        if not all(map(_positive, dims)):
            raise ValueError("invalid transform dimensions")
        if self.crop.right > self.source_width or self.crop.bottom > self.source_height:
            raise ValueError("crop exceeds source dimensions")

    def norm_to_client(self, nx: float, ny: float) -> tuple[int, int]:
        if not (_unit(nx) and _unit(ny)):
            raise ValueError("expected normalized coordinates in [0, 1]")
        c = self.crop
        return (
            min(c.right - 1, c.left + int(nx * (c.right - c.left))),
            min(c.bottom - 1, c.top + int(ny * (c.bottom - c.top))),
        )

    def crop_norm_to_frame_norm(self, nx: float, ny: float) -> tuple[float, float]:
        if not (_unit(nx) and _unit(ny)):
            raise ValueError("expected normalized coordinates in [0, 1]")
        c = self.crop
        fx = (c.left + nx * (c.right - c.left)) / self.source_width
        fy = (c.top + ny * (c.bottom - c.top)) / self.source_height
        return round(min(1.0, max(0.0, fx)), 4), round(min(1.0, max(0.0, fy)), 4)

    @classmethod
    def full_frame(cls, frame: RingFrame) -> "FrameTransform":
        crop = PixelRect(0, 0, frame.width, frame.height)
        return cls(
            frame.frame_number,
            frame.capture_ns,
            frame.transform_version,
            frame.width,
            frame.height,
            crop,
            frame.width,
            frame.height,
        )


@dataclass(frozen=True, slots=True)
class EncodedFrame:
    transform: FrameTransform
    media_type: str
    data: bytes
    base64_data: str

    @property
    def data_url(self) -> str:
        return f"data:{self.media_type};base64,{self.base64_data}"


def ring_frame_to_rgb(frame: RingFrame) -> Image.Image:
    w, h, stride = frame.width, frame.height, frame.row_stride
    if not (_positive(w) and _positive(h) and type(stride) is int and stride >= w * 4):
        raise ValueError("invalid BGRA8 dimensions or row stride")
    if len(frame.pixels) != stride * h:
        raise ValueError("BGRA8 buffer length does not match row stride and height")
    return Image.frombytes("RGB", (w, h), frame.pixels, "raw", "BGRX", stride, 1)


def frame_signature(frame: RingFrame, *, grid: int = 16) -> bytes:
    if not _positive(grid):
        raise ValueError("signature grid must be a positive integer")
    gray = ring_frame_to_rgb(frame).convert("L")
    return gray.resize((grid, grid), Image.Resampling.BOX).tobytes()


def roi_signature(frame: RingFrame, roi: NormRect, *, grid: int = 16) -> bytes:
    if not _positive(grid):
        raise ValueError("signature grid must be a positive integer")
    patch, _ = _region(frame, roi)
    return patch.convert("L").resize((grid, grid), Image.Resampling.BOX).tobytes()


def signature_distance(first: bytes, second: bytes) -> float:
    if not first or len(first) != len(second):
        raise ValueError("signatures must have equal, nonzero length")
    return sum(abs(a - b) for a, b in zip(first, second, strict=True)) / (255.0 * len(first))


@dataclass(frozen=True, slots=True)
class FrameMarker:
    nx: float
    ny: float
    kind: Literal["last_click", "dead_point", "last_drag", "dead_drag"]
    label: str = ""
    to_nx: float | None = None
    to_ny: float | None = None

    def __post_init__(self) -> None:
        valid_kinds = ("last_click", "dead_point", "last_drag", "dead_drag")
        if not (_unit(self.nx) and _unit(self.ny) and self.kind in valid_kinds):
            raise ValueError("invalid frame marker")
        is_drag = self.kind in ("last_drag", "dead_drag")
        has_to = self.to_nx is not None or self.to_ny is not None
        if is_drag:
            if not (
                self.to_nx is not None
                and self.to_ny is not None
                and _unit(self.to_nx)
                and _unit(self.to_ny)
            ):
                raise ValueError("drag marker requires valid to_nx and to_ny in [0, 1]")
        elif has_to:
            raise ValueError("point marker must not specify to_nx or to_ny")


def _draw_arrow_head(
    draw: ImageDraw.ImageDraw, x1: int, y1: int, x2: int, y2: int, *, fill: str, size: int
) -> None:
    ang = math.atan2(y2 - y1, x2 - x1)
    a1 = (x2 - size * math.cos(ang - 0.5), y2 - size * math.sin(ang - 0.5))
    a2 = (x2 - size * math.cos(ang + 0.5), y2 - size * math.sin(ang + 0.5))
    draw.polygon([(x2, y2), a1, a2], fill=fill)


def _draw_markers(image: Image.Image, markers: Sequence[FrameMarker]) -> None:
    draw = ImageDraw.Draw(image)
    w, h = image.size
    dead_radius = max(7, min(w, h) // 55)
    for marker in markers:
        x, y = min(w - 1, int(marker.nx * w)), min(h - 1, int(marker.ny * h))
        radius = dead_radius + 4 if marker.kind == "last_click" else dead_radius
        bounds = (x - radius, y - radius, x + radius, y + radius)
        if marker.kind == "last_click":
            draw.ellipse(bounds, outline="white", width=4)
            draw.ellipse(bounds, outline="red", width=2)
            draw.line((x - radius, y, x + radius, y), fill="red", width=2)
            draw.line((x, y - radius, x, y + radius), fill="red", width=2)
        elif marker.kind == "dead_point":
            draw.ellipse(bounds, fill="orangered", outline="black", width=2)
            arm = radius // 2
            draw.line((x - arm, y - arm, x + arm, y + arm), fill="white", width=2)
            draw.line((x - arm, y + arm, x + arm, y - arm), fill="white", width=2)
        else:
            assert marker.to_nx is not None and marker.to_ny is not None
            tx, ty = min(w - 1, int(marker.to_nx * w)), min(h - 1, int(marker.to_ny * h))
            color = "red" if marker.kind == "last_drag" else "orangered"
            draw.line((x, y, tx, ty), fill="white", width=5)
            draw.line((x, y, tx, ty), fill=color, width=3)
            r0 = max(5, dead_radius - 2)
            draw.ellipse((x - r0, y - r0, x + r0, y + r0), fill=color, outline="white", width=2)
            _draw_arrow_head(draw, x, y, tx, ty, fill=color, size=max(10, dead_radius + 3))
            if marker.kind == "dead_drag":
                arm = max(4, r0 // 2)
                for cx, cy in ((x, y), (tx, ty)):
                    draw.line((cx - arm, cy - arm, cx + arm, cy + arm), fill="white", width=2)
                    draw.line((cx - arm, cy + arm, cx + arm, cy - arm), fill="white", width=2)


def _region(
    frame: RingFrame, roi: NormRect | None, edge: int | None = None
) -> tuple[Image.Image, PixelRect]:
    image = ring_frame_to_rgb(frame)
    c = PixelRect(0, 0, *image.size) if roi is None else norm_rect_to_pixels(roi, *image.size)
    if roi is not None:
        image = image.crop((c.left, c.top, c.right, c.bottom))
    if edge is not None:
        if not _positive(edge):
            raise ValueError("long edge must be a positive integer")
        image.thumbnail((edge, edge), Image.Resampling.BOX)
    return image, c


def encode_frame(
    frame: RingFrame,
    *,
    max_long_edge: int = 1024,
    crop: NormRect | None = None,
    image_format: Literal["jpeg", "png"] = "jpeg",
    jpeg_quality: int = 85,
    markers: Sequence[FrameMarker] = (),
) -> EncodedFrame:
    valid_quality = type(jpeg_quality) is int and 1 <= jpeg_quality <= 100
    if image_format not in ("jpeg", "png") or not valid_quality:
        raise ValueError("invalid image format or JPEG quality")
    image, pixels = _region(frame, crop, max_long_edge)
    if markers and min(image.size) >= 64:
        _draw_markers(image, markers)
    buf = BytesIO()
    options = {"quality": jpeg_quality} if image_format == "jpeg" else {}
    image.save(buf, format=image_format, **options)
    data = buf.getvalue()
    transform = FrameTransform(
        frame.frame_number,
        frame.capture_ns,
        frame.transform_version,
        frame.width,
        frame.height,
        pixels,
        *image.size,
    )
    encoded = base64.b64encode(data).decode("ascii")
    return EncodedFrame(transform, f"image/{image_format}", data, encoded)


@dataclass(frozen=True, slots=True)
class FrameDiff:
    changed_ratio: float
    mean_abs_diff: float
    sample_width: int
    sample_height: int


def frame_diff(
    before: RingFrame,
    after: RingFrame,
    *,
    roi: NormRect | None = None,
    sample_long_edge: int = 160,
    channel_threshold: int = 12,
) -> FrameDiff:
    """Count pixels whose largest absolute channel difference exceeds the threshold."""
    if type(channel_threshold) is not int or not 0 <= channel_threshold <= 255:
        raise ValueError("channel threshold must be an integer in [0, 255]")
    if (before.width, before.height) != (after.width, after.height):
        return FrameDiff(1.0, 255.0, 0, 0)
    first, last = (_region(f, roi, sample_long_edge)[0] for f in (before, after))
    diff = ImageChops.difference(first, last)
    r, g, b = diff.split()
    histogram = ImageChops.lighter(ImageChops.lighter(r, g), b).histogram()
    ratio = sum(histogram[channel_threshold + 1 :]) / (diff.width * diff.height)
    return FrameDiff(ratio, sum(ImageStat.Stat(diff).mean) / 3, *diff.size)


@dataclass(frozen=True, slots=True)
class FrameLuma:
    mean_luma: float
    is_dark: bool
    is_bright: bool


def frame_luma(
    frame: RingFrame,
    *,
    sample_long_edge: int = 96,
    dark_threshold: float = 12.0,
    bright_threshold: float = 245.0,
) -> FrameLuma:
    """Measure downsampled luminance to detect black/white fade or loading transitions."""
    gray = _region(frame, None, sample_long_edge)[0].convert("L")
    mean = float(ImageStat.Stat(gray).mean[0])
    return FrameLuma(mean, mean <= dark_threshold, mean >= bright_threshold)


def detect_transition(
    frame: RingFrame,
    previous: RingFrame | None = None,
    *,
    motion_threshold: float = 0.45,
) -> str | None:
    """Return a transition reason for dark/bright fades or rapid full-screen motion."""
    if frame.width < 64 or frame.height < 64:
        return None
    luma = frame_luma(frame)
    if luma.is_dark:
        return "dark_transition"
    if luma.is_bright:
        return "bright_transition"
    if previous is not None and frame_diff(previous, frame).changed_ratio >= motion_threshold:
        return "fast_motion"
    return None
