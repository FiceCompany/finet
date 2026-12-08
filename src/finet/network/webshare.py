"""Fi.Drop web handover: the QR opens a page, the phone gets the payload.

The app-to-app code stays encrypted and one-time; this module adds the bridge
a phone camera can actually use.  Each shared offer also gets a token URL on a
small local HTTP server, and the QR encodes that URL.  Scanning it opens a
single self-contained page (Tailwind + Inter from CDN, flat dark editorial
surface) where the receiver downloads the file, the folder archive or the
note — no Fi.Net install, no account.

Everything lives in this one module: the server, the token registry and the
whole HTML document as a string, so no extra folders or template files appear
next to the product.  The page degrades gracefully: if the CDNs are unreachable
(the phone may be on a LAN with no internet) an inline fallback stylesheet
keeps it dark, readable and fully functional.

A web delivery spends the drop exactly like an app delivery: once the bytes
have left, the offer is consumed, the temporary folder archive is deleted and
the page turns into its "used" state.
"""
from __future__ import annotations

import asyncio
import datetime
import hashlib
import ipaddress
import json
import logging
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Set, Tuple
from urllib.parse import quote, urlparse

import urllib.request

from finet.network import fw, natmap
from finet.network.protocols import drop as drop_proto

logger = logging.getLogger("finet.drop_web")


def firewall_rule(port: int, add: bool) -> bool:
    """Let the LAN reach the drop port: Windows blocks unsolicited inbound.

    The rule is scoped to this exact port — one TCP port, inbound only — and is
    inert when no socket listens.  ``profile=any`` is deliberate: Windows
    labels unfamiliar Wi-Fi as Public, and a Private-only rule then matches
    nothing at all, which is how a link ends up working on the sender's own
    machine and nowhere else.  Without elevation netsh refuses; the UI then
    offers the elevated retry instead of pretending the link works.
    """
    if sys.platform != "win32":
        return False
    name = f"Fi.Drop web {port}"
    if add:
        args = [
            "netsh", "advfirewall", "firewall", "add", "rule", f"name={name}",
            "dir=in", "action=allow", "protocol=TCP", f"localport={port}",
            # Public is included on purpose: Windows marks a strange Wi-Fi
            # network as Public, and a Private-only rule then silently does
            # nothing — which is exactly "the link opens on this PC only".
            "profile=any",
        ]
    else:
        args = ["netsh", "advfirewall", "firewall", "delete", "rule", f"name={name}"]
    try:
        done = subprocess.run(args, capture_output=True, timeout=5)
        if done.returncode == 0:
            return True
    except Exception:
        logger.debug("drop web: firewall rule unchanged", exc_info=True)
        return False
    if not add:
        # The delete could not run (no elevation).  A rule that exists is a
        # best effort to remove anyway: the port stops listening either way.
        return False
    # ``add`` needs elevation, which a plain run never has.  Before asking the
    # user for a UAC prompt, look at what is *already* there: reading rules
    # needs no elevation, and a rule left by an elevated run of an older build
    # may be exactly the stale "Domain, Private" variant that matches nothing
    # on a Public network — only a rule covering every profile counts.
    return firewall_rule_active(port)


def firewall_rule_active(port: int) -> bool:
    """True when an inbound TCP allow for this port exists on every profile.

    The check runs through PowerShell so its keys (``Enabled``, ``Action``,
    ``Profile``) do not depend on the OS language, unlike ``netsh`` output
    whose text varies.  A Private-or-Domain-only rule is reported as *not*
    active: on the Public network an unfamiliar Wi-Fi becomes, it matches
    nothing — the exact failure that made a share link work on the sender's
    own machine only.
    """
    if sys.platform != "win32":
        return False
    name = f"Fi.Drop web {port}"
    ps = (
        "$ErrorActionPreference='SilentlyContinue';"
        f"$rules=Get-NetFirewallRule -DisplayName '{name}';"
        f"foreach($x in $rules){{"
        f" if($x.Enabled -ne 'True' -or $x.Action -ne 'Allow' -or $x.Direction -ne 'Inbound'){{continue}}"
        f" $ports=(Get-NetFirewallPortFilter -AssociatedNetFirewallRule $x).LocalPort;"
        f" if(@($ports) -notcontains {int(port)}){{continue}}"
        f" $prof=[string]$x.Profile;"
        f" if($prof -match 'Any'){{exit 0}}"
        f" if($prof -match 'Domain' -and $prof -match 'Private' -and $prof -match 'Public'){{exit 0}}"
        f"}}"
        "exit 1"
    )
    try:
        done = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
            capture_output=True, timeout=20,
        )
        return done.returncode == 0
    except Exception:
        logger.debug("drop web: cannot inspect the firewall rule", exc_info=True)
        return False


def allow_port_inbound(port: int) -> bool:
    """Let other devices reach ``port``, with at most one UAC prompt.

    One owner for the rules: ``finet.network.fw`` creates the
    "Fi.Net TCP <port>" rules at startup and *repairs* them instead of adding
    copies.  A rule left by an older build under the "Fi.Drop web <port>" name
    is still honoured, and only a port the probe reports as shut reaches the
    elevated repair.
    """
    port = int(port or 0)
    if not 1 <= port <= 65535:
        return False
    # One owner for the rules: ``fw`` knows the "Fi.Net TCP <port>" rules the
    # app creates at startup and repairs them instead of adding a copy.  The
    # legacy "Fi.Drop web <port>" name is still honoured for older installs.
    if fw.port_allowed(port, "TCP"):
        return True
    if firewall_rule_active(port):
        return True
    if sys.platform != "win32":
        return False
    if fw.ensure_port(port, "TCP"):
        return True
    return firewall_rule_active(port)


#: How long a spent/expired token keeps answering with its state page, so a
#: phone that reloads after the download sees "received" instead of a dead
#: socket.  After that the record is purged and the server may stop.
_REVOKED_GRACE = 600.0

_TOKEN_RE = re.compile(r"/s/([A-Za-z0-9_-]{8,64})(?:/(state|payload))?/?$")

#: The whole receiver interface: one HTML document, no external assets beyond
#: the two CDNs.  ``@@BASE@@`` is replaced with ``/s/<token>`` before serving.
SHARE_HTML = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0a0a0c">
<meta name="robots" content="noindex, nofollow">
<title>Fi.Drop</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%23ededf0'/%3E%3Cpath d='M32 14v26m0 0l-11-11m11 11l11-11M18 48h28' stroke='%230a0a0c' stroke-width='5' fill='none' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<script src="https://cdn.tailwindcss.com/3.4.16"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap" rel="stylesheet">
<script>
  if (window.tailwind) {
    tailwind.config = {
      theme: { extend: {
        fontFamily: { sans: ['Inter', 'Segoe UI', 'system-ui', 'sans-serif'] },
        colors: { ink: '#0a0a0c', signal: '#22d3ee' }
      } }
    };
  }
