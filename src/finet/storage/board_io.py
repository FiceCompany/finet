"""Board .fmbl export/import (legacy-compatible JSON)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Dict, List


def export_fmbl(path: Path, board: Dict[str, Any]) -> None:
    payload = {
        "format": "fmbl",
        "version": 1,
        "id": board.get("id"),
        "title": board.get("title"),
        "creator_name": board.get("creator_name"),
        "ops": board.get("ops") or [],
    }
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")


def import_fmbl(path: Path) -> Dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if data.get("format") != "fmbl":
        raise ValueError("Not an .fmbl file")
    return {
        "id": data.get("id") or "",
        "title": data.get("title") or "Imported Board",
        "creator_name": data.get("creator_name") or "",
        "ops": data.get("ops") or [],
    }


def ops_from_board(board: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(board.get("ops") or [])
