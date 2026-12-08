"""Deterministic micro-skills: Crop-and-Zoom retargeting and repeatable UI classification."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace

from bellis_game.io.protocol import NormRect
from bellis_game.perception import FrameMarker

from .proposals import AgentDecision, ClickProposal, DragProposal, ScrollProposal

_REPEATABLE_TARGET_RE = re.compile(
    r"(?:[+＋]|(?<!\w)-(?!\w)|－|增加|减少|加号|减号|次数|购买|买经验|刷新|升级|强化|合成"
    r"|下一页|上一页|翻页|reroll|refresh|buy|upgrade|plus|minus|next\s*page)",
    re.I,
)


def is_repeatable_target(target: str, extra_keywords: Sequence[str] = ()) -> bool:
    """Identify controls clicked repeatedly on the same screen (counters, shop, pagination)."""
    clean = target.strip()
    if not clean:
        return False
    if _REPEATABLE_TARGET_RE.search(clean) is not None:
        return True
    lowered = clean.casefold()
    return any(kw.strip() and kw.strip().casefold() in lowered for kw in extra_keywords)


def zoom_crop_rect(nx: float, ny: float, *, span: float = 0.36) -> NormRect:
    """Construct a clamped normalized zoom window centered near ``(nx, ny)``."""
    if not (0.0 <= nx <= 1.0 and 0.0 <= ny <= 1.0):
        raise ValueError("zoom center must be in [0, 1]")
    if not 0.1 <= span <= 0.9:
        raise ValueError("zoom span must be in [0.1, 0.9]")
    half = span / 2.0
    left = max(0.0, min(1.0 - span, nx - half))
    top = max(0.0, min(1.0 - span, ny - half))
    return NormRect(
        round(left, 4),
        round(top, 4),
        round(min(1.0, left + span), 4),
        round(min(1.0, top + span), 4),
    )


def _in_crop(nx: float, ny: float, crop: NormRect) -> bool:
    return crop.left <= nx <= crop.right and crop.top <= ny <= crop.bottom


def _to_crop(nx: float, ny: float, crop: NormRect) -> tuple[float, float]:
    w = crop.right - crop.left
    h = crop.bottom - crop.top
    cx = min(1.0, max(0.0, (nx - crop.left) / w))
    cy = min(1.0, max(0.0, (ny - crop.top) / h))
    return round(cx, 4), round(cy, 4)


def _from_crop(cx: float, cy: float, crop: NormRect) -> tuple[float, float]:
    fx = crop.left + cx * (crop.right - crop.left)
    fy = crop.top + cy * (crop.bottom - crop.top)
    return round(min(1.0, max(0.0, fx)), 4), round(min(1.0, max(0.0, fy)), 4)


def project_markers_to_crop(markers: Sequence[FrameMarker], crop: NormRect) -> list[FrameMarker]:
    """Project full-frame visual markers into ``crop``-local ``[0, 1]`` space."""
    out: list[FrameMarker] = []
    for m in markers:
        if m.to_nx is None or m.to_ny is None:
            if _in_crop(m.nx, m.ny, crop):
                cx, cy = _to_crop(m.nx, m.ny, crop)
                out.append(FrameMarker(cx, cy, m.kind, m.label))
        elif _in_crop(m.nx, m.ny, crop) and _in_crop(m.to_nx, m.to_ny, crop):
            cx, cy = _to_crop(m.nx, m.ny, crop)
            tx, ty = _to_crop(m.to_nx, m.to_ny, crop)
            out.append(FrameMarker(cx, cy, m.kind, m.label, to_nx=tx, to_ny=ty))
    return out


def project_dead_points_to_crop(
    dead_points: Sequence[dict[str, object]], crop: NormRect
) -> list[dict[str, object]]:
    """Project 0-1000 prompt dead_points into crop-local 0-1000 coordinates."""
    out: list[dict[str, object]] = []
    for entry in dead_points:
        if entry.get("kind") == "drag":
            fx, fy = entry.get("from_x"), entry.get("from_y")
            tx, ty = entry.get("to_x"), entry.get("to_y")
            if all(isinstance(v, int | float) for v in (fx, fy, tx, ty)):
                nfx, nfy = float(fx) / 1000.0, float(fy) / 1000.0  # type: ignore[arg-type]
                ntx, nty = float(tx) / 1000.0, float(ty) / 1000.0  # type: ignore[arg-type]
                if _in_crop(nfx, nfy, crop) and _in_crop(ntx, nty, crop):
                    cfx, cfy = _to_crop(nfx, nfy, crop)
                    ctx, cty = _to_crop(ntx, nty, crop)
                    out.append(
                        {
                            **entry,
                            "from_x": round(cfx * 1000),
                            "from_y": round(cfy * 1000),
                            "to_x": round(ctx * 1000),
                            "to_y": round(cty * 1000),
                        }
                    )
        else:
            x, y = entry.get("x"), entry.get("y")
            if isinstance(x, int | float) and isinstance(y, int | float):
                nx, ny = float(x) / 1000.0, float(y) / 1000.0
                if _in_crop(nx, ny, crop):
                    cx, cy = _to_crop(nx, ny, crop)
                    out.append({**entry, "x": round(cx * 1000), "y": round(cy * 1000)})
    return out


def unproject_decision_from_crop(decision: AgentDecision, crop: NormRect) -> AgentDecision:
    """Map crop-relative pointer coordinates back to full-frame ``[0, 1]`` coordinates."""
    prop = decision.proposal
    if isinstance(prop, ClickProposal):
        fx, fy = _from_crop(prop.nx, prop.ny, crop)
        return replace(decision, proposal=replace(prop, nx=fx, ny=fy))
    if isinstance(prop, ScrollProposal):
        fx, fy = _from_crop(prop.nx, prop.ny, crop)
        return replace(decision, proposal=replace(prop, nx=fx, ny=fy))
    if isinstance(prop, DragProposal):
        fx, fy = _from_crop(prop.from_nx, prop.from_ny, crop)
        tx, ty = _from_crop(prop.to_nx, prop.to_ny, crop)
        return replace(decision, proposal=replace(prop, from_nx=fx, from_ny=fy, to_nx=tx, to_ny=ty))
    return decision
