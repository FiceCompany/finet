"""Fi.Drop web handover regression checks.

The QR must lead somewhere a phone can actually use: a local page that hands
over the file, the folder archive or the note without Fi.Net installed.

These checks pin the promises of that bridge:

  * every share publishes an http URL on the LAN address, and the tab shows
    that URL (and its QR) with the encrypted code kept underneath;
  * the page is one self-contained HTML document with a flat dark editorial
    look (Tailwind CDN, Inter, hairline surfaces, no gradients) and an offline
    fallback;
  * file, text and folder payloads download byte-identical, and a download
    spends the drop exactly once — replay is refused, the temp zip is gone;
  * expired, cancelled and unknown tokens answer with their state, not bytes;
  * HEAD probes and parallel downloads cannot spend or duplicate the one-time
    payload — only a single completed GET consumes the drop;
  * an app receiver is refused while a browser download is in flight, and the
    encrypted app-to-app path still completes alongside the web server;
  * the listening socket dies with the manager.

Run:  PYTHONIOENCODING=utf-8 QT_QPA_PLATFORM=offscreen python tests/test_drop_webshare.py
"""
from __future__ import annotations

import asyncio
import io
import os
import re
import socket
import sys
import tempfile
import threading
import time
import types
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPSHandler, ProxyHandler, Request, build_opener

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "src"))
sys.path.insert(0, HERE)

import _isolate  # noqa: E402,F401 - throwaway data dir and LAN port

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("PYTHONIOENCODING", "utf-8")

from finet.network import netif  # noqa: E402
from finet.network import webshare  # noqa: E402
#: The real UAC ladder, captured before main() parks it behind a mock for the
#: whole run — the elevated-retry check wants the genuine function back.
REAL_ALLOW_PORT_INBOUND = webshare.allow_port_inbound  # noqa: E402
from finet.network.drop_manager import DropManager  # noqa: E402
from finet.network.protocols import drop as proto  # noqa: E402
from finet.ui import i18n as ui_i18n  # noqa: E402
from finet.ui.drop import DropView, qr_pixmap  # noqa: E402
from test_drop import FakeNode, wait_until, wire_pair  # noqa: E402

failed = 0
checks = 0


def check(cond: bool, msg: str, detail: str = "") -> bool:
    global failed, checks
    checks += 1
    if cond:
        print(f"  [ok] {msg}")
    else:
        failed += 1
        suffix = f" :: {detail}" if detail else ""
        print(f"  [FAIL] {msg}{suffix}")
    return bool(cond)


class WebNode:
    """A sender whose addresses look like a real LAN machine."""

    def __init__(self) -> None:
        self.sent: list = []

    def _own_tcp_endpoints(self):
        return [
            ("203.0.113.9", 45001),
            ("127.0.0.1", 45001),
            ("192.168.77.5", 45001),
            ("2001:db8::5", 45001),
        ]

    async def dial(self, host, port):
        return None

    async def send_to_peer(self, peer_id, packet):
        self.sent.append(packet)
        return False


def make_sender(events: dict) -> DropManager:
    node = WebNode()
    manager = DropManager(
        node,
        types.SimpleNamespace(nid="web-sender", name="Tester"),
        on_shared=events["shared"].append,
        on_progress=events["progress"].append,
        on_done=events["done"].append,
        on_error=events["error"].append,
    )
    manager.start()
    return manager


def events() -> dict:
    return {"shared": [], "progress": [], "done": [], "error": []}


def local(url: str) -> str:
    """Point the published URL at loopback: the server binds every interface."""
    port = url.rsplit(":", 1)[1].split("/", 1)[0]
    return re.sub(r"https?://[^/]+", f"https://127.0.0.1:{port}", url)


def _no_verify():
    """The share's certificate is self-signed by design; fetch anyway."""
    import ssl

    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def _direct_open(request: Request, timeout: float = 8.0):
    opener = build_opener(ProxyHandler({}), HTTPSHandler(context=_no_verify()))
    return opener.open(request, timeout=timeout)


def http_get(url: str):
    try:
        with _direct_open(Request(url), timeout=8) as response:
            return response.status, dict(response.headers), response.read()
    except HTTPError as exc:
        return exc.code, dict(exc.headers), exc.read()


async def get(url: str):
    return await asyncio.to_thread(http_get, local(url))


