"""Корень корпуса и обязательные fixture. Пропуск не заменяет отсутствующий файл."""

from __future__ import annotations

import json
import os
from pathlib import Path

from dxf_read.dxf import HatchPiece

ROOT = Path(__file__).resolve().parents[1]


def corpus_root() -> Path:
    raw = os.environ.get("DWGREADER_CORPUS_ROOT", "").strip()
    if raw:
        return Path(raw)
    return ROOT


def require_corpus_file(relative: str) -> Path:
    path = corpus_root() / relative
    if not path.is_file():
        raise AssertionError(f"обязательный файл корпуса отсутствует: {relative}")
    return path


def load_control_pieces() -> list[HatchPiece]:
    payload = json.loads(require_corpus_file("tests/fixtures/kasimovskaya_control.json").read_text(encoding="utf-8"))
    pieces = []
    for item in payload["pieces"]:
        pieces.append(HatchPiece(
            category=str(item["category"]),
            layer=str(item["layer"]),
            vertices=[tuple(point) for point in item["vertices"]],
            holes=[[tuple(point) for point in ring] for ring in item.get("holes") or []],
            handle=str(item.get("handle") or ""),
            host_id=str(item.get("host_id") or ""),
        ))
    return pieces
