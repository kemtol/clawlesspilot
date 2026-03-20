"""
Copilot CLI Output Parser (Global)
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~
Shared parser for all agents. Parses the raw tmux capture-pane buffer
from a Copilot CLI session.

tmux buffer format:
  ❯ <user message>       — user prompt
  ● <copilot response>   — bot response line
    <continuation>       — indented continuation / line-wrapped text
  └ <sub-info>           — nested info line
  ◎ <thinking>           — thinking indicator
  (status bar chrome)    — model info, keybindings, path etc.
"""

import logging
import re

log = logging.getLogger("copilot-parser")

# ── ANSI / non-printable cleaning ───────────────────────────────────────────

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[a-zA-Z]|\x1b\].*?\x07|\x1b\[.*?[@-~]")
_NONPRINT_RE = re.compile(
    r"[^\x20-\x7E\n\t"
    r"\u00C0-\u024F"     # Latin extended
    r"\u0400-\u04FF"     # Cyrillic
    r"\u4E00-\u9FFF"     # CJK
    r"\u2500-\u257F"     # box-drawing
    r"●❯⎇└─•◎✅❌⚠️🤖📊🧠🔄💡"
    r"]"
)

# UI chrome patterns to strip (status bar, keybindings, separators)
_CHROME_PATTERNS = [
    re.compile(r"^\s*shift\+tab.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*ctrl\+[a-z].*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*GPT-[\d.]+-Codex.*$", re.MULTILINE),
    re.compile(r"^\s*Remaining reqs\..*$", re.MULTILINE),
    re.compile(r"^[─━═]{4,}.*$", re.MULTILINE),
    re.compile(r"^.*Type @ to mention files.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*# for issues.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*/ for commands.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*\? for shortcuts.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^\s*~/\S.*\[.*\].*$", re.MULTILINE),       # path + git branch
    re.compile(r"^\s*\(medium\).*$", re.MULTILINE),
    re.compile(r"^.*shift\+enter.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*Copilot uses AI.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*run /init to generate.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*Skipped terminal setup.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*Environment loaded:.*MCP server.*$", re.MULTILINE),
    re.compile(r"^.*Added key binding.*$", re.MULTILINE | re.IGNORECASE),
    re.compile(r"^.*switch mode.*run command.*$", re.MULTILINE | re.IGNORECASE),
]

# Busy indicators — Copilot is still processing
_BUSY_PATTERNS = [
    "Thinking",
    "Esc to cancel",
    "Working",
    "Generating",
    "Reading",
    "Searching",
    "Analyzing",
    "Running",
]

# Approval prompt (per TSD §5.3)
_APPROVAL_RE = re.compile(
    r"1\.\s*(Yes|Allow).*\n"
    r".*2\.\s*(Yes,?\s*always|Always allow).*\n"
    r".*3\.\s*(No|Don.t allow|Deny)",
    re.IGNORECASE | re.DOTALL,
)


# ── Cleaning pipeline ──────────────────────────────────────────────────────


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes."""
    return _ANSI_RE.sub("", text)


def _is_conversation_line(line: str) -> bool:
    """Check if a line is part of the conversation (not chrome)."""
    s = line.strip()
    return s.startswith(("●", "❯", "└", "◎", "│"))


def clean(raw: str) -> str:
    """Full cleaning pipeline: ANSI → non-printable → UI chrome → collapse blanks.

    Chrome patterns are only applied to non-conversation lines to avoid
    stripping actual response content that happens to match (e.g. model name).
    """
    text = strip_ansi(raw)
    text = _NONPRINT_RE.sub("", text)

    # Apply chrome patterns line-by-line, preserving conversation lines
    cleaned_lines = []
    for line in text.splitlines():
        if _is_conversation_line(line):
            cleaned_lines.append(line)
            continue
        stripped = line
        for pat in _CHROME_PATTERNS:
            stripped = pat.sub("", stripped)
        cleaned_lines.append(stripped)

    text = "\n".join(cleaned_lines)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


# ── State detection ─────────────────────────────────────────────────────────


def is_busy(text: str) -> bool:
    """Check if the last few lines indicate Copilot is still processing."""
    tail = "\n".join(text.splitlines()[-5:]) if text else ""
    return any(p in tail for p in _BUSY_PATTERNS)


def detect_approval(text: str) -> bool:
    """Check if the output contains a Copilot approval prompt."""
    return bool(_APPROVAL_RE.search(text))


def has_response_after_last_prompt(text: str) -> bool:
    """
    Check if there's a ● response after the last user prompt (❯ with text).
    This detects that Copilot has produced output for the latest message.
    """
    lines = text.splitlines()
    last_prompt_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped.startswith("❯") and len(stripped) > 2:
            last_prompt_idx = i
            break
    if last_prompt_idx == -1:
        return False
    for line in lines[last_prompt_idx + 1:]:
        stripped = line.strip()
        if stripped.startswith("●"):
            return True
    return False


# ── Response extraction ────────────────────────────────────────────────────


def extract_response(capture: str) -> str:
    """
    Parse the Copilot CLI conversation and extract the last bot response.

    Handles:
    - ● prefixed response lines
    - Continuation lines (line-wrapped text without ● prefix)
    - └ nested info lines
    - Multi-part responses with multiple ● blocks
    """
    lines = capture.splitlines()

    # Find the last user prompt (❯ with actual text, not bare ❯)
    last_prompt_idx = -1
    for i in range(len(lines) - 1, -1, -1):
        stripped = lines[i].strip()
        if stripped.startswith("❯") and len(stripped) > 2:
            last_prompt_idx = i
            break

    if last_prompt_idx == -1:
        log.debug("extract_response: no user prompt found")
        return ""

    # Skip continuation lines of the prompt (indented text right after ❯)
    # These are multi-line user messages echoed back
    start_idx = last_prompt_idx + 1
    while start_idx < len(lines):
        s = lines[start_idx].strip()
        if not s or s.startswith("●") or s.startswith("└") or s.startswith("❯"):
            break
        # Check if this looks like a continuation of the user prompt
        # (indented, no marker prefix, appears right after ❯)
        if not lines[start_idx].startswith(" ") and not lines[start_idx].startswith("\t"):
            break
        start_idx += 1

    # Collect response lines after the prompt block
    response_lines: list[str] = []
    in_response = False

    for line in lines[start_idx:]:
        stripped = line.strip()

        # Skip blank lines between sections, but keep blanks within response
        if not stripped:
            if in_response:
                response_lines.append("")
            continue

        # Stop if we hit a new bare ❯ (next input prompt waiting)
        if stripped == "❯":
            break

        # Skip if it's another user prompt (shouldn't happen normally)
        if stripped.startswith("❯"):
            continue

        # Bot response line (● prefix)
        if stripped.startswith("●"):
            in_response = True
            content = stripped[1:].strip()
            if content:
                response_lines.append(content)
            continue

        # Nested info (└ prefix)
        if stripped.startswith("└"):
            if in_response:
                response_lines.append("  " + stripped)
            continue

        # Pipe info (│ prefix)
        if stripped.startswith("│"):
            if in_response:
                response_lines.append("  " + stripped)
            continue

        # Continuation / wrapped line — only include if we're inside a response
        if in_response:
            response_lines.append(stripped)

    # Trim trailing empty lines
    while response_lines and not response_lines[-1]:
        response_lines.pop()

    result = "\n".join(response_lines).strip()
    log.debug("extract_response: got %d chars", len(result))
    return result


# ── Pipe-pane delta extraction ─────────────────────────────────────────────


def extract_from_delta(raw_delta: str) -> str:
    """
    Extract the Copilot response from a raw pipe-pane delta.

    Unlike extract_response() which parses a full 200-line buffer,
    this only sees the NEW terminal output since the last send().
    The delta typically contains:
      1. Echoed user input
      2. Thinking/busy indicators
      3. ● response lines + continuations
      4. Chrome / status bar redraws
      5. Final bare ❯ prompt

    Parsing is simpler because there's no old conversation to confuse things.
    """
    text = strip_ansi(raw_delta)
    text = _NONPRINT_RE.sub("", text)

    lines = text.splitlines()
    response_lines: list[str] = []
    in_response = False
    found_prompt = False

    for line in lines:
        stripped = line.strip()

        # Skip empty lines outside response
        if not stripped:
            if in_response:
                response_lines.append("")
            continue

        # Skip busy/thinking indicators
        if any(p in stripped for p in _BUSY_PATTERNS):
            continue

        # Skip chrome patterns
        is_chrome = False
        for pat in _CHROME_PATTERNS:
            if pat.search(stripped):
                is_chrome = True
                break
        if is_chrome:
            continue

        # The echoed user prompt (❯ with text) — skip it
        if stripped.startswith("❯") and len(stripped) > 2:
            found_prompt = True
            continue

        # Bare ❯ = next input prompt — stop
        if stripped == "❯":
            break

        # ● response line
        if stripped.startswith("●"):
            in_response = True
            content = stripped[1:].strip()
            if content:
                response_lines.append(content)
            continue

        # ◎ thinking line — skip
        if stripped.startswith("◎"):
            continue

        # └ / │ info lines
        if stripped.startswith(("└", "│")):
            if in_response:
                response_lines.append("  " + stripped)
            continue

        # Continuation / wrapped text — only if inside response
        if in_response:
            response_lines.append(stripped)

    # Trim trailing empty lines
    while response_lines and not response_lines[-1]:
        response_lines.pop()

    result = "\n".join(response_lines).strip()
    log.debug("extract_from_delta: got %d chars (prompt_found=%s)",
              len(result), found_prompt)
    return result
