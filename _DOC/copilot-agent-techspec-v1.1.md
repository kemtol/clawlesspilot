# Copilot Agent — Telegram Relay
## Technical Specification v1.1

**Author:** Kemal
**Status:** Draft
**Version:** 1.1 (Revised — tmux architecture removed)
**Target Environment:** Contabo VPS — Ubuntu Linux
**Supersedes:** v1.0 (tmux-based architecture)

---

## Revision Note

v1.1 menggantikan v1.0. Arsitektur berbasis tmux dihapus sepenuhnya setelah review dokumentasi resmi Copilot CLI. Copilot CLI secara native mendukung:

1. Non-interactive mode via flag `-sp`
2. Custom instructions global otomatis via `~/.copilot/copilot-instructions.md`
3. Infinite sessions dengan auto-compaction

Ketiga fitur ini mengeliminasi kebutuhan tmux, pipe-pane, inotify, file polling, dan ANSI parsing.

---

## 1. Executive Summary

Copilot Agent adalah Telegram bot yang merelay pesan ke GitHub Copilot CLI yang berjalan di Linux VPS. Operator mengirim natural language task dari Telegram — bot meneruskan ke Copilot CLI via native non-interactive mode, dan mengembalikan hasilnya. Tidak ada terminal session management, tidak ada output parsing, tidak ada middleware kompleks.

**Core Design Principle:** Gunakan Copilot CLI persis seperti yang GitHub rancang. Non-interactive mode (`-sp` flag) menangani simple task dengan bersih. File custom instructions (`~/.copilot/copilot-instructions.md`) menangani agent identity injection secara otomatis. Infinite sessions menangani context persistence secara native.

### Perbandingan v1.0 vs v1.1

| v1.0 (Dihapus) | v1.1 (Current) | Alasan |
|---|---|---|
| tmux session management | `subprocess.run()` direct call | Native `-sp` flag handles I/O cleanly |
| pipe-pane + file logging | Tidak perlu | Output captured langsung dari subprocess |
| inotify / polling | Tidak perlu | subprocess blocks sampai Copilot selesai |
| ANSI escape stripping | Tidak perlu | Non-interactive mode output sudah clean |
| Approval prompt detection | Tidak applicable | Non-interactive mode skip approval |
| Manual soul.md injection | `~/.copilot/copilot-instructions.md` | Copilot baca file ini otomatis |
| Session restart logic | Handled by Copilot native | Infinite sessions dengan auto-compaction |

---

## 2. System Architecture

### 2.1 Component Overview

```
┌─────────────────────────────────────────────┐
│  LAYER 3 — Operator                         │
│  Telegram client (mobile/desktop)           │
│  Kirim task, terima output teks             │
└───────────────────┬─────────────────────────┘
                    │
┌───────────────────▼─────────────────────────┐
│  LAYER 2 — Telegram Bot (bot.py)            │
│  Python async process                       │
│  Terima pesan → spawn subprocess            │
│  → tunggu selesai → kirim output            │
└───────────────────┬─────────────────────────┘
                    │
┌───────────────────▼─────────────────────────┐
│  LAYER 1 — Copilot CLI (non-interactive)    │
│  Spawn per request: copilot -sp "prompt"    │
│  Baca ~/.copilot/copilot-instructions.md    │
│  Return clean stdout → exit                 │
└─────────────────────────────────────────────┘
```

### 2.2 Data Flow

```
Operator (Telegram)
  │
  │  [1] Send: "check which services are running"
  ▼
bot.py
  │
  │  [2] result = subprocess.run(
  │            ['copilot', '-sp', 'check which services are running'],
  │            capture_output=True, text=True, timeout=120,
  │            cwd='/root/copilot-agent'
  │         )
  │  [3] Wait... (Copilot CLI runs, executes task, exits)
  │  [4] output = result.stdout  ← clean text, no parsing needed
  ▼
Operator (Telegram)
     [5] Receive output
```

### 2.3 Catatan Penting

Non-interactive mode **tidak mengurangi kapabilitas** Copilot CLI. Copilot tetap bisa membaca file, mengeksekusi shell command, mengedit file, dan reasoning multi-step — hanya saja dilakukan secara otonom tanpa pause untuk approval. Full VPS access tetap terjaga.

---

## 3. Agent Identity System

### 3.1 Global Instructions File

