#!/usr/bin/env python3
"""
Telegram Channel (v1.1)
~~~~~~~~~~~~~~~~~~~~~~~
Telegram bot handlers for the Copilot Agent.
Non-interactive mode — each message spawns `copilot -sp`.
No tmux, no polling, no ANSI parsing.

Handles:
  - Text messages → agent.ask()
  - Photo/document → save + ask Copilot about the file
    - Commands: /start, /status, /clear, /compact, /model, /mem, /remember, /run
"""

import asyncio
import html
import json
import signal
import subprocess
import sys
from pathlib import Path

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from ..config import (
    INSTRUCTIONS_FILE,
    RELAY_PORT,
    TG_BOT_TOKEN,
    TG_CHAT_ID,
    WORKSPACE_DIR,
    log,
)
from ..core import CopilotAgent

# ── Singleton agent instance ────────────────────────────────────────────────

agent = CopilotAgent()

# In-memory pending attachments: chat_id -> list of saved paths
_pending_attachments: dict[int, list[Path]] = {}


# ── Authorization ───────────────────────────────────────────────────────────


def _authorized(update: Update) -> bool:
    if not TG_CHAT_ID:
        return True
    return str(update.effective_chat.id) == str(TG_CHAT_ID)


# ── Commands ────────────────────────────────────────────────────────────────


async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/start — welcome message."""
    if not _authorized(update):
        return

    await update.message.reply_text(
        "\U0001f916 <b>Copilot Agent</b> — Relay active (v1.1)\n\n"
        "Commands:\n"
        "  /status   — Copilot CLI health\n"
        "  /clear    — reset conversation context\n"
        "  /compact  — paksa compact history session\n"
        "  /model    — switch model (persistent)\n"
        "  /mem      — print instructions file\n"
        "  /remember — add to instructions file\n"
        "  /run &lt;cmd&gt; — raw shell command\n\n"
        "Send text — goes to Copilot CLI.\n"
        "Send photo/file — saved, then asks what to do.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_status(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/status — health check."""
    if not _authorized(update):
        return

    copilot_ok = agent.copilot_installed()
    instructions_ok = INSTRUCTIONS_FILE.exists()

    sessions = agent.list_sessions()
    lines = [
        "\U0001f4ca <b>Copilot Agent Status</b>",
        f"  Copilot CLI: {'\u2705' if copilot_ok else '\u274c not found'}",
        f"  Model: {agent.get_model()}",
        f"  Session: <b>{html.escape(agent.session_id)}</b> ({agent.get_context_count()} turns)",
        f"  Persona: {'<i>' + html.escape(agent.get_persona()[:60]) + '\u2026</i>' if agent.get_persona() else '\u2014 (none)'}",
        f"  Sessions: {len(sessions)} total",
        f"  Instructions: {'\u2705' if instructions_ok else '\u274c missing'}",
        f"  Chat ID: <code>{update.effective_chat.id}</code>",
    ]
    await update.message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)