async def publish_checks(tmp: Path) -> None:
    print("publishing the phone-facing URL")
    from unittest import mock

    from finet.network import drop_manager as dm
    from finet.network import netif

    ev = events()
    sender = make_sender(ev)
    try:
        # Hermetic address catalogue: without it the QR follows whatever LAN
        # card the machine running the tests happens to have, and the address
        # this test asserts on is a fixture no real adapter could match.
        fake = (
            netif.Adapter("192.168.77.5", "Wi-Fi", "Realtek Wireless Adapter",
                          "192.168.77.1"),
        )
        # Only the catalogue and the route are pinned: ``dm.socket`` *is* the
        # socket module, so patching ``getaddrinfo`` here would also break the
        # share server's own bind.
        with mock.patch.object(netif, "adapters", return_value=fake), \
                mock.patch.object(dm, "_default_route_host",
                                  return_value="192.168.77.5"):
            check(sender._web_host() == "192.168.77.5",
                  "the QR host is the LAN address, not loopback or public",
                  sender._web_host())
            src = tmp / "photo.bin"
            payload = os.urandom(300_000)
            src.write_bytes(payload)
            info = await sender.share_path(str(src))
        url = str((info or {}).get("url") or "")
        check(url.startswith("https://192.168.77.5:") and "/s/" in url,
              "a share publishes an https URL on the LAN address", url)
        check(bool(info.get("cert_fp")) and len(info["cert_fp"]) == 64,
              "the share reports its certificate fingerprint", str(info.get("cert_fp"))[:20])

        # The transport really is TLS, the certificate really is the reported
        # one, and plain HTTP really gets nothing: that is the difference
        # between "we said https" and an encrypted channel.
        import hashlib
        import ssl
        import socket as _socket

        port = url.rsplit(":", 1)[1].split("/", 1)[0]
        peer_der = b""
        with _socket.create_connection(("127.0.0.1", int(port)), timeout=4) as raw:
            peek = ssl.create_default_context()
            peek.check_hostname = False
            peek.verify_mode = ssl.CERT_NONE
            with peek.wrap_socket(raw) as tls:
                peer_der = tls.getpeercert(binary_form=True) or b""
        check(hashlib.sha256(peer_der).hexdigest() == info.get("cert_fp"),
              "the served certificate is the one the app can verify")

        plain_refused = False
        try:
            with _socket.create_connection(("127.0.0.1", int(port)), timeout=4) as raw:
                raw.sendall(b"GET /s/x HTTP/1.1" + b"\r\n" + b"Host: 127.0.0.1" + b"\r\n" + b"\r\n")
                raw.settimeout(3)
                plain_refused = not raw.recv(256)
        except OSError:
            plain_refused = True
        check(plain_refused, "plain HTTP on the share port gets nothing back")
        check(bool(info.get("code")), "the encrypted app code still ships alongside")
        token = url.rsplit("/s/", 1)[1]
        check(len(token) >= 16, "the token is long enough to be unguessable", token)

        status, headers, body = await get(url)
        page = body.decode("utf-8")
        check(status == 200 and "text/html" in headers.get("Content-Type", ""),
              "the URL opens an HTML page", str(status))
        check("cdn.tailwindcss.com" in page, "the page pulls Tailwind from the CDN")
        check("Inter" in page, "the page uses the Inter font")
        check("rgba(255, 255, 255" in page, "surfaces are separated by light hairlines")
        check("linear-gradient" not in page and "radial-gradient" not in page
              and "backdrop-filter" not in page, "the page is flat, no gradient fills")
        check("no-tw" in page, "an offline fallback keeps the page usable without CDNs")
        check(f"/s/{token}" in page, "the page is bound to its own token")
        check("@@BASE@@" not in page, "no template placeholder leaks into the page")

        status, _h, body = await get(url + "/state")
        import json
        state = json.loads(body)
        check(status == 200 and state.get("state") == "ready",
              "the state endpoint reports a ready drop", str(state)[:80])
        check(state.get("name") == "photo.bin" and state.get("kind") == "f"
              and state.get("size") == len(payload) and state.get("from") == "Tester",
              "the state describes the payload and its sender")

        status, _h, _b = await get(f"https://192.168.77.5:{port}/s/unknown-token-xx")
        check(status == 404, "an unknown token answers 404", str(status))
        status, _h, _b = await get(f"https://192.168.77.5:{port}/../../etc/passwd")
        check(status == 404, "path traversal outside /s/<token> answers 404", str(status))

        # The file downloads byte-identical and spends the drop once.
        status, headers, body = await get(url + "/payload")
        check(status == 200 and body == payload,
              "the browser download is byte-identical", f"{status} {len(body)}")
        check("attachment" in headers.get("Content-Disposition", "")
              and "photo.bin" in headers.get("Content-Disposition", ""),
              "the download arrives as a named attachment",
              headers.get("Content-Disposition", ""))
        check(await wait_until(lambda: ev["done"]),
              "a finished web download reports the drop as sent")
        check(not sender.outgoing, "the web download spends the offer exactly once")
        status, _h, body = await get(url + "/state")
        check(json.loads(body).get("state") == "used",
              "the page turns into its used state after the download")
        status, _h, _b = await get(url + "/payload")
        check(status == 410, "a replayed download is refused with 410", str(status))
    finally:
        await sender.stop()


async def text_folder_checks(tmp: Path) -> None:
    print("text and folder over the web")
    import json
    ev = events()
    sender = make_sender(ev)
    try:
        text = "привет из браузера\nsecond line"
        info = await sender.share_text(text)
        url = info["url"]
        _s, _h, body = await get(url + "/state")
        state = json.loads(body)
        check(state.get("kind") == "x" and state.get("text") == text,
              "a note is readable straight on the page")
        status, headers, body = await get(url + "/payload")
        check(status == 200 and body.decode("utf-8") == text,
              "the note downloads verbatim as UTF-8")
        check(".txt" in headers.get("Content-Disposition", ""),
              "the note arrives as a .txt attachment")
        check(await wait_until(lambda: ev["done"]), "the note download spends the drop")

        ev["done"].clear()
        folder = tmp / "webproj"
        (folder / "nested").mkdir(parents=True)
        (folder / "a.txt").write_text("A", encoding="utf-8")
        (folder / "nested" / "b.txt").write_text("B", encoding="utf-8")
        info = await sender.share_path(str(folder))
        url = info["url"]
        offer = sender.outgoing[info["drop_id"]]
        tmp_dir = offer["tmp_dir"]
        _s, _h, body = await get(url + "/state")
        check(json.loads(body).get("kind") == "d", "the page knows it is a folder")
        status, headers, body = await get(url + "/payload")
        check(status == 200 and "zip" in headers.get("Content-Type", ""),
              "a folder downloads as a ZIP archive", headers.get("Content-Type", ""))
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            names = archive.namelist()
            check(any(n.endswith("a.txt") for n in names)
                  and any(n.endswith("nested/b.txt") or n.endswith("nested\\b.txt") for n in names),
                  "the archive carries the whole folder tree", str(names))
            check(archive.read(next(n for n in names if n.endswith("a.txt"))) == b"A",
                  "the archived bytes are intact")
        check(await wait_until(lambda: ev["done"]), "the folder download spends the drop")
        check(not Path(tmp_dir).exists(),
              "the temporary folder archive is deleted after the web delivery")
    finally:
        await sender.stop()


