#!/usr/bin/env python3
"""
Agent Container Server
~~~~~~~~~~~~~~~~~~~~~~
Minimal HTTP server running inside each agent container.
One container = one agent with isolated persona + session state.

Endpoints:
  POST /ask        {"message": "..."}  → {"output": "...", "turns": N}
  POST /clear      {}                  → {"ok": true}
  GET  /status     →  {"ok": true, "turns": N, "persona": "..."}

Persona: read from PERSONA_FILE env var (default /persona/instructions.md)
          Falls back to ~/.copilot/copilot-instructions.md (Copilot native)
Session: context stored in /data/context.json (persistent volume)
"""

import json
import logging
import os
import subprocess
import sys
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

# ── Config ──────────────────────────────────────────────────────────────────

PORT = int(os.environ.get("AGENT_PORT", "8080"))
HARD_TIMEOUT = int(os.environ.get("HARD_TIMEOUT", "120"))
MAX_CONTEXT_TURNS = int(os.environ.get("MAX_CONTEXT_TURNS", "10"))
PERSONA_FILE = Path(os.environ.get("PERSONA_FILE", "/persona/instructions.md"))
CONTEXT_FILE = Path("/data/context.json")
AGENT_NAME = os.environ.get("AGENT_NAME", "agent")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s — %(message)s",
)
log = logging.getLogger(AGENT_NAME)

# ── Context ──────────────────────────────────────────────────────────────────


def load_context() -> list[dict]:
    if CONTEXT_FILE.exists():
        try:
            return json.loads(CONTEXT_FILE.read_text())
        except Exception:
            pass
    return []


def save_context(ctx: list[dict]) -> None:
    CONTEXT_FILE.parent.mkdir(parents=True, exist_ok=True)
    CONTEXT_FILE.write_text(json.dumps(ctx, indent=2, ensure_ascii=False))


def load_persona() -> str:
    if PERSONA_FILE.exists():
        return PERSONA_FILE.read_text().strip()
    return ""


def build_prompt(message: str, context: list[dict]) -> str:
    lines = []

    persona = load_persona()
    if persona:
        lines += ["[Session persona:]", persona, ""]

    if context:
        lines += ["[Previous conversation:]", ""]
        for entry in context:
            role = "User" if entry["role"] == "user" else "Copilot"
            lines.append(f"{role}: {entry['content']}")
        lines += ["", "[Current request:]", message]
    else:
        if lines:
            lines += ["[Request:]", message]
        else:
            return message

    return "\n".join(lines)


def add_turn(ctx: list[dict], user_msg: str, assistant_msg: str) -> list[dict]:
    ctx.append({"role": "user", "content": user_msg,
                "ts": datetime.now().isoformat()})
    ctx.append({"role": "assistant", "content": assistant_msg[:2000],
                "ts": datetime.now().isoformat()})
    max_entries = MAX_CONTEXT_TURNS * 2
    if len(ctx) > max_entries:
        ctx = ctx[-max_entries:]
    return ctx


# ── Copilot call ─────────────────────────────────────────────────────────────


def call_copilot(message: str) -> str:
    ctx = load_context()
    prompt = build_prompt(message, ctx)

    model = os.environ.get("COPILOT_MODEL", "")
    cmd = ["copilot", "--model", model, "-sp", prompt] if model else \
          ["copilot", "-sp", prompt]

    log.info("ask: %d chars, context=%d turns", len(prompt), len(ctx) // 2)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=HARD_TIMEOUT,
        )
        output = result.stdout.strip() or result.stderr.strip() or "(no output)"
        log.info("got %d chars (exit=%d)", len(output), result.returncode)
    except subprocess.TimeoutExpired:
        output = "⏱ Timeout — task terlalu lama."
        log.warning("timeout after %ds", HARD_TIMEOUT)

    ctx = add_turn(ctx, message, output)
    save_context(ctx)
    return output


# ── HTTP handler ─────────────────────────────────────────────────────────────


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # suppress default access log

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        body = self.rfile.read(length) if length else b"{}"
        try:
            return json.loads(body)
        except Exception:
            return {}

    def _send_json(self, data: dict, status: int = 200) -> None:
        body = json.dumps(data, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/status":
            ctx = load_context()
            persona = load_persona()
            self._send_json({
                "ok": True,
                "agent": AGENT_NAME,
                "turns": len(ctx) // 2,
                "persona": persona[:100] + "…" if len(persona) > 100 else persona,
                "persona_file": str(PERSONA_FILE),
            })
        else:
            self._send_json({"error": "not found"}, 404)

    def do_POST(self):
        if self.path == "/ask":
            data = self._read_json()
            message = data.get("message", "").strip()
            if not message:
                self._send_json({"error": "message required"}, 400)
                return
            ctx = load_context()
            output = call_copilot(message)
            self._send_json({
                "output": output,
                "agent": AGENT_NAME,
                "turns": len(load_context()) // 2,
            })

        elif self.path == "/clear":
            save_context([])
            log.info("context cleared")
            self._send_json({"ok": True})

        else:
            self._send_json({"error": "not found"}, 404)


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if not Path("/usr/bin/copilot").exists() and \
       subprocess.run(["which", "copilot"], capture_output=True).returncode != 0:
        log.error("copilot CLI not found — install @github/copilot first")
        sys.exit(1)

    log.info("Agent '%s' listening on :%d", AGENT_NAME, PORT)
    log.info("Persona: %s", PERSONA_FILE)
    log.info("Context: %s", CONTEXT_FILE)

    server = HTTPServer(("0.0.0.0", PORT), Handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("Shutting down")
