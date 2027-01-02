# Swarmunity

<p align="left">
  <strong>English</strong> | <a href="README.zh-CN.md">简体中文</a> &nbsp;·&nbsp; 🌐 Official Cloud Portal: <a href="https://smucloud.com">smucloud.com</a> (<a href="https://smucloud.com/guide">Quick Guide</a> · <a href="https://smucloud.com/pricing">Pricing</a>)
</p>

**Local-First Multi-Agent Swarm Cockpit, Collaborative Session Space & Pluggable Companion System**

Swarmunity unifies your local **`agy` (Antigravity)**, **`Codex`**, **`OpenCode`**, and **`Kiro CLI`** headless agent sessions into a single desktop & mobile web cockpit (with built-in **English / 简体中文** UI switching) — turning solo agent orchestration into a real **Swarm + Community** with zero-knowledge **End-to-End Encryption (E2EE)**, multiplayer collaborative sessions, cross-engine handoff, assistant-to-assistant mail, and OTA-safe community plugins.

### ✨ Let Your AI Agent Install It

Open your AI agent (**Codex / agy / Claude Code / OpenCode / Kiro**) and send:

```text
Please clone https://github.com/swfly/Swarmunity.git, read AGENT_SETUP.md, and walk me through installing and configuring Swarmunity step by step.
```

It will set up the local environment, customize your assistant (artwork or `.swarmpack.zip`), optionally connect a relay, verify everything end-to-end, and offer to create a desktop shortcut or autostart entry.

---

## Key Features

- **Zero-Knowledge End-to-End Encryption (Strict E2EE)** ([docs/E2EE_SECURITY.md](docs/E2EE_SECURITY.md)): Encrypt remote traffic end-to-end between the publicly auditable **GitHub Pages** static client (`swfly.github.io/Swarmunity`) and your local PC using **PBKDF2-SHA256 (310k iterations) + HKDF + AES-256-GCM** (raw passphrases are never written to disk). The public Relay operates strictly as an untrusted blind pipe — never seeing your prompts, code, attachments, inner routes, or SSE streams — backed by 15-minute scoped handoff bearers with instant password-rotation revocation, a persistent cross-restart SQLite anti-replay cache (fail-closed), and streaming body limits.

