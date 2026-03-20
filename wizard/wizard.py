#!/usr/bin/env python3
"""
Agent Wizard — Backend Server
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Web-based wizard for creating/managing Copilot agent containers.
All agent config lives in SQLite. On "deploy" it builds & runs a Docker
container from the blueprint Dockerfile (agent/addnew/).

Usage:
    python wizard.py              # http://localhost:19200
    WIZARD_PORT=9000 python wizard.py

API:
    GET  /                        → index.html
    GET  /api/agents              → list all agents
    GET  /api/agents/<id>         → single agent detail
    POST /api/agents              → create agent config
    PUT  /api/agents/<id>         → update agent config
    DELETE /api/agents/<id>       → remove agent (stop + delete)
    POST /api/agents/<id>/deploy  → build image + run container
    POST /api/agents/<id>/stop    → stop container
    POST /api/agents/<id>/start   → start stopped container
    GET  /api/agents/<id>/logs    → tail container logs
"""

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import urlparse, parse_qs

# ── Config ───────────────────────────────────────────────────────────────────

WIZARD_DIR = Path(__file__).resolve().parent
COPILOT_DIR = WIZARD_DIR.parent                      # copilot/
ADDNEW_DIR = COPILOT_DIR / "agent" / "addnew"        # blueprint Dockerfile
DB_PATH = WIZARD_DIR / "agents.db"
PORT = int(os.environ.get("WIZARD_PORT", "19200"))
DOCKER_IMAGE = "copilot-agent"
CONTAINER_PREFIX = "copilot-agent-"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] wizard — %(message)s",
)
log = logging.getLogger("wizard")

# ── Slug validation ──────────────────────────────────────────────────────────

_SLUG_RE = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")


def valid_slug(s: str) -> bool:
    return bool(_SLUG_RE.match(s))


# ── SQLite ───────────────────────────────────────────────────────────────────

def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_db():
    conn = get_db()
    conn.executescript("""
    CREATE TABLE IF NOT EXISTS agents (
        id           TEXT PRIMARY KEY,
        name         TEXT NOT NULL,
        tg_token     TEXT DEFAULT '',
        tg_chat_id   TEXT DEFAULT '',
        gh_pat       TEXT DEFAULT '',
        model        TEXT DEFAULT '',
        soul         TEXT DEFAULT '',
        skills       TEXT DEFAULT '',
        tools        TEXT DEFAULT '',
        port         INTEGER DEFAULT 0,
        container_id TEXT DEFAULT '',
        status       TEXT DEFAULT 'stopped',
        created_at   TEXT DEFAULT (datetime('now')),
        updated_at   TEXT DEFAULT (datetime('now'))
    );
    """)
    conn.commit()
    conn.close()


_db_lock = threading.Lock()


def db_exec(sql: str, params: tuple = ()) -> list[dict]:
    with _db_lock:
        conn = get_db()
        try:
            cur = conn.execute(sql, params)
            conn.commit()
            if cur.description:
                return [dict(row) for row in cur.fetchall()]
            return []
        finally:
            conn.close()


def db_one(sql: str, params: tuple = ()) -> dict | None:
    rows = db_exec(sql, params)
    return rows[0] if rows else None


# ── Docker helpers ───────────────────────────────────────────────────────────

def docker_available() -> bool:
    return shutil.which("docker") is not None


def image_exists() -> bool:
    try:
        r = subprocess.run(
            ["docker", "image", "inspect", DOCKER_IMAGE],
            capture_output=True, timeout=10,
        )
        return r.returncode == 0
    except Exception:
        return False


def build_image() -> tuple[bool, str]:
    """Build the agent blueprint image from addnew/Dockerfile."""
    if not ADDNEW_DIR.exists():
        return False, f"Blueprint dir not found: {ADDNEW_DIR}"
    try:
        r = subprocess.run(
            ["docker", "build", "-t", DOCKER_IMAGE, "."],
            capture_output=True, text=True, timeout=300,
            cwd=str(ADDNEW_DIR),
        )
        if r.returncode != 0:
            return False, r.stderr[-2000:]
        return True, "Image built"
    except subprocess.TimeoutExpired:
        return False, "Build timed out"


