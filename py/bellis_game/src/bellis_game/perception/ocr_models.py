"""SHA-256 verified model management for lightweight ONNX Runtime CN/EN OCR."""

from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import urllib.request
from collections.abc import Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Final

PPOCR_VERSION: Final = "PP-OCRv4-mobile"
DET_MODEL_FILE: Final = "ch_PP-OCRv4_det_infer.onnx"
REC_MODEL_FILE: Final = "ch_PP-OCRv4_rec_infer.onnx"
KEYS_FILE: Final = "ppocr_keys_v1.txt"

_MODELscope_BASE: Final = (
    "https://www.modelscope.cn/models/RapidAI/RapidOCR/resolve/v3.4.0/onnx/PP-OCRv4"
)
DET_MODEL_URL: Final = f"{_MODELscope_BASE}/det/ch_PP-OCRv4_det_infer.onnx"
REC_MODEL_URL: Final = f"{_MODELscope_BASE}/rec/ch_PP-OCRv4_rec_infer.onnx"
KEYS_URL: Final = (
    "https://raw.githubusercontent.com/PaddlePaddle/PaddleOCR/release/2.7/"
    "ppocr/utils/ppocr_keys_v1.txt"
)


@dataclass(frozen=True, slots=True)
class OcrArtifactSpec:
    filename: str
    url: str
    min_bytes: int
    expected_sha256: str | None = None


DEFAULT_OCR_SPECS: Final[tuple[OcrArtifactSpec, ...]] = (
    OcrArtifactSpec(DET_MODEL_FILE, DET_MODEL_URL, min_bytes=1_000_000),
    OcrArtifactSpec(REC_MODEL_FILE, REC_MODEL_URL, min_bytes=2_000_000),
    OcrArtifactSpec(KEYS_FILE, KEYS_URL, min_bytes=10_000),
)


@dataclass(frozen=True, slots=True)
class OcrModelPaths:
    det_model: Path
    rec_model: Path
    keys_file: Path


def default_ocr_models_dir() -> Path:
    base = Path(os.getenv("LOCALAPPDATA") or tempfile.gettempdir())
    return base / "Bellis" / "models" / "ocr"


def default_ocr_model_paths(directory: Path | None = None) -> OcrModelPaths:
    root = default_ocr_models_dir() if directory is None else directory
    return OcrModelPaths(
        det_model=root / DET_MODEL_FILE,
        rec_model=root / REC_MODEL_FILE,
        keys_file=root / KEYS_FILE,
    )


def compute_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def verify_ocr_artifact(
    path: Path,
    *,
    min_bytes: int = 16,
    expected_sha256: str | None = None,
    expected_size: int | None = None,
) -> Path:
    if not path.is_file():
        raise FileNotFoundError(f"OCR artifact not found: {path}")
    size = path.stat().st_size
    if expected_size is not None and size != expected_size:
        raise ValueError(f"OCR artifact size mismatch for {path.name}: {size} != {expected_size}")
    if size < min_bytes:
        raise ValueError(f"OCR artifact too small for {path.name}: {size} < {min_bytes}")
    actual = compute_sha256(path)
    sidecar = path.with_suffix(path.suffix + ".sha256")
    pinned = expected_sha256
    if pinned is None and sidecar.is_file():
        pinned = sidecar.read_text(encoding="utf-8").strip().split()[0].casefold()
    if pinned is not None and actual.casefold() != pinned.casefold():
        raise ValueError(
            f"OCR artifact sha256 mismatch for {path.name}: expected {pinned}, got {actual}"
        )
    return path


def verify_ocr_bundle(
    directory: Path | None = None,
    *,
    det_sha256: str | None = None,
    rec_sha256: str | None = None,
    keys_sha256: str | None = None,
    min_bytes_override: int | None = None,
) -> OcrModelPaths:
    paths = default_ocr_model_paths(directory)
    det_min = 16 if min_bytes_override is not None else 1_000_000
    rec_min = 16 if min_bytes_override is not None else 2_000_000
    key_min = 2 if min_bytes_override is not None else 10_000
    verify_ocr_artifact(paths.det_model, min_bytes=det_min, expected_sha256=det_sha256)
    verify_ocr_artifact(paths.rec_model, min_bytes=rec_min, expected_sha256=rec_sha256)
    verify_ocr_artifact(paths.keys_file, min_bytes=key_min, expected_sha256=keys_sha256)
    return paths


def fetch_ocr_models(
    directory: Path | None = None,
    *,
    specs: Sequence[OcrArtifactSpec] = DEFAULT_OCR_SPECS,
    timeout_s: float = 90.0,
) -> OcrModelPaths:
    root = default_ocr_models_dir() if directory is None else directory
    root.mkdir(parents=True, exist_ok=True)
    for spec in specs:
        target = root / spec.filename
        if target.is_file():
            with suppress(ValueError):
                verify_ocr_artifact(
                    target, min_bytes=spec.min_bytes, expected_sha256=spec.expected_sha256
                )
                continue
        if not spec.url.startswith("https://"):
            raise ValueError(f"OCR model URL must use https://: {spec.url}")
        part = target.with_suffix(target.suffix + ".part")
        sidecar = target.with_suffix(target.suffix + ".sha256")
        try:
            with (
                urllib.request.urlopen(spec.url, timeout=timeout_s) as resp,
                part.open("wb") as out,
            ):
                while chunk := resp.read(65536):
                    out.write(chunk)
            verify_ocr_artifact(
                part, min_bytes=spec.min_bytes, expected_sha256=spec.expected_sha256
            )
            digest = compute_sha256(part)
            os.replace(part, target)
            sidecar.write_text(f"{digest}  {spec.filename}\n", encoding="utf-8")
        except BaseException:
            with suppress(OSError):
                part.unlink()
            raise
    return default_ocr_model_paths(root)


def load_vocab_keys(path: Path) -> tuple[str, ...]:
    lines = path.read_text(encoding="utf-8").splitlines()
    chars = [line.rstrip("\r\n") for line in lines if line.rstrip("\r\n")]
    if not chars:
        raise ValueError(f"OCR vocabulary file is empty: {path}")
    # PP-OCR CTC index 0 is blank; indices 1..N are dictionary tokens, N+1 is trailing space.
    return ("", *chars, " ")


def cli_main(argv: Sequence[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args[0] if args else "check"
    target_dir = Path(args[1]) if len(args) > 1 else default_ocr_models_dir()
    try:
        if cmd == "fetch":
            paths = fetch_ocr_models(target_dir)
            print(f"OCR {PPOCR_VERSION} fetched and verified at {paths.det_model.parent}")
            return 0
        if cmd == "check":
            paths = verify_ocr_bundle(target_dir)
            print(f"OCR {PPOCR_VERSION} OK: {paths.det_model.parent}")
            return 0
    except Exception as exc:
        print(f"ocr model {cmd} failed: {exc}", file=sys.stderr)
        return 1
    print("usage: python -m bellis_game.perception.ocr [fetch|check] [dir]", file=sys.stderr)
    return 2
