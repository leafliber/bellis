"""Lightweight 3D RPG top-left minimap quest-beacon and player-heading geometry extractor."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Final

import numpy as np

from bellis_game.io.frame_ring import RingFrame
from bellis_game.io.protocol import NormRect

from .frame import norm_rect_to_pixels, ring_frame_to_rgb

MINIMAP_ROI: Final = NormRect(0.015, 0.025, 0.165, 0.255)


def _wrap_deg(angle: float) -> float:
    wrapped = (angle + 180.0) % 360.0 - 180.0
    return round(wrapped, 2)


@dataclass(frozen=True, slots=True)
class MinimapReading:
    beacon_detected: bool
    beacon_angle_deg: float = 0.0
    beacon_dist_norm: float = 0.0
    player_heading_deg: float | None = None
    turn_angle_deg: float = 0.0


def extract_minimap_reading(
    frame: RingFrame, *, roi: NormRect = MINIMAP_ROI, camera_locked_north: bool = False
) -> MinimapReading:
    """Detect golden quest-tracking beacon & central cyan player arrow on the circular minimap.

    Angles follow screen compass convention: ``0°`` = straight up (camera forward when minimap
    rotates with camera), ``+90°`` = right (turn right / positive ``dx``), ``-90°`` = left.
    """
    full = ring_frame_to_rgb(frame)
    fw, fh = full.size
    px = norm_rect_to_pixels(roi, fw, fh)
    patch = np.asarray(full.crop((px.left, px.top, px.right, px.bottom)), dtype=np.int16)
    ph, pw, _ = patch.shape
    if pw < 16 or ph < 16:
        return MinimapReading(False)

    cx = (pw - 1) / 2.0
    cy = (ph - 1) / 2.0
    radius = max(8.0, min(pw, ph) / 2.0)

    ys, xs = np.mgrid[0:ph, 0:pw]
    dx = xs - cx
    dy = ys - cy
    dist = np.hypot(dx, dy)
    r_ch = patch[:, :, 0]
    g_ch = patch[:, :, 1]
    b_ch = patch[:, :, 2]

    # Central player arrow / view-cone (cyan/sky-blue highlight near radar center)
    cone_ring = (dist >= radius * 0.06) & (dist <= radius * 0.34)
    cyan_mask = cone_ring & (b_ch >= 185) & (g_ch >= 165) & ((b_ch - r_ch) >= 55)
    heading_deg: float | None = None
    if int(cyan_mask.sum()) >= 3:
        hx = float(dx[cyan_mask].mean())
        hy = float(dy[cyan_mask].mean())
        if math.hypot(hx, hy) >= 0.75:
            heading_deg = round(math.degrees(math.atan2(hx, -hy)), 2)

    # Golden/amber quest tracking beacon on radar ring or interior
    radar_annulus = (dist >= radius * 0.16) & (dist <= radius * 0.96)
    gold_mask = (
        radar_annulus
        & (r_ch >= 205)
        & (g_ch >= 145)
        & (g_ch <= 248)
        & (b_ch <= 115)
        & ((r_ch - b_ch) >= 100)
        & (np.abs(r_ch - g_ch) <= 90)
    )
    if int(gold_mask.sum()) < 4:
        return MinimapReading(False, player_heading_deg=heading_deg)

    weights = np.clip((r_ch[gold_mask] - b_ch[gold_mask]).astype(np.float64), 1.0, None)
    bx = float(np.average(dx[gold_mask], weights=weights))
    by = float(np.average(dy[gold_mask], weights=weights))
    b_dist = math.hypot(bx, by)
    if b_dist < 1.0:
        return MinimapReading(False, player_heading_deg=heading_deg)

    beacon_deg = round(math.degrees(math.atan2(bx, -by)), 2)
    ref_heading = (heading_deg or 0.0) if camera_locked_north else 0.0
    turn_deg = _wrap_deg(beacon_deg - ref_heading)
    return MinimapReading(
        beacon_detected=True,
        beacon_angle_deg=beacon_deg,
        beacon_dist_norm=round(min(1.0, b_dist / radius), 4),
        player_heading_deg=heading_deg,
        turn_angle_deg=turn_deg,
    )
