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
        return SESSIONS_DIR / f"{self._session_id}.md"

    def _legacy_session_file(self) -> Path:
        """Return legacy JSON session path for migration compatibility."""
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
        names = {p.stem for p in SESSIONS_DIR.glob("*.md")}
        names.update(p.stem for p in SESSIONS_DIR.glob("*.json"))
        return sorted(names)

    def new_session(self, session_id: str | None = None) -> str:
        """Create a new session and switch to it."""
        if not session_id:
            existing = self.list_sessions()
            n = len(existing) + 1
            session_id = f"session-{n}"
        self.switch_session(session_id)
        return session_id

    # ── Context persistence (plaintext 3-block format) ────────────────
    #
    # Session file format (sessions/<id>.md):
    # persona=<persona prose>
    # ---
    # summary=<summary prose>
    # ---
    # u:pertanyaan;a:jawaban;u:pertanyaan;a:jawaban
    #
    # File extension is .md for clarity; .json is still read for migration.

    def _load_context(self) -> None:
        """Load persona + summary + turns from session file.

        Supports both new plaintext format and legacy JSON for migration.
        """
        f = self._session_file()
        legacy = self._legacy_session_file()
        self._turns = ""
        self._persona = ""
        self._summary = ""

        # Prefer .md. If missing but .json exists, load legacy then migrate.
        if not f.exists() and legacy.exists():
            f = legacy

        if not f.exists():
            self._turn_count = 0
            return

        raw_text = f.read_text(encoding="utf-8").strip()
        if not raw_text:
            self._turn_count = 0
            return

        # Legacy JSON migration path
        if raw_text.startswith("{") or raw_text.startswith("["):
            try:
                data = json.loads(raw_text)
                if isinstance(data, list):
                    lines = self._migrate_legacy(data)
                    self._turns = ";".join(lines)
                elif isinstance(data, dict):
                    self._persona = str(data.get("persona", "") or "")
                    self._summary = str(data.get("summary", "") or "")
                    turns = data.get("turns", "")
                    if isinstance(turns, list):
                        if turns and isinstance(turns[0], dict):
                            self._turns = ";".join(self._migrate_legacy(turns))
                        else:
                            self._turns = ";".join(
                                str(x).strip() for x in turns if str(x).strip()
                            )
                    elif isinstance(turns, str):
                        # Accept old newline style and normalize to semicolons.
                        self._turns = ";".join(
                            line.strip() for line in turns.splitlines() if line.strip()
                        )
                self._save_context()
                if f == legacy:
                    try:
                        legacy.unlink()
                    except OSError:
                        pass
            except Exception:
                log.warning("Failed to parse session JSON, resetting: %s", f)
            self._turn_count = 0
            return

        # New plaintext format
        parts = raw_text.split("\n---\n", maxsplit=2)
        if len(parts) != 3:
            # Fallback for malformed plaintext: preserve as turns only.
            self._turns = raw_text
            self._turn_count = 0
            return

        persona_block, summary_block, turns_block = parts
        if persona_block.startswith("persona="):
            self._persona = persona_block[len("persona="):].strip()
        else:
            self._persona = persona_block.strip()

        if summary_block.startswith("summary="):
            self._summary = summary_block[len("summary="):].strip()
        else:
            self._summary = summary_block.strip()

        self._turns = turns_block.strip()
        self._turn_count = 0

    @staticmethod
    def _migrate_legacy(entries: list[dict]) -> list[str]:
        """Convert old [{role,content,ts}] to compact prose ['u: ...', 'a: ...']."""
        lines = []
        for e in entries:
            if isinstance(e, str):
                s = e.strip()
                if s:
                    lines.append(s)
                continue
            role = "u" if e.get("role") == "user" else "a"
            content = str(e.get("content", "")).replace("\n", " / ").replace(";", ",").strip()
            lines.append(f"{role}: {content}")
        return lines

    def _turn_lines(self) -> list[str]:
        """Return compact turn entries from semicolon-separated turns string."""
        if not self._turns.strip():
            return []
        return [part.strip() for part in self._turns.split(";") if part.strip()]

    def _turn_count_total(self) -> int:
        """Count user turns from compact entries."""
        return sum(1 for line in self._turn_lines() if line.startswith("u:"))

    def _save_context(self) -> None:
        """Persist session in plaintext 3-block format."""
        SESSIONS_DIR.mkdir(parents=True, exist_ok=True)
        self._session_file().write_text(
            "\n---\n".join(
                [
                    f"persona={self._persona.strip()}",
                    f"summary={self._summary.strip()}",
                    self._turns.strip(),
                ]
            )
            + "\n",
            encoding="utf-8",
        )

    def add_turn(self, user_msg: str, assistant_msg: str) -> None:
        """Record a conversation exchange as semicolon-separated compact entries."""
        clean_user = user_msg.replace("\n", " / ").replace(";", ",").strip()
        clean_assistant = assistant_msg[:2000].replace("\n", " / ").replace(";", ",").strip()

        lines = self._turn_lines()
        lines.extend([f"u: {clean_user}", f"a: {clean_assistant}"])

        self._turn_count += 1
        # Hard cap: never exceed MAX_CONTEXT_TURNS (pair = 2 entries)
        max_entries = MAX_CONTEXT_TURNS * 2
        if len(lines) > max_entries:
            lines = lines[-max_entries:]

        self._turns = ";".join(lines)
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
        self._turns = ";".join(lines[-keep_count:])
        self._turn_count = 0
        self._save_context()
        log.info("compact: done, summary=%d chars, kept=%d lines",
                 len(summary), keep_count)
        return summary

    async def force_compact(self) -> str | None:
        """Run compaction manually with lock to avoid concurrent writes."""
        lock = self._get_lock()
        async with lock:
            return await self.compact()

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
            parts += ["[Recent conversation:]", "\n".join(self._turn_lines()), ""]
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
