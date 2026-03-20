"""
Copilot Agent Core (v1.1)
~~~~~~~~~~~~~~~~~~~~~~~~~
Non-interactive subprocess-based Copilot CLI wrapper.
Each request spawns: copilot -sp "<prompt>"
Local conversation context is prepended for continuity.

Usage:
    agent = CopilotAgent()
    response = await agent.ask("What is 2+2?")
"""

import asyncio
import json
import shutil
import subprocess
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

from .config import (
    AGENT_ENDPOINTS,
    COMPACT_EVERY,
    HARD_TIMEOUT,
    MAX_CONTEXT_TURNS,
    SESSIONS_DIR,
    STATE_FILE,
    WORKSPACE_DIR,
    log,
)


class CopilotAgent:
    """Wraps Copilot CLI in non-interactive mode (`copilot -sp`)."""

    def __init__(self):
        self._turns: str = ""
        self._summary: str = ""
        self._persona: str = ""
        self._model: str | None = None
        self._lock: asyncio.Lock | None = None
        self._session_id: str = "default"
        self._turn_count: int = 0
        self._restore_state()
        self._load_context()

    def _get_lock(self) -> asyncio.Lock:
        """Lazy-init lock (must be created inside a running event loop)."""
        if self._lock is None:
            self._lock = asyncio.Lock()
        return self._lock

    # ── Session management ───────────────────────────────────────────

    def _session_file(self) -> Path:
        """Return path for current session's context file."""
        return SESSIONS_DIR / f"{self._session_id}.json"

    @property
    def session_id(self) -> str:
        return self._session_id

    def switch_session(self, session_id: str) -> None:
        """Switch to a different session (creates if new)."""
        self._session_id = session_id
        self._load_context()
        state = self._load_state()
        state["session"] = session_id
        self._save_state(state)
        log.info("Switched to session: %s", session_id)

    def list_sessions(self) -> list[str]:
        """Return all session IDs."""
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        return sorted(
            p.stem for p in SESSIONS_DIR.glob("*.json")
        )

    def new_session(self, session_id: str | None = None) -> str:
        """Create a new session and switch to it."""
        if not session_id:
            existing = self.list_sessions()
            n = len(existing) + 1
            session_id = f"session-{n}"
        self.switch_session(session_id)
        return session_id

    # ── Context persistence (prose format) ───────────────────────────
    #
    # Session file format (sessions/<id>.json):
    # {
    #   "persona": "...",
    #   "summary": "compacted memory from older turns",
    #   "turns": [
    #     "User: hello",
    #     "Assistant: hi there",
    #     ...
    #   ]
    # }
    # No timestamps, no metadata — pure prose lines.

    def _load_context(self) -> None:
        """Load persona + summary + turns from session file."""
        f = self._session_file()
        if f.exists():
            try:
                data = json.loads(f.read_text())
                # Legacy format: list of {role, content, ts} dicts
                if isinstance(data, list):
                    self._context = self._migrate_legacy(data)
                    self._persona = ""
                    self._summary = ""
                else:
                    raw = data.get("turns", [])
                    # Handle legacy dict-turns inside new wrapper
                    if raw and isinstance(raw[0], dict):
                        self._context = self._migrate_legacy(raw)
                    else:
                        self._context = raw  # already prose strings
                    self._persona = data.get("persona", "")
                    self._summary = data.get("summary", "")
            except Exception:
                self._context = []
                self._persona = ""
                self._summary = ""
        else:
            self._context = []
            self._persona = ""
            self._summary = ""
        self._turn_count = 0

    @staticmethod
    def _migrate_legacy(entries: list[dict]) -> list[str]:
        """Convert old [{role,content,ts}] to prose ['User: ...', 'Assistant: ...']."""
        lines = []
        for e in entries:
            if isinstance(e, str):
                lines.append(e)
                continue
            role = "User" if e.get("role") == "user" else "Assistant"
            lines.append(f"{role}: {e.get('content', '')}")
        return lines

    def _save_context(self) -> None:
        """Persist session as lean JSON — prose turns, no timestamps."""
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self._session_file().write_text(
            json.dumps(
                {
                    "persona": self._persona,
                    "summary": self._summary,
                    "turns": self._context,
                },
                indent=2,
                ensure_ascii=False,
            )
        )

    def add_turn(self, user_msg: str, assistant_msg: str) -> None:
        """Record a conversation exchange as prose lines."""
        self._context.append(f"User: {user_msg}")
        self._context.append(f"Assistant: {assistant_msg[:2000]}")
        self._turn_count += 1
        # Hard cap: never exceed MAX_CONTEXT_TURNS (pair = 2 lines)
        max_lines = MAX_CONTEXT_TURNS * 2
        if len(self._context) > max_lines:
            self._context = self._context[-max_lines:]
        self._save_context()

    @property
    def needs_compaction(self) -> bool:
        """True when enough turns have accumulated for compaction."""
        lines = self._turn_lines()
        return self._turn_count >= COMPACT_EVERY and len(lines) >= COMPACT_EVERY * 2

    def _archive_turns(self, text: str) -> None:
        """Append turns to daily archive before compaction.

        Format: sessions/archive/<session_id>/2026-03-20.md
        Append-only, one file per day.
        """
        today = datetime.now().strftime("%Y-%m-%d")
        archive_dir = SESSIONS_DIR / "archive" / self._session_id
        archive_dir.mkdir(parents=True, exist_ok=True)
        archive_file = archive_dir / f"{today}.md"

        header = f"\n---\n[{datetime.now().strftime('%H:%M')}]\n"
        with open(archive_file, "a", encoding="utf-8") as f:
            f.write(header + text + "\n")

        log.info("archive: %d chars → %s", len(text), archive_file.name)

    async def compact(self) -> str | None:
        """Archive older turns, summarize via LLM as prose, overwrite session."""
        lines = self._turn_lines()
        if len(lines) < COMPACT_EVERY * 2:
            return None

        # Split: older half → archive + summarize, newer half → keep
        keep_count = min(COMPACT_EVERY, MAX_CONTEXT_TURNS) * 2
        to_compact = lines[:-keep_count] if keep_count < len(lines) else []
        if not to_compact:
            return None

        compact_text = "\n".join(to_compact)

        # 1) Archive raw turns FIRST (never lose data)
        self._archive_turns(compact_text)

        # 2) LLM summarize
        existing = f"Previous summary:\n{self._summary}\n\n" if self._summary else ""

        prompt = (
            f"{existing}"
            f"Conversation to summarize:\n{compact_text}\n\n"
            "Summarize the above into concise prose. "
            "Retain key decisions, facts, code refs, and action items. "
            "No bullet points, no JSON, no timestamps — just plain prose. "
            "Write in the same language the user used. Max 300 words."
        )

        cmd = ["copilot", "-sp", prompt]
        if self._model:
            cmd = ["copilot", "--model", self._model, "-sp", prompt]

        log.info("compact: summarizing %d lines (%d chars)",
                 len(to_compact), len(compact_text))

        try:
            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                timeout=HARD_TIMEOUT,
            )
            summary = result.stdout.strip()
            if not summary:
                log.warning("compact: empty summary, skipping")
                return None
        except subprocess.TimeoutExpired:
            log.warning("compact: timeout")
            return None

        # 3) Overwrite: summary = prose, keep recent turns
        self._summary = summary
        self._turns = "\n".join(lines[-keep_count:])
        self._turn_count = 0
        self._save_context()
        log.info("compact: done, summary=%d chars, kept=%d lines",
                 len(summary), keep_count)
        return summary

    def get_summary(self) -> str:
        """Return current compacted summary."""
        return self._summary

    def clear_context(self) -> None:
        """Wipe conversation history + summary (keeps persona)."""
        self._turns = ""
        self._summary = ""
        self._turn_count = 0
        self._save_context()
        log.info("Context cleared")

    def get_context_count(self) -> int:
        """Return number of conversation turns stored."""
        return self._turn_count_total()

    # ── Persona management ──────────────────────────────────────────

    def set_persona(self, persona: str) -> None:
        """Set per-session persona, persisted in session file."""
        self._persona = persona
        self._save_context()
        log.info("Persona set for session '%s'", self._session_id)

    def get_persona(self) -> str:
        """Return current session persona."""
        return self._persona

    def clear_persona(self) -> None:
        """Remove session-specific persona."""
        self._persona = ""
        self._save_context()

    def _build_prompt(self, message: str) -> str:
        """Build prompt: [persona] + [summary] + [recent turns] + message."""
        parts = []

        if self._persona:
            parts += ["[Session persona/instructions:]", self._persona, ""]

        if self._summary:
            parts += ["[Conversation summary (compacted):]", self._summary, ""]

        if self._turns:
            parts += ["[Recent conversation:]", self._turns, ""]
            parts.append(f"[Current request:]\n{message}")
        else:
            if parts:
                parts.append(f"[Request:]\n{message}")
            else:
                return message

        return "\n".join(parts)

    # ── Model management ────────────────────────────────────────────

    def _restore_state(self) -> None:
        """Load persisted model and session preference."""
        state = self._load_state()
        self._model = state.get("model")
        self._session_id = state.get("session", "default")

    def set_model(self, name: str) -> None:
        """Set and persist model preference."""
        self._model = name
        state = self._load_state()
        state["model"] = name
        self._save_state(state)
        log.info("Model set to: %s", name)

    def get_model(self) -> str:
        """Return current model name."""
        return self._model or "(default)"

    def _load_state(self) -> dict:
        if STATE_FILE.exists():
            try:
                return json.loads(STATE_FILE.read_text())
            except Exception:
                pass
        return {}

    def _save_state(self, state: dict) -> None:
        STATE_FILE.write_text(json.dumps(state, indent=2))

    # ── Copilot CLI ─────────────────────────────────────────────────

    @staticmethod
    def copilot_installed() -> bool:
        """Check if Copilot CLI binary is available."""
        return shutil.which("copilot") is not None

    async def ask(self, message: str) -> str:
        """
        Send message to Copilot — routes to container if configured,
        otherwise runs local subprocess. Serialized via lock.
        """
        lock = self._get_lock()
        async with lock:
            endpoint = AGENT_ENDPOINTS.get(self._session_id)
            if endpoint:
                return await self._ask_container(endpoint, message)
            return await self._ask(message)

    async def _ask_container(self, endpoint: str, message: str) -> str:
        """Forward message to agent container via HTTP POST /ask."""
        url = endpoint.rstrip("/") + "/ask"
        body = json.dumps({"message": message}).encode()
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        log.info("ask_container: %s -> %s", self._session_id, url)
        try:
            with urllib.request.urlopen(req, timeout=HARD_TIMEOUT + 5) as resp:
                data = json.loads(resp.read())
                output = data.get("output", "(no output)")
                log.info("ask_container: got %d chars", len(output))
                return output
        except urllib.error.URLError as e:
            log.error("ask_container: %s", e)
            return f"⚠️ Container unreachable ({endpoint}): {e}"

    async def _ask(self, message: str) -> str:
        """Internal: spawn copilot -sp and capture output."""
        prompt = self._build_prompt(message)

        cmd = ["copilot", "-sp", prompt]
        if self._model:
            cmd = ["copilot", "--model", self._model, "-sp", prompt]

        log.info("ask: %d char prompt, context=%d turns, model=%s",
                 len(prompt), self.get_context_count(), self.get_model())

        WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

        try:
            result = await asyncio.to_thread(
                subprocess.run,
                cmd,
                capture_output=True,
                text=True,
                timeout=HARD_TIMEOUT,
                cwd=str(WORKSPACE_DIR),
            )
            output = result.stdout.strip()
            if not output:
                output = result.stderr.strip()
            if not output:
                output = "(no output)"

            log.info("ask: got %d chars (exit=%d)", len(output), result.returncode)
        except subprocess.TimeoutExpired:
            output = "\u23f1 Timeout — task terlalu lama. Coba pecah jadi lebih kecil."
            log.warning("ask: timeout after %ds", HARD_TIMEOUT)

        self.add_turn(message, output)

        # Auto-compact if threshold reached
        if self.needs_compaction:
            await self.compact()

        return output

    async def run_shell(self, cmd: str) -> str:
        """Execute a raw shell command (bypass Copilot)."""
        try:
            result = await asyncio.to_thread(
                subprocess.run,
                ["bash", "-c", cmd],
                capture_output=True,
                text=True,
                timeout=HARD_TIMEOUT,
                cwd=str(WORKSPACE_DIR),
            )
            return result.stdout.strip() or result.stderr.strip() or "(no output)"
        except subprocess.TimeoutExpired:
            return "\u23f1 Timeout."

    # ── File helpers ────────────────────────────────────────────────

    @staticmethod
    def read_file(path: Path) -> str:
        """Read a file, returning '(empty)' if missing."""
        if path.exists():
            return path.read_text().strip()
        return "(empty)"
