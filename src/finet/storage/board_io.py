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


#: An imported board is untrusted input; refuse a file that would have to be
#: read whole into memory before it can be checked.
FMBL_MAX_BYTES = 64 * 1024 * 1024


def import_fmbl(path: Path) -> Dict[str, Any]:
    if path.stat().st_size > FMBL_MAX_BYTES:
        raise ValueError("Board file is too large")
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or data.get("format") != "fmbl":
        raise ValueError("Not an .fmbl file")
    ops = data.get("ops")
    if ops is not None and not isinstance(ops, list):
        raise ValueError("Invalid board ops")
    return {
        "id": data.get("id") or "",
        "title": data.get("title") or "Imported Board",
        "creator_name": data.get("creator_name") or "",
        "ops": ops or [],
    }


def ops_from_board(board: Dict[str, Any]) -> List[Dict[str, Any]]:
    return list(board.get("ops") or [])