async def lifecycle_checks(tmp: Path) -> None:
    print("expiry, cancel, races and shutdown")
    import json
    ev = events()
    sender = make_sender(ev)
    src = tmp / "life.bin"
    src.write_bytes(b"lifecycle")
    try:
        info = await sender.share_path(str(src))
        url = info["url"]
        port = url.rsplit(":", 1)[1].split("/", 1)[0]
        sender.outgoing[info["drop_id"]]["expires"] = 0.0
        _s, _h, body = await get(url + "/state")
        check(json.loads(body).get("state") == "expired",
              "an expired offer reports expired on the page")
        status, _h, _b = await get(url + "/payload")
        check(status == 410, "an expired offer no longer hands out bytes", str(status))

        info2 = await sender.share_path(str(src))
        url2 = info2["url"]
        await sender.cancel(info2["drop_id"], "send")
        _s, _h, body = await get(url2 + "/state")
        check(json.loads(body).get("state") == "cancelled",
              "a cancelled offer reports cancelled on the page")

        # While a browser is mid-download, an app receiver must wait.
        info3 = await sender.share_path(str(src))
        offer3 = sender.outgoing[info3["drop_id"]]
        offer3["web_streaming"] = True
        packet = proto.control_packet(
            "drop_request", info3["drop_id"], offer3["key"], "req", {"offset": 0}
        )
        await sender._on_request("app-peer", info3["drop_id"], packet["payload"])
        deny = sender.node.sent[-1] if sender.node.sent else {}
        reason = proto.open_control(
            offer3["key"], info3["drop_id"], "deny", (deny.get("payload") or {}).get("blob", "")
        )
        check(deny.get("action") == "drop_deny" and (reason or {}).get("reason") == "drop_busy",
              "an app receiver is refused while the browser downloads", str(reason))
        offer3["web_streaming"] = False

        # The socket dies with the manager.
        await sender.stop()
        try:
            await asyncio.to_thread(http_get, f"https://127.0.0.1:{port}/s/x")
            check(False, "the server stops with the manager")
        except (URLError, OSError):
            check(True, "the server stops with the manager")
    finally:
        await sender.stop()


async def one_time_guards_checks(tmp: Path) -> None:
    print("HEAD probes and parallel downloads cannot spend the drop")
    ev = events()
    sender = make_sender(ev)
    try:
        src = tmp / "guard.bin"
        payload = os.urandom(400_000)
        src.write_bytes(payload)
        info = await sender.share_path(str(src))
        url = info["url"]
        drop_id = info["drop_id"]

        def http_head(u: str):
            try:
                with _direct_open(Request(u, method="HEAD"), timeout=8) as response:
                    return response.status, dict(response.headers), response.read()
            except HTTPError as exc:
                return exc.code, dict(exc.headers), exc.read()

        status, headers, body = await asyncio.to_thread(http_head, local(url + "/payload"))
        check(status == 200 and body == b"",
              "HEAD answers with headers only, no payload bytes", f"{status} {len(body)}")
        check(headers.get("Content-Length") == str(len(payload)),
              "HEAD still declares the payload size", headers.get("Content-Length", ""))
        check(drop_id in sender.outgoing and not sender.outgoing[drop_id].get("consumed"),
              "a HEAD probe does not spend the one-time drop")
        check(not ev["done"], "a probe reports no delivery")

        tinfo = await sender.share_text("guard note", name="note")
        turl = tinfo["url"]
        status, _h, body = await asyncio.to_thread(http_head, local(turl + "/payload"))
        check(status == 200 and body == b"", "HEAD on a note answers with headers only")
        status, _h, body = await get(turl + "/payload")
        check(status == 200 and body.decode("utf-8") == "guard note",
              "the note is still downloadable after a HEAD probe", str(status))
        check(await wait_until(lambda: ev["done"]), "the real note download spends the drop")

        web = sender._web
        check(web.claim(drop_id) is True, "the first downloader claims the payload")
        check(web.claim(drop_id) is False, "a parallel downloader is refused while claimed")
        web.release(drop_id)
        check(web.claim(drop_id) is True, "an interrupted download frees the claim for a retry")
        web.release(drop_id)

        results = await asyncio.gather(
            asyncio.to_thread(http_get, local(url + "/payload")),
            asyncio.to_thread(http_get, local(url + "/payload")),
        )
        ok = [r for r in results if r[0] == 200]
        refused = [r for r in results if r[0] == 410]
        check(len(ok) == 1 and len(refused) == 1,
              "exactly one of two parallel downloads gets the bytes",
              str([r[0] for r in results]))
        check(bool(ok) and ok[0][2] == payload, "the winning download is byte-identical")
        check(await wait_until(lambda: len(ev["done"]) >= 2), "the file download spends the drop")
        check(not sender.outgoing, "the offer is gone after the race")

        info3 = await sender.share_path(str(src))
        sender.outgoing[info3["drop_id"]]["path"] = str(tmp / "gone.bin")
        status, _h, _b = await get(info3["url"] + "/payload")
        check(status == 410, "a vanished file answers 410", str(status))
        check(web.claim(info3["drop_id"]) is True,
              "the claim is freed when the file cannot be opened")
        web.release(info3["drop_id"])

        disp = webshare._ShareHandler._attachment(None, 'evil\\name".bin')["Content-Disposition"]
        ascii_part = disp.split('filename="', 1)[1].split('"', 1)[0]
        check(ascii_part == "evil_name_.bin",
              "the ASCII filename carries no quote-escaping backslash", disp)
    finally:
        await sender.stop()


async def app_path_checks(tmp: Path) -> None:
    print("the encrypted app path still works beside the web server")
    sender, receiver, _sn, _rn, sev, rev = wire_pair()
    try:
        src = tmp / "both.bin"
        payload = os.urandom(proto.CHUNK_BYTES + 99)
        src.write_bytes(payload)
        info = await sender.share_path(str(src))
        check(bool(info.get("url")), "the wire sender also publishes a web URL")
        accepted = await receiver.accept(info["code"], str(tmp / "both_out"))
        check(accepted is not None, "an app receiver still accepts the code")
        check(await wait_until(lambda: rev["done"]), "the app transfer completes")
        check((tmp / "both_out" / "both.bin").read_bytes() == payload,
              "the app-received bytes are identical")
        check(not sender.outgoing, "the app delivery spends the shared offer")
        if sender._web is not None:
            token = sender._web._by_drop.get(info["drop_id"])
            check(token is None, "the web token is closed after an app delivery")
    finally:
        await sender.stop()
        await receiver.stop()