def deploy_agent(agent: dict) -> tuple[bool, str]:
    """Build image (if needed) then run container for agent."""
    if not docker_available():
        return False, "Docker not found"

    if not image_exists():
        ok, msg = build_image()
        if not ok:
            return False, f"Image build failed: {msg}"

    cname = CONTAINER_PREFIX + agent["id"]

    # Stop existing container with same name if any
    subprocess.run(
        ["docker", "rm", "-f", cname],
        capture_output=True, timeout=15,
    )

    # Write persona to temp dir
    persona_dir = tempfile.mkdtemp(prefix=f"persona-{agent['id']}-")
    persona_content = _build_persona(agent)
    Path(persona_dir, "instructions.md").write_text(persona_content, encoding="utf-8")

    # Determine port
    port = agent["port"] if agent["port"] else _next_port()

    env_args = [
        "-e", f"AGENT_NAME={agent['id']}",
        "-e", f"AGENT_PORT=8080",
        "-e", f"HARD_TIMEOUT=120",
        "-e", f"MAX_CONTEXT_TURNS=10",
    ]
    if agent.get("model"):
        env_args += ["-e", f"COPILOT_MODEL={agent['model']}"]
    if agent.get("gh_pat"):
        env_args += ["-e", f"GITHUB_TOKEN={agent['gh_pat']}"]

    cmd = [
        "docker", "run", "-d",
        "--name", cname,
        "--restart", "unless-stopped",
        "-p", f"{port}:8080",
        "-v", f"{persona_dir}:/persona:ro",
        "-v", f"copilot-agent-{agent['id']}-data:/data",
        "-v", f"copilot-agent-{agent['id']}-copilot:/root/.copilot",
        *env_args,
        DOCKER_IMAGE,
    ]

    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            return False, r.stderr.strip()[-500:]
        container_id = r.stdout.strip()[:12]
        db_exec(
            "UPDATE agents SET container_id=?, status='running', port=?, updated_at=datetime('now') WHERE id=?",
            (container_id, port, agent["id"]),
        )
        return True, f"Container {cname} running on :{port}"
    except subprocess.TimeoutExpired:
        return False, "Docker run timed out"


def stop_agent(agent: dict) -> tuple[bool, str]:
    cname = CONTAINER_PREFIX + agent["id"]
    try:
        r = subprocess.run(
            ["docker", "stop", cname],
            capture_output=True, text=True, timeout=30,
        )
        db_exec(
            "UPDATE agents SET status='stopped', updated_at=datetime('now') WHERE id=?",
            (agent["id"],),
        )
        if r.returncode != 0:
            return False, r.stderr.strip()
        return True, f"Stopped {cname}"
    except subprocess.TimeoutExpired:
        return False, "Stop timed out"


def start_agent(agent: dict) -> tuple[bool, str]:
    """Start a previously stopped container."""
    cname = CONTAINER_PREFIX + agent["id"]
    try:
        r = subprocess.run(
            ["docker", "start", cname],
            capture_output=True, text=True, timeout=15,
        )
        if r.returncode != 0:
            return False, r.stderr.strip()
        db_exec(
            "UPDATE agents SET status='running', updated_at=datetime('now') WHERE id=?",
            (agent["id"],),
        )
        return True, f"Started {cname}"
    except subprocess.TimeoutExpired:
        return False, "Start timed out"


def remove_agent(agent: dict) -> tuple[bool, str]:
    """Stop + remove container + remove from DB."""
    cname = CONTAINER_PREFIX + agent["id"]
    subprocess.run(["docker", "rm", "-f", cname], capture_output=True, timeout=15)
    db_exec("DELETE FROM agents WHERE id=?", (agent["id"],))
    return True, f"Removed {agent['id']}"


