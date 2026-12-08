"""Board service."""
from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from finet.core.account import Account
from finet.core.config import PROTOCOL_BOARD
from finet.network.protocols.board import board_display_title, make_board_op, make_board_packet


class BoardService:
    def __init__(self, account: Account, network_submit, server_service):
        self.account = account
        self.submit = network_submit
        self.servers = server_service

    def _is_staff(self, srv: Dict[str, Any]) -> bool:
        """Host or moderator (moderators are keyed by Fi.snpID)."""
        if srv.get("is_host"):
            return True
        moderators = (srv.get("config") or {}).get("moderators") or {}
        return bool(self.account.snpid) and self.account.snpid in moderators

    def create_board(self, server_id: str, title: str) -> Dict[str, Any]:
        # Check if boards are enabled in server config
        srv = self.servers.active.get(server_id)
        if srv is None:
            raise PermissionError("You are not connected to this server")
        config = srv.get("config", {})
        if not config.get("boards_enabled", True):
            raise PermissionError("Boards are disabled by server administrator")

        # "Admin only" means host OR moderator. When it is off, any member may
        # create boards. Previously this only honored is_host, so moderators and
        # (when the flag was off) the propagation path were inconsistent with the
        # host-side authority in node.py.
        if config.get("boards_admin_only", False) and not self._is_staff(srv):
            raise PermissionError("Only administrators can create boards on this server")

        board_id = uuid.uuid4().hex[:12]
        full_title = board_display_title(title, self.account.name)
        board = {
            "id": board_id,
            "server_id": server_id,
            "title": full_title,
            "creator_name": self.account.name,
            "ops": [],
        }
        self.servers.active.setdefault(server_id, {}).setdefault("boards", {})[board_id] = board
        pkt = make_board_packet(
            "board_create",
            {"server_id": server_id, "board": board},
        )
        # piggyback on server protocol for room fanout
        from finet.network.protocols import server as srv_proto

        sp = srv_proto.make_server_packet(
            "board_op",
            {"server_id": server_id, "sub": "create", "board": board},
        )
        if srv.get("is_host"):
            self.submit({"op": "relay_server", "server_id": server_id, "packet": sp})
        else:
            host_peer = srv.get("host_peer") or ""
            if host_peer:
                self.submit({"op": "send_peer", "peer_id": host_peer, "packet": sp})
        return board

    def push_op(self, server_id: str, board_id: str, tool: str, coords: List, **kwargs) -> Dict:
        op = make_board_op(
            board_id=board_id,
            tool=tool,
            coords=coords,
            color=kwargs.get("color", self.account.color),
            opacity=kwargs.get("opacity", 1.0),
            brush_size=kwargs.get("brush_size", 3.0),
            author_nid=self.account.nid,
            author_name=self.account.name,
            author_color=self.account.color,
            extra=kwargs.get("extra"),
        )
        srv = self.servers.active.get(server_id)
        if srv and board_id in srv.get("boards", {}) and tool != "cursor":
            ops = srv["boards"][board_id].setdefault("ops", [])
            if not any(existing.get("op_id") == op.get("op_id") for existing in ops[-200:]):
                ops.append(op)
        from finet.network.protocols import server as srv_proto

        sp = srv_proto.make_server_packet(
            "board_op",
            {"server_id": server_id, "sub": "op", "op": op, "board_id": board_id},
        )
        if srv and srv.get("is_host"):
            self.submit({"op": "relay_server", "server_id": server_id, "packet": sp})
        elif srv:
            host_peer = srv.get("host_peer") or ""
            if host_peer:
                self.submit({"op": "send_peer", "peer_id": host_peer, "packet": sp})
        return op

    def handle_server_board(self, payload: Dict[str, Any]) -> Optional[Dict]:
        sub = payload.get("sub")
        sid = payload.get("server_id")
        if not sid or sid not in self.servers.active:
            # still accept create for current
            pass
        if sub == "create":
            board = payload.get("board") or {}
            if sid and sid in self.servers.active and board.get("id"):
                self.servers.active[sid].setdefault("boards", {})[board["id"]] = board
            return {"kind": "board_create", "board": board}
        if sub == "op":
            op = payload.get("op") or {}
            bid = payload.get("board_id") or op.get("board_id")
            if op.get("tool") == "cursor":
                # Presence is transient and must not be written into a board
                # snapshot, otherwise a new viewer sees stale cursor marks.
                return {"kind": "board_op", "op": op}
            if sid and sid in self.servers.active and bid:
                board = self.servers.active[sid].setdefault("boards", {}).setdefault(
                    bid, {"id": bid, "ops": [], "title": bid, "creator_name": ""}
                )
                ops = board.setdefault("ops", [])
                op_id = op.get("op_id")
                if not op_id or not any(existing.get("op_id") == op_id for existing in ops[-500:]):
                    ops.append(op)
            return {"kind": "board_op", "op": op}
        return None