class FakeSignal:
    def __init__(self) -> None:
        self._slots = []

    def connect(self, slot) -> None:
        self._slots.append(slot)

    def emit(self, *args) -> None:
        for slot in list(self._slots):
            slot(*args)


class FakeNetwork:
    def __init__(self) -> None:
        self.drop_shared = FakeSignal()
        self.drop_progress = FakeSignal()
        self.drop_done = FakeSignal()
        self.drop_error = FakeSignal()
        self.commands = []

    def submit(self, cmd) -> None:
        self.commands.append(dict(cmd))


async def external_device_checks(tmp: Path) -> None:
    """The phone's journey: the real LAN address and a real Host header.

    Every other check rewrites the URL to 127.0.0.1 — which quietly swaps the
    Host header too and skips the LAN interface entirely, the exact blind spot
    that hid "the link opens on this PC only".  This one dials the machine's
    real interface address and sends the header a phone sends.  (The URL host
    itself may be fictional here — the fixtures seed the node with example
    addresses — so the target comes from the actual adapters.)
    """
    print("external-device reachability (real LAN address, real Host)")
    from finet.network import netif

    ev = events()
    sender = make_sender(ev)
    try:
        src = tmp / "ext.bin"
        payload = os.urandom(64_000)
        src.write_bytes(payload)
        info = await sender.share_path(str(src))
        url = str((info or {}).get("url") or "")
        check(url.startswith("https://") and "/s/" in url, "the share publishes a URL", url)
        port = int(url.rsplit(":", 1)[1].split("/", 1)[0])
        token = url.split("/s/", 1)[1]
        real = str((netif.advertised_ipv4("127.0.0.1") or ("127.0.0.1",))[0])
        base = f"https://{real}:{port}/s/{token}"
        status, _headers, body = await asyncio.to_thread(http_get, base)
        check(status == 200 and b"<html" in body.lower()[:4000],
              "the page loads through the machine's real LAN address and a real Host header",
              f"{real} {status}")
        status, _headers, body = await asyncio.to_thread(http_get, base + "/payload")
        check(status == 200 and body == payload,
              "the payload downloads byte-identical the way the phone fetches it", str(status))
        status, _headers, _body = await asyncio.to_thread(http_get, base + "/payload")
        check(status == 410, "and the spent link refuses a second download", str(status))
        status, _body = await asyncio.to_thread(
            http_get_host, real, port, f"/s/{token}/state", "evil.example"
        )
        check(status == 421, "a DNS-name Host is refused (anti DNS-rebinding)", str(status))
        status, _body = await asyncio.to_thread(
            http_get_host, real, port, f"/s/{token}/state", f"{real}:{port}"
        )
        check(status == 200, "while the literal host the phone sends is accepted", str(status))
    finally:
        await sender.stop()


def http_get_host(host: str, port: int, path: str, host_header: str):
    """GET with an explicit Host header — what the phone sends on the wire."""
    import http.client

    conn = http.client.HTTPSConnection(host, port, context=_no_verify(), timeout=8)
    try:
        conn.request("GET", path, headers={"Host": host_header})
        response = conn.getresponse()
        return int(response.status), response.read()
    finally:
        conn.close()


async def fallback_checks(tmp: Path) -> None:
    """The app receiver's rescue path: pinned web download when the mesh dies.

    Two locked-down networks with no relay is the case that made "the link
    works only where it was created".  The code's web token, pinned TLS
    fingerprint and payload hash deliver the file anyway — and the pin is
    load-bearing: a tampered fingerprint is refused before one payload byte.
    """
    print("pinned web fallback (app receiver, mesh unreachable)")
    from finet.network.protocols import drop as proto

    ev = events()
    sender = make_sender(ev)
    recv_ev = events()

    class DeadNode:
        peers = {}

        async def dial(self, host, port):
            return None

        async def send_to_nid(self, nid, packet):
            return False

        async def send_to_peer(self, peer_id, packet):
            return False

    receiver = DropManager(
        DeadNode(),
        types.SimpleNamespace(nid="recv-node", name="Receiver"),
        on_shared=recv_ev["shared"].append,
        on_progress=recv_ev["progress"].append,
        on_done=recv_ev["done"].append,
        on_error=recv_ev["error"].append,
    )
    receiver.start()
    try:
        src = tmp / "fb.bin"
        payload = os.urandom(150_000)
        src.write_bytes(payload)
        info = await sender.share_path(str(src))
        code = str(info["code"])

        # A MITM who swaps the pinned fingerprint in a forged code is refused.
        record = proto.parse_code(code)
        tampered = proto.build_code(
            record["drop_id"], record["key"], record["hosts"], record["name"],
            record["kind"], record["size"], record["expires"],
            nid=record["sender_nid"], web=record["web_token"],
            web_port=record["web_port"], cert_fp="ab" * 32, digest=record["digest"],
        )
        dest_bad = tmp / "recv_bad"
        result = await receiver.accept(tampered, str(dest_bad))
        check(result is None, "a tampered certificate pin is refused", str(result))
        check(not (dest_bad / "fb.bin").exists(), "and no bytes are written on refusal")

        # The genuine code still lands the file through the same path.
        dest = tmp / "recv_dir"
        result = await receiver.accept(code, str(dest))
        check(result is not None and result.get("name") == "fb.bin",
              "the receiver gets the drop through the pinned web handover", str(result))
        written = dest / "fb.bin"
        check(written.exists() and written.read_bytes() == payload,
              "the file arrives byte-identical with the mesh down", str(written))
        check(bool(recv_ev["done"]), "and the receiver reports done", str(recv_ev["done"][:1]))
        status, _headers, _body = await get(str(info["url"]) + "/payload")
        check(status == 410, "the spent handover refuses every later download", str(status))
    finally:
        await receiver.stop()
        await sender.stop()


