"""Where things live and the knobs that rarely change."""
from __future__ import annotations

import os
from pathlib import Path

HOME = Path(__file__).resolve().parents[2]
ASSETS = HOME / "assets"
ENGINE_BIN = ASSETS / "engine" / ("llama-server.exe" if os.name == "nt" else "llama-server")
MODEL_DIR = ASSETS / "models"
EVAL_DIR = ASSETS / "evals"
VOICE_DIR = ASSETS / "voice" / "small.en"
MANIFEST = ASSETS / "manifest.json"

STATE_DIR = Path(os.environ.get("CORELM_STATE", HOME / "state"))
LOGS = STATE_DIR / "logs"
DB_FILE = Path(os.environ.get("CORELM_DB", STATE_DIR / "corelm.sqlite3"))
WEB_DIST = HOME / "web" / "dist"

BIND = os.environ.get("CORELM_BIND", "0.0.0.0")
PORT = int(os.environ.get("CORELM_PORT", "7860"))

# Each llama-server instance listens on loopback only; the API is the single front door.
_ENGINE_PORT = int(os.environ.get("CORELM_ENGINE_PORT", "9301"))
ROLE_PORTS = {"primary": _ENGINE_PORT, "lite": _ENGINE_PORT + 1, "probe": _ENGINE_PORT + 2}

# RAM held back for Windows, the browser and this process when deciding what fits.
RAM_RESERVE_GB = 2.5

# Defaults the user can change from the Settings panel.
DEFAULTS = {
    "target_ttft_s": 3.0,        # slowest acceptable wait for the first token (p90)
    "target_tps": 5.0,           # slowest acceptable per-stream writing speed
    "accuracy_margin": 3.0,      # max accuracy points a quant may lose vs its Q8 sibling
    "accuracy_floor": 40.0,      # absolute minimum accuracy on the eval sets
    "objective": "balanced",     # speed | balanced | accuracy
    "kv_quant": "q8_0",          # q8_0 | f16
    "cpu_mode": "gentle",        # gentle | balanced | full: how much of the CPU engines may use
    "idle_sleep_s": 300,         # unload the model after this long without a request (0 = never)
    "prompt_cache_mb": 256,      # RAM for remembering earlier conversations
    "max_answer_tokens": 700,
    "autostart": True,
    "blocklist_extra": [],
}

for _d in (STATE_DIR, LOGS):
    _d.mkdir(parents=True, exist_ok=True)