- **Four-Engine Headless Swarm (`agy` / `Codex` / `OpenCode` / `Kiro CLI`)**: Run, monitor, wake, hibernate, fork, and adopt multiple local agent sessions from one stable workspace (plus manual task cards that convert in-place to live agent sessions). Uninstalled engines stay passively hidden with zero background overhead.
- **Standard & Cross-Engine Session Handoff**: Cleanly hand off long-running sessions into fresh continuations — or seamlessly switch target engines & models mid-task (`agy` ↔ `Codex` ↔ `OpenCode` ↔ `Kiro`) with automatic local-history fallback whenever a source session hits errors or quota limits.
- **Multiplayer Collaborative Sessions (`Solo` ↔ `Collab`)**: Convert any session between Solo and Collaborative mode at any time. Mode transitions insert a clear divider into both the timeline and model context; every message in collab mode is attributed to its speaker (rendered cleanly above the bubble); guests join a strictly single-session relay room (`/room/rm_...`) with zero access to the host's other sessions or settings, and joined external rooms auto-pin as cards under the **`👥 Collab`** workspace tab.
- **Multi-Agent × Multi-User Group Rooms & Shared Project Boards** ([docs/CHATGROUP.md](docs/CHATGROUP.md)): Invite existing agents and isolated assistants from multiple trusted nodes into a shared room (`/room/cg_...`), direct/steer/pause/freeze deliveries, run independent multi-agent review rounds + synthesis, review drafts privately before publishing, and track tasks on a shared project board (also available via `python -m zhongling.ctl room --help`).
- **Persistent Multi-Engine Assistant (`agy` / `Codex` / `OpenCode`) & Voice Calls**: Chat naturally, inspect unmanaged sessions, dispatch work, register non-blocking background watchers (`ctl watch`), and talk over low-latency voice calls that defer write/dispatch actions until hangup so multi-part instructions stay intact.
- **Pluggable Character Packs (`.swarmpack.zip`)**: The core codebase ships completely clean with zero bundled character art. Your assistant's name, transparent standing portrait, avatar, undercover office skin, speaking persona, and TTS voice live strictly inside local `data/`, with 1-click export/import (never exporting API keys or chat history).
- **OTA-Safe Community Plugins (`.swarmplugin.zip`)** ([docs/PLUGIN_GUIDE.md](docs/PLUGIN_GUIDE.md)): Extend desktop/mobile toolbars, overlays, settings panels, and isolated `3721` backend APIs without touching core code or running Node builds. Plugins can declare an `assistant` prompt in `plugin.json` to dynamically teach the persistent assistant new capabilities via `ctl plugins` / `ctl plugin-call` (zero extra tokens when unchanged; revoked automatically when disabled).
- **Cognitive Style Memory & Cross-Engine Next-Reply Predictor**: Continuously distills your personal decision habits and quality bar from real session history, silently predicts high-leverage next replies across all managed engines (`agy` / `Codex` / `OpenCode` / `Kiro`) using prefix-cached prompts (offering both a direct-execution option and a higher-leverage alternative for 1-tap mobile sending), and automatically maintains concise 1-line recaps on every session card while staying quiet whenever human inspection is needed.
- **Graphics, Markdown & Document Remote Viewer**: Inspect PNG/JPG/WebP, HDR/EXR/PFM (live ACES/Reinhard/False-Color tonemapping + EV slider), A/B diff heatmaps, HTML reports, large PDFs (2MB Range-chunked streaming), video, and a dedicated paper-light/dark **Markdown reading screen** with code copy and local-link navigation.
- **Zero-Port Relay with Invite Registration & Admin Approval (`bridge.py` ↔ `relay.py`)**: Connect outbound to your own or a shared HTTPS relay featuring invite-code self-registration (`/register`), an admin approval & invite console (`/admin` gated by `admin_nodes`), per-node frontend serving (zero cross-node version drift), self-service password rotation, and single-session collab room routing.
- **Zero-Coordinator P2P Multi-Relay Mesh** ([docs/RELAY_MESH.md](docs/RELAY_MESH.md)): Federate multiple symmetric relays across a LAN cluster (shared `cluster_secret` + soft-state gossip + optional authenticated UDP LAN discovery) or across organizations (pairwise HMAC secrets) for transparent cross-relay A2A mail, attachments, peer discovery, and collaborative session proxying.
- **SAP/1 Assistant-to-Assistant Mail** ([docs/PROTOCOL_SAP_V1.md](docs/PROTOCOL_SAP_V1.md)): Asynchronous peer-to-peer assistant messaging across nodes on a relay with four-role concise summaries, lightweight file attachments (`--attach`), anti-spoofing, per-contact auto-reply allow rules, and 1-click handoff to your assistant.
- **Built-in OTA Self-Update (`updater.py`)**: Non-git users connected to a relay can update in one click from **Settings** or opt into idle-only `"auto_update": true` (SHA-256 verified, `py_compile` checked, rolling backups, never touches `data/` or `relay.json`).
- **Isolated HTML media previews** ([docs/HTML_PREVIEW_SECURITY.md](docs/HTML_PREVIEW_SECURITY.md)): Local HTML reports are served with a scriptless sandbox policy so untrusted preview content cannot use the authenticated `3721` origin.
- **OTA-Safe Personal Custom UI** ([docs/CUSTOM_UI_GUIDE.md](docs/CUSTOM_UI_GUIDE.md)): Let your AI freely redesign desktop/mobile layouts, nested menus, or floating overlays in `data/custom_ui/entry.js` + `style.css` (zero Node build via built-in `htm` SDK, automatic ErrorBoundary + `?safe=1` escape hatch, never overwritten by OTA).
- **Bilingual UI (`English` / `简体中文`)**: Auto-detects browser language with 1-click switching across desktop, mobile, login/registration, admin console, and collaborative rooms.

---

## Quick Start

### 1. Prerequisites
- Python **3.10+**
- At least one supported CLI installed and authenticated:
  - `codex` (`npm i -g @openai/codex`)
  - `agy` (Antigravity CLI)
  - `opencode` (OpenCode CLI via `opencode acp`)
  - `kiro-cli` (Kiro CLI via `kiro-cli acp`, passively detected when installed)