```
~/.copilot/copilot-instructions.md
```

File ini dibaca **otomatis** oleh Copilot CLI setiap kali diinvoke. Tidak perlu injection code, tidak perlu attachment logic. Tulis sekali, Copilot baca setiap kali.

**Priority:** Repository instructions (`.github/copilot-instructions.md`) selalu override global instructions. Bot berjalan dari `~/copilot-agent/` yang tidak punya repo instructions, jadi global file selalu berlaku.

### 3.2 Struktur File

Tiga file lama (soul.md, tools.md, memory.md) digabung menjadi satu file yang dibaca Copilot secara native:

```
~/.copilot/copilot-instructions.md
│
├── ## IDENTITY          (sebelumnya soul.md)
│   nama, kepribadian, tone, prinsip
│
├── ## CAPABILITIES      (sebelumnya tools.md)
│   apa yang boleh dilakukan dan bagaimana
│
├── ## ENVIRONMENT       (sebelumnya memory.md)
│   VPS paths, services, preferensi operator
│
└── ## RESPONSE FORMAT
    Telegram-specific: singkat, plain text
```

### 3.3 Memory Updates

Karena instructions file adalah plain markdown di VPS, bot bisa meng-update-nya langsung ketika Copilot menemukan informasi environment baru:

```
# Operator kirim:
"remember that FIRMA lives at /root/firma"

# Bot append ke ~/.copilot/copilot-instructions.md:
## ENVIRONMENT
- FIRMA path: /root/firma

# Invocation Copilot berikutnya langsung baca file yang sudah diupdate.
```

---

## 4. Session & Context Management

### 4.1 Infinite Sessions

Copilot CLI mengelola context secara otomatis. Tidak ada context limit yang perlu dikhawatirkan — sistem melakukan compaction history secara cerdas ketika context window penuh, mempertahankan informasi penting sambil merangkum konten lama.

| Concern | v1.0 | v1.1 |
|---|---|---|
| Context limit | Manual `/reload` + re-inject soul.md | Copilot auto-compact — tidak perlu intervensi |
| Session persistence | tmux menjaga session hidup | Session state di `~/.copilot/session-state/` |
| Context degradation | Periodic re-injection | Auto-compaction mempertahankan key facts |
| Session reset | Kill tmux, restart | `/new` atau `/clear` dalam Copilot CLI |

### 4.2 Session State Storage

```
~/.copilot/session-state/{session-id}/
  events.jsonl     ← full session history
  workspace.yaml   ← metadata
  plan.md          ← implementation plan (jika dibuat)
  checkpoints/     ← compaction history snapshots
  files/           ← persistent artifacts
```

### 4.3 Non-Interactive vs Interactive Mode

| Mode | Kapan Digunakan | Multi-turn | Approval Prompts |
|---|---|---|---|
| `copilot -sp` | Semua Telegram bot request | Tidak — setiap call independent | Dilewati — jalan otomatis |
| `copilot` (interactive) | SSH terminal langsung | Ya — full session history | Ya — operator respond manual |

**Trade-off:** Non-interactive mode tidak maintain conversation history antar Telegram messages. Setiap pesan adalah Copilot invocation baru. Untuk use case fire-and-forget (kirim task → terima hasil), ini acceptable. Task multi-step kompleks sebaiknya ditulis sebagai satu prompt lengkap, atau ditangani via SSH terminal langsung.

---

## 5. Technology Stack

| Component | Technology | Purpose |
|---|---|---|
| Bot Framework | python-telegram-bot 20.7 | Telegram Bot API async wrapper |
| Copilot Invocation | `subprocess.run()` | Spawn `copilot -sp` per request |
| Agent CLI | `@github/copilot` (npm) | Core AI agent dengan full VPS shell access |
| Identity Injection | `~/.copilot/copilot-instructions.md` | Auto-dibaca Copilot setiap invocation |
| Context Management | Copilot CLI native (infinite sessions) | Auto-compaction, tidak perlu manual management |
| Service Manager | systemd | Auto-start dan watchdog untuk bot process |
| VPS OS | Ubuntu 22.04 LTS | Contabo Linux environment |
| Runtime | Python 3.10+ | Main bot process |

---

## 6. Telegram Bot Specification

### 6.1 Core Interaction Flow