def firewall_checks() -> None:
    """A link only this PC can open is not a link: the port must be open, said so."""
    from unittest import mock

    print(chr(10) + "-- drop web: the share port and the firewall behind it --")
    share = webshare.WebShare(manager=None)

    class _FakeManager:
        outgoing = {}

    share.manager = _FakeManager()
    # Publishing never touches the firewall itself: ``fw`` owns the rules and
    # adds them once at startup, so the share only reports what has already
    # been proved.  Nothing is proved in a fresh process, hence "not yet".
    with mock.patch.object(webshare, "firewall_rule", return_value=False):
        url = share.publish({"drop_id": "fw-1"}, "192.168.1.10")
    check(bool(url), "a share still publishes without a firewall rule")
    check(not share.firewall_ok,
          "and reports the port as not yet confirmed reachable from other devices")
    if url:
        port = int(url.split(":")[2].split("/")[0])
        check(webshare.DROP_WEB_PORT <= port < webshare.DROP_WEB_PORT + webshare.DROP_WEB_PORT_SPAN,
              "the share uses the stable drop port range, not a random one", str(port))

    # A rule left by an older build covers only "Domain, Private" — on the
    # Public network an unfamiliar Wi-Fi becomes, that matches nothing.  The
    # probe must refuse it, or "ready" would keep being reported for a link
    # only the creating PC can open.
    with mock.patch.object(webshare.sys, "platform", "win32"), \
            mock.patch.object(webshare.subprocess, "run") as run:
        run.return_value = mock.Mock(returncode=0, stdout=b"", stderr=b"")
        check(webshare.firewall_rule_active(41234),
              "an all-profile rule is reported active")
        run.return_value = mock.Mock(returncode=1, stdout=b"", stderr=b"")
        check(not webshare.firewall_rule_active(41235),
              "a missing or Private-only rule is not")

    # firewall_rule falls back to probing when the plain add needs elevation.
    with mock.patch.object(webshare.sys, "platform", "win32"), \
            mock.patch.object(webshare.subprocess, "run") as run, \
            mock.patch.object(webshare, "firewall_rule_active", return_value=True):
        run.return_value = mock.Mock(returncode=1, stdout=b"", stderr=b"")
        check(webshare.firewall_rule(41236, True),
              "add refused without elevation, an existing covering rule still counts")

    # The manager offers the one elevated prompt in the background and then
    # re-emits the share info once the port is reachable.
    from finet.network import drop_manager as dm_mod

    man = dm_mod.DropManager.__new__(dm_mod.DropManager)
    man._fw_lock = __import__("threading").Lock()
    man._fw_thread = None
    man._fw_starts = 0
    shared_web = share
    shared_web._fw_ok = False
    man._web = shared_web
    got = []
    man._shared_info = {"fw-9": {"url": "https://192.168.1.10:9410/s/tok", "fw_ok": False}}
    man._emit_shared = lambda payload: got.append(payload)
    with mock.patch.object(type(shared_web), "allow_inbound", return_value=True):
        man._auto_firewall()
        check(man._fw_starts == 1, "the manager starts one background firewall thread")
        deadline = time.time() + 5
        while man._fw_thread is not None and time.time() < deadline:
            time.sleep(0.01)
        # Once the worker is done the latch must be released: a second share
        # has to be able to offer its own prompt.  Leaving the finished thread
        # in place silently skipped every later firewall attempt.
        check(man._fw_thread is None, "the finished worker releases the latch")
        man._shared_info["fw-10"] = {"url": "https://192.168.1.10:9410/s/tok2", "fw_ok": False}
        man._auto_firewall()
        check(man._fw_starts == 2, "a later share starts a fresh firewall attempt")
        deadline = time.time() + 5
        while man._fw_thread is not None and time.time() < deadline:
            time.sleep(0.01)
    check(bool(got) and got[0].get("fw_ok") is True,
          "and re-emits the share as reachable once the rule lands", str(got))
    check(man._shared_info["fw-9"]["fw_ok"] is True,
          "the stored share info records it too")

    # The unelevated call failed; the elevated retry is what the UI button runs.
    with mock.patch.object(webshare, "firewall_rule", return_value=False), \
            mock.patch.object(webshare, "allow_port_inbound", REAL_ALLOW_PORT_INBOUND), \
            mock.patch.object(webshare.subprocess, "run") as run:
        run.return_value = mock.Mock(returncode=0, stdout=b"Ok.", stderr=b"")
        with mock.patch.object(webshare, "firewall_rule_active", return_value=True):
            allowed = share.allow_inbound()
    check(allowed, "the elevated retry reports success")
    check(share.firewall_ok, "and the share remembers it is reachable now")
    share.stop()


