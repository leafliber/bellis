"""Lightweight CPU ONNX Runtime CN/EN OCR (DBNet + CTC) and semantic RPG ROI extractors."""

# pyright: reportMissingTypeStubs=false, reportUnknownMemberType=false
# pyright: reportUnknownVariableType=false, reportUnknownArgumentType=false

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol

import numpy as np
import onnxruntime as ort
from numpy.typing import NDArray
from PIL import Image

from bellis_game.io.frame_ring import RingFrame
from bellis_game.io.protocol import NormRect

from .frame import norm_rect_to_pixels, ring_frame_to_rgb
from .ocr_models import (
    OcrModelPaths,
    cli_main,
    default_ocr_model_paths,
    load_vocab_keys,
    verify_ocr_bundle,
)

type Float32Array = NDArray[np.float32]
type BoolArray = NDArray[np.bool_]

DIALOGUE_ROI: Final = NormRect(0.14, 0.72, 0.86, 0.96)
CHOICE_ROI: Final = NormRect(0.56, 0.34, 0.96, 0.78)
HEADER_ROI: Final = NormRect(0.0, 0.0, 0.60, 0.14)
TOAST_ROI: Final = NormRect(0.24, 0.16, 0.76, 0.52)

_IMAGENET_MEAN: Final = np.array([0.485, 0.456, 0.406], dtype=np.float32).reshape(1, 3, 1, 1)
_IMAGENET_STD: Final = np.array([0.229, 0.224, 0.225], dtype=np.float32).reshape(1, 3, 1, 1)

_TOAST_FAILURE_RE = re.compile(
    r"(?:不足|不够|已满|已达上限|上限|无法|不可|未满足|未解锁|需要|请先|尚未|冷却中|锁定中"
    r"|人数超过|没有足够|不能|not\s+enough|insufficient|full|locked|cannot|unavailable)",
    re.I,
)
_TUTORIAL_ANCHOR_RE = re.compile(
    r"(?:教学|教程|玩法说明|规则说明|操作说明|指南说明|点击下一页|下一页|\d+\s*/\s*\d+|tutorial|how\s+to\s+play)",
    re.I,
)
_COMBAT_NOISE_RE = re.compile(r"^(?:自动战斗|回合|\d{2,6}|x\d+|LV\.\d+)$", re.I)


@dataclass(frozen=True, slots=True)
class OcrBox:
    text: str
    score: float
    left: float
    top: float
    right: float
    bottom: float

    @property
    def center(self) -> tuple[float, float]:
        return round((self.left + self.right) / 2.0, 4), round((self.top + self.bottom) / 2.0, 4)


@dataclass(frozen=True, slots=True)
class OcrSnapshot:
    boxes: tuple[OcrBox, ...]
    full_text: str


class OcrEngine(Protocol):
    def scan(self, frame: RingFrame, *, roi: NormRect | None = None) -> OcrSnapshot: ...


def _dilate_binary_mask(mask: BoolArray) -> BoolArray:
    """Fast 3x5 morphological dilation in pure NumPy without OpenCV/SciPy."""
    h, w = mask.shape
    if h < 3 or w < 5:
        return mask
    horiz = mask.copy()
    for shift in (1, 2):
        horiz[:, shift:] |= mask[:, :-shift]
        horiz[:, :-shift] |= mask[:, shift:]
    out = horiz.copy()
    out[1:, :] |= horiz[:-1, :]
    out[:-1, :] |= horiz[1:, :]
    return out


