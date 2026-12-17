# Fi.Net Kennet (Module 3) 1.4.0

[Русский](README.md) · **English**

[![Version](https://img.shields.io/badge/version-1.4.0-blue.svg)](../../releases/latest)
[![License](https://img.shields.io/badge/license-Source--Available-orange.svg)](LICENSE.en.md)
[![Platforms](https://img.shields.io/badge/platforms-Windows%20%7C%20Linux%20%7C%20macOS-lightgrey.svg)](#download-and-run)

> **New in 1.4.x:** [NEW_IN_1.4.x.md](NEW_IN_1.4.x.md) · **License:** [Русский](LICENSE.md) · [English](LICENSE.en.md) · [Español](LICENSE.es.md)

A decentralized P2P messenger: private and group chats, files, calls, voice
rooms and screen sharing. There is no central server — peers find each other
through Mainline DHT, the local network or your own node.

## Download and run

Ready-to-use builds are published in [Releases](../../releases/latest). Python
and libraries are not required — everything is bundled.

### Windows

1. Download `FiNet-1.4.0-WSS-win64.zip` and extract the **whole** `FiNet.dist`
   folder.
2. Run `FiNet-1.4.0-WSS.exe` from that folder.
3. If SmartScreen appears, click “More info” → “Run anyway”.

### Linux (x86_64)

1. Download `FiNet-1.4.0-linux-x86_64.tar.gz`.
2. Extract and run:

   ```bash
   tar -xzf FiNet-1.4.0-linux-x86_64.tar.gz
   ./FiNet.dist/FiNet
   ```

3. Requires glibc 2.38+ and the system Qt/PortAudio libraries. Tested on
   Ubuntu 24.04 LTS; Fedora 40+ and Debian 13+ should work as well.

<details>
<summary>If system libraries are missing (Ubuntu/Debian)</summary>

```bash
sudo apt update
sudo apt install -y libportaudio2 libpulse0 libasound2t64 libegl1 libgl1 \
  libxkbcommon-x11-0 libxcb-cursor0 libxcb-icccm4 libxcb-image0 \
  libxcb-keysyms1 libxcb-render-util0 libxcb-shape0 libxcb-xkb1 \
  libdbus-1-3 libfontconfig1 libfreetype6 libharfbuzz0b libsm6 libice6 \
  libxext6 libxrender1 libxi6 libxtst6 libnss3 \
  gstreamer1.0-plugins-base gstreamer1.0-plugins-good gstreamer1.0-libav
```

</details>

### macOS

1. Download the archive for your architecture:
   - `FiNet-1.4.0-macos-arm64.app.zip` — Apple Silicon (M1–M4), macOS 11+;
   - `FiNet-1.4.0-macos-x86_64.app.zip` — Intel, macOS 10.13+.
2. Extract the archive and move `FiNet.app` to Applications (or run it from
   the extracted folder).
3. First launch: right-click `FiNet.app` → “Open” → “Open”. The build is
   ad-hoc signed and not notarized by Apple, so Gatekeeper may block it.
4. If macOS says the app is damaged:

   ```bash
   xattr -dr com.apple.quarantine /Applications/FiNet.app
   ```

> The builds are not signed with paid Microsoft/Apple certificates. SmartScreen
> and Gatekeeper warnings are expected for builds without paid signing; file
> integrity is protected by the signed `FiNet.manifest`.

## First launch

1. Allow network access (on Windows, for private networks); otherwise neither
   chats nor voice will work.
2. Create an account: a name and a password.
3. Allow microphone and camera access if you plan to use calls and voice rooms.

**The password is never stored and cannot be recovered.** If you forget it, the
account is lost.

## Features

- **Identity & Security:** Fi.nID (87-HEX), Fi.linklocal, `.fdbt` accounts (AES-256-GCM), encrypted `.fibackup` backups, auto-lock + Panic PIN, mandatory encrypted transport and E2EE signaling
- **Fi.t2t:** private E2EE chats over Fi.nID/DHT, files (resumable transfers & offline queue), photos, videos, voice notes, replies/forwarding/editing/deletion, polls, silent & scheduled messages, calls, and E2EE Safety Numbers verification
- **Fi.BayEvery:** global gossip chat, 5 s slow mode, 250 characters, banned words (17 languages)
- **Fi.Servers:** group servers, admin panel, moderators, slow mode, audit log, polls, kick/ban, file limits, voice room and screen sharing; history export to `.json` and password-protected `.fijson`
- **Fi.Fields:** rooms without a permanent host: the creator defines text and voice channels, an elected keeper runs the room; `#Actions` is a read-only history of actions and deliveries
- **Fi.Drop:** one-time transfer of a file, folder or text via link and QR codes (local, WAN, and public DHT), plus `multisend` mode
- **Fi.Connections:** private overlay networks over DHT — the tab is enabled in Settings
- **Connection methods:** Mainline DHT, bootstrap nodes, Fi.Connections or your own server (Your Server), plus a live `Network Map`
- **t2t calls:** WebRTC/Opus via aiortc, microphone noise gate, call recording, and dockable mini-widget
- **Voice rooms:** WebRTC peer mesh with Opus media, dedicated signaling, a VAD speech indicator, mute/deafen and a single microphone capture per room
- **Fi.Boards:** collaborative boards (pen, shapes, arrows, fill, stickers, images)
- **Navigation & Look:** global search (`Ctrl+K`), Fi.Net clipboard (`Ctrl+Shift+V`), tabbed Settings, customizable hotkeys, `Ghost` mode, `Dark10's`, `Chinatown` themes and custom theme builder

### Platform limitations

- **Windows:** all features are available.
- **Linux:** system audio is captured through the PulseAudio monitor; sharing a
  single window is not available — only the whole screen.
- **macOS:** only whole-screen sharing; system audio capture is unavailable.
  Microphone and camera require permission in macOS Settings.

## Network

The connection method is selected on the **Network** tab and applied
immediately; it can be changed at any time with “Change connection type…”.

- **Mainline DHT** — the default: a global mesh where Fi.Net nodes find each
  other by infohash in the public DHT (Kademlia). Settings: a custom DHT
  network and router list.
- **Bootstrap nodes** — an isolated circle: peers connect only to users of the
  same bootstrap address.
- **Fi.Connections** — overlay networks on top of DHT; the tab is enabled in
  Settings or automatically when this method is selected.
- **Your Server** — the client works through your own VPS node: it registers
  there as a relay and receives records of other clients.

Default TCP port 9400, UDP 9401 for local-network discovery.
Protocols: `/finet/t2t/1.0.0`, `/finet/server/1.0.0`,
`/finet/board/1.0.0`, `/finet/signaling/1.0.0`.

Guaranteed connectivity through symmetric NAT and corporate firewalls requires
your own TURN relay: `FINET_TURN_URL`, `FINET_TURN_USERNAME`,
`FINET_TURN_PASSWORD`. STUN alone does not guarantee global connectivity.

## Where data is stored

By default, next to the program:

- **Windows:** the `FiNet.dist` folder next to `FiNet-1.4.0-WSS.exe`;
- **Linux:** the `FiNet.dist` folder;
- **macOS:** `FiNet.app/Contents/MacOS`.

If that folder is not writable (for example, when installed to `/opt` or
`/Applications`), data is automatically moved to the user profile:

- **Windows:** `%APPDATA%\Fi.Net`;
- **macOS:** `~/Library/Application Support/Fi.Net`;
- **Linux:** `$XDG_DATA_HOME/finet` or `~/.local/share/finet`.

It contains `users` (accounts), `files` (received files), `data` (database and
history), `temp`, `sounds`, `banwords`, plus `finet.log` and `finet-crash.log`.
To move everything to another computer, copy the whole data folder.

Several Fi.Net windows may run on one machine. A second plain launch gets its
own `profiles/devN` folder next to the program (or under the per-user data
folder when the program is installed in a protected location), with separate
accounts, database and downloads. A profile name can be chosen explicitly:
`FiNet-1.4.0-WSS.exe --profile work`; `FINET_PROFILE=work` does the same for a shortcut.
Profiles stay isolated and see the neighbouring windows as separate computers
on the local network.

## Chat export

A room history can be saved from the Fi.Servers or Fi.Fields admin panel:

- `.json` — a regular readable file;
- `.fijson` — the same document encrypted with a password (scrypt + AES-256-GCM).

The password is set when saving and is never stored. To open `.fijson`, use the
“Open .fijson” button on the Servers or Fields tab — the app asks for the
password and shows the decrypted conversation; the opened export can be saved
back to `.json`. The same file can be opened without starting Fi.Net:

```bash
python tools/fijson_open.py "path/to/chats.fijson"
```

## From source

For development and running without a build, Python 3.11+ is required.

```bash
python -m venv .venv
# Windows:
.venv\Scripts\activate
# Linux/macOS:
source .venv/bin/activate

pip install -r requirements.txt
python main.py
```

For voice, calls and system-audio capture:

```bash
pip install ".[voice]"
```

Several windows on one machine need no arguments: the second gets its own
`profiles/dev2` folder and a free TCP port. Explicit profiles and ports:

```bash
# Terminal 1
set FINET_PROFILE=main     # Linux/macOS: export FINET_PROFILE=main
set FINET_PORT=9400        # Linux/macOS: export FINET_PORT=9400
python main.py

# Terminal 2
set FINET_PROFILE=second   # Linux/macOS: export FINET_PROFILE=second
set FINET_PORT=9401        # Linux/macOS: export FINET_PORT=9401
python main.py
```

In the second window choose “Custom bootstrap node” and enter
`tcp://127.0.0.1:9400`.

Your own server on a VPS:

```bash
python server.py --port 9400 --name "My Server" --max-clients 64
# after installing the package: finet-server --port 9400 --name "My Server"
```

The server identity is stored in `~/.finet-server/server-identity.json` (created
once with owner-only permissions and kept across restarts). In the client its
address is set in **Settings → Network → Your Server**, for example
`tcp://203.0.113.10:9400`.

## Structure

See `src/finet/` — a modular architecture: `core` (account, cryptography,
configuration), `network` (TCP mesh, DHT, relay, WebRTC), `services`
(Fi.t2t, Fi.Servers, Fi.Fields, Fi.BayEvery, Fi.Drop), `ui` (PyQt6),
`storage` (SQLite) and `moderation`.

## Tests

Every file in `tests/` is a standalone scenario. The whole suite (80 files) runs
with one command:

```bash
set PYTHONIOENCODING=utf-8
set QT_QPA_PLATFORM=offscreen
python tests/run_all.py
```

On Linux/macOS use `export` instead of `set`. A single scenario can be run
directly, for example `python tests/test_fields.py`.

## License

Fi.Net is distributed under the **Fi.Net Source-Available License 1.0**. The
full text is in [`LICENSE.md`](LICENSE.md) (Russian, the authoritative edition);
[`LICENSE.en.md`](LICENSE.en.md) and [`LICENSE.es.md`](LICENSE.es.md) are
convenience translations.

The source code is available for reading and study; the program is free for
personal non-commercial use. Commercial use requires a separate written
agreement; publishing builds and modified versions outside the official
channels is prohibited.

Official channels: https://ficenet.netlify.app/ and the Telegram channel
t.me/ficenet. Builds from other sources may be modified and are not supported.
The program is provided “as is”, without warranty.