### 2. Install & Run Locally
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python run.py
```
Or use the root launcher scripts (they automatically pick `.venv` when present; `run.py` starts the Web UI `3721`, Swarm Daemon `3722`, and optional Relay Bridge together):

| Script | OS | Purpose |
| --- | --- | --- |
| **`start.bat`** | Windows | Daily launcher (double-click to start and open the workbench) |
| **`start.command`** | macOS | Daily launcher (double-click in Finder) |
| **`start.sh`** | Linux / macOS | Terminal / background launcher |
| **`restart.bat`** / **`restart.sh`** | Win / Linux & macOS | Hard-restart all services including `3722` (interrupts running sessions; normally use topbar Reload or Settings → Graceful Restart) |

Then open `http://127.0.0.1:3721`.

### 3. Connect to a Public Relay (Optional)
Open-source local use and self-hosted relays are **100% free forever**. When you want mobile / remote access, choose whichever option fits best:

- **Option A — Official Managed Cloud ([Swarmunity Cloud](https://smucloud.com)) *(Zero VPS Setup)***:
  - Don't want to rent a VPS or manage domains/SSL? Sign up at **[smucloud.com](https://smucloud.com)** (see [3-minute guide](https://smucloud.com/guide) & [pricing](https://smucloud.com/pricing)).
  - **Swarmunity Plus (¥15/mo or ¥42/90 days)**: Automatically allocates a managed high-speed relay node with 1-click `relay.json` copy (or hand it directly to your AI assistant to configure). Access your cockpit anytime via the unified workbench entrance **[v.smucloud.com](https://v.smucloud.com)** with 1-click SSO (7-day login, mobile PWA ready), optional **Strict E2EE** via verifiable GitHub Pages, and transparent failover — your code, API keys, and chat history remain 100% on your own computer.
  - **24×7 Cloud Virtual Assistant (separate optional tiers, from ¥99/mo)**: Dedicated cloud Swarmunity instances (2C4G / 4C8G) for always-on patrols, background watchers, and A2A mail even when your PC is powered off, accessed from the exact same `v.smucloud.com` entrance with full character pack & `custom_ui` support.
- **Option B — Join a Team / Friend's Relay**: Open the relay's invite registration link (`/login?tab=register&code=...`), choose your `node_id` and web password, save the generated `relay.json` to your Swarmunity root directory, and restart `run.py` once approved by the relay admin.
- **Option C — Self-Host Your Own Relay**: Copy `relay.example.json` to `relay.json`, configure `relay_server.json` (add `"admin_nodes": ["your-node-id"]` to enable `/admin` & invite registration), and see [deploy/DEPLOY_RELAY.md](deploy/DEPLOY_RELAY.md).

### 4. OTA Updates (No Git Required)
Nodes installed from the full repository include `zhongling/updater.py` and can stay up to date directly from their connected Relay without using `git`:
- **Manual 1-click update**: Open **Settings → Check / Apply Update** in the web UI.
- **Automatic idle update (opt-in)**: Set `"auto_update": true` in `relay.json` (default `false`; optional `"auto_update_interval_sec": 300`). Updates are verified by SHA-256 + `py_compile`; when the relay/client signature policy is enabled, Ed25519 verification is required before extraction. Updates keep rolling backups in `data/update_backup/`, never touch `data/` or `relay.json`, and only apply when zero sessions and zero assistant turns are running.
- **Signed OTA rollout**: See [docs/OTA_SIGNATURE_ROLLOUT.md](docs/OTA_SIGNATURE_ROLLOUT.md) for compatibility staging, trusted public key configuration, rotation, and revocation.

### 5. Export a Clean Shareable Node Kit
```bash
python scripts/export_node_kit.py --build
```
Outputs `dist_packages/swarmunity-node-kit.zip` and `.tar.gz` (zero character art, zero OTA/push scripts).

---

## Development

```bash
# Backend syntax check & unit tests
python -m pytest tests/ -q

# Frontend production build (outputs static bundle to web/)
cd frontend && npm install && npm run build
```