def extract_boxes_from_prob_map(
    prob: Float32Array,
    *,
    thresh: float = 0.3,
    box_score_thresh: float = 0.45,
    min_pixels: int = 12,
    unclip_pad_ratio: float = 0.22,
    max_boxes: int = 32,
) -> list[tuple[float, float, float, float, float]]:
    """Extract normalized (left, top, right, bottom, score) text boxes from a 2D DBNet map."""
    if prob.ndim != 2 or prob.size == 0:
        return []
    h, w = prob.shape
    binary = _dilate_binary_mask(prob >= thresh)
    if not binary.any():
        return []

    # Row-run connected-component labeling in pure Python/NumPy.
    parent: list[int] = []
    runs_prev: list[tuple[int, int, int]] = []
    comp_bounds: list[list[int]] = []

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    def union(a: int, b: int) -> int:
        ra, rb = find(a), find(b)
        if ra == rb:
            return ra
        if ra > rb:
            ra, rb = rb, ra
        parent[rb] = ra
        ba, bb = comp_bounds[ra], comp_bounds[rb]
        ba[0] = min(ba[0], bb[0])
        ba[1] = min(ba[1], bb[1])
        ba[2] = max(ba[2], bb[2])
        ba[3] = max(ba[3], bb[3])
        ba[4] += bb[4]
        return ra

    for y in range(h):
        row = binary[y]
        if not row.any():
            runs_prev = []
            continue
        padded = np.empty(w + 2, dtype=np.bool_)
        padded[0] = padded[-1] = False
        padded[1:-1] = row
        transitions = np.flatnonzero(padded[1:] != padded[:-1])
        starts = transitions[0::2]
        ends = transitions[1::2]
        runs_cur: list[tuple[int, int, int]] = []
        p_idx = 0
        p_len = len(runs_prev)
        for xs_np, xe_np in zip(starts, ends, strict=True):
            xs, xe = int(xs_np), int(xe_np)
            cid = -1
            while p_idx < p_len and runs_prev[p_idx][1] < xs:
                p_idx += 1
            scan = p_idx
            while scan < p_len and runs_prev[scan][0] <= xe:
                prev_cid = find(runs_prev[scan][2])
                if cid == -1:
                    cid = prev_cid
                    b = comp_bounds[cid]
                    b[0] = min(b[0], xs)
                    b[2] = max(b[2], xe)
                    b[3] = y + 1
                    b[4] += xe - xs
                else:
                    cid = union(cid, prev_cid)
                scan += 1
            if cid == -1:
                cid = len(parent)
                parent.append(cid)
                comp_bounds.append([xs, y, xe, y + 1, xe - xs])
            runs_cur.append((xs, xe, cid))
        runs_prev = runs_cur

    boxes: list[tuple[float, float, float, float, float]] = []
    seen_roots: set[int] = set()
    for cid in range(len(parent)):
        root = find(cid)
        if root in seen_roots:
            continue
        seen_roots.add(root)
        x1, y1, x2, y2, area = comp_bounds[root]
        if area < min_pixels or (x2 - x1) < 3 or (y2 - y1) < 2:
            continue
        sub = prob[y1:y2, x1:x2]
        sub_mask = binary[y1:y2, x1:x2]
        score = float(sub[sub_mask].mean()) if sub_mask.any() else 0.0
        if score < box_score_thresh:
            continue
        bh = y2 - y1
        pad_x = max(1.0, bh * unclip_pad_ratio * 1.3)
        pad_y = max(1.0, bh * unclip_pad_ratio)
        nx1 = max(0.0, (x1 - pad_x) / w)
        ny1 = max(0.0, (y1 - pad_y) / h)
        nx2 = min(1.0, (x2 + pad_x) / w)
        ny2 = min(1.0, (y2 + pad_y) / h)
        if nx2 - nx1 >= 0.01 and ny2 - ny1 >= 0.008:
            boxes.append((nx1, ny1, nx2, ny2, score))

    boxes.sort(key=lambda b: (round(b[1] * 25), b[0]))
    return boxes[:max_boxes]


def decode_ctc_greedy(
    probs: Float32Array, vocab: tuple[str, ...], *, min_score: float = 0.5
) -> tuple[str, float]:
    """Decode (T, V) CTC probabilities or logits into (text, confidence)."""
    if probs.ndim != 2 or probs.shape[0] == 0 or probs.shape[1] < 2:
        return "", 0.0
    row_sums = probs.sum(axis=-1, keepdims=True)
    if not np.allclose(row_sums, 1.0, atol=0.05):
        shifted = probs - probs.max(axis=-1, keepdims=True)
        exp = np.exp(shifted)
        matrix = exp / np.clip(exp.sum(axis=-1, keepdims=True), 1e-9, None)
    else:
        matrix = probs
    indices = matrix.argmax(axis=-1)
    max_probs = matrix.max(axis=-1)
    chars: list[str] = []
    scores: list[float] = []
    prev = -1
    v_len = len(vocab)
    for idx_np, sc_np in zip(indices, max_probs, strict=True):
        idx = int(idx_np)
        if idx != 0 and idx != prev and idx < v_len:
            token = vocab[idx]
            if token:
                chars.append(token)
                scores.append(float(sc_np))
        prev = idx
    text = "".join(chars).strip()
    if not text or not scores:
        return "", 0.0
    mean_score = sum(scores) / len(scores)
    return (text, round(mean_score, 4)) if mean_score >= min_score else ("", 0.0)