</script>
<style>
  :root {
    --ink: #0a0a0c;
    --surface: #101013;
    --inset: #0c0c0f;
    --text: #ededf0;
    --muted: #8f8f98;
    --faint: #63636b;
    --edge: rgba(255, 255, 255, 0.09);
    --edge2: rgba(255, 255, 255, 0.16);
    --signal: #22d3ee;
    --ok: #4ade80;
    --warn: #fbbf24;
    --bad: #f87171;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  html, body { min-height: 100%; }
  body {
    background: var(--ink);
    color: var(--text);
    font-family: 'Inter', 'Segoe UI', system-ui, -apple-system, sans-serif;
    -webkit-font-smoothing: antialiased;
    overflow-x: hidden;
  }
  ::selection { background: rgba(34, 211, 238, 0.30); }
  ::-webkit-scrollbar { width: 8px; height: 8px; }
  ::-webkit-scrollbar-track { background: transparent; }
  ::-webkit-scrollbar-thumb { background: rgba(255, 255, 255, 0.14); border-radius: 4px; }
  ::-webkit-scrollbar-thumb:hover { background: rgba(255, 255, 255, 0.26); }

  /* ── layout: one flat card, read as a transfer manifest ──────────────── */
  .stage { min-height: 100vh; min-height: 100dvh; display: flex; flex-direction: column;
    align-items: center; justify-content: center; padding: 32px 18px; gap: 14px; }
  .card {
    position: relative; width: 100%; max-width: 440px; overflow: hidden;
    background: var(--surface);
    border: 1px solid var(--edge);
    border-radius: 14px;
    padding: 26px 26px 22px;
    box-shadow: 0 24px 70px rgba(0, 0, 0, 0.5);
    animation: enter 0.32s cubic-bezier(0.2, 0.7, 0.3, 1) both;
  }
  @keyframes enter { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: none; } }
  .life { position: absolute; top: 0; left: 0; height: 2px; width: 0;
    background: var(--signal); transition: width 1s linear; }

  .brand { display: flex; align-items: center; justify-content: space-between; margin-bottom: 24px; }
  .wordmark { display: flex; align-items: center; gap: 9px; font-weight: 650; font-size: 15px;
    letter-spacing: -0.01em; color: var(--text); }
  .wordmark .mark { width: 22px; height: 22px; border-radius: 6px; background: var(--text); color: var(--ink);
    display: inline-flex; align-items: center; justify-content: center; }
  .wordmark .mark svg { width: 13px; height: 13px; }
  .pill { font-size: 10px; font-weight: 600; letter-spacing: 0.14em; text-transform: uppercase;
    color: var(--muted); border: 1px solid var(--edge); border-radius: 999px; padding: 4px 10px;
    white-space: nowrap; }

  .kind { display: flex; align-items: center; gap: 8px; margin-bottom: 10px;
    color: var(--muted); font-size: 11px; font-weight: 600; letter-spacing: 0.14em; text-transform: uppercase; }
  .kind svg { width: 15px; height: 15px; flex: none; }
  h1 { font-size: 22px; font-weight: 650; letter-spacing: -0.02em; line-height: 1.25; overflow-wrap: anywhere; }
  .sub { margin-top: 8px; color: var(--muted); font-size: 13.5px; line-height: 1.6; }

  .manifest { margin-top: 18px; border-top: 1px solid var(--edge); }
  .manifest .row { display: flex; justify-content: space-between; align-items: baseline; gap: 14px;
    padding: 9px 2px; border-bottom: 1px solid var(--edge); }
  .manifest dt { color: var(--muted); font-size: 12.5px; flex: none; }
  .manifest dd { font-size: 13px; font-weight: 550; font-variant-numeric: tabular-nums;
    text-align: right; overflow-wrap: anywhere; }
  .manifest dd.time { color: var(--signal); }

  .note { margin-top: 16px; padding: 12px 14px; border-radius: 10px; max-height: 200px; overflow-y: auto;
    background: var(--inset); border: 1px solid var(--edge);
    font-family: ui-monospace, 'Cascadia Mono', 'Consolas', monospace;
    font-size: 12.5px; line-height: 1.65; white-space: pre-wrap; overflow-wrap: anywhere; color: #d6d7db; }

  .btn { display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%;
    margin-top: 18px; padding: 12px 18px; border: none; border-radius: 10px; cursor: pointer;
    font-family: inherit; font-size: 14px; font-weight: 600; letter-spacing: -0.01em;
    color: var(--ink); background: var(--text);
    transition: background 0.15s ease, border-color 0.15s ease, transform 0.12s ease; }
  .btn:hover { background: #ffffff; }
  .btn:active { transform: translateY(1px); }
  .btn:disabled { opacity: 0.6; cursor: default; transform: none; }
  .btn svg { width: 16px; height: 16px; flex: none; }
  .btn.ghost { margin-top: 8px; background: transparent; color: var(--text);
    border: 1px solid var(--edge); font-weight: 550; }
  .btn.ghost:hover { background: rgba(255, 255, 255, 0.05); border-color: var(--edge2); }
  .btn:focus-visible { outline: 2px solid var(--signal); outline-offset: 2px; }
  .spin { width: 16px; height: 16px; flex: none; border-radius: 50%;
    border: 2px solid rgba(10, 10, 12, 0.25); border-top-color: var(--ink); animation: rot 0.7s linear infinite; }
  .spin.light { border-color: rgba(255, 255, 255, 0.18); border-top-color: var(--signal); }
  @keyframes rot { to { transform: rotate(360deg); } }
  .boot { display: flex; align-items: center; gap: 10px; padding: 6px 0; }
  .boot .sub { margin-top: 0; }

  .state-icon { width: 42px; height: 42px; border: 1px solid var(--edge); border-radius: 10px;
    display: flex; align-items: center; justify-content: center; margin-bottom: 14px; }
  .state-icon svg { width: 20px; height: 20px; }
  .state-icon.ok { border-color: rgba(74, 222, 128, 0.35); }
  .state-icon.warn { border-color: rgba(251, 191, 36, 0.35); }
  .state-icon.bad { border-color: rgba(248, 113, 113, 0.35); }

  .once { margin-top: 14px; color: var(--faint); font-size: 12px; line-height: 1.55; }
  .foot { display: flex; align-items: center; justify-content: center; gap: 7px;
    color: var(--faint); font-size: 11.5px; font-weight: 500; }
  .foot svg { width: 12px; height: 12px; }
  .hint { margin-top: 14px; text-align: center; color: var(--faint); font-size: 12px; line-height: 1.5; }
  .toast { position: fixed; left: 50%; bottom: 24px; transform: translateX(-50%) translateY(12px);
    background: var(--surface); border: 1px solid rgba(74, 222, 128, 0.35); color: var(--ok);
    padding: 9px 16px; border-radius: 10px; font-size: 13px; font-weight: 600;
    opacity: 0; pointer-events: none; transition: opacity 0.22s, transform 0.22s; z-index: 50; }
  .toast.show { opacity: 1; transform: translateX(-50%) translateY(0); }
  .hidden { display: none !important; }
  @media (prefers-reduced-motion: reduce) { .card { animation: none; } .life { transition: none; } }

  /* ── offline fallback: the CDNs may be unreachable on a bare LAN ─────── */
  .no-tw .stage { min-height: 100vh; display: flex; flex-direction: column; align-items: center; justify-content: center; padding: 32px 18px; gap: 14px; }
  .no-tw .card { width: 100%; max-width: 440px; padding: 26px 26px 22px; }
  .no-tw .brand { display: flex; align-items: center; justify-content: space-between; margin-bottom: 24px; }
  .no-tw .wordmark { display: flex; align-items: center; gap: 9px; font-weight: 650; font-size: 15px; }
  .no-tw .kind { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
  .no-tw .manifest .row { display: flex; justify-content: space-between; align-items: baseline; gap: 14px; padding: 9px 2px; }
  .no-tw .btn { display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%; margin-top: 18px; padding: 12px 18px; }
  .no-tw .boot { display: flex; align-items: center; gap: 10px; }
  .no-tw .state-icon { display: flex; align-items: center; justify-content: center; }
  .no-tw .foot { display: flex; align-items: center; justify-content: center; gap: 7px; }
</style>
</head>
<body class="antialiased">
  <main class="stage relative z-10 mx-auto">
    <section class="card w-full" id="card">
      <div class="life" id="life" aria-hidden="true"></div>
      <header class="brand flex items-center justify-between">
        <div class="wordmark flex items-center gap-2 select-none">
          <span class="mark"><svg viewBox="0 0 24 24" fill="none"><path d="M12 4v11m0 0l-4.5-4.5M12 15l4.5-4.5M5 19h14" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/></svg></span>
          <span>Fi.Drop</span>
        </div>
        <span class="pill shrink-0" id="pill">one-time</span>
      </header>
      <div id="body">
        <div class="boot"><span class="spin light"></span><p class="sub" id="loading">…</p></div>
      </div>
      <p class="hint text-center" id="hint"></p>
    </section>
    <footer class="foot select-none">
      <svg viewBox="0 0 24 24" fill="none"><path d="M12 3l7 3v5c0 4.5-3 8.5-7 10-4-1.5-7-5.5-7-10V6l7-3z" stroke="currentColor" stroke-width="1.8" stroke-linejoin="round"/></svg>
      <span>Fi.Net · Fice Company</span>
    </footer>
  </main>
  <div class="toast" id="toast"></div>

<script>
(function () {
  "use strict";
  if (!window.tailwind) document.documentElement.classList.add("no-tw");
  var BASE = "@@BASE@@";
  var RU = {
    loading: "Открываем передачу…", pill: "одноразово",
    file: "Файл", folder: "Папка · ZIP", text: "Текст",
    size: "Размер", fromLabel: "От", valid: "Действует ещё",
    download: "Скачать", downloadText: "Скачать .txt", downloading: "Получение…",
    copy: "Скопировать текст", copied: "Скопировано",
    once: "Одноразовая ссылка: после получения она закроется навсегда.",
    lan: "Передача идёт напрямую из локальной сети отправителя.",
    usedTitle: "Готово — получено", usedSub: "Эта ссылка уже использована и закрыта. Попросите отправителя создать новую передачу.",
    expiredTitle: "Ссылка истекла", expiredSub: "Время передачи вышло. Попросите отправителя поделиться заново.",
    cancelledTitle: "Передача отменена", cancelledSub: "Отправитель отменил эту передачу.",
    missingTitle: "Ссылка не найдена", missingSub: "Передача уже закрыта или ссылка скопирована не полностью.",
    offlineTitle: "Нет связи с отправителем", offlineSub: "Не удалось открыть передачу. Проверьте, что телефон в той же Wi-Fi сети, и попробуйте ещё раз.",
    retry: "Попробовать снова", bytes: "Б", kb: "КБ", mb: "МБ", gb: "ГБ"
  };
  var EN = {
    loading: "Opening the drop…", pill: "one-time",
    file: "File", folder: "Folder · ZIP", text: "Text",
    size: "Size", fromLabel: "From", valid: "Closes in",
    download: "Download", downloadText: "Download .txt", downloading: "Receiving…",
    copy: "Copy text", copied: "Copied",
    once: "One-time link: it closes for good once received.",
    lan: "The transfer comes straight from the sender's local network.",
    usedTitle: "Done — received", usedSub: "This link has been used and is now closed. Ask the sender for a new drop.",
    expiredTitle: "Link expired", expiredSub: "The drop ran out of time. Ask the sender to share again.",
    cancelledTitle: "Drop cancelled", cancelledSub: "The sender cancelled this drop.",
    missingTitle: "Link not found", missingSub: "The drop is already closed, or the link was copied incompletely.",
    offlineTitle: "Sender unreachable", offlineSub: "Could not open the drop. Make sure the phone is on the same Wi-Fi network and try again.",
    retry: "Try again", bytes: "B", kb: "KB", mb: "MB", gb: "GB"
  };
  var L = (navigator.language || "ru").toLowerCase().indexOf("ru") === 0 ? RU : EN;
  document.documentElement.lang = L === RU ? "ru" : "en";
  document.getElementById("loading").textContent = L.loading;
  document.getElementById("pill").textContent = L.pill;
  document.getElementById("hint").textContent = L.lan;

  var ICONS = {
    f: '<svg viewBox="0 0 24 24" fill="none"><path d="M14 3H7a2 2 0 00-2 2v14a2 2 0 002 2h10a2 2 0 002-2V8l-5-5z" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><path d="M14 3v5h5" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><path d="M12 11v6m0 0l-2.5-2.5M12 17l2.5-2.5" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    d: '<svg viewBox="0 0 24 24" fill="none"><path d="M3 7a2 2 0 012-2h4l2 2h8a2 2 0 012 2v8a2 2 0 01-2 2H5a2 2 0 01-2-2V7z" stroke="currentColor" stroke-width="1.7" stroke-linejoin="round"/><path d="M12 10.5v5m0 0l-2.2-2.2M12 15.5l2.2-2.2" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    x: '<svg viewBox="0 0 24 24" fill="none"><path d="M4 5h16M4 10h16M4 15h10M4 20h7" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"/></svg>',
    ok: '<svg viewBox="0 0 24 24" fill="none"><path d="M4.5 12.5l5 5 10-11" stroke="#4ade80" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    bad: '<svg viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="8.5" stroke="#f87171" stroke-width="1.8"/><path d="M9 9l6 6m0-6l-6 6" stroke="#f87171" stroke-width="1.8" stroke-linecap="round"/></svg>',
    warn: '<svg viewBox="0 0 24 24" fill="none"><circle cx="12" cy="12" r="8.5" stroke="#fbbf24" stroke-width="1.8"/><path d="M12 7.5V13m0 3.4v.1" stroke="#fbbf24" stroke-width="2" stroke-linecap="round"/></svg>',
    down: '<svg viewBox="0 0 24 24" fill="none"><path d="M12 4v11m0 0l-4.5-4.5M12 15l4.5-4.5M5 19h14" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"/></svg>',
    copy: '<svg viewBox="0 0 24 24" fill="none"><rect x="9" y="9" width="11" height="11" rx="2.5" stroke="currentColor" stroke-width="1.9"/><path d="M5 15V6a2 2 0 012-2h9" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"/></svg>'
  };

  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return { "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c];
    });
  }
  function human(n) {
    n = Number(n) || 0;
    if (n < 1024) return n + " " + L.bytes;
    var units = [L.kb, L.mb, L.gb], v = n / 1024, i = 0;
    while (v >= 1024 && i < units.length - 1) { v /= 1024; i++; }
    return v.toFixed(v >= 100 ? 0 : 1) + " " + units[i];
  }
  function toast(msg) {
    var t = document.getElementById("toast");
    t.textContent = msg; t.classList.add("show");
    setTimeout(function () { t.classList.remove("show"); }, 1800);
  }
  function copyText(text) {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      navigator.clipboard.writeText(text).then(function () { toast(L.copied); }, function () { legacyCopy(text); });
    } else { legacyCopy(text); }
  }
  function legacyCopy(text) {
    var ta = document.createElement("textarea");
    ta.value = text; ta.style.position = "fixed"; ta.style.opacity = "0";
    document.body.appendChild(ta); ta.select();
    try { document.execCommand("copy"); toast(L.copied); } catch (e) {}
    document.body.removeChild(ta);
  }

  var countdownTimer = null, pollTimer = null, currentState = null;

  function stopTimers() {
    if (countdownTimer) { clearInterval(countdownTimer); countdownTimer = null; }
    if (pollTimer) { clearInterval(pollTimer); pollTimer = null; }
  }

  function dead(kind, title, sub, retry) {
    stopTimers();
    var cls = kind === "used" ? "ok" : (kind === "expired" ? "warn" : "bad");
    var icon = kind === "used" ? ICONS.ok : (kind === "expired" ? ICONS.warn : ICONS.bad);
    var html = '<div class="state-icon ' + cls + '">' + icon + '</div>' +
      '<h1>' + esc(title) + '</h1><p class="sub">' + esc(sub) + '</p>';
    if (retry) html += '<button class="btn ghost" id="retry">' + esc(L.retry) + '</button>';
    document.getElementById("body").innerHTML = html;
    document.getElementById("pill").textContent = L.pill;
    document.getElementById("life").style.width = "0";
    if (retry) document.getElementById("retry").addEventListener("click", load);
  }

  function startCountdown(expires) {
    var chip = document.getElementById("countdown");
    var life = document.getElementById("life");
    if (!chip) return;
    var total = Math.max(1, expires - Date.now() / 1000);
    function tick() {
      var left = Math.max(0, Math.floor(expires - Date.now() / 1000));
      if (left <= 0) { stopTimers(); load(); return; }
      var m = Math.floor(left / 60), s = left % 60;
      chip.textContent = m + ":" + (s < 10 ? "0" : "") + s;
      if (life) life.style.width = (left / total * 100).toFixed(2) + "%";
    }
    tick();
    countdownTimer = setInterval(tick, 1000);
  }

  function renderReady(s) {
    var kind = s.kind === "d" ? "d" : (s.kind === "x" ? "x" : "f");
    var kindLabel = kind === "d" ? L.folder : (kind === "x" ? L.text : L.file);
    var name = s.name || "drop";
    function row(label, value) {
      return '<div class="row"><dt>' + esc(label) + '</dt><dd>' + esc(value) + '</dd></div>';
    }
    var html = '<p class="kind">' + ICONS[kind] + '<span>' + esc(kindLabel) + '</span></p>' +
      '<h1 title="' + esc(name) + '">' + esc(name) + '</h1>' +
      '<dl class="manifest">' +
        row(L.size, human(s.size)) +
        (s.from ? row(L.fromLabel, s.from) : '') +
        '<div class="row"><dt>' + esc(L.valid) + '</dt><dd class="time" id="countdown"></dd></div>' +
      '</dl>';
    if (kind === "x" && s.text) {
      html += '<div class="note" id="note">' + esc(s.text) + '</div>' +
        '<button class="btn ghost" id="copy">' + ICONS.copy + '<span>' + esc(L.copy) + '</span></button>';
    }
    html += '<a class="btn" id="dl" href="' + BASE + '/payload" download>' + ICONS.down +
      '<span>' + esc(kind === "x" ? L.downloadText : L.download) + '</span></a>' +
      '<p class="once">' + esc(L.once) + '</p>';
    document.getElementById("body").innerHTML = html;
    document.getElementById("hint").textContent = "";
    if (kind === "x" && s.text) {
      document.getElementById("copy").addEventListener("click", function () { copyText(s.text); });
    }
    startCountdown(Number(s.expires) || 0);
    document.getElementById("dl").addEventListener("click", function () {
      var btn = this;
      btn.innerHTML = '<span class="spin"></span><span>' + esc(L.downloading) + '</span>';
      btn.style.pointerEvents = "none";
      pollTimer = setInterval(function () {
        fetchState().then(function (st) {
          if (st.state === "used") { stopTimers(); render(st); }
          else if (st.state !== "ready") { stopTimers(); render(st); }
        });
      }, 1200);
    });
  }

  function render(s) {
    currentState = s.state;
    if (s.state === "ready") { renderReady(s); return; }
    if (s.state === "used") { dead("used", L.usedTitle, L.usedSub, false); return; }
    if (s.state === "expired") { dead("expired", L.expiredTitle, L.expiredSub, false); return; }
    if (s.state === "cancelled") { dead("bad", L.cancelledTitle, L.cancelledSub, false); return; }
    if (s.state === "offline") { dead("bad", L.offlineTitle, L.offlineSub, true); return; }
    dead("bad", L.missingTitle, L.missingSub, false);
  }

  function fetchState() {
    return fetch(BASE + "/state", { cache: "no-store" })
      .then(function (r) { return r.ok ? r.json() : { state: "missing" }; })
      .catch(function () { return { state: "offline" }; });
  }
  function load() {
    stopTimers();
    fetchState().then(render);
  }
  load();
})();
</script>
</body>
</html>
"""


def render_page(token: str) -> str:
    return SHARE_HTML.replace("@@BASE@@", "/s/" + token)


class _ShareHandler(BaseHTTPRequestHandler):
    """Serves exactly three routes under an unguessable token, nothing else."""

    server_version = "FiDrop"
    sys_version = ""
    #: Per-socket I/O timeout.  Without one, a client that connects and then
    #: sends nothing (or reads a download at one byte a minute) holds its
    #: thread forever.
    timeout = 60

    def log_message(self, *_args: Any) -> None:  # silence the default stderr log
        pass

    # ── helpers ─────────────────────────────────────────────────────────────
    def _send(self, code: int, ctype: str, body: bytes, extra: Optional[Dict[str, str]] = None) -> None:
        try:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            # Nothing here may be framed or reused by another origin: the page
            # carries a one-time download token in its URL.
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Cross-Origin-Resource-Policy", "same-origin")
            if not ctype.startswith("text/html"):
                self.send_header("Content-Security-Policy", "default-src 'none'")
            for key, value in (extra or {}).items():
                self.send_header(key, value)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass

    def _json(self, code: int, obj: Dict[str, Any]) -> None:
        self._send(code, "application/json; charset=utf-8", json.dumps(obj).encode("utf-8"))

    def _attachment(self, name: str) -> Dict[str, str]:
        # A backslash must go too: trailing ``\`` escapes the closing quote in
        # RFC 6266 parsers and would swallow the ``filename*`` parameter.
        ascii_name = re.sub(r"[^\x20-\x7e]", "_", name).replace('"', "_").replace("\\", "_") or "drop"
        return {
            "Content-Disposition": (
                f'attachment; filename="{ascii_name}"; '
                f"filename*=UTF-8''{quote(name)}"
            )
        }

    # ── routing ─────────────────────────────────────────────────────────────
    def _host_allowed(self) -> bool:
        """Accept IP literals and localhost only, never a DNS name.

        A browser sends the name it dialled in ``Host``.  If a public page
        points ``evil.example`` at this machine's address (DNS rebinding), the
        request arrives with that name — and the token is the only thing that
        would stop it.  Refusing non-literal hosts removes that class of attack
        without breaking LAN or forwarded-port links, which are always IPs.
        """
        host = self.headers.get("Host", "")
        if not host:
            return True  # HTTP/1.0 clients and our own self-check
        name = host.rsplit(":", 1)[0].strip("[]").lower()
        if name in ("localhost", "127.0.0.1", "::1"):
            return True
        try:
            ipaddress.ip_address(name)
            return True
        except ValueError:
            return False

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send(421, "text/plain; charset=utf-8", b"misdirected request")
            return
        match = _TOKEN_RE.match(urlparse(self.path).path)
        if match is None:
            self._send(404, "text/plain; charset=utf-8", b"not found")
            return
        token, route = match.group(1), match.group(2) or "page"
        share: "WebShare" = self.server.share  # type: ignore[attr-defined]
        record = share.record(token)
        if record is None:
            if route == "state":
                self._json(404, {"state": "missing"})
            else:
                self._send(404, "text/plain; charset=utf-8", b"not found")
            return
        if route == "state":
            self._json(200, share.state(token))
        elif route == "payload":
            self._payload(share, record)
        else:
            self._send(200, "text/html; charset=utf-8", render_page(token).encode("utf-8"))

    do_HEAD = do_GET

    def _payload(self, share: "WebShare", record: Dict[str, Any]) -> None:
        manager = share.manager
        offer = manager.outgoing.get(record["drop_id"])
        if offer is None or offer.get("consumed") or time.time() > float(offer.get("expires") or 0.0):
            self._json(410, {"state": record.get("state") or "expired"})
            return
        kind = str(offer.get("kind") or "f")
        name = str(offer.get("name") or "drop")
        if kind == "x":
            body = str(offer.get("text") or "").encode("utf-8")
            size, ctype, filename = len(body), "text/plain; charset=utf-8", name
        else:
            body = b""
            size = int(offer.get("size") or 0)
            filename = name + ".zip" if kind == "d" else name
            ctype = "application/zip" if kind == "d" else "application/octet-stream"
        if self.command == "HEAD":
            # Prefetchers and scanners probe links with HEAD.  Answer with
            # metadata only: streaming here would hand the bytes to a probe,
            # and spending the drop would let it consume the one-time transfer
            # before any receiver arrived.
            try:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(size))
                self.send_header("Cache-Control", "no-store")
                self.send_header("X-Content-Type-Options", "nosniff")
                for key, value in self._attachment(filename).items():
                    self.send_header(key, value)
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            return
        # One downloader at a time: consumption happens asynchronously on the
        # network thread, so without an atomic claim two parallel GETs would
        # both pass the "consumed" check and both receive the whole payload.
        if not share.claim(record["drop_id"]):
            self._json(410, {"state": "used"})
            return
        if kind == "x":
            self._send(200, ctype, body, self._attachment(filename))
            share.delivered(record["drop_id"])
            return
        try:
            handle = open(str(offer.get("path") or ""), "rb")
        except OSError:
            share.release(record["drop_id"])
            self._json(410, {"state": "missing"})
            return
        offer["web_streaming"] = True
        complete = False
        try:
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(size))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            for key, value in self._attachment(filename).items():
                self.send_header(key, value)
            self.end_headers()
            remaining = size
            while remaining > 0:
                chunk = handle.read(min(256 * 1024, remaining))
                if not chunk:
                    break
                self.wfile.write(chunk)
                remaining -= len(chunk)
            complete = remaining == 0
        except (BrokenPipeError, ConnectionResetError, OSError):
            complete = False
        finally:
            try:
                handle.close()
            except OSError:
                pass
            offer["web_streaming"] = False
        if complete:
            share.delivered(record["drop_id"])
        else:
            # An interrupted download must not burn the offer: free the claim
            # so the receiver can retry.
            share.release(record["drop_id"])


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 32
    #: Connections served at once.  The share is reachable from the internet
    #: when a router port is mapped, and a thread per connection is otherwise
    #: unbounded.
    MAX_CONNECTIONS = 32

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address) -> None:  # type: ignore[override]
        if not self._slots.acquire(blocking=False):
            try:
                request.close()
            except OSError:
                pass
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address) -> None:  # type: ignore[override]
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


#: The share listens on a stable port instead of an ephemeral one.  Windows
#: Firewall rules are written per port, so a random port meant a new UAC prompt
#: (or a silently blocked link) on every single share; a small fixed range makes
#: one rule enough for the whole session.
#: The share speaks HTTPS only.  A plain HTTP link would hand the payload, the
#: file name and the one-time token to every router and ISP on the path — the
#: residual risk that has to be closed with encryption rather than documented.
#: The certificate is self-signed (there is no public domain to certify), so a
#: phone shows one warning per visit; the fingerprint is printed next to the
#: code in the app and can be compared with the warning page's.
CERT_NAME = "drop_cert.pem"
KEY_NAME = "drop_key.pem"


def _certificate_paths() -> Tuple["Path", "Path"]:
    from finet.core.config import DATA_DIR

    return DATA_DIR / CERT_NAME, DATA_DIR / KEY_NAME


def ensure_certificate() -> Tuple[str, str, str]:
    """``(certfile, keyfile, sha256 fingerprint)``, generated once per install.

    An EC P-256 key and a one-year certificate are cheap to make on the spot;
    caching them keeps the warning fingerprint stable, so a user who checked it
    once does not have to check again on the next share.
    """
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    import ipaddress as _ip

    def current_names() -> "list":
        """Every name the share may be dialled by: hostname + all interfaces.

        The certificate has to cover the IP the phone actually dials.  After a
        DHCP move or while switching networks an address that was not known
        when the certificate was issued appears in the URL, the browser calls
        it a name mismatch, and no click-through exists on a phone — the link
        then works "only on the PC that built it".
        """
        names: set = set()
        try:
            host, _aliases, addresses = socket.gethostbyname_ex(socket.gethostname())
            names.update(addresses)
            names.add(host)
        except OSError:
            pass
        try:
            names.update(info[4][0] for info in socket.getaddrinfo(
                socket.gethostname(), None, socket.AF_INET))
        except OSError:
            pass
        return sorted(names)

    def has_ip(cert, host: str) -> bool:
        """True when the address the share is dialled by is in the SAN.

        Non-IP names count as covered: the share only serves IP literals (the
        handler refuses any DNS name), and demanding a hostname entry would
        reissue the certificate on every launch of a machine whose netbios
        name was never in it.
        """
        try:
            value = _ip.ip_address(host)
        except ValueError:
            return True
        try:
            ext = cert.extensions.get_extension_for_class(x509.SubjectAlternativeName)
        except Exception:  # noqa: BLE001 - no extension, no coverage
            return False
        for item in ext.value:
            # str() of a GeneralName yields its ASN.1 repr; only the typed
            # value compares equal to the address.
            if isinstance(item, x509.IPAddress) and item.value == value:
                return True
        return False

    certfile, keyfile = _certificate_paths()
    try:
        if certfile.exists() and keyfile.exists():
            cached = x509.load_pem_x509_certificate(certfile.read_bytes())
            missing = [
                host for host in current_names()
                if host not in ("",) and not host.startswith("127.")
                and not has_ip(cached, host)
            ]
            # A one-year certificate cached on disk eventually expires.  A
            # browser then refuses the share with an error no click-through
            # can dismiss, and the fingerprint in the code is useless.  Renew
            # it while there is still time, not when the first phone fails.
            not_after = getattr(cached, "not_valid_after_utc", None)
            if not_after is None:
                not_after = cached.not_valid_after.replace(
                    tzinfo=datetime.timezone.utc
                )
            now = datetime.datetime.now(datetime.timezone.utc)
            if not_after - now < datetime.timedelta(days=30):
                missing.append("<expiring>")
            if not missing:
                der = cached.public_bytes(serialization.Encoding.DER)
                return str(certfile), str(keyfile), hashlib.sha256(der).hexdigest()
            logger.info(
                "drop web: certificate is stale for %s: %s; reissuing it",
                len(missing), ", ".join(missing[:4]),
            )
    except Exception:  # noqa: BLE001 - a damaged cache is regenerated below
        logger.debug("drop web: cached certificate unusable", exc_info=True)

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Fi.Drop")])
    sans: List[Any] = [x509.DNSName("finet-drop.local"), x509.IPAddress(
        __import__("ipaddress").ip_address("127.0.0.1"))]
    # The very set the staleness check above compares against: today's
    # addresses, whatever route the hostname's resolver happened to name.
    for address in current_names():
        if not address or address.startswith("127."):
            continue
        try:
            item = x509.IPAddress(__import__("ipaddress").ip_address(address))
        except ValueError:
            continue
        if item not in sans:
            sans.append(item)
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=5))
        .not_valid_after(now + datetime.timedelta(days=365))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .sign(key, hashes.SHA256())
    )
    der = cert.public_bytes(serialization.Encoding.DER)
    fp = hashlib.sha256(der).hexdigest()
    try:
        certfile.parent.mkdir(parents=True, exist_ok=True)
        keyfile.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        certfile.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    except OSError:
        logger.debug("drop web: cannot cache the certificate", exc_info=True)
    return str(certfile), str(keyfile), fp


def _server_ssl_context(certfile: str, keyfile: str):
    import ssl

    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    context.load_cert_chain(certfile, keyfile)
    return context


def _fetch_unverified(url: str, timeout: float = 3.0):
    """GET over our own self-signed TLS (the CA is us, by design)."""
    import ssl as _ssl

    context = _ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = _ssl.CERT_NONE
    return urllib.request.urlopen(url, timeout=timeout, context=context)


DROP_WEB_PORT = 9410
DROP_WEB_PORT_SPAN = 10


def fetch_pinned(
    host: str,
    port: int,
    path: str,
    pin: str,
    on_chunk: Callable[[bytes], None],
    timeout: float = 30.0,
    max_bytes: int = 0,
) -> int:
    """Download over HTTPS, refusing any certificate that fails the pin.

    ``pin`` is the SHA-256 of the certificate's DER — the fingerprint the
    sender's app prints and the drop code carries over an end-to-end encrypted
    chat.  A browser can only warn about a self-signed certificate; a pinned
    comparison can *decide*, so an active man-in-the-middle on the LAN — who
    can present their own certificate and harvest a click-through — fails here
    before a single payload byte is accepted.
    """
    import http.client
    import ssl

    want = str(pin or "").strip().lower()
    if len(want) != 64:
        raise ValueError("cert_pin_missing")
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    conn = http.client.HTTPSConnection(
        str(host), int(port), context=context, timeout=timeout
    )
    try:
        conn.connect()
        der = conn.sock.getpeercert(binary_form=True)
        actual = hashlib.sha256(der or b"").hexdigest()
        if actual != want:
            raise ValueError("cert_pin_mismatch")
        conn.request(
            "GET", path, headers={"Host": f"{host}:{port}", "Connection": "close"}
        )
        response = conn.getresponse()
        if int(response.status) != 200:
            raise ValueError(f"web_status_{int(response.status)}")
        limit = max(0, int(max_bytes or 0))
        try:
            declared = int(response.getheader("Content-Length") or 0)
        except (TypeError, ValueError):
            declared = 0
        if limit and declared > limit:
            raise ValueError("payload_too_big")
        total = 0
        while True:
            chunk = response.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if limit and total > limit:
                # The pin proves who serves it, not how much they will send:
                # stop before an endless body fills the disk.
                raise ValueError("payload_too_big")
            on_chunk(chunk)
        return total
    finally:
        try:
            conn.close()
        except Exception:  # noqa: BLE001
            pass


class _ProbeShare:
    """Answers exactly one probe token; proves the socket is really ours.

    ``allow_reuse_address`` (SO_REUSEADDR) lets a *second* socket bind a port
    that another process already serves — on Windows both binds succeed and
    incoming connections keep going to the old listener.  The new share then
    published a URL whose requests died on somebody else's 404, which is the
    "the QR opens nothing" report.  Binding is not proof of ownership; getting
    an answer to a record only this process registered is.
    """

    manager = None

    def __init__(self, token: str) -> None:
        self.token = str(token)

    def record(self, token: str):
        if str(token) == self.token:
            return {"drop_id": "probe", "state": "ready", "created": 0.0, "revoked": 0.0}
        return None

    def state(self, token: str):
        return {"state": "probe", "probe": self.token}

    def delivered(self, _drop_id: str) -> None:  # pragma: no cover - never asked
        pass

    def release(self, _drop_id: str) -> None:  # pragma: no cover - never asked
        pass


def _owns_socket(server: "_Server") -> bool:
    """True when *this* server answers on its port, not a foreign listener."""
    token = secrets.token_urlsafe(16)
    probe = _ProbeShare(token)
    server.share = probe  # type: ignore[attr-defined]
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.1}, daemon=True
    )
    thread.start()
    server._thread = thread  # type: ignore[attr-defined] - kept for shutdown
    port = int(server.server_address[1])
    try:
        with _fetch_unverified(
            f"https://127.0.0.1:{port}/s/{token}/state", timeout=1.5
        ) as response:
            body = response.read(4096).decode("utf-8", "replace")
            return int(getattr(response, "status", 0) or 0) == 200 and probe.token in body
    except Exception:  # noqa: BLE001 - any failure means "not ours"
        logger.debug("drop web: port %s belongs to another listener", port, exc_info=True)
        return False


def _bind_share_server() -> Optional["_Server"]:
    """A listening server this process truly owns.

    Every port in the drop range is bound *and proven* before it is used; a
    port that another Fi.Net instance (or an earlier share of this one) still
    answers on is skipped instead of silently publishing a dead link.
    """
    for port in list(range(DROP_WEB_PORT, DROP_WEB_PORT + DROP_WEB_PORT_SPAN)) + [0]:
        try:
            server = _Server(("0.0.0.0", port), _ShareHandler)
        except OSError:
            continue
        try:
            context = _server_ssl_context(*_certificate_paths()[:2])
            # The handshake runs lazily in the connection's own thread (bounded by the
            # handler timeout).  Done inside accept(), one client that stalls the
            # TLS exchange would freeze the whole listener.
            server.socket = context.wrap_socket(
                server.socket, server_side=True, do_handshake_on_connect=False
            )
        except Exception:  # noqa: BLE001 - a broken TLS stack disables the share
            logger.warning("drop web: cannot start TLS", exc_info=True)
            try:
                server.server_close()
            except Exception:  # noqa: BLE001
                pass
            return None
        if _owns_socket(server):
            return server
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
        try:
            server.server_close()
        except Exception:  # noqa: BLE001
            pass
    logger.warning("drop web: every candidate port is owned by another listener")
    return None


class WebShare:
    """Token registry + local HTTP server for the sender's active offers.

    The server starts with the first published offer and stops once every
    token has been revoked and its grace period passed, so an idle Fi.Net
    keeps no extra listening socket.
    """

    def __init__(self, manager: Any) -> None:
        self.manager = manager
        try:
            self.cert_fp = str(ensure_certificate()[2])
        except Exception:  # noqa: BLE001 - reported as "not encrypted" below
            logger.debug("drop web: certificate unavailable", exc_info=True)
        self._records: Dict[str, Dict[str, Any]] = {}
        self._by_drop: Dict[str, str] = {}
        self._claim_lock = threading.Lock()
        self._inflight: Set[str] = set()
        self._server: Optional[_Server] = None
        self._thread: Optional[threading.Thread] = None
        self._fw_port = 0
        self._wan: Optional[Tuple[str, str, str, int]] = None
        self._wan_base = ""
        self._wan_tried = False
        #: Whether Windows will let another device reach the share port.  Read
        #: by the UI: a link that only works on this machine must say so.
        self._fw_ok = False
        #: Whether the advertised LAN address answered our own request.
        self._self_ok = True

    # ── publishing ──────────────────────────────────────────────────────────
    @property
    def web_port(self) -> int:
        """The HTTPS handover port; 0 before the server is bound."""
        try:
            return int(self._server.server_address[1]) if self._server is not None else 0
        except Exception:  # noqa: BLE001
            return 0

    def publish(self, offer: Dict[str, Any], host: str) -> str:
        """Register the offer and return its phone-facing URL ("" if impossible)."""
        host = str(host or "").strip()
        if not host:
            return ""
        self._purge()
        if self._server is None:
            self._server = _bind_share_server()
            if self._server is None:
                return ""
            self._server.share = self  # type: ignore[attr-defined]
            # ``_bind_share_server`` already has the server serving (it had to,
            # to prove the port is ours).
            self._thread = getattr(self._server, "_thread", None)
            # The startup rules (see ``finet.network.fw``) already cover the
            # whole share range on every profile, so publishing must not add a
            # rule: that is how one machine collected 69 copies of "Fi.Drop web
            # 9410".  Only a cached positive answer is used here — the probe is
            # a PowerShell call and this runs on the GUI thread.  When the cache
            # is still cold ``allow_inbound`` repeats the check in a worker and
            # the UI updates when it answers.
            port = int(self._server.server_address[1])
            self._fw_port = port
            self._fw_ok = bool(fw.port_cached(port, "TCP"))
        token = secrets.token_urlsafe(16)
        self._records[token] = {
            "drop_id": str(offer["drop_id"]),
            "state": "ready",
            "created": time.time(),
            "revoked": 0.0,
        }
        self._by_drop[str(offer["drop_id"])] = token
        offer["web_token"] = token
        port = int(self._server.server_address[1])
        # Optimistic until the background check answers: the probe is a
        # network round-trip and this runs on the event loop.  A wrong address
        # is reported as soon as it is proven, not by freezing the transfer.
        self._self_ok = True
        return f"https://{host}:{port}/s/{token}"

    def probe_own_url(self, url: str) -> bool:
        """Re-check a published URL from a worker thread and cache the answer."""
        parsed = urlparse(str(url or ""))
        host = parsed.hostname or ""
        port = parsed.port or 443
        parts = [part for part in parsed.path.split("/") if part]
        token = parts[1] if len(parts) >= 2 and parts[0] == "s" else ""
        if not host or not token:
            return False
        ok = self._probe_self(host, int(port), token)
        self._self_ok = ok
        return ok

    def _probe_self(self, host: str, port: int, token: str) -> bool:
        """Fetch our own state page through the LAN address we advertise.

        Catches the boring failure that looks like a network problem: the URL
        points at an interface the server is not actually reachable on (a
        virtual adapter, a stale address, a bind that ended up on loopback).
        Local, so it costs milliseconds; it cannot detect a firewall that only
        blocks *other* hosts, which is why the UI still asks about that.
        """
        url = f"https://{host}:{port}/s/{token}/state"
        try:
            with _fetch_unverified(url, timeout=1.5) as response:
                return int(getattr(response, "status", 0) or 0) == 200
        except Exception:  # noqa: BLE001 - any failure means "not verified"
            logger.debug("drop web: self-check failed for %s", url, exc_info=True)
            return False

    # ── router mapping (other networks) ─────────────────────────────────────
    def wan_url_for(self, token: str) -> str:
        return f"{self._wan_base}/s/{token}" if self._wan_base else ""

    def start_wan(
        self,
        stun_ip: str,
        on_ready: Callable[[str], None],
        on_fail: Optional[Callable[[], None]] = None,
    ) -> None:
        """Ask the router to forward the drop port (UPnP, then NAT-PMP).

        Runs off the network thread: SSDP and SOAP may take a couple of
        seconds, and a router that never answers must not delay the share.
        One success covers every later share of this server; a failure is not
        remembered, so the next share tries again.
        """
        if self._wan_tried or self._server is None:
            return
        self._wan_tried = True
        port = self._server.server_address[1]

        def work() -> None:
            mapping = natmap.map_port(port, stun_ip)
            if mapping is None:
                # Nothing was forwarded, so let the *next* share ask again:
                # routers that answer SSDP only after their Wi-Fi comes up (or
                # miss one sweep) used to leave every later link LAN-only for
                # the whole lifetime of this server, with no way to recover.
                # A successful mapping still latches, so a working router is
                # never swept twice.
                self._wan_tried = False
                if on_fail is not None:
                    try:
                        on_fail()
                    except Exception:  # noqa: BLE001 - a hint cannot break a share
                        logger.debug("drop wan: on_fail hook failed", exc_info=True)
                return
            if self._server is None:
                natmap.unmap_port(mapping)
                return
            self._wan = mapping
            self._wan_base = f"https://{mapping[2]}:{mapping[3]}"
            on_ready(self._wan_base)

        threading.Thread(target=work, name="finet-drop-wan", daemon=True).start()

    @property
    def firewall_ok(self) -> bool:
        return bool(self._fw_ok)

    @property
    def address_ok(self) -> bool:
        return bool(self._self_ok)

    def allow_inbound(self) -> bool:
        """Open the share port for other devices (may raise one UAC prompt)."""
        server = self._server
        if server is None:
            return False
        port = int(server.server_address[1])
        if allow_port_inbound(port):
            self._fw_port = port
            self._fw_ok = True
            return True
        return False

    def revoke(self, drop_id: str, state: str) -> None:
        token = self._by_drop.pop(str(drop_id or ""), None)
        if token and token in self._records:
            self._records[token]["state"] = str(state or "used")
            self._records[token]["revoked"] = time.time()
        self.release(str(drop_id or ""))
        self._purge()
        if not self._records:
            self._stop_server()

    def stop(self) -> None:
        self._records.clear()
        self._by_drop.clear()
        with self._claim_lock:
            self._inflight.clear()
        self._stop_server()

    def _stop_server(self) -> None:
        server, thread = self._server, self._thread
        self._server, self._thread = None, None
        # The rule deliberately outlives the socket: without a listener the
        # port is closed anyway, and deleting meant the *next* share needed a
        # fresh elevated prompt — the moment a hurried send is most likely to
        # end up with a link only this PC can open.  Nothing else is left
        # behind: one TCP port, inbound, profile any.
        self._fw_port = 0
        mapping, self._wan = self._wan, None
        self._wan_base = ""
        self._wan_tried = False
        if mapping is not None:
            threading.Thread(
                target=natmap.unmap_port, args=(mapping,),
                name="finet-drop-wan-off", daemon=True,
            ).start()
        if server is None:
            return
        try:
            server.shutdown()
            server.server_close()
        except Exception:
            logger.debug("drop web: server stop failed", exc_info=True)
        if thread is not None:
            thread.join(timeout=2.0)

    def _purge(self) -> None:
        now = time.time()
        for token in list(self._records):
            record = self._records[token]
            if record["state"] != "ready":
                if now - float(record.get("revoked") or now) > _REVOKED_GRACE:
                    del self._records[token]
            elif now - float(record.get("created") or now) > drop_proto.DROP_TTL + _REVOKED_GRACE:
                del self._records[token]

    # ── reads from the HTTP thread ──────────────────────────────────────────
    def record(self, token: str) -> Optional[Dict[str, Any]]:
        return self._records.get(token)

    def claim(self, drop_id: str) -> bool:
        """Reserve the payload for exactly one downloader at a time."""
        drop_id = str(drop_id)
        with self._claim_lock:
            offer = self.manager.outgoing.get(drop_id)
            if offer is None or offer.get("consumed"):
                return False
            if time.time() > float(offer.get("expires") or 0.0):
                return False
            if drop_id in self._inflight:
                return False
            self._inflight.add(drop_id)
            return True

    def release(self, drop_id: str) -> None:
        with self._claim_lock:
            self._inflight.discard(str(drop_id))

    def state(self, token: str) -> Dict[str, Any]:
        record = self._records.get(token)
        if record is None:
            return {"state": "missing"}
        offer = self.manager.outgoing.get(record["drop_id"])
        if record["state"] == "ready":
            if offer is None:
                return {"state": "missing"}
            if offer.get("consumed"):
                return {"state": "used"}
            if time.time() > float(offer.get("expires") or 0.0):
                return {"state": "expired"}
        payload: Dict[str, Any] = {"state": record["state"]}
        if offer is not None and record["state"] == "ready":
            payload.update(
                {
                    "name": str(offer.get("name") or ""),
                    "kind": str(offer.get("kind") or "f"),
                    "size": int(offer.get("size") or 0),
                    "expires": float(offer.get("expires") or 0.0),
                    "from": str(getattr(self.manager.account, "name", "") or ""),
                }
            )
            if offer.get("kind") == "x":
                payload["text"] = str(offer.get("text") or "")
        return payload

    def delivered(self, drop_id: str) -> None:
        """A web download finished: spend the drop on the network thread."""
        loop = getattr(self.manager, "_loop", None)
        if loop is None or loop.is_closed():
            return
        try:
            loop.call_soon_threadsafe(self._spawn_delivery, str(drop_id))
        except RuntimeError:
            pass

    def _spawn_delivery(self, drop_id: str) -> None:
        try:
            self.manager._spawn(self.manager._web_delivered(drop_id))
        except RuntimeError:
            logger.debug("drop web: delivery task could not start")