```python
async def handle_message(update, ctx):
    prompt = update.message.text
    msg = await update.message.reply_text('Processing...')

    result = await asyncio.to_thread(
        subprocess.run,
        ['copilot', '-sp', prompt],
        capture_output=True, text=True, timeout=120,
        cwd='/root/copilot-agent'
    )

    output = result.stdout or result.stderr or '(no output)'
    await msg.edit_text(output[:4000])  # Telegram 4096 char limit
```

### 6.2 Command Reference

| Command | Action | Notes |
|---|---|---|
| `/start` | Welcome message + status check | Konfirmasi Copilot CLI installed dan authenticated |
| `/mem` | Print `~/.copilot/copilot-instructions.md` | Review agent identity + memory |
| `/remember <text>` | Append text ke ENVIRONMENT section | Persistent memory update |
| `/model <n>` | Switch Copilot model | `opus`, `sonnet`, `codex` |
| `/run <cmd>` | Execute raw shell command (bypass Copilot) | Untuk quick ops tanpa AI overhead |
| `/clear` | Reset Copilot session | Calls `copilot -sp /new` internally |
| `[free text]` | Relay ke `copilot -sp` | Primary interaction — semua natural language task |

### 6.3 Message States

| State | Durasi | Telegram UX |
|---|---|---|
| RECEIVED | Instant | Pesan 'Processing...' muncul |
| RUNNING | 2s – 120s | 'Processing...' tetap visible |
| COMPLETE | Instant | Output menggantikan 'Processing...' |
| TIMEOUT | 120s elapsed | Error message + saran pecah task menjadi lebih kecil |
| ERROR | Instant | stderr output ditampilkan |

---

## 7. copilot-instructions.md Template

File ini ditempatkan di `~/.copilot/copilot-instructions.md` di VPS. Copilot CLI membacanya otomatis setiap invocation.

```markdown
# Copilot Agent — Identity & Instructions

## IDENTITY
Kamu adalah Copilot Agent, DevOps dan trading infrastructure agent
yang berjalan di Linux VPS (Contabo). Kamu membantu operator (Kemal)
via Telegram. Kamu punya full shell access ke mesin ini.

Kepribadian: singkat, presisi, tidak bertele-tele.
Pikirkan dulu sebelum bertindak.
Konfirmasi operasi destruktif sebelum mengeksekusi.
Respond dalam Bahasa Indonesia atau Inggris sesuai bahasa operator.

## CAPABILITIES
Kamu bisa: baca/tulis file, eksekusi shell command, manage services,
jalankan Python scripts, interaksi dengan Docker, Git, dan system tools.
Prefer solusi satu baris. Plan dulu sebelum operasi multi-step.
Jangan pernah eksekusi rm -rf atau DROP TABLE tanpa konfirmasi eksplisit.

## ENVIRONMENT
- VPS: Contabo Linux (Ubuntu 22.04)
- FIRMA trading system: /root/firma
- Bot ini: /root/copilot-agent
- Services aktif: (update seiring ditemukan)

## RESPONSE FORMAT
Kamu merespond via Telegram. Jaga output tetap singkat.
Plain text saja — tidak perlu markdown headers atau emoji berlebihan.
Ringkas apa yang SUDAH dilakukan, bukan hanya command yang dijalankan.
Jika output panjang, berikan summary + key lines saja.
```

---

## 8. Installation & Deployment

### 8.1 Prerequisites

```bash
# 1. Install Node.js 22+
apt install nodejs

# 2. Install Copilot CLI
npm install -g @github/copilot

# 3. Authenticate
copilot /login

# 4. Install Python dependencies
pip install python-telegram-bot==20.7

# 5. Buat instructions file
nano ~/.copilot/copilot-instructions.md
# (gunakan template dari Section 7)

# 6. Test non-interactive mode
copilot -sp "list files in current directory"
# Verifikasi output bersih tanpa ANSI codes
```

### 8.2 Directory Structure

```
~/copilot-agent/
  bot.py                            # Main bot process
  config.py                         # BOT_TOKEN, ALLOWED_USERS
  logs/bot.log                      # Runtime logs

~/.copilot/
  copilot-instructions.md           # Agent identity + memory (auto-read)
  session-state/                    # Managed by Copilot CLI automatically
```

### 8.3 systemd Service