def _cpu_ort_session(path: Path) -> ort.InferenceSession:
    if not path.is_file():
        raise FileNotFoundError(f"ONNX OCR model not found: {path}")
    opts = ort.SessionOptions()
    opts.log_severity_level = 3
    opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
    opts.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
    opts.intra_op_num_threads = 1
    opts.inter_op_num_threads = 1
    return ort.InferenceSession(str(path), sess_options=opts, providers=["CPUExecutionProvider"])


class OnnxOcrEngine:
    """Single-threaded CPU ONNX Runtime CN/EN text detector + recognizer."""

    def __init__(
        self,
        paths: OcrModelPaths,
        *,
        det_max_side: int = 800,
        rec_height: int = 48,
        rec_max_width: int = 640,
        min_score: float = 0.5,
    ) -> None:
        self.paths = paths
        self._det = _cpu_ort_session(paths.det_model)
        self._rec = _cpu_ort_session(paths.rec_model)
        self._vocab = load_vocab_keys(paths.keys_file)
        self._det_in = str(self._det.get_inputs()[0].name)
        self._det_out = str(self._det.get_outputs()[0].name)
        self._rec_in = str(self._rec.get_inputs()[0].name)
        self._rec_out = str(self._rec.get_outputs()[0].name)
        self._det_max_side = max(64, det_max_side)
        self._rec_h = max(16, rec_height)
        self._rec_max_w = max(64, rec_max_width)
        self._min_score = min_score

    def _prepare_det(self, img: Image.Image) -> Float32Array:
        w, h = img.size
        scale = min(1.0, self._det_max_side / max(w, h))
        tw = max(32, int(round(w * scale / 32.0)) * 32)
        th = max(32, int(round(h * scale / 32.0)) * 32)
        resized = img.resize((tw, th), Image.Resampling.BILINEAR)
        arr = np.asarray(resized, dtype=np.float32) / 255.0
        chw = np.transpose(arr, (2, 0, 1))[None, ...]
        return np.ascontiguousarray((chw - _IMAGENET_MEAN) / _IMAGENET_STD, dtype=np.float32)

    def _prepare_rec(self, crop: Image.Image) -> Float32Array:
        cw, ch = crop.size
        ratio = cw / max(1, ch)
        tw = min(self._rec_max_w, max(16, math.ceil(self._rec_h * ratio)))
        resized = crop.resize((tw, self._rec_h), Image.Resampling.BILINEAR)
        arr = (np.asarray(resized, dtype=np.float32) / 255.0 - 0.5) / 0.5
        return np.ascontiguousarray(np.transpose(arr, (2, 0, 1))[None, ...], dtype=np.float32)

    def scan(self, frame: RingFrame, *, roi: NormRect | None = None) -> OcrSnapshot:
        full_img = ring_frame_to_rgb(frame)
        fw, fh = full_img.size
        if roi is not None:
            px = norm_rect_to_pixels(roi, fw, fh)
            region = full_img.crop((px.left, px.top, px.right, px.bottom))
            off_x, off_y = px.left / fw, px.top / fh
            scale_x, scale_y = (px.right - px.left) / fw, (px.bottom - px.top) / fh
        else:
            region = full_img
            off_x = off_y = 0.0
            scale_x = scale_y = 1.0

        rw, rh = region.size
        if rw < 16 or rh < 12:
            return OcrSnapshot((), "")

        det_input = self._prepare_det(region)
        (det_raw,) = self._det.run([self._det_out], {self._det_in: det_input})
        det_arr = np.asarray(det_raw, dtype=np.float32)
        prob_map = det_arr[0, 0] if det_arr.ndim == 4 else np.squeeze(det_arr)
        if prob_map.ndim != 2:
            return OcrSnapshot((), "")

        raw_boxes = extract_boxes_from_prob_map(prob_map)
        results: list[OcrBox] = []
        for lx1, ly1, lx2, ly2, _ in raw_boxes:
            cx1 = max(0, int(math.floor(lx1 * rw)))
            cy1 = max(0, int(math.floor(ly1 * rh)))
            cx2 = min(rw, int(math.ceil(lx2 * rw)))
            cy2 = min(rh, int(math.ceil(ly2 * rh)))
            if cx2 - cx1 < 4 or cy2 - cy1 < 4:
                continue
            rec_in = self._prepare_rec(region.crop((cx1, cy1, cx2, cy2)))
            (rec_raw,) = self._rec.run([self._rec_out], {self._rec_in: rec_in})
            rec_mat = np.asarray(rec_raw, dtype=np.float32)[0]
            text, score = decode_ctc_greedy(rec_mat, self._vocab, min_score=self._min_score)
            if text:
                results.append(
                    OcrBox(
                        text=text,
                        score=score,
                        left=round(off_x + lx1 * scale_x, 4),
                        top=round(off_y + ly1 * scale_y, 4),
                        right=round(off_x + lx2 * scale_x, 4),
                        bottom=round(off_y + ly2 * scale_y, 4),
                    )
                )
        full_text = "\n".join(b.text for b in results)
        return OcrSnapshot(tuple(results), full_text)