def ui_checks() -> None:
    print("the tab shows the URL and keeps the code")
    from PyQt6.QtWidgets import QApplication

    app = QApplication.instance() or QApplication([])
    net = FakeNetwork()
    view = DropView(None, net)
    try:
        code = proto.build_code(
            "web-ui", "k" * 64, [["127.0.0.1", 45001]], "ui.bin", "f", 10, time.time() + 600
        )
        url = "https://192.168.77.5:8765/s/abcdefghijklmnop"
        net.drop_shared.emit(
            {"drop_id": "web-ui", "code": code, "link": proto.make_link(code), "url": url,
             "name": "ui.bin", "kind": "f", "size": 10, "expires": time.time() + 600,
             "wan_url": "https://203.0.113.9:40000/s/abcdefghijklmnop"}
        )
        check(view.code_view.text() == url,
              "the copyable field carries the browser URL", view.code_view.text())
        check(view.wan_row.isVisibleTo(view)
              and view.wan_view.text() == "https://203.0.113.9:40000/s/abcdefghijklmnop",
              "a router-mapped share adds the other-networks link")
        check(view.app_code_view.text() == code,
              "the Fi.Net code stays available underneath")
        check(view.lbl_web_hint.isVisibleTo(view) and view.app_code_row.isVisibleTo(view),
              "the web hint and code row appear with a URL")
        pixmap = qr_pixmap(view.code_view.text())
        if pixmap.isNull():
            print("  [ok] QR encoder unavailable; the copyable URL is the fallback")
        else:
            check(not pixmap.isNull() and view.qr_label.pixmap() is not None,
                  "the QR now encodes the URL a phone can open")
            check(pixmap.width() >= 100, "the QR renders at a scannable size",
                  str(pixmap.width()))
            public = qr_pixmap("https://203.0.113.9:40000/s/abcdefghijklmnop")
            if not public.isNull():
                check(view.qr_wan_label.pixmap() is not None
                      and view.qr_wan_label.isVisibleTo(view)
                      and view.lbl_qr_wan.isVisibleTo(view),
                      "the other-networks link gets its own QR square")

        # Without a web URL the tab falls back to the bare code, as before.
        net.drop_shared.emit(
            {"drop_id": "web-ui", "code": code, "link": proto.make_link(code), "url": "",
             "name": "ui.bin", "kind": "f", "size": 10, "expires": time.time() + 600}
        )
        check(view.code_view.text() == code, "without a URL the bare code is shown")
        check(not view.app_code_row.isVisibleTo(view),
              "without a URL the secondary code row stays hidden")
        check(not view.wan_row.isVisibleTo(view),
              "without a mapping the other-networks row stays hidden")
        check(not view.qr_wan_label.isVisibleTo(view),
              "without a mapping the second QR stays hidden")

        # A router that refused the mapping is stated, not left as a blank row.
        net.drop_shared.emit(
            {"drop_id": "web-ui", "code": code, "link": proto.make_link(code), "url": url,
             "name": "ui.bin", "kind": "f", "size": 10, "expires": time.time() + 600,
             "wan_url": "", "wan_ok": False}
        )
        check(not view.wan_row.isVisibleTo(view)
              and view.lbl_wan_hint.isVisibleTo(view)
              and view.lbl_wan_hint.text() == ui_i18n.T("drop_wan_lan_only"),
              "a refused mapping explains that the link is LAN-only",
              view.lbl_wan_hint.text()[:60])

        # A spent drop clears both fields.
        net.drop_shared.emit(
            {"drop_id": "web-ui", "code": code, "link": proto.make_link(code), "url": url,
             "name": "ui.bin", "kind": "f", "size": 10, "expires": time.time() + 600}
        )
        net.drop_done.emit({"drop_id": "web-ui", "direction": "send", "name": "ui.bin",
                            "kind": "f", "size": 10})
        check(view.code_view.text() == "" and view.app_code_view.text() == "",
              "a spent drop clears the link and the code")
        view.retranslate()
        check(True, "retranslate completes with the new labels")
    finally:
        view.deleteLater()
        app.processEvents()


class FakeIGD(BaseHTTPRequestHandler):
    """A router that answers SSDP-discovered SOAP calls on loopback."""

    calls: list = []

    def log_message(self, *_args) -> None:
        pass

    def _send(self, body: str) -> None:
        raw = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/xml")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:
        self._send(
            '<?xml version="1.0"?><root xmlns="urn:schemas-upnp-org:device-1-0">'
            "<device><serviceList><service>"
            "<serviceType>urn:schemas-upnp-org:service:WANIPConnection:1</serviceType>"
            "<controlURL>/ctl</controlURL>"
            "</service></serviceList></device></root>"
        )

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        action = str(self.headers.get("SOAPACTION") or "")
        FakeIGD.calls.append((action, raw.decode("utf-8", "replace")))
        if "GetExternalIPAddress" in action:
            self._send(
                '<?xml version="1.0"?><s:Envelope '
                'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                "<u:GetExternalIPAddressResponse "
                'xmlns:u="urn:schemas-upnp-org:service:WANIPConnection:1">'
                "<NewExternalIPAddress>203.0.113.9</NewExternalIPAddress>"
                "</u:GetExternalIPAddressResponse></s:Body></s:Envelope>"
            )
        else:
            self._send(
                '<?xml version="1.0"?><s:Envelope '
                'xmlns:s="http://schemas.xmlsoap.org/soap/envelope/"><s:Body>'
                "</s:Body></s:Envelope>"
            )