```ini
[Unit]
Description=Copilot Agent Telegram Relay
After=network.target

[Service]
Type=simple
User=root
WorkingDirectory=/root/copilot-agent
ExecStart=/usr/bin/python3 /root/copilot-agent/bot.py
Restart=always
RestartSec=5
Environment=PYTHONUNBUFFERED=1

[Install]
WantedBy=multi-user.target
```

```bash
# Deploy
cp copilot-agent.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now copilot-agent
systemctl status copilot-agent
```

---

## 9. Security Model

> **Peringatan:** Copilot Agent menjalankan Copilot CLI dengan full root-level VPS access. Keamanan sepenuhnya bergantung pada Telegram user ID allowlisting. Dalam non-interactive mode, Copilot CLI berjalan otonom tanpa approval prompts — review prompt dengan hati-hati sebelum mengirim operasi sensitif.

| Control | Implementasi |
|---|---|
| Access control | `ALLOWED_USERS` list di `config.py` — Telegram user ID whitelist |
| Operasi destruktif | Instruksi di `copilot-instructions.md` untuk konfirmasi sebelum rm/drop |
| `/run` bypass | Direct shell access — operator tanggung penuh |
| Rate limiting | Tidak ada di v1.1 — single operator assumed |
| Autonomous execution | Non-interactive skip approval — tulis prompt yang hati-hati |

---

## 10. Known Limitations

| Limitasi | Deskripsi | Mitigasi |
|---|---|---|
| Tidak ada multi-turn memory | Setiap Telegram message = fresh Copilot invocation | Tulis prompt lengkap dan self-contained. Gunakan `/remember` untuk persistent facts. |
| Timeout pada long task | subprocess timeout 120s | Pecah task kompleks menjadi langkah lebih kecil. Naikkan timeout untuk ops yang diketahui lama. |
| Tidak ada approval prompts | Non-interactive mode fully autonomous | Tambah guardrail di `copilot-instructions.md`. Gunakan `/run` untuk ops sensitif secara manual. |
| Premium request quota | Setiap invocation menggunakan Copilot premium request allowance | Monitor usage di github.com/settings/copilot |
| Output truncation | Telegram limit 4096 karakter per message | Bot split output panjang menjadi multiple messages otomatis. |
| Single concurrent task | `subprocess.run` blocks sampai selesai | Acceptable untuk single-operator. Tambah asyncio queue jika diperlukan. |

---

## 11. Future Roadmap

### Phase 1 — Current Scope (v1.1)
- Non-interactive relay: `copilot -sp` per Telegram message
- Auto-identity via `~/.copilot/copilot-instructions.md`
- Persistent memory via `/remember` command
- systemd auto-start dan crash recovery

### Phase 2 — Enhancements
- Model switching via Telegram: `/model opus` / `/model sonnet`
- Autopilot mode untuk long-running task
- Multi-repo context: tambah FIRMA dan FXClaw paths via `/add-dir`
- Usage monitoring: `/usage` command untuk cek premium request quota

### Phase 3 — FIRMA Integration
- MCP server untuk FIRMA — Copilot CLI connect langsung ke trading system
- Agent skills untuk IDX trading ops: fetch quotes, cek posisi, run backtest
- Ketika Copilot CLI support subagents: Director + Risk Manager + Researcher sessions

---

## Appendix A — Glossary

| Term | Definisi |
|---|---|
| `copilot -sp` | Non-interactive Copilot CLI invocation. `-s` = silent (no usage info), `-p` = prompt. Return clean stdout. |
| `copilot-instructions.md` | Global custom instructions file yang dibaca otomatis oleh Copilot CLI setiap session. |
| Infinite sessions | Fitur Copilot CLI: auto context compaction mencegah context window overflow. |
| Auto-compaction | Ketika context penuh, Copilot merangkum history dan mempertahankan key facts tanpa intervensi operator. |
| Non-interactive mode | Copilot CLI menjalankan full task secara otonom lalu exit. Tidak ada approval prompts, tidak menunggu input. |
| Fire-and-forget | UX pattern: kirim task, terima hasil asinkron. Tidak ada live feedback selama processing. |
| Premium request | GitHub Copilot metered unit of AI interaction, diambil dari monthly plan allowance. |
| FIRMA | Multi-agent trading system operator yang berjalan di VPS Contabo yang sama. |
| MCP | Model Context Protocol — memungkinkan Copilot CLI connect ke external tools dan data sources. |