def load_default_ocr_engine(directory: Path | None = None) -> OnnxOcrEngine | None:
    paths = default_ocr_model_paths(directory)
    if not (paths.det_model.is_file() and paths.rec_model.is_file() and paths.keys_file.is_file()):
        return None
    if directory is None:
        verify_ocr_bundle()
    return OnnxOcrEngine(paths)


@dataclass(frozen=True, slots=True)
class DialogueObservation:
    speaker: str
    line: str
    choices: tuple[str, ...] = ()
    is_tutorial: bool = False

    @property
    def formatted_line(self) -> str:
        return f"{self.speaker}: {self.line}" if self.speaker else self.line


def extract_dialogue_scene(ocr: OcrEngine, frame: RingFrame) -> DialogueObservation | None:
    """Detect bottom RPG subtitle/speaker and optional right-side branch choices via local OCR."""
    header = ocr.scan(frame, roi=HEADER_ROI)
    if _TUTORIAL_ANCHOR_RE.search(header.full_text) is not None:
        return DialogueObservation("", header.full_text[:120], is_tutorial=True)

    diag = ocr.scan(frame, roi=DIALOGUE_ROI)
    lines = [
        b.text.strip()
        for b in diag.boxes
        if b.text.strip() and _COMBAT_NOISE_RE.match(b.text.strip()) is None
    ]
    if not lines:
        return None
    if _TUTORIAL_ANCHOR_RE.search(" ".join(lines)) is not None:
        return DialogueObservation("", " ".join(lines)[:160], is_tutorial=True)

    speaker = ""
    if len(lines) >= 2 and 1 <= len(lines[0]) <= 14 and len(lines[1]) >= 2:
        speaker = lines[0].strip("【】[]：: ")
        utterance = " ".join(lines[1:]).strip()
    else:
        utterance = " ".join(lines).strip()
    if len(utterance) < 2:
        return None

    choice_snap = ocr.scan(frame, roi=CHOICE_ROI)
    choices: list[str] = []
    for box in choice_snap.boxes:
        t = box.text.strip()
        if 1 <= len(t) <= 42 and t != speaker and t not in utterance and t not in choices:
            choices.append(t)
    return DialogueObservation(
        speaker=speaker[:24],
        line=utterance[:180],
        choices=tuple(choices[:4]),
        is_tutorial=False,
    )


def extract_transient_toast(ocr: OcrEngine, frame: RingFrame) -> str:
    """Extract center transient failure/precondition toast messages (e.g. '开拓力不足')."""
    snap = ocr.scan(frame, roi=TOAST_ROI)
    for box in snap.boxes:
        text = " ".join(box.text.split()).strip()
        if 2 <= len(text) <= 60 and _TOAST_FAILURE_RE.search(text) is not None:
            return text
    return ""


def extract_header_anchors(ocr: OcrEngine, frame: RingFrame) -> tuple[str, ...]:
    """Extract top header titles/anchors for lightweight sub-mode routing."""
    snap = ocr.scan(frame, roi=HEADER_ROI)
    return tuple(b.text.strip()[:48] for b in snap.boxes if b.text.strip())


if __name__ == "__main__":
    raise SystemExit(cli_main())
