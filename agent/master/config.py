"""
Agent Configuration (v1.1)
~~~~~~~~~~~~~~~~~~~~~~~~~~
Environment variables and constants for non-interactive Copilot CLI relay.
tmux removed — uses `copilot -sp` subprocess per request.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv

# ── Paths ───────────────────────────────────────────────────────────────────

AGENT_DIR = Path(__file__).resolve().parent          # agent/master/
COPILOT_DIR = AGENT_DIR.parent.parent                # copilot/
ENV_FILE = COPILOT_DIR / ".copilot.env"

WORKSPACE_DIR = AGENT_DIR / "workspace"
STATE_FILE = AGENT_DIR / "state.json"
SESSIONS_DIR = AGENT_DIR / "sessions"

# ── Container routing ────────────────────────────────────────────────────────
# Map session name → agent container HTTP endpoint.
# Example env: AGENT_ENDPOINTS={"devops":"http://agent-devops:8080","trading":"http://agent-trading:8080"}
# Empty = all sessions run locally via subprocess.

import json as _json
_raw = os.environ.get("AGENT_ENDPOINTS", "{}")
try:
    AGENT_ENDPOINTS: dict[str, str] = _json.loads(_raw)
except Exception:
    AGENT_ENDPOINTS = {}

# Instructions file — Copilot CLI reads this automatically every invocation
INSTRUCTIONS_FILE = Path(os.environ.get(
    "COPILOT_INSTRUCTIONS",
    str(Path.home() / ".copilot" / "copilot-instructions.md"),
))

# ── Load env ────────────────────────────────────────────────────────────────

if ENV_FILE.exists():
    load_dotenv(ENV_FILE)

# ── Telegram ────────────────────────────────────────────────────────────────

TG_BOT_TOKEN: str = os.environ.get("TG_BOT_TOKEN", "")
TG_CHAT_ID: str = os.environ.get("TG_CHAT_ID", "")

# ── Network ─────────────────────────────────────────────────────────────────

RELAY_PORT: int = int(os.environ.get("RELAY_PORT", "19191"))

# ── Subprocess ──────────────────────────────────────────────────────────────

HARD_TIMEOUT: int = int(os.environ.get("HARD_TIMEOUT", "120"))

# ── Context ─────────────────────────────────────────────────────────────────

MAX_CONTEXT_TURNS: int = int(os.environ.get("MAX_CONTEXT_TURNS", "10"))
COMPACT_EVERY: int = int(os.environ.get("COMPACT_EVERY", "6"))  # compact after N turns

# ── Logging ─────────────────────────────────────────────────────────────────

LOG_LEVEL: str = os.environ.get("RELAY_LOG_LEVEL", "INFO").upper()

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL, logging.INFO),
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)

log = logging.getLogger("copilot-agent")
