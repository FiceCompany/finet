"""Diagnose why main.py fails to start."""
import sys
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

_failed: list[str] = []

def step(name, fn):
    try:
        fn()
        print(f"OK  {name}")
        return True
    except Exception as e:
        print(f"FAIL {name}: {e}")
        traceback.print_exc()
        _failed.append(name)
        return False

step("config", lambda: __import__("finet.core.config", fromlist=["ensure_runtime_dirs"]).ensure_runtime_dirs())
step("themes", lambda: __import__("finet.ui.themes", fromlist=["THEMES"]))
step("auth", lambda: __import__("finet.ui.auth", fromlist=["AuthUI"]))
step("banwords", lambda: __import__("finet.moderation.banwords", fromlist=["get_filter"]).get_filter())
step("node", lambda: __import__("finet.network.node", fromlist=["FinetNode"]))
step("hub", lambda: __import__("finet.ui.hub", fromlist=["MainHub"]))
step("t2t", lambda: __import__("finet.ui.t2t", fromlist=["T2TView"]))
step("boards", lambda: __import__("finet.ui.boards", fromlist=["BoardWindow"]))
step("servers", lambda: __import__("finet.ui.servers", fromlist=["ServersView"]))
step("webrtc session", lambda: __import__("finet.network.webrtc.session", fromlist=["VoiceSession"]))
step("voice room", lambda: __import__("finet.network.webrtc.voice_room", fromlist=["VoiceRoom"]))

from PyQt6.QtWidgets import QApplication
app = QApplication([])
step("AuthUI()", lambda: __import__("finet.ui.auth", fromlist=["AuthUI"]).AuthUI())
print("DIAG DONE")
# A diagnostic that swallows every exception and still exits 0 reads as "green"
# in any script that only looks at the exit code.  Every failed step now fails
# the run.
if _failed:
    print("FAILED: " + ", ".join(_failed))
    sys.exit(1)
