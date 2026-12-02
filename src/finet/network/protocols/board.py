"""Board sync protocol helpers."""
from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional


def board_display_title(title: str, creator_name: str) -> str:
    # Creator metadata is kept separately.  Appending it to a new board title
    # resembles an unexplained coloured annotation on an otherwise empty board.
    return (title or "Untitled board").strip()


def make_board_op(
    board_id: str,
    tool: str,
    coords: List,
    color: str,
    opacity: float,
    brush_size: float,
    author_nid: str,
    author_name: str,
    author_color: str,
    extra: Optional[Dict] = None,
) -> Dict[str, Any]:
    op = {
        "op_id": str(uuid.uuid4()),
        "board_id": board_id,
        "tool": tool,
        "coords": coords,
        "color": color,
        "opacity": opacity,
        "brush_size": brush_size,
        "author_nid": author_nid,
        "author_name": author_name,
        "author_color": author_color,
        "ts": time.time(),
    }
    if extra:
        op.update(extra)
    return op


def make_board_packet(action: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "action": action,
        "protocol": "/finet/board/1.0.0",
        "payload": payload,
        "ts": time.time(),
    }