async def cmd_clear(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/clear \u2014 reset current session context."""
    if not _authorized(update):
        return
    agent.clear_context()
    await update.message.reply_text(
        f"\u2705 Session <b>{html.escape(agent.session_id)}</b> context cleared.",
        parse_mode=ParseMode.HTML,
    )


async def cmd_compact(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/compact — force manual compaction for current session."""
    if not _authorized(update):
        return

    sent = await update.message.reply_text("\u23f3 Compacting history…")
    summary = await agent.force_compact()
    if summary:
        preview = html.escape(summary[:900])
        await sent.edit_text(
            "\u2705 Compaction selesai.\n\n"
            f"<b>Summary:</b>\n<pre>{preview}</pre>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await sent.edit_text(
            "\u2139\ufe0f Belum ada turn lama yang bisa di-compact. "
            "Lanjut chat dulu lalu /compact lagi.",
            parse_mode=ParseMode.HTML,
        )


async def cmd_session(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/session [new|switch <id>|list] \u2014 manage conversation sessions."""
    if not _authorized(update):
        return

    args = ctx.args or []
    sub = args[0].lower() if args else ""

    if sub == "new":
        name = args[1] if len(args) > 1 else None
        sid = agent.new_session(name)
        await update.message.reply_text(
            f"\u2705 New session: <b>{html.escape(sid)}</b>",
            parse_mode=ParseMode.HTML,
        )
    elif sub == "switch" and len(args) > 1:
        sid = args[1]
        agent.switch_session(sid)
        await update.message.reply_text(
            f"\u2705 Switched to: <b>{html.escape(sid)}</b> ({agent.get_context_count()} turns)",
            parse_mode=ParseMode.HTML,
        )
    elif sub == "list":
        sessions = agent.list_sessions()
        if not sessions:
            await update.message.reply_text("No sessions yet.")
            return
        lines = []
        for s in sessions:
            marker = "\u25b6" if s == agent.session_id else "  "
            lines.append(f"{marker} {html.escape(s)}")
        await update.message.reply_text(
            f"\U0001f4cb <b>Sessions</b>\n<pre>{chr(10).join(lines)}</pre>",
            parse_mode=ParseMode.HTML,
        )
    else:
        await update.message.reply_text(
            f"Current: <b>{html.escape(agent.session_id)}</b> ({agent.get_context_count()} turns)\n\n"
            "Usage:\n"
            "  /session list\n"
            "  /session new [name]\n"
            "  /session switch &lt;name&gt;",
            parse_mode=ParseMode.HTML,
        )


async def cmd_model(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/model <name> — switch Copilot CLI model (persistent)."""
    if not _authorized(update):
        return

    model_name = " ".join(ctx.args) if ctx.args else ""
    if not model_name:
        await update.message.reply_text(
            f"Current model: {agent.get_model()}\n\n"
            "Usage: /model <name>\n"
            "Examples: /model claude-sonnet-4, /model gpt-4.1",
        )
        return

    agent.set_model(model_name)
    await update.message.reply_text(f"\u2705 Model set to: {model_name}")


async def cmd_mem(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/mem — print copilot-instructions.md."""
    if not _authorized(update):
        return
    content = agent.read_file(INSTRUCTIONS_FILE)
    await update.message.reply_text(
        f"\U0001f9e0 <b>copilot-instructions.md</b>\n\n"
        f"<pre>{html.escape(content[:3500])}</pre>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_remember(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/remember <text> — append to copilot-instructions.md."""
    if not _authorized(update):
        return
    text = " ".join(ctx.args) if ctx.args else ""
    if not text:
        await update.message.reply_text(
            "Usage: /remember &lt;text&gt;\n"
            "Example: /remember FIRMA lives at /root/firma",
            parse_mode=ParseMode.HTML,
        )
        return

    INSTRUCTIONS_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(INSTRUCTIONS_FILE, "a") as f:
        f.write(f"\n- {text}\n")

    await update.message.reply_text(f"\u2705 Remembered: {html.escape(text)}",
                                    parse_mode=ParseMode.HTML)


async def cmd_run(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/run <cmd> — bypass Copilot, run raw shell command."""
    if not _authorized(update):
        return
    cmd_text = " ".join(ctx.args) if ctx.args else ""
    if not cmd_text:
        await update.message.reply_text(
            "Usage: /run &lt;command&gt;", parse_mode=ParseMode.HTML
        )
        return

    sent = await update.message.reply_text("\u23f3 Executing\u2026")
    output = await agent.run_shell(cmd_text)
    await sent.edit_text(
        f"<pre>{html.escape(output[:4000])}</pre>",
        parse_mode=ParseMode.HTML,
    )


async def cmd_persona(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/persona [text|clear] \u2014 set or view session-specific persona."""
    if not _authorized(update):
        return

    args = ctx.args or []

    if not args:
        persona = agent.get_persona()
        if persona:
            await update.message.reply_text(
                f"\U0001f9e0 <b>Persona ({html.escape(agent.session_id)}):</b>\n"
                f"<pre>{html.escape(persona[:3000])}</pre>",
                parse_mode=ParseMode.HTML,
            )
        else:
            await update.message.reply_text(
                f"Session <b>{html.escape(agent.session_id)}</b> has no persona.\n\n"
                "Usage: /persona &lt;text&gt;\n"
                "       /persona clear",
                parse_mode=ParseMode.HTML,
            )
        return

    if args[0].lower() == "clear":
        agent.clear_persona()
        await update.message.reply_text(
            f"\u2705 Persona cleared for <b>{html.escape(agent.session_id)}</b>.",
            parse_mode=ParseMode.HTML,
        )
        return

    persona_text = " ".join(args)
    agent.set_persona(persona_text)
    await update.message.reply_text(
        f"\u2705 Persona set for <b>{html.escape(agent.session_id)}</b>:\n"
        f"<i>{html.escape(persona_text[:200])}</i>",
        parse_mode=ParseMode.HTML,
    )


# ── Text message handler ───────────────────────────────────────────────────


async def on_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Relay free text to Copilot CLI."""
    if not _authorized(update):
        return
    text = (update.message.text or "").strip()
    if not text:
        return

    sent = await update.message.reply_text("\u23f3 Processing\u2026")
    output = await agent.ask(text)
    await _send_result(sent, output)


# ── Attachment handlers (photo / document) ──────────────────────────────────

_ATTACH_KB = InlineKeyboardMarkup([
    [
        InlineKeyboardButton("\U0001f50d Analisa", callback_data="attach_analisa"),
        InlineKeyboardButton("\U0001f4dd Describe", callback_data="attach_describe"),
    ],
    [
        InlineKeyboardButton("\u274c Cancel", callback_data="attach_cancel"),
    ],
])


async def _save_attachment(update: Update, ctx: ContextTypes.DEFAULT_TYPE, kind: str) -> Path | None:
    """Download photo/document and save to workspace. Returns saved path."""
    WORKSPACE_DIR.mkdir(parents=True, exist_ok=True)

    if kind == "photo":
        photo = update.message.photo[-1]
        tg_file = await ctx.bot.get_file(photo.file_id)
        filename = f"telegram_{photo.file_unique_id}.jpg"
    elif kind == "document":
        doc = update.message.document
        tg_file = await ctx.bot.get_file(doc.file_id)
        orig = doc.file_name or f"doc_{doc.file_unique_id}"
        filename = f"telegram_{orig}"
    else:
        return None

    save_path = WORKSPACE_DIR / filename
    await tg_file.download_to_drive(str(save_path))
    log.info("Attachment saved: %s", save_path)
    return save_path


async def on_photo(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Intercept photo — save, then ask user what to do."""
    if not _authorized(update):
        return

    path = await _save_attachment(update, ctx, "photo")
    if not path:
        return

    chat_id = update.effective_chat.id
    _pending_attachments.setdefault(chat_id, []).append(path)

    caption = (update.message.caption or "").strip()
    label = f"\U0001f4f7 <b>{html.escape(path.name)}</b> saved."
    if caption:
        label += f"\nCaption: <i>{html.escape(caption)}</i>"
    label += "\n\nMau diapain?"

    await update.message.reply_text(label, parse_mode=ParseMode.HTML, reply_markup=_ATTACH_KB)


async def on_document(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Intercept document — save, then ask user what to do."""
    if not _authorized(update):
        return

    path = await _save_attachment(update, ctx, "document")
    if not path:
        return

    chat_id = update.effective_chat.id
    _pending_attachments.setdefault(chat_id, []).append(path)

    caption = (update.message.caption or "").strip()
    label = f"\U0001f4c4 <b>{html.escape(path.name)}</b> saved."
    if caption:
        label += f"\nCaption: <i>{html.escape(caption)}</i>"
    label += "\n\nMau diapain?"

    await update.message.reply_text(label, parse_mode=ParseMode.HTML, reply_markup=_ATTACH_KB)


async def on_attach_button(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """Handle inline button for attachment actions."""
    query = update.callback_query
    await query.answer()

    chat_id = query.message.chat.id
    if TG_CHAT_ID and str(chat_id) != str(TG_CHAT_ID):
        return

    action = query.data.replace("attach_", "")
    paths = _pending_attachments.pop(chat_id, [])

    if action == "cancel" or not paths:
        await query.edit_message_text("\u274c Cancelled.")
        return

    action_map = {
        "analisa": "Analisa file ini",
        "describe": "Describe this file",
    }
    verb = action_map.get(action, action)
    file_refs = " ".join(str(p) for p in paths)
    prompt = f"{verb}: {file_refs}"

    await query.edit_message_text(f"\u23f3 {verb}\u2026")
    output = await agent.ask(prompt)
    await _send_result(query.message, output)


# ── Result formatting helpers ───────────────────────────────────────────────


def _format_output(text: str) -> tuple[str, str | None]:
    """Format Copilot output for Telegram. Returns (formatted_text, parse_mode)."""
    text = text[:4000]

    if "```" in text:
        parts = text.split("```")
        result = []
        for i, part in enumerate(parts):
            if i % 2 == 1:
                code = part.lstrip()
                if "\n" in code:
                    first_line, rest = code.split("\n", 1)
                    if first_line and " " not in first_line and len(first_line) < 20:
                        code = rest
                result.append(f"<pre>{html.escape(code)}</pre>")
            else:
                result.append(html.escape(part))
        return "".join(result), ParseMode.HTML

    return html.escape(text), ParseMode.HTML


async def _send_result(sent_msg, output: str) -> None:
    """Edit the 'Processing…' message with the result."""
    formatted, mode = _format_output(output)
    try:
        await sent_msg.edit_text(formatted, parse_mode=mode)
    except Exception:
        # Fallback: send as plain text if HTML parsing fails
        await sent_msg.edit_text(output[:4000])


# ── HTTP healthcheck ────────────────────────────────────────────────────────


async def _health_handler(reader, writer):
    """Tiny HTTP health endpoint."""
    await reader.read(4096)
    copilot_ok = agent.copilot_installed()
    status = "ok" if copilot_ok else "degraded"
    body = (
        f'{{"status":"{status}","service":"copilot-agent",'
        f'"mode":"non-interactive","context_turns":{agent.get_context_count()}}}'
    )
    resp = (
        f"HTTP/1.1 200 OK\r\n"
        f"Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        f"Connection: close\r\n\r\n"
        f"{body}"
    )
    writer.write(resp.encode())
    await writer.drain()
    writer.close()


async def _start_healthcheck():
    server = await asyncio.start_server(_health_handler, "0.0.0.0", RELAY_PORT)
    log.info("Health endpoint on :%d", RELAY_PORT)
    return server


# ── Entry point ─────────────────────────────────────────────────────────────


def run():
    """Start the Telegram bot (blocking)."""
    if not TG_BOT_TOKEN:
        log.error("TG_BOT_TOKEN not set — cannot start.")
        sys.exit(1)

    log.info("Starting Copilot Agent v1.1 — non-interactive mode")
    log.info("Model: %s", agent.get_model())
    log.info("Session: %s (%d turns)", agent.session_id, agent.get_context_count())
    log.info("Chat ID filter: %s", TG_CHAT_ID or "(open)")
    log.info("Instructions: %s", INSTRUCTIONS_FILE)

    app = ApplicationBuilder().token(TG_BOT_TOKEN).build()

    app.add_handler(CommandHandler("start", cmd_start))
    app.add_handler(CommandHandler("status", cmd_status))
    app.add_handler(CommandHandler("session", cmd_session))
    app.add_handler(CommandHandler("clear", cmd_clear))
    app.add_handler(CommandHandler("compact", cmd_compact))
    app.add_handler(CommandHandler("persona", cmd_persona))
    app.add_handler(CommandHandler("model", cmd_model))
    app.add_handler(CommandHandler("mem", cmd_mem))
    app.add_handler(CommandHandler("remember", cmd_remember))
    app.add_handler(CommandHandler("run", cmd_run))
    app.add_handler(CallbackQueryHandler(on_attach_button, pattern=r"^attach_"))
    app.add_handler(MessageHandler(filters.PHOTO, on_photo))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_message))

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(_start_healthcheck())

    def _shutdown(sig, frame):
        log.info("Received %s, shutting down…", signal.Signals(sig).name)
        sys.exit(0)

    signal.signal(signal.SIGTERM, _shutdown)
    signal.signal(signal.SIGINT, _shutdown)

    app.run_polling(drop_pending_updates=True)