async def reach_checks() -> None:
    print("reach: LAN candidates, firewall allow, router mapping")
    from unittest import mock

    from finet.network import drop_manager as dm
    from finet.network import natmap

    FakeIGD.calls = []
    igd = ThreadingHTTPServer(("127.0.0.1", 0), FakeIGD)
    threading.Thread(target=igd.serve_forever, daemon=True).start()
    location = f"http://127.0.0.1:{igd.server_address[1]}/dev.xml"
    try:
        with mock.patch.object(natmap, "discover_igd", return_value=location):
            mapping = natmap.map_port(40000, "203.0.113.9")
        check(mapping is not None and mapping[2] == "203.0.113.9" and mapping[3] == 40000,
              "UPnP forwards the drop port and publishes the public address",
              str(mapping))
        added = [body for action, body in FakeIGD.calls if "AddPortMapping" in action]
        check(any("<NewInternalPort>40000</NewInternalPort>" in body for body in added),
              "the mapping points at the local web port")
        with mock.patch.object(natmap, "discover_igd", return_value=location):
            cgnat = natmap.map_port(40000, "198.51.100.7")
        check(cgnat is None, "a CGNAT uplink is refused instead of promising reach")
        natmap.unmap_port(mapping)
        check(any("DeletePortMapping" in action for action, _ in FakeIGD.calls),
              "the lease is released when the socket closes")
        check(natmap._parse(b'<!DOCTYPE r [<!ENTITY x "y">]><r/>') is None,
              "router XML carrying a DTD is refused")
    finally:
        igd.shutdown()
        igd.server_close()

    with mock.patch.object(webshare.sys, "platform", "win32"), \
            mock.patch.object(webshare.subprocess, "run") as run:
        run.return_value = types.SimpleNamespace(returncode=0)
        check(webshare.firewall_rule(41234, True),
              "Windows gets an inbound allow for the drop port")
        args = run.call_args[0][0]
        check("localport=41234" in args and "profile=any" in args
              and "dir=in" in args and "action=allow" in args,
              "the rule is one inbound TCP port, on any profile", str(args))
        check("private,domain" not in str(args),
              "Public Wi-Fi is covered too: a Private-only rule matches nothing "
              "on a network Windows marked as Public")
        webshare.firewall_rule(41234, False)
        check("delete" in run.call_args[0][0],
              "the rule is deleted again when the server stops")

    # ── the web endpoint itself: who may ask, and what it answers ───────────
    handler = webshare._ShareHandler
    fake = object.__new__(handler)

    class _Headers(dict):
        def get(self, key, default=""):
            return dict.get(self, key.lower(), default)

    def host_of(value: str) -> bool:
        fake.headers = _Headers({"host": value})
        return handler._host_allowed(fake)

    check(host_of("192.168.1.5:9410"), "a LAN address may open a share")
    check(host_of("203.0.113.9:41234"), "so may a forwarded public address")
    check(host_of("localhost:9410") and host_of("[::1]:9410"),
          "and loopback, for the sender's own self-check")
    check(not host_of("evil.example:9410"),
          "a DNS name is refused: that is a DNS-rebinding attempt",
          "Host is the only thing that says which name the browser dialled")

    # ── NAT-PMP: the protocol the ISPs' own routers speak ───────────────────
    natpmp_requests: list = []

    def fake_natpmp(host, payload, expect, timeout=1.0):
        """Answer the way a NAT-PMP gateway would, and record the request."""
        natpmp_requests.append((host, payload))
        if payload[1] == 0:  # public address
            return bytes((0, 128, 0, 0, 0, 0, 0, 0)) + socket.inet_aton("203.0.113.9")
        if payload[1] == 2:  # map TCP
            return bytes((0, 130, 0, 0, 0, 0, 0, 0)) + payload[4:6] + payload[6:8] + payload[8:12]
        return None

    with mock.patch.object(natmap, "discover_igd", return_value=None), \
            mock.patch.object(natmap, "_gateway_candidates", return_value=["192.168.1.1"]), \
            mock.patch.object(natmap, "_natpmp_request", side_effect=fake_natpmp):
        mapped = natmap.map_port(40000, "203.0.113.9")
    check(mapped is not None and mapped[2] == "203.0.113.9" and mapped[3] == 40000,
          "NAT-PMP forwards the port when no UPnP router answers", str(mapped))
    map_requests = [payload for _host, payload in natpmp_requests if payload[1] == 2]
    check(bool(map_requests) and map_requests[0][:4] == bytes((0, 2, 0, 0)),
          "the NAT-PMP request is a TCP mapping, not UDP")
    check(bool(map_requests) and int.from_bytes(map_requests[0][4:6], "big") == 40000,
          "it maps exactly the local web port")
    check(bool(map_requests) and int.from_bytes(map_requests[0][8:12], "big") <= 3600,
          "and it expires: a permanent hole is never requested")

    natpmp_requests.clear()
    with mock.patch.object(natmap, "discover_igd", return_value=None), \
            mock.patch.object(natmap, "_gateway_candidates", return_value=["192.168.1.1"]), \
            mock.patch.object(natmap, "_natpmp_request", side_effect=fake_natpmp):
        cgnat_pmp = natmap.map_port(40000, "198.51.100.7")
    check(cgnat_pmp is None, "NAT-PMP also refuses a CGNAT uplink")

    ev = events()
    sender = make_sender(ev)
    try:
        # Hermetic adapter catalogue: one real Wi-Fi card, one VPN tunnel,
        # one default-route tunnel and one VMware host-only switch — the mix
        # that used to hand the QR to the virtual adapter.
        fake = (
            netif.Adapter("192.168.77.5", "Wi-Fi", "Realtek Wireless Adapter", "192.168.77.1"),
            netif.Adapter("10.8.0.2", "Corp VPN", "Contoso Tunnel Adapter", "10.8.0.1"),
            netif.Adapter("172.18.0.1", "happ-tun", "sing-tun Tunnel", "172.18.0.2"),
            netif.Adapter("192.168.44.1", "VMware Network Adapter VMnet8",
                          "VMware Virtual Ethernet Adapter for VMnet8", ""),
        )
        infos = [(2, 1, 6, "", ("10.8.0.2", 0)), (2, 1, 6, "", ("192.168.77.5", 0))]
        with mock.patch.object(netif, "adapters", return_value=fake), \
                mock.patch.object(dm.socket, "getaddrinfo", return_value=infos):
            hosts = sender._web_hosts()
        check(hosts and hosts[0] == "192.168.77.5",
              "the Wi-Fi subnet wins the QR over other adapters", str(hosts))
        check("10.8.0.2" in hosts, "every local IPv4 stays a candidate")

        virtual = [(2, 1, 6, "", ("172.18.0.1", 0)), (2, 1, 6, "", ("192.168.77.5", 0))]
        with mock.patch.object(sender, "_endpoints",
                               return_value=[["203.0.113.9", 45001], ["172.18.0.1", 45001]]), \
                mock.patch.object(netif, "adapters", return_value=fake), \
                mock.patch.object(dm, "_default_route_host", return_value="172.18.0.1"), \
                mock.patch.object(dm.socket, "getaddrinfo", return_value=virtual):
            hosts = sender._web_hosts()
        check(hosts and hosts[0] == "192.168.77.5",
              "a virtual adapter owning the default route loses to Wi-Fi", str(hosts))

        # The very failure that kept drop links working on the creator's
        # machine only: the default route and enumeration order both point at
        # a VMware host-only switch, and the real LAN card must still win.
        vm = (
            netif.Adapter("192.168.1.40", "Ethernet",
                          "Realtek Gaming 2.5GbE Family Controller", "192.168.1.1"),
            netif.Adapter("192.168.44.1", "VMware Network Adapter VMnet8",
                          "VMware Virtual Ethernet Adapter for VMnet8", ""),
        )
        vm_infos = [(2, 1, 6, "", ("192.168.44.1", 0)), (2, 1, 6, "", ("192.168.1.40", 0))]
        with mock.patch.object(sender.node, "_own_tcp_endpoints",
                               return_value=[("192.168.44.1", 45001), ("192.168.1.40", 45001)]), \
                mock.patch.object(netif, "adapters", return_value=vm), \
                mock.patch.object(dm, "_default_route_host", return_value="192.168.44.1"), \
                mock.patch.object(dm.socket, "getaddrinfo", return_value=vm_infos):
            hosts = sender._web_hosts()
            code_hosts = [host for host, _port in sender._endpoints()]
        check(hosts and hosts[0] == "192.168.1.40",
              "the real LAN card beats a VMware host-only switch even when the "
              "default route and the enumeration order favour the virtual one",
              str(hosts))
        check(code_hosts and "192.168.1.40" in code_hosts
              and code_hosts.index("192.168.1.40") < code_hosts.index("192.168.44.1"),
              "the drop code names the real LAN address before the virtual switch",
              str(code_hosts))

        with mock.patch.object(webshare, "firewall_rule", return_value=False), \
                mock.patch.object(webshare.natmap, "map_port",
                                  return_value=("http://127.0.0.1:1/ctl", "svc",
                                                "203.0.113.9", 40000)) as mp:
            first = await sender.share_text("wan hello", name="wan")
            for _ in range(80):
                if any(e.get("wan_url") for e in ev["shared"]):
                    break
                await asyncio.sleep(0.05)
            republished = [e for e in ev["shared"] if e.get("wan_url")]
            check(bool(republished), "a successful mapping republishes the share")
            if republished:
                token = str(first["url"]).rsplit("/s/", 1)[1]
                check(republished[-1]["wan_url"] == f"https://203.0.113.9:40000/s/{token}",
                      "the WAN link carries the same one-time token",
                      republished[-1]["wan_url"])
            second = await sender.share_text("again", name="wan2")
            check(bool(second.get("wan_url")) and mp.call_count == 1,
                  "later offers reuse the mapping without a second SSDP sweep")

        # A router that missed the first sweep must not poison every later
        # link: the failed attempt used to latch for the whole server life.
        ev2 = events()
        retry_sender = make_sender(ev2)
        try:
            with mock.patch.object(webshare, "firewall_rule", return_value=False), \
                    mock.patch.object(webshare.natmap, "map_port", return_value=None):
                missed = await retry_sender.share_text("no router", name="lan-only")
                for _ in range(80):
                    if any(e.get("wan_ok") is False for e in ev2["shared"]):
                        break
                    await asyncio.sleep(0.05)
            check(bool(missed.get("url")) and not missed.get("wan_url"),
                  "without a router the link stays LAN-only", str(missed.get("url")))
            check(any(e.get("wan_ok") is False for e in ev2["shared"]),
                  "and the share reports that the router did not forward the port")
            with mock.patch.object(webshare, "firewall_rule", return_value=False), \
                    mock.patch.object(webshare.natmap, "map_port",
                                      return_value=("http://127.0.0.1:1/ctl", "svc",
                                                    "203.0.113.9", 40001)) as retried:
                await retry_sender.share_text("router back", name="wan-back")
                for _ in range(80):
                    if any(e.get("wan_url") for e in ev2["shared"]):
                        break
                    await asyncio.sleep(0.05)
                back = [e for e in ev2["shared"] if e.get("wan_url")]
                wan = str(back[-1]["wan_url"]) if back else ""
                check(retried.call_count >= 1 and "40001" in wan,
                      "the next share retries the router and gets a WAN link",
                      f"calls={retried.call_count} url={wan}")
        finally:
            await retry_sender.stop()
    finally:
        await sender.stop()