def agent_logs(agent: dict, lines: int = 80) -> str:
    cname = CONTAINER_PREFIX + agent["id"]
    try:
        r = subprocess.run(
            ["docker", "logs", "--tail", str(lines), cname],
            capture_output=True, text=True, timeout=10,
        )
        return r.stdout + r.stderr
    except Exception as e:
        return f"Error: {e}"


def _build_persona(agent: dict) -> str:
    """Assemble persona markdown from agent fields."""
    parts = []
    if agent.get("soul"):
        parts.append(agent["soul"])
    if agent.get("skills"):
        parts.append(f"\n## SKILLS\n{agent['skills']}")
    if agent.get("tools"):
        parts.append(f"\n## TOOLS\n{agent['tools']}")
    return "\n".join(parts) if parts else f"# {agent['name']}\nGeneral assistant."


def _next_port() -> int:
    """Auto-assign next available port starting at 18100."""
    rows = db_exec("SELECT port FROM agents WHERE port > 0 ORDER BY port DESC LIMIT 1")
    if rows and rows[0]["port"] >= 18100:
        return rows[0]["port"] + 1
    return 18100


def _sync_status(agent: dict) -> str:
    """Check actual Docker container status."""
    cname = CONTAINER_PREFIX + agent["id"]
    try:
        r = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", cname],
            capture_output=True, text=True, timeout=5,
        )
        status = r.stdout.strip() if r.returncode == 0 else "stopped"
        if status not in ("running", "created", "restarting"):
            status = "stopped"
        if status != agent.get("status"):
            db_exec(
                "UPDATE agents SET status=?, updated_at=datetime('now') WHERE id=?",
                (status, agent["id"]),
            )
        return status
    except Exception:
        return agent.get("status", "stopped")


# ── HTTP handler ─────────────────────────────────────────────────────────────

