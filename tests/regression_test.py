"""Regression coverage for security and transport bugs fixed in Module 3."""
from __future__ import annotations

import hashlib
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

from finet.moderation.banwords import BanwordFilter
from finet.network.gossip import GossipHub
from finet.network.webrtc.voice import VoiceActivityDetector
from finet.network.protocols.board import board_display_title
from finet.services.t2t_service import T2TService
from finet.ui.boards import _normalized_ops


def test_banword_boundaries_and_unicode() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        for lang in ("ru", "en", "es", "fr", "de", "uk", "be", "kk", "uz", "hy", "ka", "zh", "ja", "pt", "it", "pl", "tr"):
            (root / f"{lang}.txt").write_text("", encoding="utf-8")
        (root / "en.txt").write_text("hell\nbadword\nvery bad\nstraße\n", encoding="utf-8")
        f = BanwordFilter(root)
        assert f.find("hello") is None
        assert f.find("badword123") is None
        assert f.find("BadWord!") == "badword"
        assert f.find("very,   bad") == "very bad"
        assert f.find("STRASSE") == "strasse"


def test_gossip_deduplicates_local_echoes() -> None:
    hub = GossipHub()
    got = []
    hub.subscribe("topic", got.append)
    envelope = hub.make_envelope("topic", {"kind": "chat"}, "me")
    assert hub.remember(envelope["msg_id"])
    assert not hub.ingest(envelope)
    other = hub.make_envelope("topic", {"kind": "chat"}, "peer")
    assert hub.ingest(other)
    assert not hub.ingest(other)
    assert got == [other]


def test_empty_board_has_no_creator_annotation_in_its_title() -> None:
    assert board_display_title("Shared board", "Alice") == "Shared board"


def test_legacy_cursors_are_not_persisted_and_48khz_vad_is_used() -> None:
    assert _normalized_ops([
        {"op_id": "cursor", "tool": "cursor", "coords": [[1, 1]]},
        {"op_id": "line", "tool": "pencil", "coords": [[1, 1], [2, 2]]},
    ]) == [{"op_id": "line", "tool": "pencil", "coords": [[1, 1], [2, 2]]}]

    class StubVad:
        def __init__(self):
            self.called = False

        def is_speech(self, pcm, sample_rate):
            self.called = (len(pcm), sample_rate)
            return True

    detector = VoiceActivityDetector(sample_rate=48000)
    detector._vad = StubVad()
    assert detector.is_speech(b"\0" * 1920, 48000)
    assert detector._vad.called == (1920, 48000)


def test_t2t_file_chunks_are_checked_and_streamed_to_disk() -> None:
    # _assemble_file does not need a real account/db; avoid opening network/UI.
    svc = T2TService(SimpleNamespace(ecdh_pub="", nid="", linklocal="", downloads_dir=""), lambda _: None, None)
    data = b"abcdef"
    first = data[:3]
    second = data[3:]
    base = {"file_id": "regression-file", "name": "../safe.bin", "total": len(data), "is_photo": False, "sender": {}}
    p1 = {**base, "offset": 0, "data_b64": __import__("base64").b64encode(first).decode(), "chunk_sha256": hashlib.sha256(first).hexdigest()}
    p2 = {**base, "offset": 3, "data_b64": __import__("base64").b64encode(second).decode(), "chunk_sha256": hashlib.sha256(second).hexdigest()}
    assert svc._assemble_file(p1, "peer")["kind"] == "file_progress"
    result = svc._assemble_file(p2, "peer")
    assert result and result["kind"] == "file_done"
    path = Path(result["path"])
    assert path.read_bytes() == data
    path.unlink()


def test_t2t_broken_transfer_leaves_no_partial_file() -> None:
    import base64

    from finet.services.t2t_service import incoming_part_path

    svc = T2TService(SimpleNamespace(ecdh_pub="", nid="", linklocal="", downloads_dir=""), lambda _: None, None)
    base = {"file_id": "broken-regression", "name": "x.bin", "total": 6, "is_photo": False, "sender": {}}

    def chunk(offset: int, data: bytes) -> dict:
        return {
            **base,
            "offset": offset,
            "data_b64": base64.b64encode(data).decode(),
            "chunk_sha256": hashlib.sha256(data).hexdigest(),
        }

    part = incoming_part_path("broken-regression")
    # A chunk that is not the first must not create a scratch file.
    result = svc._assemble_file(chunk(3, b"def"), "peer")
    assert result and result["kind"] == "file_error"
    assert not part.exists()
    assert svc._incoming_files == {}

    assert svc._assemble_file(chunk(0, b"abc"), "peer")["kind"] == "file_progress"
    assert part.exists()
    # A gap aborts the transfer and removes what was already written, so the
    # next attempt starts clean instead of appending to a poisoned file.
    result = svc._assemble_file(chunk(4, b"f"), "peer")
    assert result and result["kind"] == "file_error"
    assert not part.exists()
    assert svc._incoming_files == {}


def test_attachments_classify_images_and_refuse_empty_payloads() -> None:
    from finet.ui.attachments import FILE_HREF, attachment_from_url, attachment_kind

    assert attachment_kind({"name": "photo.JPG"}) == "photo"
    assert attachment_kind({"name": "anim.gif"}) == "gif"
    assert attachment_kind({"name": "archive.zip"}) == "file"
    assert attachment_kind({"name": "clip.mp4"}) == "video"
    try:
        attachment_from_url(
            {"a": {"name": "a.png", "size": 10, "data_b64": ""}}, FILE_HREF + "a"
        )
    except ValueError as exc:
        assert str(exc) == "attachment_unavailable"
    else:
        raise AssertionError("an unreadable payload was saved as an empty file")


def test_bayevery_limits_and_presence_ttl() -> None:
    from finet.core.config import BAYEVERY_MAX_ATTACHMENT_BYTES
    from finet.services.bayevery_service import BayEveryService

    assert BAYEVERY_MAX_ATTACHMENT_BYTES == 1024 * 1024
    svc = BayEveryService(SimpleNamespace(nid="n", name="N"), lambda _: None)
    ok, reason = svc.validate("hi", {"size": BAYEVERY_MAX_ATTACHMENT_BYTES + 1})
    assert not ok and reason == "attach_limit"
    svc.active_users["peer"] = {"ts": __import__("time").time() - 60}
    svc.prune_inactive()
    assert "peer" in svc.active_users
    svc.active_users["peer"]["ts"] = __import__("time").time() - 100
    svc.prune_inactive()
    assert "peer" not in svc.active_users


if __name__ == "__main__":
    test_banword_boundaries_and_unicode()
    test_gossip_deduplicates_local_echoes()
    test_empty_board_has_no_creator_annotation_in_its_title()
    test_legacy_cursors_are_not_persisted_and_48khz_vad_is_used()
    test_t2t_file_chunks_are_checked_and_streamed_to_disk()
    test_t2t_broken_transfer_leaves_no_partial_file()
    test_attachments_classify_images_and_refuse_empty_payloads()
    test_bayevery_limits_and_presence_ttl()
    print("REGRESSION OK")