def single_file_checks() -> None:
    print("one module, one HTML document")
    html = webshare.SHARE_HTML
    check("<!doctype html>" in html.lower() and "</html>" in html.lower(),
          "the whole interface is a single HTML document")
    check(html.count("<script src=") == 1, "only the Tailwind CDN is an external script")
    check("rounded" in html or "border-radius" in html, "cards are rounded")
    check(":hover" in html, "buttons animate on hover")
    module_dir = Path(webshare.__file__).parent
    check(not (module_dir / "templates").exists(),
          "no template folder was created next to the product")


def main() -> int:
    from unittest import mock

    # The product now offers the elevated firewall prompt in the background
    # when a share's link would be unreachable from other devices.  Tests must
    # never raise a real UAC dialog: the L escalation stays mocked for the
    # whole run (individual checks mock it again where they assert on it).
    mock.patch.object(webshare, "allow_port_inbound", return_value=False).start()

    with tempfile.TemporaryDirectory(prefix="finet-drop-web-test-") as raw:
        tmp = Path(raw)
        with mock.patch.object(webshare, "firewall_rule", return_value=False):
            asyncio.run(publish_checks(tmp))
            asyncio.run(text_folder_checks(tmp))
            asyncio.run(lifecycle_checks(tmp))
            asyncio.run(one_time_guards_checks(tmp))
            asyncio.run(app_path_checks(tmp))
            asyncio.run(external_device_checks(tmp))
            asyncio.run(fallback_checks(tmp))
    firewall_checks()
    ui_checks()
    asyncio.run(reach_checks())
    single_file_checks()
    print(f"{checks - failed}/{checks} checks passed")
    print("RESULT: PASS" if not failed else "RESULT: FAIL")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())