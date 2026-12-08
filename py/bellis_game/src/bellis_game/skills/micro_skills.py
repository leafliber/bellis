"""Deterministic micro-skills: Crop-and-Zoom retargeting and repeatable UI classification."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, replace

from bellis_game.io.protocol import NormRect
from bellis_game.perception import FrameMarker, MinimapReading, OcrBox, OcrSnapshot

from .proposals import (
    AgentDecision,
    AltClickProposal,
    CameraTurnProposal,
    ClickProposal,
    DragProposal,
    HoldKeyProposal,
    InputProposal,
    KeyProposal,
    ScrollProposal,
)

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
    if isinstance(prop, ClickProposal | AltClickProposal):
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


_TUTORIAL_TITLE_RE = re.compile(
    r"(?:教学|教程|玩法说明|规则说明|操作说明|指南说明|机制说明|词条说明|tutorial|how\s+to\s+play)",
    re.I,
)
_PAGE_COUNTER_RE = re.compile(r"(?:第\s*)?(\d{1,2})\s*/\s*(\d{1,2})(?:\s*页)?")
_NEXT_PAGE_BTN_RE = re.compile(r"^(?:下一页|下一步|继续阅读|next(?:\s*page)?|＞|>|→)$", re.I)
_CLOSE_TUTORIAL_BTN_RE = re.compile(
    r"(?:点击空白处关闭|知道了|我知道了|完成教学|完成|确认|关闭|开始体验|got\s+it|close)",
    re.I,
)
_HELP_ICON_RE = re.compile(r"^(?:\?|？|玩法说明|规则说明|说明|帮助)$", re.I)


@dataclass(frozen=True, slots=True)
class TutorialPageObservation:
    title: str
    page_index: int | None
    page_total: int | None
    rule_summary: str
    next_proposal: InputProposal
    page_key: str


def find_help_button_box(snap: OcrSnapshot) -> OcrBox | None:
    """Locate a top-bar '?' or '玩法说明' help button from an OCR snapshot."""
    for box in snap.boxes:
        text = box.text.strip()
        if box.top <= 0.25 and _HELP_ICON_RE.match(text) is not None:
            return box
    return None


def inspect_tutorial_modal(
    snap: OcrSnapshot, *, allow_esc: bool = True
) -> TutorialPageObservation | None:
    """Parse an in-game multi-page tutorial/help modal and synthesize a page-turn or close step."""
    if not snap.boxes:
        return None
    full = snap.full_text
    has_title = _TUTORIAL_TITLE_RE.search(full) is not None
    page_match = _PAGE_COUNTER_RE.search(full)
    page_idx: int | None = None
    page_tot: int | None = None
    if page_match is not None:
        idx_val, tot_val = int(page_match.group(1)), int(page_match.group(2))
        if 1 <= idx_val <= tot_val <= 20:
            page_idx, page_tot = idx_val, tot_val

    next_box: OcrBox | None = None
    close_box: OcrBox | None = None
    title = ""
    body_parts: list[str] = []

    for box in snap.boxes:
        text = " ".join(box.text.split()).strip()
        if not text:
            continue
        if next_box is None and _NEXT_PAGE_BTN_RE.match(text) is not None:
            next_box = box
            continue
        if (
            close_box is None
            and _CLOSE_TUTORIAL_BTN_RE.search(text) is not None
            and len(text) <= 14
        ):
            close_box = box
            continue
        if _PAGE_COUNTER_RE.fullmatch(text) is not None:
            continue
        if not title and _TUTORIAL_TITLE_RE.search(text) is not None and len(text) <= 28:
            title = _PAGE_COUNTER_RE.sub("", text).strip(" -·:：")
            continue
        body_parts.append(text)

    if not has_title and not (
        page_idx is not None and (next_box is not None or close_box is not None)
    ):
        return None

    eff_title = (title or "玩法教学")[:32]
    rule_summary = "；".join(body_parts)[:180].strip() or eff_title
    more_pages = page_idx is not None and page_tot is not None and page_idx < page_tot

    if next_box is not None and (page_idx is None or more_pages):
        cx, cy = next_box.center
        proposal: InputProposal = ClickProposal(
            cx, cy, f"教学翻页: {next_box.text.strip()[:16]}", "翻阅下一页玩法说明"
        )
    elif more_pages:
        proposal = ClickProposal(
            0.86, 0.52, f"教学翻页箭头 ({page_idx}/{page_tot})", "翻阅下一页玩法说明"
        )
    elif close_box is not None:
        cx, cy = close_box.center
        proposal = ClickProposal(
            cx, cy, f"读完关闭教学: {close_box.text.strip()[:16]}", "读完教学规则后关闭弹窗"
        )
    elif allow_esc:
        proposal = KeyProposal("esc", "tutorial_read_complete", "读完教学规则后关闭弹窗")
    else:
        proposal = ClickProposal(0.50, 0.88, "点击空白处关闭已读教学", "读完教学规则后关闭弹窗")

    page_tag = f"{page_idx}/{page_tot}" if page_idx is not None and page_tot is not None else "1/1"
    page_key = f"{eff_title}:{page_tag}:{rule_summary[:32]}"
    return TutorialPageObservation(
        title=eff_title,
        page_index=page_idx,
        page_total=page_tot,
        rule_summary=rule_summary,
        next_proposal=proposal,
        page_key=page_key,
    )


def plan_minimap_navigation(
    reading: MinimapReading,
    *,
    pixels_per_deg: float = 7.5,
    max_turn_px: int = 650,
    align_tolerance_deg: float = 14.0,
    move_ms: int = 550,
) -> InputProposal | None:
    """Synthesize a smooth 3D camera turn or forward move toward an observed minimap beacon."""
    if not reading.beacon_detected:
        return None
    angle = reading.turn_angle_deg
    if abs(angle) > align_tolerance_deg:
        raw_dx = round(angle * pixels_per_deg)
        clamped = max(-max_turn_px, min(max_turn_px, raw_dx))
        if clamped == 0:
            clamped = 1 if angle > 0 else -1
        return CameraTurnProposal(
            dx=clamped,
            dy=0,
            reason=f"minimap_align({angle:+.1f}deg)",
            expected_effect="平滑转动视角对准小地图任务追踪黄标",
        )
    return HoldKeyProposal(
        "w",
        duration_ms=move_ms,
        reason="minimap_advance",
        expected_effect="朝正前方任务追踪黄标移动靠近交互点",
    )