class WizardHandler(BaseHTTPRequestHandler):

    def log_message(self, fmt, *args):
        log.info(fmt, *args)

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(body)
        except Exception:
            return {}

    def _json(self, data, status=200):
        body = json.dumps(data, ensure_ascii=False, default=str).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _html(self, path: Path):
        if not path.exists():
            self._json({"error": "not found"}, 404)
            return
        body = path.read_bytes()
        self.send_response(200)
        ct = "text/html"
        if path.suffix == ".css":
            ct = "text/css"
        elif path.suffix == ".js":
            ct = "application/javascript"
        self.send_header("Content-Type", f"{ct}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _error(self, msg, status=400):
        self._json({"error": msg}, status)

    # ── Routing ──────────────────────────────────────────────────────

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/") or "/"

        if path == "/" or path == "/index.html":
            self._html(WIZARD_DIR / "index.html")

        elif path == "/api/agents":
            agents = db_exec("SELECT * FROM agents ORDER BY created_at DESC")
            # sync live status
            for a in agents:
                a["status"] = _sync_status(a)
            self._json(agents)

        elif path.startswith("/api/agents/") and path.count("/") == 3:
            aid = path.split("/")[3]
            agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
            if not agent:
                return self._error("agent not found", 404)
            agent["status"] = _sync_status(agent)
            self._json(agent)

        elif path.startswith("/api/agents/") and path.endswith("/logs"):
            aid = path.split("/")[3]
            agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
            if not agent:
                return self._error("agent not found", 404)
            self._json({"logs": agent_logs(agent)})

        else:
            self._error("not found", 404)

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path == "/api/agents":
            return self._create_agent()

        if path.startswith("/api/agents/") and path.endswith("/deploy"):
            aid = path.split("/")[3]
            return self._deploy_agent(aid)

        if path.startswith("/api/agents/") and path.endswith("/stop"):
            aid = path.split("/")[3]
            return self._stop_agent(aid)

        if path.startswith("/api/agents/") and path.endswith("/start"):
            aid = path.split("/")[3]
            return self._start_agent(aid)

        self._error("not found", 404)

    def do_PUT(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path.startswith("/api/agents/") and path.count("/") == 3:
            aid = path.split("/")[3]
            return self._update_agent(aid)

        self._error("not found", 404)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        path = parsed.path.rstrip("/")

        if path.startswith("/api/agents/") and path.count("/") == 3:
            aid = path.split("/")[3]
            return self._delete_agent(aid)

        self._error("not found", 404)

    # ── Handlers ─────────────────────────────────────────────────────

    def _create_agent(self):
        data = self._read_json()
        aid = (data.get("id") or "").strip().lower()
        name = (data.get("name") or "").strip()

        if not aid or not valid_slug(aid):
            return self._error("Invalid id: lowercase letters, digits, hyphens only (a-z start)")
        if not name:
            return self._error("name is required")
        if db_one("SELECT id FROM agents WHERE id=?", (aid,)):
            return self._error(f"Agent '{aid}' already exists")

        db_exec(
            """INSERT INTO agents (id, name, tg_token, tg_chat_id, gh_pat, model, soul, skills, tools, port)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                aid, name,
                data.get("tg_token", ""),
                data.get("tg_chat_id", ""),
                data.get("gh_pat", ""),
                data.get("model", ""),
                data.get("soul", ""),
                data.get("skills", ""),
                data.get("tools", ""),
                int(data.get("port", 0)),
            ),
        )
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        log.info("Created agent: %s", aid)
        self._json(agent, 201)

    def _update_agent(self, aid: str):
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        if not agent:
            return self._error("agent not found", 404)

        data = self._read_json()
        fields = ["name", "tg_token", "tg_chat_id", "gh_pat", "model", "soul", "skills", "tools", "port"]
        sets = []
        vals = []
        for f in fields:
            if f in data:
                sets.append(f"{f}=?")
                vals.append(int(data[f]) if f == "port" else data[f])
        if not sets:
            return self._error("nothing to update")

        sets.append("updated_at=datetime('now')")
        vals.append(aid)
        db_exec(f"UPDATE agents SET {', '.join(sets)} WHERE id=?", tuple(vals))
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        self._json(agent)

    def _delete_agent(self, aid: str):
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        if not agent:
            return self._error("agent not found", 404)
        ok, msg = remove_agent(agent)
        self._json({"ok": ok, "message": msg})

    def _deploy_agent(self, aid: str):
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        if not agent:
            return self._error("agent not found", 404)
        ok, msg = deploy_agent(agent)
        if ok:
            agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
            self._json({"ok": True, "message": msg, "agent": agent})
        else:
            self._json({"ok": False, "error": msg}, 500)

    def _stop_agent(self, aid: str):
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        if not agent:
            return self._error("agent not found", 404)
        ok, msg = stop_agent(agent)
        self._json({"ok": ok, "message": msg})

    def _start_agent(self, aid: str):
        agent = db_one("SELECT * FROM agents WHERE id=?", (aid,))
        if not agent:
            return self._error("agent not found", 404)
        ok, msg = start_agent(agent)
        self._json({"ok": ok, "message": msg})


# ── CORS (allow dashboard iframe) ────────────────────────────────────────────

class CORSHandler(WizardHandler):
    def end_headers(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET,POST,PUT,DELETE,OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")
        super().end_headers()

    def do_OPTIONS(self):
        self.send_response(204)
        self.end_headers()


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    init_db()
    log.info("Wizard listening on :%d", PORT)
    log.info("Database: %s", DB_PATH)
    log.info("Blueprint: %s", ADDNEW_DIR)
    log.info("Docker: %s", "available" if docker_available() else "NOT FOUND")

    server = HTTPServer(("0.0.0.0", PORT), CORSHandler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
