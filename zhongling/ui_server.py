"""Hot-reloadable Web UI & Agentic BFF Server for Zhongling (钟灵) — Port 3721.

Completely decoupled from `zhongling.daemon` (port 3722):
- Serves `web/` with zero browser cache + live file-watcher hot-reload over SSE
  (CSS hot-swaps in place without refreshing; HTML/JS triggers smart reload)
- Runs semi-agentic distillation / briefing / chat using the user's configured
  `preferences.agentic_model`, so editing `agentic.py` or `ui_server.py`
  hot-reloads cleanly via `uvicorn --reload` with ZERO interruption to running
  `agy` workers in the Swarm Daemon!
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import mimetypes
import os

mimetypes.add_type("font/woff2", ".woff2")
import py_compile
import re
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import __version__, chat_attachments as files
from .a2a import A2AManager
from .agentic import chat_with_zhongling, generate_briefing
from .assistant_session import AssistantSessionManager, is_assistant_internal_text, UPLOADS_DIR, save_assistant_upload
from .brand import BrandManager
from .bridge import load_bridge_config, normalize_relay_ws_url
from .character_pack import export_character_pack, import_character_pack
from .config import BASE_DIR, DAEMON_URL, DATA_DIR, DEFAULT_AGENTIC_MODEL, DEFAULT_HOST, DEFAULT_PORT, WEB_DIR
from .drain import DaemonDrainManager
from .handoff import (
    COMPACT_SUGGEST_MIN_TOKENS,
    HANDOFF_SUGGEST_MIN_MB,
    HANDOFF_SUGGEST_MIN_MEDIA_MB,
    HANDOFF_SUGGEST_MIN_MESSAGES,
    HandoffManager,
    attach_session_sizes,
)
from .http_compress import SafeGZipMiddleware
from .pwa_assets import build_pwa_redirect, normalize_url_prefix, serve_pwa_asset
from .media_viewer import (
    HDR_SUFFIXES,
    HTML_SUFFIXES,
    IMAGE_SUFFIXES,
    PDF_SUFFIXES,
    RangeNotSatisfiableError,
    SVG_SUFFIXES,
    TEXT_SUFFIXES,
    VIDEO_SUFFIXES,
    classify_path,
    compute_diff_stats,
    get_or_build_video_preview,
    inspect_media,
    list_directory_media,
    parse_media_path,
    read_raw_media,
    read_raw_media_range,
    render_diff_image,
    render_media_image,
    render_media_image_cached,
    resolve_site_asset,
)
from .models import ChatMessage, DashboardSnapshot, ManagedRecord, ManagedWorkSnapshot
import posixpath
from .a2a_proto import format_address, normalize_node_address, normalize_node_address_list, to_apex_domain
from .collab import CollabManager
from .e2ee import E2EEManager, E2EEReplayStoreError
from .engine_settings import EngineSecretStore, EngineSettingsManager
from .opencode_providers import OpenCodeProviderManager
from .chatgroup_node import ChatgroupNode
from .group_assistant import GroupAssistant
from .persona import PersonaManager
from .knowledge_memory import KnowledgeMemoryManager
from .lang import get_language_config, update_language_config
from .plugins import PluginBackendASGI, PluginManager
from .style_memory import StyleMemoryManager
from .swarm import AGY_BRAIN_DIR, _transcript_signature, load_messages_from_transcript, load_opencode_models_cache, probe_opencode_models_cli
from .uploads import (
    CHUNK_SIZE_BYTES,
    FILE_EXT_MIME,
    MAX_CHUNK_BYTES,
    MAX_UPLOAD_BYTES,
    ChunkedUploadManager,
    InvalidUploadError,
    get_max_large_upload_bytes,
    normalize_file_mime,
    resolve_upload_filename,
    sanitize_display_filename,
    save_general_upload,
)
try:
    from .updater import NodeUpdater, OTA_FULL_RESTART_CODE
except ImportError:  # Standalone node deployment kits omit OTA updater cleanly
    NodeUpdater = None  # type: ignore[assignment]
    OTA_FULL_RESTART_CODE = 76
from .usage_monitor import UsageMonitor
from .voice import VoiceManager, pick_fast_voice_model
from .watchers import WatcherManager
from .routines import RoutineManager

UI_RELOAD_EXIT_CODE = 75


class UpdateApplyReq(BaseModel):
    force: bool = False


class HandoffStartReq(BaseModel):
    next_focus: str = ""
    new_title: str = ""
    hibernate_old: bool = True
    target_engine: str = ""
    target_model: str = ""
    target_effort: str = ""
    target_ssh_host: str | None = None
    target_cwd: str = ""
    direct_fallback: bool = False


class HandoffBatchReq(BaseModel):
    work_ids: list[str] | None = None
    min_mb: float = HANDOFF_SUGGEST_MIN_MB
    min_media_mb: float = HANDOFF_SUGGEST_MIN_MEDIA_MB
    min_messages: int = HANDOFF_SUGGEST_MIN_MESSAGES
    next_focus: str = ""
    hibernate_old: bool = True
    include_hibernated: bool = False
    direct_fallback: bool = False
    wait_timeout: float = 300.0


class CompactBatchReq(BaseModel):
    work_ids: list[str] | None = None
    min_tokens: int = COMPACT_SUGGEST_MIN_TOKENS
    max_mb: float = HANDOFF_SUGGEST_MIN_MB
    max_media_mb: float = HANDOFF_SUGGEST_MIN_MEDIA_MB
    wait_timeout: float = 120.0


class PluginToggleReq(BaseModel):
    enabled: bool = True


class CollabModeReq(BaseModel):
    mode: str = Field(pattern="^(solo|collab)$")
    host_name: str = ""
    allowed_nodes: list[str] | None = None
    is_public: bool = False
    notify_via_a2a: bool = False
    notify_targets: list[str] = Field(default_factory=list)
    notify_note: str = Field(default="", max_length=300)


class AssistantGuestRoomReq(BaseModel):
    title: str = Field(default="", max_length=120)
    host_name: str = Field(default="", max_length=40)
    guest_intro: str = Field(default="", max_length=500)
    is_public: bool = True
    allowed_nodes: list[str] = Field(default_factory=list)
    notify_via_a2a: bool = False
    notify_targets: list[str] = Field(default_factory=list)
    notify_note: str = Field(default="", max_length=300)


class CollabRoomSendReq(BaseModel):
    prompt: str = Field(min_length=1, max_length=24000)
    sender: str = ""
    sender_node: str = ""
    images: list[dict[str, Any]] = Field(default_factory=list)


class E2EEConfigReq(BaseModel):
    passphrase: str | None = None
    enabled: bool | None = None
    strict: bool | None = None
    disable: bool = False


class E2EETotpCodeReq(BaseModel):
    code: str = Field(min_length=4, max_length=16)


class ChatReq(BaseModel):
    message: str = ""
    attachments: list[dict[str, Any]] = Field(default_factory=list)
    model: str | None = None
    voice_mode: bool = False
    interrupt_if_running: bool = False
    quiet_trigger: bool = False


class VoiceTtsReq(BaseModel):
    text: str = Field(min_length=1)
    voice: str | None = None
    rate: str | None = None
    pitch: str | None = None


class VoiceConfigPatchReq(BaseModel):
    tts_provider: str | None = None
    voice: str | None = None
    rate: str | None = None
    pitch: str | None = None
    voice_model: str | None = None
    input_mode: str | None = None
    beep_enabled: bool | None = None
    stt_provider: str | None = None
    stt_api_url: str | None = None
    stt_api_key: str | None = None
    stt_model: str | None = None
    tts_api_url: str | None = None
    tts_api_key: str | None = None
    tts_api_model: str | None = None
    tts_api_voice: str | None = None


class WatcherCreateReq(BaseModel):
    source_work_id: str = Field(min_length=1)
    target_work_id: str = ""
    notify_assistant: bool = False
    prompt: str = ""
    note: str = ""


class RoutineCreateReq(BaseModel):
    kind: str = "once"  # once | recurring
    title: str = ""
    text: str = Field(min_length=1, max_length=4000)
    action_mode: str = "notify"  # notify | assistant_prompt
    run_at: str = ""
    delay: str = ""
    schedule_type: str = ""  # daily | weekdays | interval
    time_of_day: str = ""
    interval_minutes: int = 0
    enabled: bool = True


class RoutinePatchReq(BaseModel):
    title: str | None = None
    text: str | None = None
    action_mode: str | None = None
    run_at: str | None = None
    delay: str | None = None
    schedule_type: str | None = None
    time_of_day: str | None = None
    interval_minutes: int | None = None
    enabled: bool | None = None


class RoutinePauseAllReq(BaseModel):
    paused: bool = True


class ChatConfigPatchReq(BaseModel):
    engine: str | None = None
    codex_model: str | None = None
    codex_effort: str | None = None
    opencode_model: str | None = None


class BrandPatchReq(BaseModel):
    name: str | None = None
    assistant_name: str | None = None
    short_tab: str | None = None
    rail_tag: str | None = None
    doc_title: str | None = None
    undercover_name: str | None = None
    undercover_assistant_name: str | None = None
    undercover_short_tab: str | None = None
    undercover_rail_tag: str | None = None
    undercover_doc_title: str | None = None


class BrandImagePathReq(BaseModel):
    slot: str = Field(min_length=1)
    file: str = Field(min_length=1)
    remove_bg: bool = True
    auto_avatar: bool = False


class DistillReq(BaseModel):
    model: str | None = None


class LocalOpenReq(BaseModel):
    url: str = Field(min_length=1)
    reveal: bool = False


class A2ASendReq(BaseModel):
    to: str = Field(min_length=1, max_length=192)
    summary: str = Field(default="", max_length=600)
    summary_tpl: str = Field(default="", max_length=600)
    body: str = Field(default="", max_length=8000)
    for_user: str = Field(default="", max_length=4000)
    for_llm: str = Field(default="", max_length=8000)
    kind: str = Field(default="request")
    thread_id: str | None = None
    reply_to: str | None = None
    expect_reply: bool | None = None
    max_hops: int = 6
    attachments: list[str] = Field(default_factory=list)
    source: str = Field(default="assistant_ctl")
    include_card: bool = False


class A2AInstructReq(BaseModel):
    to: str = Field(min_length=1, max_length=192)
    instruction: str = Field(min_length=1, max_length=2000)
    kind: str = Field(default="request")
    thread_id: str | None = None
    reply_to: str | None = None
    expect_reply: bool | None = None
    attachments: list[str] = Field(default_factory=list)
    include_card: bool = False


class A2AProfilePatchReq(BaseModel):
    display_name: str | None = Field(default=None, max_length=48)
    bio: str | None = Field(default=None, max_length=120)


class A2ADraftReq(BaseModel):
    msg_id: str = Field(min_length=1, max_length=128)
    source: str = Field(default="user")


class A2AHandoffReq(BaseModel):
    msg_id: str = Field(min_length=1, max_length=128)
    instruction: str = Field(default="", max_length=2000)


class A2AContactCreateReq(BaseModel):
    address: str
    alias: str = ""
    note: str = ""
    reply_mode: str = "manual"
    allow_rule: str = ""


class A2AContactPatchReq(BaseModel):
    reply_mode: str | None = None
    allow_rule: str | None = None
    note: str | None = None
    alias: str | None = None


class A2ARetentionPatchReq(BaseModel):
    auto_cleanup_days: int | None = None
    attachment_retention_days: int | None = None


class A2ACleanupReq(BaseModel):
    mode: str = Field(default="old_read", max_length=32)
    older_than_days: int | None = None
    peer: str = Field(default="", max_length=128)
    include_unread: bool = False
    dry_run: bool = False
    actor: str = Field(default="user", max_length=32)


_EXEC_SUFFIXES = {".bat", ".cmd", ".exe", ".msi", ".ps1", ".vbs", ".com", ".scr", ".reg"}
_POSIX_EXEC_SUFFIXES = {".sh", ".command", ".app", ".pkg", ".dmg", ".run", ".appimage"}
_BROWSER_SUFFIXES = {".html", ".htm"}
_CODE_SUFFIXES = {
    ".py", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".css", ".scss",
    ".json", ".jsonl", ".md", ".markdown", ".txt", ".yaml", ".yml", ".toml", ".ini", ".cfg",
    ".conf", ".sh", ".bash", ".zsh", ".sql", ".xml", ".csv", ".tsv", ".log", ".env",
    ".c", ".cc", ".cpp", ".cxx", ".h", ".hh", ".hpp", ".rs", ".go", ".java", ".kt",
    ".cs", ".rb", ".php", ".lua", ".r", ".cu", ".cuh", ".glsl", ".hlsl", ".slang", ".wgsl",
}


def _parse_local_target(raw_url: str) -> tuple[Path, int | None]:
    s = raw_url.strip()
    line_num: int | None = None

    a2a_target = _parse_a2a_media_uri(s)
    if a2a_target is not None:
        fpath, _att, _uri = _resolve_a2a_media(*a2a_target)
        return fpath, None

    if s.lower().startswith("file:"):
        parsed = urlparse(s)
        frag = parsed.fragment or ""
        m_line = re.search(r"L?(\d+)", frag)
        if m_line:
            line_num = int(m_line.group(1))
        path_part = unquote(parsed.path or "")
        # file:///C:/workspace/app/run.py -> /C:/workspace/app/run.py -> C:/workspace/app/run.py
        if os.name == "nt" and len(path_part) >= 3 and path_part[0] == "/" and path_part[2] == ":":
            path_part = path_part[1:]
        if parsed.netloc and parsed.netloc.lower() != "localhost":
            if os.name == "nt":
                win_tail = path_part.replace("/", "\\")
                path_part = f"\\\\{parsed.netloc}{win_tail}"
            else:
                path_part = f"//{parsed.netloc}{path_part}"
        return Path(path_part), line_num

    # Raw local path, optionally ending with #L123 or :123
    m_frag = re.search(r"#L?(\d+)(?:-L?\d+)?$", s, re.IGNORECASE)
    if m_frag:
        line_num = int(m_frag.group(1))
        s = s[: m_frag.start()]
    else:
        m_colon = re.search(r":(\d+)(?::\d+)?$", s)
        if m_colon and not (len(s) == 2 and s[1] == ":"):
            line_num = int(m_colon.group(1))
            s = s[: m_colon.start()]
    return Path(unquote(s)), line_num


def _open_local_path_sync(target: Path, line_num: int | None, reveal: bool) -> dict[str, Any]:
    if not target.exists():
        raise FileNotFoundError(f"本地路径不存在：{target}")

    resolved = target.resolve()
    suffix = resolved.suffix.lower()

    if os.name == "nt":
        no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        if reveal or (resolved.is_file() and suffix in _EXEC_SUFFIXES):
            subprocess.Popen(["explorer", f"/select,{resolved}"], creationflags=no_win)
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name,
                "line": line_num,
                "action": "explorer",
            }
        if resolved.is_dir():
            os.startfile(str(resolved))  # type: ignore[attr-defined]
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name or str(resolved),
                "line": None,
                "action": "folder",
            }
        if suffix in _BROWSER_SUFFIXES and line_num is None:
            webbrowser.open_new_tab(resolved.as_uri())
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name,
                "line": None,
                "action": "browser",
            }
        code_bin = shutil.which("code")
        if code_bin and (suffix in _CODE_SUFFIXES or line_num is not None):
            arg = f"{resolved}:{line_num}" if line_num else str(resolved)
            subprocess.Popen(
                [code_bin, "--goto", arg] if line_num else [code_bin, arg],
                creationflags=no_win,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name,
                "line": line_num,
                "action": "vscode",
            }
        os.startfile(str(resolved))  # type: ignore[attr-defined]
        return {
            "ok": True,
            "path": str(resolved),
            "name": resolved.name,
            "line": line_num,
            "action": "startfile",
        }

    # macOS / Linux native handling
    is_macos = sys.platform == "darwin"
    if is_macos:
        if reveal or suffix in _POSIX_EXEC_SUFFIXES:
            subprocess.Popen(["open", "-R", str(resolved)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name,
                "line": line_num,
                "action": "finder",
            }
        if resolved.is_dir():
            subprocess.Popen(["open", str(resolved)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name or str(resolved),
                "line": None,
                "action": "folder",
            }
        if suffix in _BROWSER_SUFFIXES and line_num is None:
            webbrowser.open_new_tab(resolved.as_uri())
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name,
                "line": None,
                "action": "browser",
            }
        code_bin = shutil.which("code") or (
            "/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code"
            if Path("/Applications/Visual Studio Code.app/Contents/Resources/app/bin/code").is_file()
            else None
        )
        if code_bin and (suffix in _CODE_SUFFIXES or line_num is not None):
            arg = f"{resolved}:{line_num}" if line_num else str(resolved)
            subprocess.Popen(
                [code_bin, "--goto", arg] if line_num else [code_bin, arg],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return {
                "ok": True,
                "path": str(resolved),
                "name": resolved.name,
                "line": line_num,
                "action": "vscode",
            }
        subprocess.Popen(["open", str(resolved)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "path": str(resolved), "name": resolved.name, "line": line_num, "action": "open"}

    # Linux / other POSIX fallback
    opener = shutil.which("xdg-open") or shutil.which("open")
    if reveal or (resolved.is_file() and suffix in _POSIX_EXEC_SUFFIXES):
        if opener:
            subprocess.Popen([opener, str(resolved.parent)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return {"ok": True, "path": str(resolved), "name": resolved.name, "line": line_num, "action": "reveal"}
    code_bin = shutil.which("code")
    if code_bin and (suffix in _CODE_SUFFIXES or line_num is not None):
        arg = f"{resolved}:{line_num}" if line_num else str(resolved)
        subprocess.Popen(
            [code_bin, "--goto", arg] if line_num else [code_bin, arg],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        return {"ok": True, "path": str(resolved), "name": resolved.name, "line": line_num, "action": "vscode"}
    if opener:
        subprocess.Popen([opener, str(resolved)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return {"ok": True, "path": str(resolved), "name": resolved.name, "line": line_num, "action": "open"}


class _DaemonStoreProxy:
    """Thin sync adapter implementing the ManagedStore methods used by agentic.py over HTTP."""

    def __init__(self, daemon_url: str) -> None:
        self._base = daemon_url.rstrip("/")

    def _req(self, method: str, path: str, json_body: dict[str, Any] | None = None) -> Any:
        with httpx.Client(base_url=self._base, timeout=60.0, trust_env=False) as c:
            r = c.request(method, path, json=json_body)
            if r.status_code >= 400:
                raise RuntimeError(f"Daemon HTTP {r.status_code}: {r.text[:240]}")
            return r.json()

    def add_internal_id(self, conv_id: str) -> None:
        try:
            self._req("POST", "/daemon/internal-id", {"conv_id": conv_id})
        except Exception:
            pass

    def get_chat_history(self, limit: int = 40) -> list[dict[str, Any]]:
        data = self._req("GET", "/api/chat")
        return list((data.get("messages") or [])[-limit:])

    def append_chat(
        self,
        role: str,
        content: str,
        actions: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        return self._req("POST", "/daemon/chat/append", {"role": role, "content": content, "actions": actions or []})

    def patch_record(self, work_id: str, patch: dict[str, Any]) -> ManagedRecord | None:
        data = self._req("PATCH", f"/api/managed/{work_id}/memory", patch)
        return ManagedRecord.model_validate(data)

    def add_idea(self, work_id: str, text: str, status: str = "draft") -> tuple[ManagedRecord, Any] | None:
        data = self._req("POST", f"/api/managed/{work_id}/ideas", {"text": text, "status": status})
        return ManagedRecord.model_validate(data["memory"]), data["idea"]

    def create_manual_task(
        self,
        title: str,
        project: str = "个人计划",
        current_status_note: str = "",
        first_idea: str = "",
        priority: str = "normal",
    ) -> ManagedRecord:
        data = self._req(
            "POST",
            "/api/manual-tasks",
            {
                "title": title,
                "project": project,
                "current_status_note": current_status_note,
                "first_idea": first_idea,
                "priority": priority,
            },
        )
        return ManagedRecord.model_validate(data)

    # --- Full Session Lifecycle Management (Managed + Unmanaged) ---

    def discover_sessions(self, limit: int = 40) -> list[dict[str, Any]]:
        data = self._req("GET", f"/api/discover/sessions?limit={int(limit)}&engine=all")
        return list(data.get("sessions") or [])

    def create_session(
        self,
        cwd: str,
        title: str = "",
        project: str = "",
        initial_prompt: str = "",
        mode: str = "auto",
        model: str = "",
        auto_approve: bool = True,
        engine: str = "agy",
    ) -> dict[str, Any]:
        return self._req(
            "POST",
            "/api/managed/new",
            {
                "cwd": cwd,
                "engine": engine or "agy",
                "title": title,
                "project": project,
                "prompt": initial_prompt,
                "mode": mode,
                "model": model or None,
                "auto_approve": auto_approve,
            },
        )

    def adopt_session(
        self,
        session_id: str,
        cwd: str = "",
        title: str = "",
        project: str = "",
        release_pid: int | None = None,
        engine: str = "agy",
    ) -> dict[str, Any]:
        return self._req(
            "POST",
            "/api/managed/adopt",
            {
                "session_id": session_id,
                "engine": engine or "agy",
                "cwd": cwd,
                "title": title,
                "project": project,
                "auto_approve": True,
                "mode": "auto",
                "release_pid": release_pid,
            },
        )

    def fork_session(
        self,
        session_id: str,
        cwd: str = "",
        title: str = "",
        project: str = "",
        engine: str = "agy",
    ) -> dict[str, Any]:
        return self._req(
            "POST",
            "/api/managed/fork",
            {
                "session_id": session_id,
                "engine": engine or "agy",
                "cwd": cwd,
                "title": title,
                "project": project,
                "auto_approve": True,
                "mode": "auto",
            },
        )

    def wake_session(self, work_id: str) -> dict[str, Any]:
        return self._req("POST", f"/api/managed/{work_id}/wake")

    def hibernate_session(self, work_id: str) -> dict[str, Any]:
        return self._req("POST", f"/api/managed/{work_id}/hibernate")

    def interrupt_session(self, work_id: str) -> dict[str, Any]:
        return self._req("POST", f"/api/managed/{work_id}/cancel")

    def send_prompt(self, work_id: str, prompt: str) -> dict[str, Any]:
        if style_mgr is not None and str(prompt or "").strip():
            style_mgr.record_injected_turn(work_id, prompt, origin="assistant")
        return self._req("POST", f"/api/managed/{work_id}/send", {"prompt": prompt})

    def remove_managed(self, work_id: str) -> dict[str, Any]:
        return self._req("DELETE", f"/api/managed/{work_id}")

    def delete_session_permanently(self, session_id: str, engine: str = "") -> dict[str, Any]:
        qs = f"?engine={engine}" if engine else ""
        return self._req("DELETE", f"/api/sessions/{session_id}{qs}")

    def preview_session(self, session_id: str, engine: str = "", limit: int = 20) -> dict[str, Any]:
        params = [f"limit={int(limit)}"]
        if engine:
            params.append(f"engine={engine}")
        return self._req("GET", f"/api/sessions/{session_id}/preview?{'&'.join(params)}")


class StyleConfigPatchReq(BaseModel):
    auto_predict: bool | None = None
    auto_learn: bool | None = None
    learn_interval_hours: int | None = None
    predict_model: str | None = None


class StyleRuleCreateReq(BaseModel):
    category: str = "个人偏好"
    trigger: str = Field(min_length=1)
    pattern: str = Field(min_length=1)
    locked: bool = True


class StyleRulePatchReq(BaseModel):
    category: str | None = None
    trigger: str | None = None
    pattern: str | None = None
    locked: bool | None = None
    confidence: float | None = None


class StyleSummaryPatchReq(BaseModel):
    text: str | None = None
    locked: bool | None = None


class StyleFeedbackReq(BaseModel):
    work_id: str = Field(min_length=1)
    outcome: str = Field(min_length=1)
    actual_user_text: str = ""
    chosen_text: str = ""
    title: str = ""
    project: str = ""


class StyleLearnReq(BaseModel):
    force_full: bool = False


class PersonaUpdateReq(BaseModel):
    enabled: bool | None = None
    summary: str | None = None
    address_user: str | None = None
    tone_rules: list[str] | None = None
    catchphrases: list[str] | None = None
    avoid_rules: list[str] | None = None
    sample_dialogues: list[dict[str, str]] | None = None


http_client: httpx.AsyncClient | None = None
style_mgr: StyleMemoryManager | None = None
memory_mgr: KnowledgeMemoryManager | None = None
persona_mgr: PersonaManager | None = None
usage_mgr: UsageMonitor | None = None
drain_mgr: DaemonDrainManager | None = None
assistant_mgr: AssistantSessionManager | None = None
voice_mgr: VoiceManager | None = None
watcher_mgr: WatcherManager | None = None
routine_mgr: RoutineManager | None = None
brand_mgr: BrandManager | None = None
a2a_mgr: A2AManager | None = None
handoff_mgr: HandoffManager | None = None
plugin_mgr: PluginManager | None = None
collab_mgr: CollabManager | None = None
node_updater: Any = None


def _is_node_idle_for_ota() -> tuple[bool, str]:
    """Return (True, '') when 3721 assistant/voice are idle.

    Running 3722 managed sessions do NOT block OTA because OTA never restarts 3722 Daemon.
    """
    try:
        if assistant_mgr is not None:
            ast = assistant_mgr.get_state()
            if ast.get("running"):
                return False, "助理正在回复中，请稍候片刻再更新"
            vst = assistant_mgr.get_voice_state()
            if vst.get("running"):
                return False, "语音通话进行中，请结束后再更新"
    except Exception:
        pass
    return True, ""


def _get_daemon_started_at() -> str:
    try:
        with httpx.Client(timeout=2.0, trust_env=False) as c:
            r = c.get(f"{_get_daemon_url()}/daemon/health")
            if r.status_code == 200:
                return str(r.json().get("started_at") or "").strip()
    except Exception:
        pass
    return ""


def _schedule_ota_ui_reload() -> bool:
    """Safely hot-reload ONLY the 3721 UI process (exit code 75) when supervised by run.py.

    NEVER touches or shuts down the 3722 Swarm Daemon.
    """
    if os.environ.get("ZHONGLING_UI_SUPERVISED") != "1":
        return False

    def _exit_soon() -> None:
        time.sleep(0.55)
        os._exit(UI_RELOAD_EXIT_CODE)

    threading.Thread(target=_exit_soon, name="zl-ota-ui-reload", daemon=True).start()
    return True


def _is_pid_running(pid: int) -> bool:
    try:
        import psutil

        proc = psutil.Process(pid)
        return proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE
    except Exception:
        return False


def _wait_for_daemon_shutdown(daemon_url: str, old_pid: int | None = None, timeout_sec: float = 10.0) -> bool:
    """Wait until the shutting-down daemon PID has exited and /daemon/health is unreachable."""
    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    while time.monotonic() < deadline:
        pid_alive = _is_pid_running(old_pid) if old_pid else False
        http_alive = False
        try:
            with httpx.Client(timeout=1.0, trust_env=False) as c:
                c.get(f"{daemon_url}/daemon/health")
                http_alive = True
        except Exception:
            http_alive = False
        if not pid_alive and not http_alive:
            return True
        time.sleep(0.2)
    return False


def _schedule_ota_full_restart() -> None:
    """Gracefully shut down daemon, wait for it to exit, then exit UI with code 76 so run.py/systemd respawns fresh code."""
    time.sleep(0.8)
    if os.environ.get("ZHONGLING_UI_SUPERVISED") != "1":
        return
    daemon_url = _get_daemon_url()
    old_pid: int | None = None
    try:
        with httpx.Client(timeout=3.0, trust_env=False) as c:
            r = c.post(f"{daemon_url}/daemon/shutdown")
            if r.status_code == 200:
                raw_pid = r.json().get("pid")
                if raw_pid:
                    old_pid = int(raw_pid)
    except Exception:
        pass
    _wait_for_daemon_shutdown(daemon_url, old_pid=old_pid, timeout_sec=10.0)
    os._exit(OTA_FULL_RESTART_CODE)


def _get_daemon_url() -> str:
    return os.environ.get("ZHONGLING_DAEMON_URL", DAEMON_URL).rstrip("/")


def _get_local_ui_url() -> str:
    port = os.environ.get("ZHONGLING_UI_PORT") or str(DEFAULT_PORT)
    return f"http://127.0.0.1:{port}"


_dashboard_sse_lock = threading.Lock()
_dashboard_sse_clients = 0


def _get_dashboard_client_count() -> int:
    with _dashboard_sse_lock:
        return _dashboard_sse_clients


def _adjust_dashboard_clients(delta: int) -> int:
    global _dashboard_sse_clients
    with _dashboard_sse_lock:
        _dashboard_sse_clients = max(0, _dashboard_sse_clients + int(delta))
        cur = _dashboard_sse_clients
    if plugin_mgr is not None:
        plugin_mgr.notify_dashboard_clients_changed(cur)
    return cur


e2ee_mgr: E2EEManager | None = None
engine_settings_mgr: EngineSettingsManager | None = None
engine_secret_store: EngineSecretStore | None = None
opencode_provider_mgr: OpenCodeProviderManager | None = None


def _get_e2ee_mgr() -> E2EEManager:
    global e2ee_mgr
    if e2ee_mgr is None:
        e2ee_mgr = E2EEManager()
    return e2ee_mgr


def _get_engine_settings_mgr() -> EngineSettingsManager:
    global engine_settings_mgr
    if engine_settings_mgr is None:
        engine_settings_mgr = EngineSettingsManager()
    return engine_settings_mgr


def _get_engine_secret_store() -> EngineSecretStore:
    global engine_secret_store
    if engine_secret_store is None:
        engine_secret_store = EngineSecretStore()
    return engine_secret_store


def _get_opencode_provider_mgr() -> OpenCodeProviderManager:
    global opencode_provider_mgr
    if opencode_provider_mgr is None:
        opencode_provider_mgr = OpenCodeProviderManager(
            settings_mgr=_get_engine_settings_mgr(),
            secret_store=_get_engine_secret_store(),
        )
    return opencode_provider_mgr


@asynccontextmanager
async def lifespan(_app: FastAPI):
    global http_client, style_mgr, memory_mgr, persona_mgr, usage_mgr, drain_mgr, assistant_mgr, voice_mgr, watcher_mgr, routine_mgr, brand_mgr, a2a_mgr, handoff_mgr, plugin_mgr, collab_mgr, node_updater, e2ee_mgr, engine_settings_mgr, engine_secret_store, opencode_provider_mgr
    http_client = httpx.AsyncClient(timeout=httpx.Timeout(60.0, connect=5.0), trust_env=False)
    e2ee_mgr = E2EEManager()
    engine_settings_mgr = EngineSettingsManager()
    engine_secret_store = EngineSecretStore()
    opencode_provider_mgr = OpenCodeProviderManager(
        settings_mgr=engine_settings_mgr,
        secret_store=engine_secret_store,
    )
    handoff_mgr = HandoffManager(_get_daemon_url)
    plugin_mgr = PluginManager(
        daemon_url_getter=_get_daemon_url,
        ui_url_getter=_get_local_ui_url,
        dashboard_client_count_getter=_get_dashboard_client_count,
    )
    collab_mgr = CollabManager()
    persona_mgr = PersonaManager()
    brand_mgr = BrandManager()
    usage_mgr = UsageMonitor()
    drain_mgr = DaemonDrainManager(daemon_url=_get_daemon_url())
    memory_mgr = KnowledgeMemoryManager(
        daemon_url_fn=_get_daemon_url,
        engine_cfg_fn=lambda: assistant_mgr.get_engine_config() if assistant_mgr else {},
        on_index_changed=lambda ver: assistant_mgr.notify_memory_index_changed(ver) if assistant_mgr else None,
    )
    assistant_mgr = AssistantSessionManager(
        daemon_url_fn=_get_daemon_url,
        persona_mgr=persona_mgr,
        brand_mgr=brand_mgr,
        plugin_mgr=plugin_mgr,
        memory_mgr=memory_mgr,
        on_state_changed=lambda info: _broadcast_sse_event("chat_refresh", info),
    )
    style_mgr = StyleMemoryManager(
        daemon_url_fn=_get_daemon_url,
        engine_cfg_fn=lambda: assistant_mgr.get_engine_config() if assistant_mgr else {},
        acp_predict_fn=assistant_mgr.run_isolated_predict_turn,
    )
    voice_mgr = VoiceManager()
    watcher_mgr = WatcherManager(
        daemon_url_fn=_get_daemon_url,
        notify_cb=lambda txt: assistant_mgr.append_system_notice(txt) if assistant_mgr else None,
        assistant_prompt_cb=lambda wrapped, disp: assistant_mgr.send_message(
            message=wrapped,
            display_content=disp,
        )
        if assistant_mgr
        else None,
    )
    routine_mgr = RoutineManager(
        notify_cb=lambda txt: assistant_mgr.append_system_notice(txt) if assistant_mgr else None,
        prompt_cb=lambda wrapped, disp: assistant_mgr.send_message(
            message=wrapped,
            display_content=disp,
        )
        if assistant_mgr
        else None,
    )
    a2a_mgr = A2AManager(
        daemon_url_fn=_get_daemon_url,
        engine_cfg_fn=lambda: assistant_mgr.get_engine_config() if assistant_mgr else {},
        brand_mgr=brand_mgr,
        persona_mgr=persona_mgr,
        notify_cb=lambda txt: assistant_mgr.append_system_notice(txt) if assistant_mgr else None,
    )
    if NodeUpdater is not None:
        node_updater = NodeUpdater(
            is_idle_fn=_is_node_idle_for_ota,
            on_ui_reload_fn=_schedule_ota_ui_reload,
            get_daemon_started_at_fn=_get_daemon_started_at,
        )
        node_updater.start_background_loop()
    else:
        node_updater = None
    _app.state.chatgroup = None
    group_task = None
    group_assistant = GroupAssistant(assistant_mgr, DATA_DIR)
    try:
        groups = ChatgroupNode(load_bridge_config(), DATA_DIR, http_client, _get_daemon_url(), collab_mgr,
                               assistant=group_assistant)
        _app.state.chatgroup = groups
        group_task = asyncio.create_task(groups.run())
    except (OSError, ValueError):
        print("[chatgroup] 无法加载节点配置或群授权，群聊已停用")
    try:
        yield
    finally:
        if group_task:
            group_task.cancel()
            await asyncio.gather(group_task, return_exceptions=True)
        await group_assistant.close()
        _app.state.chatgroup = None
        if node_updater:
            node_updater.stop_background_loop()
            node_updater = None
        if watcher_mgr:
            watcher_mgr.shutdown()
            watcher_mgr = None
        if routine_mgr:
            routine_mgr.shutdown()
            routine_mgr = None
        if a2a_mgr:
            a2a_mgr.shutdown()
            a2a_mgr = None
        voice_mgr = None
        brand_mgr = None
        if assistant_mgr:
            assistant_mgr.shutdown()
            assistant_mgr = None
        if drain_mgr:
            drain_mgr.shutdown()
            drain_mgr = None
        usage_mgr = None
        if persona_mgr:
            persona_mgr.shutdown()
            persona_mgr = None
        if style_mgr:
            style_mgr.shutdown()
            style_mgr = None
        if memory_mgr:
            memory_mgr.shutdown()
            memory_mgr = None
        if plugin_mgr:
            plugin_mgr.shutdown()
            plugin_mgr = None
        if http_client:
            await http_client.aclose()
            http_client = None


app = FastAPI(title="Swarmunity Web UI", version=__version__, lifespan=lifespan)
app.add_middleware(SafeGZipMiddleware, min_size=1024, compresslevel=5)


@app.middleware("http")
async def _no_cache_frontend(request: Request, call_next):
    resp = await call_next(request)
    p = request.url.path
    if p == "/pwa" or p.startswith("/pwa/"):
        return resp
    if p == "/" or p.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp


CUSTOM_UI_DIR = DATA_DIR / "custom_ui"
CUSTOM_WEB_DIR = DATA_DIR / "custom_web"


def _resolve_scoped_asset(base_dir: Path, rel_path: str) -> Path:
    clean = unquote(rel_path or "").lstrip("/\\")
    if not clean or ".." in Path(clean).parts:
        raise HTTPException(status_code=400, detail="非法相对路径")
    root = base_dir.resolve()
    target = (root / clean).resolve()
    try:
        target.relative_to(root)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="禁止越界访问目录外文件") from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="资源不存在")
    return target


if WEB_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(WEB_DIR)), name="static")


@app.api_route("/pwa", methods=["GET", "HEAD"])
async def pwa_root_redirect(request: Request):
    prefix = normalize_url_prefix(request.headers.get("x-forwarded-prefix", ""))
    return build_pwa_redirect(url_prefix=prefix)


@app.api_route("/pwa/{rel_path:path}", methods=["GET", "HEAD"])
async def pwa_public_asset(rel_path: str, request: Request):
    prefix = normalize_url_prefix(request.headers.get("x-forwarded-prefix", ""))
    host_label = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    return serve_pwa_asset(
        rel_path,
        url_prefix=prefix,
        host_label=host_label,
        description="Swarmunity 多 Agent 工作台（同域全屏体验）",
        head_only=(request.method == "HEAD"),
    )


@app.get("/")
async def index(request: Request):
    # Optional full-site takeover via data/custom_web/index.html (bypass anytime with ?safe=1)
    if request.query_params.get("safe") != "1":
        custom_index = CUSTOM_WEB_DIR / "index.html"
        if custom_index.is_file():
            return FileResponse(str(custom_index), headers={"Cache-Control": "no-store, no-cache, must-revalidate"})
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Web UI not found")
    return FileResponse(str(index_file))


@app.get("/api/custom-ui/manifest")
async def api_custom_ui_manifest():
    entry_file = CUSTOM_UI_DIR / "entry.js"
    style_file = CUSTOM_UI_DIR / "style.css"
    has_entry = entry_file.is_file()
    has_style = style_file.is_file()
    entry_v = entry_file.stat().st_mtime_ns if has_entry else 0
    style_v = style_file.stat().st_mtime_ns if has_style else 0
    return {
        "enabled": bool(has_entry or has_style),
        "has_entry": has_entry,
        "has_style": has_style,
        "entry_url": f"/api/custom-ui/files/entry.js?v={entry_v}" if has_entry else "",
        "style_url": f"/api/custom-ui/files/style.css?v={style_v}" if has_style else "",
        "dir": str(CUSTOM_UI_DIR),
    }


@app.get("/api/custom-ui/files/{rel_path:path}")
async def api_custom_ui_file(rel_path: str):
    target = _resolve_scoped_asset(CUSTOM_UI_DIR, rel_path)
    suf = target.suffix.lower()
    if suf in (".js", ".mjs"):
        media_type = "application/javascript; charset=utf-8"
    elif suf == ".css":
        media_type = "text/css; charset=utf-8"
    else:
        media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return FileResponse(
        str(target),
        media_type=media_type,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


@app.get("/api/custom-web/{rel_path:path}")
async def api_custom_web_file(rel_path: str):
    target = _resolve_scoped_asset(CUSTOM_WEB_DIR, rel_path)
    suf = target.suffix.lower()
    if suf in (".js", ".mjs"):
        media_type = "application/javascript; charset=utf-8"
    elif suf == ".css":
        media_type = "text/css; charset=utf-8"
    else:
        media_type = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
    return FileResponse(
        str(target),
        media_type=media_type,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


def _get_plugin_mgr() -> PluginManager:
    global plugin_mgr
    if plugin_mgr is None:
        plugin_mgr = PluginManager(
            daemon_url_getter=_get_daemon_url,
            ui_url_getter=_get_local_ui_url,
            dashboard_client_count_getter=_get_dashboard_client_count,
        )
    return plugin_mgr


@app.get("/api/plugins")
async def api_list_plugins():
    mgr = _get_plugin_mgr()
    return {
        "ok": True,
        "dir": str(mgr.plugins_dir),
        "plugins": mgr.list_plugins(),
    }


@app.post("/api/plugins/reload")
async def api_reload_plugins():
    mgr = _get_plugin_mgr()
    items = await asyncio.to_thread(mgr.reload)
    return {"ok": True, "dir": str(mgr.plugins_dir), "plugins": items}


@app.post("/api/plugins/import")
async def api_import_plugin(request: Request):
    mgr = _get_plugin_mgr()
    raw = await request.body()
    try:
        rec = await asyncio.to_thread(mgr.import_zip, raw)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "plugin": rec, "plugins": mgr.list_plugins()}


@app.post("/api/plugins/{plugin_id}/toggle")
async def api_toggle_plugin(plugin_id: str, body: PluginToggleReq):
    mgr = _get_plugin_mgr()
    try:
        rec = await asyncio.to_thread(mgr.set_enabled, plugin_id, body.enabled)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "plugin": rec, "plugins": mgr.list_plugins()}


@app.delete("/api/plugins/{plugin_id}")
async def api_delete_plugin(plugin_id: str):
    mgr = _get_plugin_mgr()
    try:
        res = await asyncio.to_thread(mgr.uninstall, plugin_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {**res, "plugins": mgr.list_plugins()}


@app.get("/api/plugins/{plugin_id}/export")
async def api_export_plugin(plugin_id: str):
    mgr = _get_plugin_mgr()
    try:
        zip_bytes, filename = await asyncio.to_thread(mgr.export_zip, plugin_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


@app.get("/api/plugins/{plugin_id}/assistant-guide")
async def api_plugin_assistant_guide(plugin_id: str):
    mgr = _get_plugin_mgr()
    guide = mgr.get_assistant_guide(plugin_id)
    if guide is None:
        raise HTTPException(status_code=404, detail=f"未找到已启用且包含助理调用指南的插件：{plugin_id}")
    return {"ok": True, **guide}


@app.get("/api/plugins/files/{plugin_id}/{file_path:path}")
async def api_plugin_static_file(plugin_id: str, file_path: str):
    mgr = _get_plugin_mgr()
    resolved = mgr.resolve_static_file(plugin_id, file_path)
    if resolved is None:
        raise HTTPException(status_code=404, detail="插件资源不存在")
    target, media_type = resolved
    return FileResponse(
        str(target),
        media_type=media_type,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )


app.mount("/api/plugin-api", PluginBackendASGI(lambda: _get_plugin_mgr()))


@app.get("/api/health")
async def health():
    daemon_ok = False
    daemon_info: dict[str, Any] = {}
    try:
        assert http_client is not None
        r = await http_client.get(f"{_get_daemon_url()}/daemon/health", timeout=2.0)
        if r.status_code == 200:
            daemon_ok = True
            daemon_info = r.json()
    except Exception:
        pass
    release_version = ""
    try:
        rf = BASE_DIR / "release_info.json"
        if rf.is_file():
            rdata = json.loads(rf.read_text(encoding="utf-8"))
            if isinstance(rdata, dict):
                release_version = str(rdata.get("version") or "").strip()
    except Exception:
        pass
    return {
        "status": "ok",
        "role": "ui_server",
        "ui_pid": os.getpid(),
        "version": __version__,
        "release_version": release_version,
        "daemon_url": _get_daemon_url(),
        "daemon_ok": daemon_ok,
        "daemon": daemon_info,
    }


async def _resolve_agentic_model(explicit: str | None) -> str:
    if explicit is not None and explicit.strip():
        return explicit.strip()
    try:
        assert http_client is not None
        r = await http_client.get(f"{_get_daemon_url()}/api/preferences", timeout=3.0)
        if r.status_code == 200:
            pref_model = str(r.json().get("agentic_model") or "").strip()
            if pref_model:
                return pref_model
    except Exception:
        pass
    return DEFAULT_AGENTIC_MODEL


async def _resolve_voice_model(explicit: str | None) -> str:
    if explicit is not None and explicit.strip():
        return explicit.strip()
    configured = voice_mgr.get_voice_model_setting() if voice_mgr else ""
    if configured:
        return configured
    avail: list[dict[str, Any]] = []
    try:
        assert http_client is not None
        r = await http_client.get(f"{_get_daemon_url()}/api/snapshot", timeout=2.0)
        if r.status_code == 200:
            avail = list(r.json().get("available_models") or [])
    except Exception:
        pass
    picked = pick_fast_voice_model(avail, configured="")
    if picked:
        return picked
    return await _resolve_agentic_model(None)


@app.post("/api/ui/reload")
async def ui_safe_reload(force: bool = False):
    """Validate UI Python syntax first, guard active assistant turns, then ask run.py supervisor to respawn UI (Daemon untouched)."""
    pkg_dir = BASE_DIR / "zhongling"
    for fname in (
        "config.py",
        "models.py",
        "lang.py",
        "http_compress.py",
        "agentic.py",
        "assistant_codex.py",
        "assistant_session.py",
        "chat_attachments.py",
        "collab.py",
        "brand.py",
        "voice.py",
        "watchers.py",
        "media_viewer.py",
        "style_memory.py",
        "knowledge_memory.py",
        "persona.py",
        "usage_monitor.py",
        "drain.py",
        "ui_server.py",
    ):
        fpath = pkg_dir / fname
        if not fpath.exists():
            continue
        try:
            py_compile.compile(str(fpath), doraise=True)
        except py_compile.PyCompileError as exc:
            raise HTTPException(status_code=400, detail=f"语法检查未通过，已拒绝重载以保护当前界面：{exc.msg}") from exc

    if not force and assistant_mgr is not None:
        try:
            st = assistant_mgr.get_state()
            if st.get("running") or st.get("voice_summarizing"):
                raise HTTPException(
                    status_code=409,
                    detail="助理正在回复中，为避免打断当前回复已暂停重载；请等待几秒完成后重试，或传 force=true 强制重载",
                )
        except HTTPException:
            raise
        except Exception:
            pass

    if os.environ.get("ZHONGLING_UI_SUPERVISED") != "1":
        return {"ok": True, "reloading": False, "old_pid": os.getpid()}

    def _exit_for_reload() -> None:
        time.sleep(0.2)
        os._exit(UI_RELOAD_EXIT_CODE)

    threading.Thread(target=_exit_for_reload, daemon=True).start()
    return {"ok": True, "reloading": True, "old_pid": os.getpid()}


_LOCAL_PROBE_ORIGIN_RE = re.compile(r"^https://(www|v|r\d+)\.smucloud\.com$", re.IGNORECASE)


def _local_probe_headers(request: Request) -> dict[str, str]:
    headers: dict[str, str] = {
        "Vary": "Origin",
        "Cache-Control": "no-store",
    }
    origin = (request.headers.get("origin") or "").strip()
    if origin and _LOCAL_PROBE_ORIGIN_RE.fullmatch(origin):
        headers["Access-Control-Allow-Origin"] = origin
        headers["Access-Control-Allow-Methods"] = "GET, OPTIONS"
        headers["Access-Control-Allow-Private-Network"] = "true"
    return headers


def _safe_local_probe_url(raw_url: str) -> str:
    candidate = str(raw_url or "").strip().rstrip("/")
    if candidate:
        try:
            parsed = urlparse(candidate)
            if (
                parsed.scheme == "http"
                and parsed.hostname in ("127.0.0.1", "localhost")
                and parsed.username is None
                and parsed.password is None
            ):
                port_part = f":{parsed.port}" if parsed.port else ""
                return f"http://{parsed.hostname}{port_part}"
        except Exception:
            pass
    return _get_local_ui_url().rstrip("/")


@app.options("/api/local-probe")
async def api_local_probe_options(request: Request):
    if (request.headers.get("x-swarmunity-via-bridge") or "").strip() == "1":
        raise HTTPException(status_code=403, detail="local-probe is loopback only")
    return Response(status_code=204, headers=_local_probe_headers(request))


@app.get("/api/local-probe")
async def api_local_probe_get(request: Request):
    """Read-only loopback discovery endpoint for zero-relay direct open on the same PC."""
    if (request.headers.get("x-swarmunity-via-bridge") or "").strip() == "1":
        raise HTTPException(status_code=403, detail="local-probe is loopback only")
    cfg = load_bridge_config()
    node_id = str(cfg.get("node_id") or "").strip()
    local_ui_url = _safe_local_probe_url(str(cfg.get("local_ui_url") or ""))
    return JSONResponse(
        {
            "ok": True,
            "node_id": node_id,
            "local_ui_url": local_ui_url,
        },
        headers=_local_probe_headers(request),
    )


@app.post("/api/local/open")
async def ui_open_local_file(body: LocalOpenReq):
    try:
        target, line_num = _parse_local_target(body.url)
        return await asyncio.to_thread(_open_local_path_sync, target, line_num, body.reveal)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"打开本地文件失败：{exc}") from exc


_agy_transcript_cache: OrderedDict[str, tuple[tuple[int, int], list[Any]]] = OrderedDict()
_agy_transcript_cache_lock = threading.Lock()
_AGY_TRANSCRIPT_CACHE_MAX = 48


def _get_cached_agy_transcript_msgs(work_id: str) -> list[Any]:
    sig = _transcript_signature(work_id)
    if sig == (0, 0):
        return []
    with _agy_transcript_cache_lock:
        hit = _agy_transcript_cache.get(work_id)
        if hit is not None and hit[0] == sig:
            _agy_transcript_cache.move_to_end(work_id)
            return hit[1]
    disk_msgs = load_messages_from_transcript(work_id, limit=200)
    with _agy_transcript_cache_lock:
        _agy_transcript_cache[work_id] = (sig, disk_msgs)
        _agy_transcript_cache.move_to_end(work_id)
        while len(_agy_transcript_cache) > _AGY_TRANSCRIPT_CACHE_MAX:
            _agy_transcript_cache.popitem(last=False)
    return disk_msgs


def _extract_pending_ask_questions(work_id: str, *, brain_dir: Path | None = None) -> list[dict[str, Any]]:
    """Read structured `ask_question` tool arguments from the tail of agy's transcript.jsonl."""
    base = brain_dir or AGY_BRAIN_DIR
    tf = base / work_id / ".system_generated" / "logs" / "transcript.jsonl"
    try:
        raw = tf.read_bytes()
    except OSError:
        return []
    if len(raw) > 128 * 1024:
        raw = raw[-128 * 1024 :]
        nl = raw.find(b"\n")
        if nl >= 0:
            raw = raw[nl + 1 :]
    steps: list[dict[str, Any]] = []
    for ln in raw.decode("utf-8", errors="replace").splitlines():
        ln = ln.strip()
        if not ln:
            continue
        try:
            obj = json.loads(ln)
            if isinstance(obj, dict):
                steps.append(obj)
        except Exception:
            continue
    if not steps:
        return []
    # Only consider an unanswered ask_question at the very end of the transcript
    for obj in reversed(steps[-4:]):
        if obj.get("type") == "USER_INPUT" or obj.get("source") == "USER":
            return []
        if obj.get("type") == "GENERIC" and str(obj.get("status") or "").upper() == "DONE":
            return []
        tcalls = obj.get("tool_calls") or []
        for tc in tcalls:
            if not isinstance(tc, dict) or tc.get("name") != "ask_question":
                continue
            args = tc.get("args") or {}
            raw_q = args.get("questions") if isinstance(args, dict) else None
            if isinstance(raw_q, str):
                try:
                    raw_q = json.loads(raw_q)
                except Exception:
                    raw_q = None
            if not isinstance(raw_q, list):
                continue
            out: list[dict[str, Any]] = []
            for idx, q in enumerate(raw_q):
                if not isinstance(q, dict):
                    continue
                q_text = str(q.get("question") or "").strip()
                raw_opts = q.get("options") or []
                opts: list[dict[str, str]] = []
                for o in raw_opts:
                    if isinstance(o, dict):
                        lbl = str(o.get("label") or o.get("text") or "").strip()
                        desc = str(o.get("description") or "").strip()
                        if lbl:
                            opts.append({"label": lbl, "description": desc})
                    else:
                        lbl = str(o or "").strip()
                        if lbl:
                            opts.append({"label": lbl, "description": ""})
                if q_text and opts:
                    out.append(
                        {
                            "id": str(q.get("id") or f"q{idx + 1}"),
                            "header": str(q.get("header") or "").strip(),
                            "question": q_text,
                            "is_multi_select": bool(q.get("is_multi_select")),
                            "is_other": True,
                            "options": opts,
                        }
                    )
            if out:
                return out
    return []


def _enrich_agy_messages_with_progress(work_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    """Attach true `progress_logs` split & hydrate `<truncated N bytes>` from transcript_full (zero 3722 restart needed)."""
    mem = payload.get("memory") or {}
    if mem.get("source_type") != "agy":
        return payload
    msgs = payload.get("messages")
    if not isinstance(msgs, list) or not msgs:
        return payload

    disk_msgs = _get_cached_agy_transcript_msgs(work_id)
    if not disk_msgs:
        return payload

    def _compact(s: str) -> str:
        return re.sub(r"\s+", "", s or "")

    disk_by_id = {dm.id: dm for dm in disk_msgs}
    disk_asst_all = [dm for dm in disk_msgs if dm.role == "assistant" and (dm.progress_logs or dm.text)]
    disk_asst = [dm for dm in disk_asst_all if dm.progress_logs]

    by_id = {dm.id: dm for dm in disk_asst_all}
    by_compact: dict[str, Any] = {}
    disk_entries: list[tuple[Any, str, str]] = []
    for dm in disk_asst_all:
        joined = "\n\n".join([*dm.progress_logs, dm.text] if dm.text else dm.progress_logs).strip()
        cj = _compact(joined)
        if cj:
            by_compact[cj] = dm
        if dm.progress_logs:
            p0 = _compact(dm.progress_logs[0])[:48]
            t_end = _compact(dm.text)[-48:] if dm.text else ""
            disk_entries.append((dm, p0, t_end))

    for m in msgs:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "")
        raw_txt = str(m.get("text") or "").strip()
        raw_progs = m.get("progress_logs") or []
        has_trunc = ("<truncated " in raw_txt) or any("<truncated " in str(p or "") for p in raw_progs)

        # Hydrate any `<truncated N bytes>` messages directly from full transcript (works even before 3722 restarts!)
        if has_trunc:
            dm_full = disk_by_id.get(mid)
            if dm_full is None and raw_txt:
                head_c = _compact(raw_txt.split("<truncated ", 1)[0])[:40]
                tail_c = _compact(raw_txt.rsplit(">", 1)[-1])[-40:]
                for cand in reversed(disk_msgs):
                    if cand.role != m.get("role"):
                        continue
                    cc = _compact(cand.text)
                    if (head_c and cc.startswith(head_c)) and (not tail_c or cc.endswith(tail_c)):
                        dm_full = cand
                        break
            if dm_full is not None:
                m["text"] = dm_full.text
                if dm_full.progress_logs:
                    m["progress_logs"] = list(dm_full.progress_logs)
                continue

        if m.get("role") != "assistant":
            continue
        if not disk_asst_all or (not raw_txt and not raw_progs):
            continue
        combined_raw = "\n\n".join([*(str(p or "") for p in raw_progs), raw_txt]) if raw_progs else raw_txt
        c_raw = _compact(combined_raw)
        dm = by_id.get(mid) or by_compact.get(c_raw)
        if dm is None:
            # Fuzzy whitespace-tolerant match for live-streamed turns whose chunks concatenated without \n\n
            for cand, p0, t_end in reversed(disk_entries):
                if p0 and c_raw.startswith(p0) and (not t_end or c_raw.endswith(t_end)):
                    dm = cand
                    break
        if dm is not None:
            if not m.get("streaming") or len(dm.progress_logs) > len(raw_progs) or not raw_progs:
                m["progress_logs"] = list(dm.progress_logs)
                m["text"] = dm.text
            continue
        if raw_progs:
            continue
        # Live in-progress turn fallback: strip completed progress_logs prefix from streaming text
        if m.get("streaming") and disk_asst:
            latest = disk_asst[-1]
            p0 = _compact(latest.progress_logs[0])[:48]
            if p0 and c_raw.startswith(p0):
                rem = raw_txt
                matched_logs: list[str] = []
                for seg in latest.progress_logs:
                    seg_s = seg.strip()
                    if seg_s and rem.lstrip().startswith(seg_s):
                        rem = rem.lstrip()[len(seg_s):].lstrip()
                        matched_logs.append(seg_s)
                    else:
                        break
                if matched_logs:
                    m["progress_logs"] = matched_logs
                    m["text"] = rem

    # Attach exact structured `ask_questions` to an unanswered trailing agy ask_question message
    last_msg = msgs[-1] if msgs else None
    worker = payload.get("worker") or {}
    if isinstance(last_msg, dict) and last_msg.get("role") == "assistant" and worker.get("status") != "running":
        tools = last_msg.get("tools") or []
        has_pending_ask = any(
            isinstance(t, dict)
            and "ask_question" in str(t.get("title") or "").lower()
            and str(t.get("status") or "").lower() != "completed"
            for t in tools
        )
        if has_pending_ask:
            ask_qs = _extract_pending_ask_questions(work_id)
            if ask_qs:
                last_msg["ask_questions"] = ask_qs

    return payload


@app.get("/api/managed/{work_id}/messages")
async def ui_get_managed_messages(request: Request, work_id: str, limit: int = 0):
    assert http_client is not None
    eff_limit = max(0, int(limit or 0))
    params = {"limit": eff_limit} if eff_limit > 0 else None
    r = await http_client.get(f"{_get_daemon_url()}/api/managed/{work_id}/messages", params=params)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text)
    data = r.json()
    msgs = data.get("messages")
    if isinstance(msgs, list):
        total = int(data.get("total_messages") or len(msgs))
        if eff_limit > 0 and len(msgs) > eff_limit:
            data["messages"] = msgs[-eff_limit:]
            data["has_more"] = True
        else:
            data.setdefault("has_more", False)
        data["total_messages"] = max(total, len(msgs))
    try:
        data = await asyncio.to_thread(_enrich_agy_messages_with_progress, work_id, data)
    except Exception:
        pass
    if collab_mgr is not None:
        if isinstance(data.get("messages"), list):
            raw_total = data.get("total_messages")
            data["messages"] = collab_mgr.inject_transitions_into_messages(
                work_id,
                data["messages"],
                total_messages=int(raw_total) if raw_total is not None else None,
            )
        data["collab"] = collab_mgr.get_session(work_id)
    return _etag_json_response(request, data)


@app.post("/api/managed/new")
async def ui_create_managed_session(request: Request):
    """Forward new managed session creation while tracking non-user initial prompts for Style Memory."""
    assert http_client is not None
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}
    origin = str(body.pop("origin", "") or "").strip().lower()
    init_prompt = str(body.get("prompt") or "").strip()

    r = await http_client.post(f"{_get_daemon_url()}/api/managed/new", json=body, timeout=60.0)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:
            detail = r.text
        raise HTTPException(status_code=r.status_code, detail=detail)
    try:
        data = r.json()
    except Exception:
        data = {"ok": True}
    if (
        style_mgr is not None
        and origin
        and origin != "user"
        and init_prompt
        and isinstance(data, dict)
        and data.get("work_id")
    ):
        style_mgr.record_injected_turn(str(data["work_id"]), init_prompt, origin=origin)
    return data


@app.post("/api/managed/{work_id}/send")
async def ui_send_managed_message(work_id: str, request: Request):
    """Intercept host message sends to apply collab speaker prefixes, track injected origin & pending mode-switch notices."""
    assert http_client is not None
    try:
        body = await request.json()
    except Exception:
        body = {}
    if not isinstance(body, dict):
        body = {}

    origin = str(body.pop("origin", "") or "").strip().lower()
    raw_prompt = str(body.get("prompt") or "")

    pending_ids: list[str] = []
    if collab_mgr is not None and isinstance(body.get("prompt"), str):
        formatted, pending_ids = collab_mgr.prepare_outbound_prompt(
            work_id,
            body.get("prompt") or "",
            sender_name=str(body.get("sender") or ""),
            is_host=True,
        )
        body = {**body, "prompt": formatted}
        body.pop("sender", None)
        if collab_mgr.get_session(work_id).get("guest_mirror"):
            body["auto_approve"] = False

    r = await http_client.post(f"{_get_daemon_url()}/api/managed/{work_id}/send", json=body, timeout=30.0)
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:
            detail = r.text
        raise HTTPException(status_code=r.status_code, detail=detail)
    if style_mgr is not None and origin and origin != "user":
        if raw_prompt.strip():
            style_mgr.record_injected_turn(work_id, raw_prompt, origin=origin)
        sent_prompt = str(body.get("prompt") or "")
        if sent_prompt.strip() and sent_prompt != raw_prompt:
            style_mgr.record_injected_turn(work_id, sent_prompt, origin=origin)
    if collab_mgr is not None and pending_ids:
        collab_mgr.mark_transitions_injected(work_id, pending_ids)
    try:
        return r.json()
    except Exception:
        return {"ok": True}


@app.post("/api/chatgroup")
async def ui_chatgroup(body: dict, request: Request, response: Response):
    groups = getattr(request.app.state, "chatgroup", None)
    if not groups:
        raise HTTPException(503, "群聊服务不可用，请检查本机配置或群授权文件")
    if request.headers.get("content-type", "").split(";")[0].strip().lower() != "application/json":
        raise HTTPException(415, "请使用 JSON 请求")
    response.headers["Cache-Control"] = "private, no-store"
    return await groups.request(body)


@app.get("/api/collab/sessions")
async def ui_list_collab_sessions(refresh: bool = False):
    if collab_mgr is None:
        return {"ok": True, "sessions": {}, "joined": []}
    joined = await asyncio.to_thread(collab_mgr.fetch_joined_rooms, force=bool(refresh))
    return {"ok": True, "sessions": collab_mgr.list_collab_map(), "joined": joined}


@app.delete("/api/collab/joined/{token}")
async def ui_remove_joined_collab(token: str):
    if collab_mgr is None:
        return {"ok": True, "removed": False}
    removed = await asyncio.to_thread(collab_mgr.remove_joined_room, token)
    return {"ok": True, "removed": removed}


@app.get("/api/room/{token}/state")
async def ui_proxy_external_room_state(token: str, limit: int = 120, relay: str = ""):
    """Allow local Desktop/Mobile UI (127.0.0.1:3721) to open joined external collab rooms in-drawer via relay."""
    if collab_mgr is None:
        raise HTTPException(status_code=503, detail="协作模块未就绪")
    status_code, data = await asyncio.to_thread(collab_mgr.fetch_external_room_state, token, limit, relay)
    if status_code >= 400:
        raise HTTPException(status_code=status_code, detail=data.get("detail") or f"HTTP {status_code}")
    return data


@app.post("/api/room/{token}/send")
async def ui_proxy_external_room_send(token: str, body: CollabRoomSendReq, relay: str = ""):
    """Allow local Desktop/Mobile UI (127.0.0.1:3721) to send messages to joined external collab rooms via relay."""
    if collab_mgr is None:
        raise HTTPException(status_code=503, detail="协作模块未就绪")
    status_code, data = await asyncio.to_thread(
        collab_mgr.send_external_room_message, token, body.prompt, body.sender, relay
    )
    if status_code >= 400:
        raise HTTPException(status_code=status_code, detail=data.get("detail") or f"HTTP {status_code}")
    return data


def _send_collab_a2a_invites(
    *,
    collab_rec: dict[str, Any],
    room_title: str,
    targets: list[str],
    note: str = "",
) -> dict[str, Any]:
    """Send best-effort A2A invite notifications carrying structured collab_room metadata for in-drawer opening."""
    result: dict[str, Any] = {"sent": [], "failed": []}
    if a2a_mgr is None:
        return result
    token = str(collab_rec.get("room_token") or "").strip().lower()
    if not token:
        return result
    clean_targets = normalize_node_address_list(targets, limit=64) if targets else []
    if not clean_targets:
        return result

    rc = load_bridge_config()
    self_raw = str(rc.get("node_id") or "").strip()
    relay_url = str(rc.get("relay_url") or "").strip()
    parsed_relay = urlparse(relay_url) if relay_url else None
    relay_host = (parsed_relay.hostname or "").strip().lower() if parsed_relay else ""
    relay_host_with_port = (
        f"{relay_host}:{parsed_relay.port}" if (parsed_relay and relay_host and parsed_relay.port) else relay_host
    )
    self_domain = to_apex_domain(relay_host) if relay_host else ""
    self_addr = format_address(self_raw, self_domain) if (self_raw and self_domain) else ""

    share_url = str(collab_rec.get("share_url") or "").strip()
    parsed_share = urlparse(share_url) if share_url else None
    share_host = (parsed_share.hostname or "").strip().lower() if parsed_share else ""
    share_host_with_port = (
        f"{share_host}:{parsed_share.port}" if (parsed_share and share_host and parsed_share.port) else share_host
    )
    host_relay_hint = share_host_with_port or relay_host_with_port or self_domain
    host_name = str(collab_rec.get("host_name") or self_raw or "").strip()
    guest_mirror = bool(collab_rec.get("guest_mirror", False))
    assistant_name = str(collab_rec.get("assistant_name") or "").strip()
    clean_title = (room_title or "").strip()[:100] or ("助理会客厅" if guest_mirror else "协作 Session")
    clean_note = str(note or "").strip()[:300]

    collab_meta: dict[str, Any] = {
        "token": token,
        "title": clean_title,
        "share_url": share_url,
        "host_name": host_name,
        "host_node": self_addr,
        "host_relay": host_relay_hint,
        "guest_mirror": guest_mirror,
        "assistant_name": assistant_name,
    }
    if guest_mirror:
        summary_tpl = f"{{sender}}邀请{{recipient}}进入「{clean_title}」聊天"
    else:
        summary_tpl = f"{{sender}}邀请{{recipient}}加入协作对话「{clean_title}」"

    body_lines = [
        f"邀请你加入{'助理会客厅' if guest_mirror else '协作对话'}：**{clean_title}**",
    ]
    if clean_note:
        body_lines.append(f"\n附言：{clean_note}")
    if share_url:
        body_lines.append(f"\n协作入口：{share_url}")
    body_text = "\n".join(body_lines)

    for addr in clean_targets:
        if self_addr and addr.lower() == self_addr.lower():
            continue
        try:
            a2a_mgr.send_message(
                to=addr,
                summary_tpl=summary_tpl,
                body=body_text,
                kind="notify",
                expect_reply=False,
                meta={"collab_room": collab_meta},
                source="user",
            )
            result["sent"].append(addr)
        except Exception as exc:
            result["failed"].append({"to": addr, "error": str(exc)[:160]})
    return result


@app.post("/api/managed/{work_id}/collab")
async def ui_set_session_collab_mode(work_id: str, body: CollabModeReq):
    groups = getattr(app.state, "chatgroup", None)
    if groups and body.mode == "collab":
        async with groups.membership_lock:
            if groups.attached(work_id):
                raise HTTPException(409, "请先将该 Agent 从群聊移除，避免会话记录跨房间共享")
            return await _set_session_collab_mode(work_id, body)
    return await _set_session_collab_mode(work_id, body)


async def _set_session_collab_mode(work_id: str, body: CollabModeReq):
    assert http_client is not None and collab_mgr is not None
    clean_allowed: list[str] | None = None
    if body.allowed_nodes is not None:
        try:
            clean_allowed = normalize_node_address_list(body.allowed_nodes, limit=64)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
    if body.mode == "collab" and not body.is_public and not clean_allowed:
        raise HTTPException(400, "请勾选「公开房间」或明确填写允许加入的节点地址（节点@域名）")
    found = False
    title = ""
    after_msg_id = ""
    after_msg_count = 0
    try:
        sr = await http_client.get(f"{_get_daemon_url()}/api/snapshot", timeout=10.0)
        if sr.status_code == 200:
            for it in sr.json().get("items") or []:
                if isinstance(it, dict) and str(it.get("work_id") or "") == work_id:
                    if str(it.get("source_type") or "") == "manual":
                        raise HTTPException(status_code=400, detail="手动任务卡不支持协作模式，请先转为 AI 会话")
                    title = str(it.get("title") or "")
                    found = True
                    if body.mode == "collab" and it.get("state") == "running":
                        raise HTTPException(409, "请等本轮结束再开启协作")
                    after_msg_count = int(it.get("message_count") or 0)
                    break
    except HTTPException:
        raise
    except Exception:
        pass
    history_ready = False
    try:
        mr = await http_client.get(f"{_get_daemon_url()}/api/managed/{work_id}/messages", params={"limit": 4}, timeout=10.0)
        if mr.status_code == 200:
            mdata = mr.json()
            mlist = mdata.get("messages") or []
            after_msg_count = max(after_msg_count, int(mdata.get("total_messages") or len(mlist)))
            if mlist:
                after_msg_id = str(mlist[-1].get("id") or "")
            history_ready = isinstance(mdata.get("messages"), list) and (not after_msg_count or bool(after_msg_id))
    except Exception:
        pass

    if body.mode == "collab" and not (found and history_ready):
        raise HTTPException(409, "无法确认会话历史边界，请稍后重试")

    try:
        rec = await asyncio.to_thread(
            collab_mgr.set_mode,
            work_id,
            mode=body.mode,
            title=title,
            host_name=body.host_name,
            allowed_nodes=clean_allowed,
            is_public=body.is_public,
            after_msg_id=after_msg_id,
            after_msg_count=after_msg_count,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    notifications: dict[str, Any] = {"sent": [], "failed": []}
    if body.mode == "collab" and body.notify_via_a2a:
        try:
            raw_targets = body.notify_targets if body.notify_targets else list(rec.get("allowed_nodes") or [])
            notifications = await asyncio.to_thread(
                _send_collab_a2a_invites,
                collab_rec=rec,
                room_title=title,
                targets=raw_targets,
                note=body.notify_note,
            )
        except Exception as exc:
            notifications = {"sent": [], "failed": [{"to": "*", "error": str(exc)[:160]}]}
    return {"ok": True, "collab": rec, "notifications": notifications}


async def _enforce_guest_mirror_permission(work_id: str, pending: dict[str, Any]) -> None:
    """Zero-restart 3721 safety net: auto-reject any non-memory tool permission on a guest mirror session."""
    assert http_client is not None
    perm_id = str(pending.get("perm_id") or "").strip()
    if not perm_id:
        return
    from .collab import is_allowed_guest_memory_permission

    tool_title = str(pending.get("tool_title") or "")
    options = pending.get("options") or []
    allowed = is_allowed_guest_memory_permission(tool_title, DATA_DIR / "memory")
    chosen = ""
    if allowed:
        for pref in ("allow_once", "allow_always"):
            for o in options:
                if isinstance(o, dict) and str(o.get("kind") or "").lower() == pref and o.get("option_id"):
                    chosen = str(o["option_id"])
                    break
            if chosen:
                break
    else:
        for pref in ("reject_once", "reject_always", "cancel", "deny"):
            for o in options:
                if isinstance(o, dict) and str(o.get("kind") or "").lower() == pref and o.get("option_id"):
                    chosen = str(o["option_id"])
                    break
            if chosen:
                break
        if not chosen:
            for o in options:
                if isinstance(o, dict) and o.get("option_id"):
                    oid = str(o["option_id"])
                    if any(k in oid.lower() for k in ("reject", "deny", "decline", "cancel")):
                        chosen = oid
                        break
    if not chosen:
        chosen = "allow_once" if allowed else "reject_once"
    try:
        await http_client.post(
            f"{_get_daemon_url()}/api/managed/{work_id}/permission",
            json={"perm_id": perm_id, "option_id": chosen},
            timeout=10.0,
        )
    except Exception:
        pass


@app.post("/api/assistant/guest-room")
async def ui_create_assistant_guest_room(body: AssistantGuestRoomReq):
    """Fork the active assistant session into a strictly read-only memory-only collab guest room."""
    assert http_client is not None and collab_mgr is not None and assistant_mgr is not None
    try:
        clean_allowed = normalize_node_address_list(body.allowed_nodes or [], limit=64)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not body.is_public and not clean_allowed:
        raise HTTPException(status_code=400, detail="请勾选「公开房间」或填写允许加入的节点地址（节点@域名）")

    st = await asyncio.to_thread(assistant_mgr.get_state, False)
    engine = str(st.get("effective_engine") or "agy").strip().lower()
    asst_sid = str(st.get("session_id") or "").strip()
    if not asst_sid:
        raise HTTPException(status_code=409, detail="助理主会话尚未初始化，请先和助理发一句消息后再开启会客厅")
    if engine not in ("agy", "codex", "opencode"):
        raise HTTPException(status_code=400, detail=f"当前助理引擎「{engine}」暂不支持分叉镜像")

    brand_name = ""
    if brand_mgr is not None:
        try:
            brand_name = str(brand_mgr.get_config().get("name") or "").strip()
        except Exception:
            brand_name = ""
    assistant_name = brand_name if (brand_name and brand_name != "Swarmunity") else "助理"
    host_name = body.host_name.strip() or collab_mgr._default_host_name()
    clean_title = body.title.strip() or f"{assistant_name}的会客厅"

    memory_dir = DATA_DIR / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    fork_mode = "read-only" if engine == "codex" else "plan"

    fr = await http_client.post(
        f"{_get_daemon_url()}/api/managed/fork",
        json={
            "session_id": asst_sid,
            "engine": engine,
            "cwd": str(memory_dir),
            "title": clean_title,
            "project": "助理会客",
            "mode": fork_mode,
            "auto_approve": False,
            "guest_readonly": True,
        },
        timeout=50.0,
    )
    if fr.status_code >= 400:
        try:
            detail = fr.json().get("detail") or fr.text[:240]
        except Exception:
            detail = fr.text[:240]
        raise HTTPException(status_code=fr.status_code, detail=f"分叉助理会话失败：{detail}")
    fork_rec = fr.json()
    new_work_id = str(fork_rec.get("work_id") or "").strip()
    if not new_work_id:
        raise HTTPException(status_code=500, detail="分叉助理会话未返回有效的 work_id")

    # Ensure clean title and strict read-only / non-auto-approve settings even on an un-restarted 3722 daemon
    try:
        pr = await http_client.patch(
            f"{_get_daemon_url()}/api/managed/{new_work_id}/memory",
            json={
                "title": clean_title,
                "project": "助理会客",
                "mode": fork_mode,
                "auto_approve": False,
            },
            timeout=10.0,
        )
        if pr.status_code == 200:
            fork_rec = pr.json()
    except Exception:
        pass

    after_msg_id = ""
    after_msg_count = 0
    try:
        mr = await http_client.get(
            f"{_get_daemon_url()}/api/managed/{new_work_id}/messages",
            params={"limit": 4},
            timeout=15.0,
        )
        if mr.status_code == 200:
            mdata = mr.json()
            mlist = mdata.get("messages") or []
            after_msg_count = int(mdata.get("total_messages") or len(mlist))
            if mlist:
                after_msg_id = str(mlist[-1].get("id") or "")
    except Exception:
        pass

    from .collab import build_assistant_guest_charter

    charter = build_assistant_guest_charter(
        assistant_name=assistant_name,
        host_name=host_name,
        memory_dir=memory_dir,
        guest_intro=body.guest_intro,
    )
    collab_rec = await asyncio.to_thread(
        collab_mgr.set_mode,
        new_work_id,
        mode="collab",
        title=clean_title,
        host_name=host_name,
        allowed_nodes=clean_allowed,
        is_public=body.is_public,
        guest_mirror=True,
        assistant_name=assistant_name,
        custom_collab_title=f"🍵 {assistant_name}会客厅（只读记忆镜像）",
        custom_collab_llm_detail=charter,
        after_msg_id=after_msg_id,
        after_msg_count=after_msg_count,
    )
    notifications: dict[str, Any] = {"sent": [], "failed": []}
    if body.notify_via_a2a:
        try:
            raw_targets = body.notify_targets if body.notify_targets else list(collab_rec.get("allowed_nodes") or [])
            notifications = await asyncio.to_thread(
                _send_collab_a2a_invites,
                collab_rec=collab_rec,
                room_title=clean_title,
                targets=raw_targets,
                note=body.notify_note,
            )
        except Exception as exc:
            notifications = {"sent": [], "failed": [{"to": "*", "error": str(exc)[:160]}]}
    return {
        "ok": True,
        "work_id": new_work_id,
        "engine": engine,
        "assistant_name": assistant_name,
        "record": fork_rec,
        "collab": collab_rec,
        "notifications": notifications,
    }


@app.get("/api/collab/room/{work_id}/state")
async def ui_collab_room_state(work_id: str, limit: int = 80):
    """Strictly single-session view for relay guest collaborators (never leaks other sessions or host config)."""
    assert http_client is not None
    if collab_mgr is None or not collab_mgr.is_collab(work_id):
        raise HTTPException(status_code=410, detail="该会话当前不是协作模式（可能已切换回普通会话）")

    item: dict[str, Any] | None = None
    sr = await http_client.get(f"{_get_daemon_url()}/api/snapshot", timeout=10.0)
    if sr.status_code == 200:
        for it in sr.json().get("items") or []:
            if isinstance(it, dict) and str(it.get("work_id") or "") == work_id:
                item = it
                break
    if item is None:
        raise HTTPException(status_code=404, detail="找不到该协作会话")

    rec = collab_mgr.get_session(work_id)
    worker = item.get("worker") or {}
    if rec.get("guest_mirror") and worker.get("status") == "waiting_permission" and isinstance(worker.get("pending_permission"), dict):
        await _enforce_guest_mirror_permission(work_id, worker["pending_permission"])

    eff_limit = max(10, min(int(limit or 80), 200))
    mr = await http_client.get(f"{_get_daemon_url()}/api/managed/{work_id}/messages", timeout=15.0)
    if mr.status_code >= 400:
        raise HTTPException(status_code=mr.status_code, detail="读取会话消息失败")
    mdata = mr.json()
    try:
        mdata = await asyncio.to_thread(_enrich_agy_messages_with_progress, work_id, mdata)
    except Exception:
        pass
    msgs = mdata.get("messages") if isinstance(mdata.get("messages"), list) else []
    complete_history = (
        mdata.get("work_id") == work_id
        and mdata.get("has_more") is False
        and mdata.get("total_messages") == len(msgs)
    )
    msgs = collab_mgr.guest_messages(work_id, msgs, complete_history=complete_history)[-eff_limit:]

    return {
        "ok": True,
        "work_id": work_id,
        "title": str(item.get("title") or work_id[:8]),
        "project": str(item.get("project") or ""),
        "source_type": str(item.get("source_type") or "agy"),
        "state": str(item.get("state") or ""),
        "worker_status": str(worker.get("status") or ""),
        "status_detail": "",
        "last_error": "",
        "host_name": rec.get("host_name") or "",
        "mode": rec.get("mode") or "collab",
        "is_public": bool(rec.get("is_public", False)),
        "guest_mirror": bool(rec.get("guest_mirror", False)),
        "assistant_name": str(rec.get("assistant_name") or ""),
        "messages": msgs,
        "total_messages": len(msgs),
    }


@app.post("/api/collab/room/{work_id}/send")
async def ui_collab_room_send(work_id: str, body: CollabRoomSendReq):
    """Allow an authorized (or public-room anonymous) collaborator to post a speaker-prefixed prompt."""
    assert http_client is not None
    if collab_mgr is None or not collab_mgr.is_collab(work_id):
        raise HTTPException(status_code=410, detail="该会话已切换回普通模式，协作已结束")

    # Guard against colliding with an active running turn
    source_type = "agy"
    sr = await http_client.get(f"{_get_daemon_url()}/api/snapshot", timeout=10.0)
    if sr.status_code == 200:
        for it in sr.json().get("items") or []:
            if isinstance(it, dict) and str(it.get("work_id") or "") == work_id:
                source_type = str(it.get("source_type") or "agy")
                st = str((it.get("worker") or {}).get("status") or it.get("state") or "")
                if st == "running":
                    raise HTTPException(status_code=409, detail="Agent 正在回复上一轮，请等几秒完成后再发送")
                break

    room = collab_mgr.get_session(work_id)
    if not room["relay_synced"]:
        raise HTTPException(403, "房间未同步到中继")
    if not room.get("is_public"):
        try:
            sender_addr = normalize_node_address(body.sender_node)
        except ValueError:
            raise HTTPException(403, "节点未获授权") from None
        if sender_addr not in room["allowed_nodes"]:
            raise HTTPException(403, "节点未获授权")
    speaker = body.sender.strip() or body.sender_node.strip() or "访客"
    formatted, pending_ids = collab_mgr.prepare_outbound_prompt(
        work_id,
        body.prompt,
        sender_name=speaker,
        is_host=False,
    )
    send_payload: dict[str, Any] = {"prompt": formatted, "images": body.images or []}
    if room.get("guest_mirror"):
        send_payload["auto_approve"] = False
        send_payload["mode"] = "read-only" if source_type == "codex" else "plan"
    r = await http_client.post(
        f"{_get_daemon_url()}/api/managed/{work_id}/send",
        json=send_payload,
        timeout=30.0,
    )
    if r.status_code >= 400:
        try:
            detail = r.json().get("detail") or r.text
        except Exception:
            detail = r.text
        raise HTTPException(status_code=r.status_code, detail=detail)
    if pending_ids:
        collab_mgr.mark_transitions_injected(work_id, pending_ids)
    if style_mgr is not None:
        if str(body.prompt or "").strip():
            style_mgr.record_injected_turn(work_id, body.prompt, origin="collab_guest")
        if str(formatted or "").strip() and formatted != body.prompt:
            style_mgr.record_injected_turn(work_id, formatted, origin="collab_guest")
    return {"ok": True, "speaker": speaker}


# --- Agentic Routes (live in UI Server so prompt/agentic edits hot-reload freely!) ---


_opencode_ui_probe_lock = threading.Lock()
_opencode_ui_last_probe_ts = 0.0


def _ui_fallback_opencode_models(refresh: bool = False) -> list[dict[str, str]]:
    global _opencode_ui_last_probe_ts
    if not refresh:
        cached = load_opencode_models_cache()
        if cached:
            return cached
    with _opencode_ui_probe_lock:
        if not refresh:
            cached = load_opencode_models_cache()
            if cached:
                return cached
            now = time.time()
            if _opencode_ui_last_probe_ts > 0 and (now - _opencode_ui_last_probe_ts) < 5.0:
                return []
        _opencode_ui_last_probe_ts = time.time()
        provider_env = None
        friendly_seed = list(load_opencode_models_cache())
        try:
            pmgr = _get_opencode_provider_mgr()
            provider_env = pmgr.build_subprocess_env()
            friendly_seed.extend(pmgr.configured_model_entries())
        except Exception:
            provider_env = None
        probed = probe_opencode_models_cli(
            timeout=8.0,
            write_cache=True,
            existing_models=friendly_seed,
            env=provider_env,
            prefer_standalone=bool(provider_env and provider_env.get("OPENCODE_CONFIG_CONTENT")),
        )
        if probed:
            return probed
        return load_opencode_models_cache()


@app.get("/api/opencode/models")
async def ui_get_opencode_models(refresh: bool = False):
    """Fetch OpenCode model catalog via 3722 daemon, with local cache/CLI fallback for pre-restart 3722."""
    assert http_client is not None
    base = _get_daemon_url()
    try:
        r = await http_client.get(
            f"{base}/api/opencode/models",
            params={"refresh": "1" if refresh else "0"},
            timeout=12.0,
        )
        if r.status_code == 200:
            data = r.json()
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    models = await asyncio.to_thread(_ui_fallback_opencode_models, refresh)
    return {
        "ok": True,
        "models": models,
        "modes": [{"id": "build", "name": "Build"}, {"id": "plan", "name": "Plan"}],
        "alive": False,
        "source": "ui_fallback",
    }


@app.post("/api/managed/{work_id}/handoff")
async def ui_start_handoff(work_id: str, body: HandoffStartReq | None = None):
    """Trigger standardized session handoff: old session writes handoff.md -> spawn successor -> archive old."""
    assert handoff_mgr is not None
    req = body or HandoffStartReq()
    try:
        handoff_kwargs: dict[str, Any] = {
            "next_focus": req.next_focus,
            "new_title": req.new_title,
            "hibernate_old": req.hibernate_old,
            "target_engine": req.target_engine,
            "target_model": req.target_model,
            "direct_fallback": req.direct_fallback,
        }
        if req.target_effort:
            handoff_kwargs["target_effort"] = req.target_effort
        if req.target_ssh_host is not None:
            handoff_kwargs["target_ssh_host"] = req.target_ssh_host
        if req.target_cwd:
            handoff_kwargs["target_cwd"] = req.target_cwd
        job = await asyncio.to_thread(
            handoff_mgr.start_handoff,
            work_id,
            **handoff_kwargs,
        )
        return {"ok": True, "job": job}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"启动交接失败：{exc}") from exc


@app.get("/api/handoff/jobs")
async def ui_list_handoff_jobs(limit: int = 20):
    assert handoff_mgr is not None
    return {"ok": True, "jobs": handoff_mgr.list_jobs(limit=limit)}


@app.get("/api/handoff/jobs/{job_id}")
async def ui_get_handoff_job(job_id: str):
    assert handoff_mgr is not None
    job = handoff_mgr.get_job(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="未找到该交接任务")
    return {"ok": True, "job": job}


@app.get("/api/sessions/bloated")
async def ui_scan_bloated_sessions(
    min_mb: float = HANDOFF_SUGGEST_MIN_MB,
    min_media_mb: float = HANDOFF_SUGGEST_MIN_MEDIA_MB,
    min_messages: int = HANDOFF_SUGGEST_MIN_MESSAGES,
    min_tokens: int = COMPACT_SUGGEST_MIN_TOKENS,
    include_hibernated: bool = False,
):
    """Scan active sessions into Handoff (>= min_mb .db / >= min_media_mb media / >= min_messages) and /compact (>= min_tokens) buckets."""
    assert handoff_mgr is not None
    try:
        report = await asyncio.to_thread(
            handoff_mgr.scan_bloated,
            min_mb=min_mb,
            min_media_mb=min_media_mb,
            min_messages=min_messages,
            compact_min_tokens=min_tokens,
            include_hibernated=include_hibernated,
        )
        return {"ok": True, **report}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"扫描超大/高上下文会话失败：{exc}") from exc


@app.post("/api/handoff/batch")
async def ui_start_batch_handoff(body: HandoffBatchReq | None = None):
    """Serially hand off oversized/media-bloated/ultra-long sessions one by one to avoid bandwidth spikes."""
    assert handoff_mgr is not None
    req = body or HandoffBatchReq()
    try:
        batch = await asyncio.to_thread(
            handoff_mgr.start_batch_handoff,
            work_ids=req.work_ids,
            min_mb=req.min_mb,
            min_media_mb=req.min_media_mb,
            min_messages=req.min_messages,
            next_focus=req.next_focus,
            hibernate_old=req.hibernate_old,
            include_hibernated=req.include_hibernated,
            direct_fallback=req.direct_fallback,
            wait_timeout=req.wait_timeout,
        )
        return {"ok": True, "batch": batch}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"启动批量交接失败：{exc}") from exc


@app.get("/api/handoff/batch")
async def ui_list_batch_jobs(limit: int = 20):
    assert handoff_mgr is not None
    return {"ok": True, "batches": handoff_mgr.list_batch_jobs(limit=limit)}


@app.get("/api/handoff/batch/{batch_id}")
async def ui_get_batch_job(batch_id: str):
    assert handoff_mgr is not None
    batch = handoff_mgr.get_batch_job(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="未找到该批量任务")
    return {"ok": True, "batch": batch}


@app.post("/api/sessions/compact-batch")
async def ui_start_batch_compact(body: CompactBatchReq | None = None):
    """Serially send `/compact` to high-token agy sessions (< max_mb .db & < max_media_mb media) to cut per-step upload traffic."""
    assert handoff_mgr is not None
    req = body or CompactBatchReq()
    try:
        batch = await asyncio.to_thread(
            handoff_mgr.start_batch_compact,
            work_ids=req.work_ids,
            min_tokens=req.min_tokens,
            max_mb=req.max_mb,
            max_media_mb=req.max_media_mb,
            wait_timeout=req.wait_timeout,
        )
        return {"ok": True, "batch": batch}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"启动批量压缩失败：{exc}") from exc


@app.get("/api/sessions/compact-batch/{batch_id}")
async def ui_get_compact_batch_job(batch_id: str):
    assert handoff_mgr is not None
    batch = handoff_mgr.get_batch_job(batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="未找到该批量压缩任务")
    return {"ok": True, "batch": batch}


@app.get("/api/discover/sessions")
async def ui_discover_sessions(limit: int = 60, engine: str = "all"):
    """Proxy session discovery from daemon while guaranteeing assistant-internal sessions are always filtered."""
    assert http_client is not None
    base = _get_daemon_url()
    r = await http_client.get(f"{base}/api/discover/sessions", params={"limit": limit, "engine": engine}, timeout=30.0)
    if r.status_code >= 400:
        raise HTTPException(status_code=r.status_code, detail=r.text)
    data = r.json()
    sessions = data.get("sessions") or []
    internal_ids = assistant_mgr.get_known_internal_ids() if assistant_mgr is not None else set()
    filtered = []
    for s in sessions:
        if not isinstance(s, dict):
            continue
        sid = str(s.get("session_id") or "")
        if sid and sid in internal_ids:
            continue
        if is_assistant_internal_text(str(s.get("preview") or "")) or is_assistant_internal_text(str(s.get("title") or "")):
            continue
        filtered.append(s)
    return {"sessions": filtered}


def _etag_json_response(request: Request, payload: Any) -> Response:
    """Return compact JSON with weak ETag, replying 304 Not Modified (0 bytes) when unchanged."""
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    etag = f'W/"{hashlib.sha256(raw).hexdigest()[:20]}"'
    inm = (request.headers.get("if-none-match") or "").strip()
    if inm == etag or etag in [p.strip() for p in inm.split(",") if p.strip()]:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": "no-cache"})
    return Response(content=raw, media_type="application/json", headers={"ETag": etag, "Cache-Control": "no-cache"})


@app.get("/api/chat")
async def ui_get_chat(request: Request, stream_only: bool = False):
    assert assistant_mgr is not None
    state = assistant_mgr.get_state(include_messages=not stream_only)
    return _etag_json_response(request, state)


@app.get("/api/chat/config")
async def ui_get_chat_config():
    assert assistant_mgr is not None
    return assistant_mgr.get_engine_config()


@app.patch("/api/chat/config")
async def ui_patch_chat_config(body: ChatConfigPatchReq):
    assert assistant_mgr is not None
    try:
        return assistant_mgr.set_engine_config(
            engine=body.engine,
            codex_model=body.codex_model,
            codex_effort=body.codex_effort,
            opencode_model=body.opencode_model,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/character-pack/export")
async def api_export_character_pack():
    assert brand_mgr is not None
    from urllib.parse import quote

    zip_bytes, filename = await asyncio.to_thread(
        export_character_pack,
        brand_mgr,
        persona_mgr,
        voice_mgr,
    )
    ascii_fallback = "character.swarmpack.zip"
    disp = f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(filename)}"
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": disp,
            "Cache-Control": "no-store",
        },
    )


@app.post("/api/character-pack/import")
async def api_import_character_pack(request: Request):
    assert brand_mgr is not None
    raw = await request.body()
    try:
        return await asyncio.to_thread(
            import_character_pack,
            raw,
            brand_mgr,
            persona_mgr,
            voice_mgr,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"导入角色包失败：{exc}") from exc


@app.post("/api/character-pack/reset")
async def api_reset_character_pack():
    assert brand_mgr is not None
    b = brand_mgr.reset_brand()
    p = persona_mgr.reset_persona() if persona_mgr is not None else None
    return {"ok": True, "brand": b, "persona": p, "summary": "已恢复为纯净默认 Swarmunity 工作台"}


# --- Dynamic Brand Name & Visual Identity (Custom Portrait / Avatar / Undercover Skin) ---


@app.get("/api/brand")
async def api_get_brand():
    assert brand_mgr is not None
    return brand_mgr.get_config()


class LanguagePatchReq(BaseModel):
    mode: str | None = None
    browser_lang: str | None = None


@app.get("/api/language")
async def api_get_language():
    return {"ok": True, **get_language_config()}


@app.patch("/api/language")
async def api_patch_language(body: LanguagePatchReq):
    before = get_language_config()
    after = update_language_config(mode=body.mode, browser_lang=body.browser_lang)
    if after.get("effective_lang") != before.get("effective_lang") and assistant_mgr is not None:
        try:
            assistant_mgr.notify_language_changed(after["effective_lang"])
        except Exception:
            pass
    return {"ok": True, **after}


@app.patch("/api/brand")
async def api_patch_brand(body: BrandPatchReq):
    assert brand_mgr is not None
    return brand_mgr.update_brand(body.model_dump(exclude_none=True))


@app.post("/api/brand/image")
async def api_set_brand_image_path(body: BrandImagePathReq):
    assert brand_mgr is not None
    try:
        return await asyncio.to_thread(
            brand_mgr.set_image_from_path,
            body.slot,
            body.file,
            body.remove_bg,
            body.auto_avatar,
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"处理形象图片失败：{exc}") from exc


@app.post("/api/brand/upload")
async def api_upload_brand_image(
    request: Request,
    slot: str = "portrait",
    filename: str = "image.png",
    remove_bg: bool = True,
    auto_avatar: bool = False,
):
    assert brand_mgr is not None
    raw = await request.body()
    try:
        return await asyncio.to_thread(
            brand_mgr.set_image_from_bytes,
            slot,
            raw,
            filename,
            remove_bg,
            auto_avatar,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"上传形象图片失败：{exc}") from exc


@app.post("/api/brand/reset")
async def api_reset_brand():
    assert brand_mgr is not None
    return brand_mgr.reset_brand()


@app.get("/api/brand/assets/{filename}")
async def api_get_brand_asset(filename: str):
    assert brand_mgr is not None
    target = brand_mgr.resolve_asset_path(filename)
    if target is None:
        raise HTTPException(status_code=404, detail="形象素材不存在")
    return FileResponse(str(target), headers={"Cache-Control": "public, max-age=31536000, immutable"})


@app.post("/api/chat")
async def ui_post_chat(body: ChatReq):
    assert assistant_mgr is not None
    model = await (_resolve_voice_model(body.model) if body.voice_mode else _resolve_agentic_model(body.model))
    try:
        st = await asyncio.to_thread(
            assistant_mgr.send_message,
            body.message,
            body.attachments,
            model,
            body.voice_mode,
            body.interrupt_if_running or body.voice_mode,
            "",
            None,
            body.quiet_trigger,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {**st, "model_used": model or "(跟随 agy 默认)"}


# --- Car-Ready Cloud Voice Chat (Zero-VRAM TTS / Optional Cloud STT) ---


@app.get("/api/voice/config")
async def api_get_voice_config():
    assert voice_mgr is not None
    cfg = voice_mgr.get_public_config()
    cfg["effective_voice_model"] = await _resolve_voice_model(None)
    return cfg


@app.patch("/api/voice/config")
async def api_patch_voice_config(body: VoiceConfigPatchReq):
    assert voice_mgr is not None
    cfg = voice_mgr.update_config(body.model_dump(exclude_none=True))
    cfg["effective_voice_model"] = await _resolve_voice_model(None)
    return cfg


@app.post("/api/voice/warm")
async def api_voice_warm():
    assert assistant_mgr is not None
    model = await _resolve_voice_model(None)
    try:
        res = await asyncio.to_thread(assistant_mgr.warm_voice_session, model)
        return res
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"语音预热失败：{exc}") from exc


@app.get("/api/voice/state")
async def api_voice_state():
    assert assistant_mgr is not None
    return assistant_mgr.get_voice_state()


@app.post("/api/voice/cancel")
async def api_voice_cancel():
    assert assistant_mgr is not None
    return assistant_mgr.cancel_voice()


@app.post("/api/voice/end")
async def api_voice_end():
    assert assistant_mgr is not None
    model = await _resolve_voice_model(None)
    res = await asyncio.to_thread(assistant_mgr.end_voice_call, model)
    return {**res, "chat": assistant_mgr.get_state()}


@app.post("/api/voice/turn")
async def api_voice_turn(request: Request, filename: str = "speech.wav"):
    """Single-roundtrip isolated voice turn (no raw WAV cards or per-turn clutter in main text chat!)."""
    assert assistant_mgr is not None
    assert voice_mgr is not None
    ctype = (request.headers.get("content-type") or "").lower()
    model = await _resolve_voice_model(None)

    if "application/json" in ctype:
        body = await request.json()
        text = str((body or {}).get("text") or "").strip()
        if not text:
            return {"ok": False, "empty": True}
        st = await asyncio.to_thread(assistant_mgr.send_voice_turn, text, None, "audio/wav", model)
        return {**st, "ok": True, "transcribed_text": text, "model_used": model}

    raw = await request.body()
    mime = ctype.split(";", 1)[0].strip() or "audio/wav"
    if not raw:
        raise HTTPException(status_code=400, detail="语音内容为空")
    cfg = voice_mgr.get_public_config()
    if cfg.get("has_stt_key") and cfg.get("stt_provider") == "openai_compat":
        try:
            text = await voice_mgr.transcribe_audio(raw, filename=filename, mime_type=mime)
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"云端识别失败：{exc}") from exc
        if not text:
            return {"ok": False, "empty": True}
        st = await asyncio.to_thread(assistant_mgr.send_voice_turn, text, None, mime, model)
        return {**st, "ok": True, "transcribed_text": text, "model_used": model}

    try:
        st = await asyncio.to_thread(assistant_mgr.send_voice_turn, "", raw, mime, model)
        return {**st, "ok": True, "model_used": model}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"语音发送失败：{exc}") from exc


@app.get("/api/voice/tts.mp3")
async def api_voice_tts_stream(text: str, voice: str | None = None, rate: str | None = None, pitch: str | None = None):
    assert voice_mgr is not None
    if not (text or "").strip():
        raise HTTPException(status_code=400, detail="没有可朗读的文本")
    return StreamingResponse(
        voice_mgr.stream_speech_chunks(text, voice=voice, rate=rate, pitch=pitch),
        media_type="audio/mpeg",
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/voice/tts")
async def api_voice_tts(body: VoiceTtsReq):
    assert voice_mgr is not None
    try:
        audio_bytes, mime = await voice_mgr.synthesize_speech(
            body.text, voice=body.voice, rate=body.rate, pitch=body.pitch
        )
        return Response(
            content=audio_bytes,
            media_type=mime,
            headers={"Cache-Control": "no-store"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"语音合成失败：{exc}") from exc


@app.post("/api/voice/stt")
async def api_voice_stt(request: Request, filename: str = "speech.webm"):
    assert voice_mgr is not None
    raw = await request.body()
    mime = request.headers.get("content-type") or "audio/webm"
    try:
        text = await voice_mgr.transcribe_audio(raw, filename=filename, mime_type=mime)
        return {"ok": True, "text": text}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"语音识别失败：{exc}") from exc


# --- Non-Blocking Background Session Watchers (Handoffs without locking chat!) ---


@app.get("/api/watchers")
async def api_list_watchers(include_done: bool = False):
    assert watcher_mgr is not None
    return {"watchers": watcher_mgr.list_watchers(include_done=include_done)}


@app.post("/api/watchers")
async def api_create_watcher(body: WatcherCreateReq):
    assert watcher_mgr is not None
    try:
        w = await asyncio.to_thread(
            watcher_mgr.add_watcher,
            body.source_work_id,
            body.target_work_id,
            body.prompt,
            body.note,
            body.notify_assistant,
        )
        return {"ok": True, "watcher": w}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/watchers/{watcher_id}")
async def api_delete_watcher(watcher_id: str):
    assert watcher_mgr is not None
    ok = watcher_mgr.cancel_watcher(watcher_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到活跃盯盘任务")
    return {"ok": True, "cancelled": True}


# --- Native Scheduled Reminders & Lightweight Recurring Routines (3721) ---


@app.get("/api/routines")
async def api_list_routines(include_done: bool = True):
    assert routine_mgr is not None
    return {"ok": True, **routine_mgr.get_state(include_done=include_done)}


@app.post("/api/routines")
async def api_create_routine(body: RoutineCreateReq):
    assert routine_mgr is not None
    try:
        item = await asyncio.to_thread(
            routine_mgr.add_routine,
            kind=body.kind,
            text=body.text,
            title=body.title,
            action_mode=body.action_mode,
            run_at=body.run_at,
            delay=body.delay,
            schedule_type=body.schedule_type,
            time_of_day=body.time_of_day,
            interval_minutes=body.interval_minutes,
            enabled=body.enabled,
        )
        return {"ok": True, "routine": item, **routine_mgr.get_state()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/routines/{routine_id}")
async def api_patch_routine(routine_id: str, body: RoutinePatchReq):
    assert routine_mgr is not None
    try:
        item = await asyncio.to_thread(
            routine_mgr.update_routine,
            routine_id,
            body.model_dump(exclude_none=True),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=404, detail="未找到该定时提醒/例程")
    return {"ok": True, "routine": item, **routine_mgr.get_state()}


@app.delete("/api/routines/{routine_id}")
async def api_delete_routine(routine_id: str):
    assert routine_mgr is not None
    ok = await asyncio.to_thread(routine_mgr.delete_routine, routine_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该定时提醒/例程")
    return {"ok": True, "deleted": True, **routine_mgr.get_state()}


@app.post("/api/routines/pause-all")
async def api_pause_all_routines(body: RoutinePauseAllReq):
    assert routine_mgr is not None
    st = await asyncio.to_thread(routine_mgr.set_paused_all, body.paused)
    return {"ok": True, **st}


@app.post("/api/routines/{routine_id}/run-now")
async def api_run_routine_now(routine_id: str):
    assert routine_mgr is not None
    try:
        res = await asyncio.to_thread(routine_mgr.run_now, routine_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return res


class ChatAskAnswerReq(BaseModel):
    message_id: str = ""
    text: str = Field(default="", max_length=24000)
    answers: dict[str, Any] = Field(default_factory=dict)
    model: str | None = None
    cancel: bool = False


@app.post("/api/chat/ask-answer")
async def ui_answer_chat_question(body: ChatAskAnswerReq):
    assert assistant_mgr is not None
    model = None if body.cancel else await _resolve_agentic_model(body.model)
    try:
        st = await asyncio.to_thread(
            assistant_mgr.answer_pending_question,
            text=body.text,
            answers=body.answers,
            message_id=body.message_id,
            model=model,
            cancel=body.cancel,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {**st, "model_used": model or "(跟随 agy 默认)"}


@app.post("/api/chat/cancel")
async def ui_cancel_chat():
    assert assistant_mgr is not None
    return assistant_mgr.cancel()


@app.delete("/api/chat/queue/{queue_id}")
async def ui_remove_chat_queue(queue_id: str):
    assert assistant_mgr is not None
    return assistant_mgr.remove_queued_message(queue_id)


@app.post("/api/chat/queue/{queue_id}/steer")
async def ui_steer_chat_queue(queue_id: str):
    assert assistant_mgr is not None
    try:
        return await asyncio.to_thread(assistant_mgr.steer_queued_message, queue_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@app.post("/api/chat/slim")
async def ui_slim_chat():
    assert assistant_mgr is not None
    try:
        return await asyncio.to_thread(assistant_mgr.slim_context)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/chat")
async def ui_clear_chat():
    assert assistant_mgr is not None
    return await asyncio.to_thread(assistant_mgr.clear)


@app.get("/api/chat/capabilities")
async def ui_get_chat_capabilities():
    assert assistant_mgr is not None
    return {
        "ok": True,
        "max_file_bytes": files.MAX_UPLOAD_BYTES,
        "max_large_file_bytes": get_max_large_upload_bytes(),
        "chunked_upload": True,
        "chunk_size_bytes": CHUNK_SIZE_BYTES,
        "max_attachments": files.MAX_ATTACHMENTS,
        "accepted_extensions": list(files.MIME),
        "document_extractors": await asyncio.to_thread(files.capabilities),
        "engines": assistant_mgr.get_engine_config()["available_engines"],
    }


_chunk_upload_mgr = ChunkedUploadManager(uploads_dir=lambda: UPLOADS_DIR)


@app.post("/api/chat/upload/start")
async def ui_upload_chunk_start(
    request: Request,
    filename: str = "",
    size: int = 0,
    mime_type: str = "",
):
    fname = filename
    total_size = size
    mime = mime_type or request.headers.get("content-type") or ""
    raw_body = await request.body()
    if raw_body:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            payload = None
        if isinstance(payload, dict):
            fname = str(payload.get("filename") or payload.get("name") or fname)
            if payload.get("size") is not None:
                total_size = payload.get("size")
            elif payload.get("total_size") is not None:
                total_size = payload.get("total_size")
            if payload.get("mime_type"):
                mime = str(payload.get("mime_type"))
    if not fname:
        fname = "upload.bin"
    try:
        info = await asyncio.to_thread(_chunk_upload_mgr.start, fname, total_size, mime)
        return {"ok": True, **info}
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"初始化分片上传失败：{exc}") from exc


@app.post("/api/chat/upload/chunk")
async def ui_upload_chunk_part(
    request: Request,
    upload_id: str = "",
    index: int | None = None,
    offset: int | None = None,
):
    raw = bytearray()
    async for piece in request.stream():
        if not piece:
            continue
        if len(raw) + len(piece) > MAX_CHUNK_BYTES:
            raise HTTPException(
                status_code=413,
                detail=f"单个分片超过上限（{MAX_CHUNK_BYTES // (1024 * 1024)}MB）",
            )
        raw.extend(piece)
    try:
        res = await asyncio.to_thread(
            _chunk_upload_mgr.append_chunk,
            upload_id,
            bytes(raw),
            index=index,
            offset=offset,
        )
        return {"ok": True, **res}
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"写入分片失败：{exc}") from exc


@app.post("/api/chat/upload/finish")
async def ui_upload_chunk_finish(
    request: Request,
    upload_id: str = "",
    sha256: str = "",
):
    uid = upload_id
    exp_sha = sha256
    raw_body = await request.body()
    if raw_body:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            payload = None
        if isinstance(payload, dict):
            uid = str(payload.get("upload_id") or uid)
            exp_sha = str(payload.get("sha256") or exp_sha)
    try:
        meta = await asyncio.to_thread(_chunk_upload_mgr.finish, uid, expected_sha256=exp_sha)
        return {"ok": True, "attachment": meta, "file": meta}
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"完成分片上传失败：{exc}") from exc


@app.post("/api/chat/upload/abort")
async def ui_upload_chunk_abort(
    request: Request,
    upload_id: str = "",
):
    uid = upload_id
    raw_body = await request.body()
    if raw_body:
        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception:
            payload = None
        if isinstance(payload, dict):
            uid = str(payload.get("upload_id") or uid)
    aborted = await asyncio.to_thread(_chunk_upload_mgr.abort, uid)
    return {"ok": True, "aborted": bool(aborted)}


def _is_clean_general_chat_filename(filename: str) -> bool:
    if (
        not isinstance(filename, str)
        or not 1 <= len(filename) <= 120
        or not filename.isprintable()
        or filename.strip() != filename
        or filename.startswith(".")
        or re.search(r'[\\/:*?"<>|]|%[a-fA-F0-9]{2}', filename)
    ):
        return False
    ext = Path(filename).suffix.lower()
    return ext in FILE_EXT_MIME and ext not in files.MIME and ext != ".svg"


@app.post("/api/chat/upload")
async def ui_upload_chat_media(request: Request, filename: str = "upload.bin"):
    raw = bytearray()
    async for chunk in request.stream():
        if len(raw) + len(chunk) > files.MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=400, detail="单文件上限 24MB")
        raw.extend(chunk)
    mime = request.headers.get("content-type") or ""
    try:
        if _is_clean_general_chat_filename(filename):
            att = await asyncio.to_thread(save_assistant_upload, bytes(raw), filename, mime)
            att.pop("path", None)
            att.setdefault("processing_status", "stored")
            return {"ok": True, "attachment": att}
        att = await asyncio.to_thread(files.store, UPLOADS_DIR, raw, filename, mime)
        att.pop("path", None)
        return {"ok": True, "attachment": att}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail="上传失败") from exc


@app.post("/api/uploads/file")
async def ui_upload_general_file(request: Request, filename: str = "upload.bin"):
    raw = await request.body()
    mime = request.headers.get("content-type") or ""
    try:
        meta = await asyncio.to_thread(save_general_upload, raw, filename, mime, uploads_dir=UPLOADS_DIR)
        return {"ok": True, "file": meta}
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"上传失败：{exc}") from exc


@app.api_route("/api/uploads/{filename}", methods=["GET", "HEAD"])
async def ui_serve_upload(request: Request, filename: str, name: str = ""):
    if filename.startswith("file-"):
        return await _serve_task_upload(request, filename, name=name)
    try:
        status_code, data, kind, ext, headers = await asyncio.to_thread(
            files.download, UPLOADS_DIR, filename, request.headers.get("range"), request.method == "HEAD"
        )
        headers["X-Content-Type-Options"] = "nosniff"
        if kind == "document":
            display = files.safe_name(name or filename, ext)
            headers["Content-Disposition"] = f"attachment; filename=\"document{ext}\"; filename*=UTF-8''{quote(display, safe='')}"
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return Response(content=data, status_code=status_code, media_type=files.MIME[ext], headers=headers)
    except RangeNotSatisfiableError as exc:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{exc.total_size}", "Accept-Ranges": "bytes"},
        )
    except ValueError as exc:
        raise HTTPException(status_code=404, detail="附件不可用") from exc


async def _serve_task_upload(request: Request, filename: str, name: str = ""):
    try:
        target = resolve_upload_filename(filename, uploads_dir=UPLOADS_DIR)
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在")
    try:
        range_hdr = request.headers.get("range")
        head_only = request.method == "HEAD"
        disp = "attachment"
        if name:
            safe_disp = sanitize_display_filename(name, fallback=target.name)
            ext = target.suffix.lower() or ".bin"
            disp = f"attachment; filename=\"download{ext}\"; filename*=UTF-8''{quote(safe_disp, safe='')}"
        common_sec_headers = {
            "Content-Disposition": disp,
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "sandbox; default-src 'none'",
        }
        if not range_hdr and not head_only and target.is_file() and target.stat().st_size > 16 * 1024 * 1024:
            mime = normalize_file_mime(target.name)
            return FileResponse(
                str(target),
                media_type=mime,
                headers={
                    "Accept-Ranges": "bytes",
                    "Cache-Control": "private, max-age=300",
                    **common_sec_headers,
                },
            )
        status_code, data, mime, headers = await asyncio.to_thread(
            read_raw_media_range,
            str(target),
            range_hdr,
            head_only,
            max_raw_bytes=MAX_UPLOAD_BYTES,
        )
        headers.update(common_sec_headers)
        return Response(content=data, status_code=status_code, media_type=mime, headers=headers)
    except RangeNotSatisfiableError as exc:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{exc.total_size}", "Accept-Ranges": "bytes"},
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取附件失败：{exc}") from exc


@app.post("/api/briefing")
async def ui_post_briefing(body: DistillReq | None = None):
    assert assistant_mgr is not None
    model = await _resolve_agentic_model(body.model if body else None)
    try:
        st = assistant_mgr.run_briefing(model=model)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    return {**st, "model_used": model or "(跟随 agy 默认)"}


# --- Long-Term Style Memory & Silent Next-Move Prediction ---


@app.get("/api/style")
async def get_style_snapshot():
    assert style_mgr is not None
    return style_mgr.get_snapshot()


@app.get("/api/style/predictions")
async def get_style_predictions(request: Request):
    assert style_mgr is not None
    return _etag_json_response(request, style_mgr.get_predictions_map())


@app.post("/api/style/predict/{work_id}")
async def post_style_predict(work_id: str):
    assert style_mgr is not None
    return style_mgr.trigger_predict_session(work_id, force=True)


@app.post("/api/style/feedback")
async def post_style_feedback(body: StyleFeedbackReq):
    assert style_mgr is not None
    try:
        entry = style_mgr.record_feedback(
            work_id=body.work_id,
            outcome=body.outcome,
            actual_user_text=body.actual_user_text,
            chosen_text=body.chosen_text,
            title=body.title,
            project=body.project,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"entry": entry, "predictions": style_mgr.get_predictions_map()}


@app.post("/api/style/learn")
async def post_style_learn(body: StyleLearnReq | None = None):
    assert style_mgr is not None
    return style_mgr.trigger_learn(force_full=bool(body.force_full) if body else False)


@app.post("/api/style/rollup")
async def post_style_rollup():
    assert style_mgr is not None
    return style_mgr.trigger_deep_rollup()


@app.get("/api/style/reviews")
async def get_style_reviews(limit: int = 30, offset: int = 0):
    assert style_mgr is not None
    return style_mgr.list_reviews(limit=limit, offset=offset)


@app.get("/api/style/feedback")
async def get_style_feedback(outcome: str = "", project: str = "", q: str = "", limit: int = 40, offset: int = 0):
    assert style_mgr is not None
    return style_mgr.list_feedback(outcome=outcome, project=project, query=q, limit=limit, offset=offset)


@app.post("/api/style/rules/{rule_id}/restore")
async def restore_style_rule(rule_id: str):
    assert style_mgr is not None
    restored = style_mgr.restore_archived_rule(rule_id)
    if restored is None:
        raise HTTPException(status_code=404, detail="归档规则不存在")
    return {"rule": restored, "style": style_mgr.get_snapshot()}


@app.patch("/api/style/config")
async def patch_style_config(body: StyleConfigPatchReq):
    assert style_mgr is not None
    return style_mgr.update_config(body.model_dump(exclude_none=True))


@app.patch("/api/style/summary")
async def patch_style_summary(body: StyleSummaryPatchReq):
    assert style_mgr is not None
    return style_mgr.update_summary(text=body.text, locked=body.locked)


@app.post("/api/style/rules")
async def post_style_rule(body: StyleRuleCreateReq):
    assert style_mgr is not None
    try:
        rule = style_mgr.add_rule(
            trigger=body.trigger,
            pattern=body.pattern,
            category=body.category,
            locked=body.locked,
            source="user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"rule": rule, "style": style_mgr.get_snapshot()}


@app.patch("/api/style/rules/{rule_id}")
async def patch_style_rule(rule_id: str, body: StyleRulePatchReq):
    assert style_mgr is not None
    rule = style_mgr.update_rule(rule_id, body.model_dump(exclude_none=True))
    if rule is None:
        raise HTTPException(status_code=404, detail="风格规则不存在")
    return {"rule": rule, "style": style_mgr.get_snapshot()}


@app.delete("/api/style/rules/{rule_id}")
async def delete_style_rule(rule_id: str):
    assert style_mgr is not None
    if not style_mgr.delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="风格规则不存在")
    return {"ok": True, "style": style_mgr.get_snapshot()}


@app.delete("/api/style/exemplars/{ex_id}")
async def delete_style_exemplar(ex_id: str):
    assert style_mgr is not None
    if not style_mgr.delete_exemplar(ex_id):
        raise HTTPException(status_code=404, detail="范例不存在")
    return {"ok": True, "style": style_mgr.get_snapshot()}


# --- Personal Knowledge Memory (`data/memory/`) API ---


class MemoryPageUpsertReq(BaseModel):
    path: str = Field(min_length=1, max_length=160)
    body: str | None = None
    append_text: str | None = None
    title: str | None = None
    summary: str | None = None
    enabled: bool | None = None
    scope: str | None = None
    locked: bool | None = None
    tags: list[str] | None = None


class MemoryArchiveReq(BaseModel):
    path: str = Field(min_length=1, max_length=160)
    reason: str = ""


class MemoryHydrateReq(BaseModel):
    force: bool = False
    sync: bool = False


class MemoryConfigPatchReq(BaseModel):
    auto_hydrate: bool | None = None
    hydrate_interval_hours: int | None = None
    hydrate_model: str | None = None
    sources: dict[str, bool] | None = None


class MemoryEventReq(BaseModel):
    source: str = Field(min_length=1, max_length=64)
    text: str = Field(min_length=1, max_length=2000)
    kind: str = "fact"
    topic_hint: str = ""
    entity: str = ""
    ts: str = ""


@app.get("/api/memory")
async def api_get_memory():
    assert memory_mgr is not None
    return memory_mgr.get_snapshot()


@app.get("/api/memory/page")
async def api_get_memory_page(path: str):
    assert memory_mgr is not None
    try:
        return {"ok": True, "page": memory_mgr.get_page(path)}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.put("/api/memory/page")
async def api_put_memory_page(body: MemoryPageUpsertReq):
    assert memory_mgr is not None
    try:
        page = await asyncio.to_thread(
            memory_mgr.upsert_page,
            body.path,
            body=body.body,
            append_text=body.append_text,
            title=body.title,
            summary=body.summary,
            enabled=body.enabled,
            scope=body.scope,
            locked=body.locked,
            tags=body.tags,
            actor="user",
            snapshot_reason="user_edit",
        )
        return {"ok": True, "page": page, "memory": memory_mgr.get_snapshot()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/memory/page/archive")
async def api_archive_memory_page(body: MemoryArchiveReq):
    assert memory_mgr is not None
    try:
        res = await asyncio.to_thread(memory_mgr.archive_page, body.path, reason=body.reason, actor="user")
        return {**res, "memory": memory_mgr.get_snapshot()}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/memory/page")
async def api_delete_memory_page(path: str):
    assert memory_mgr is not None
    try:
        deleted = await asyncio.to_thread(memory_mgr.delete_page, path)
        if not deleted:
            raise HTTPException(status_code=404, detail="记忆页面不存在")
        return {"ok": True, "memory": memory_mgr.get_snapshot()}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/memory/search")
async def api_search_memory(q: str = "", archive: bool = False, scope: str = "", limit: int = 10):
    assert memory_mgr is not None
    hits = await asyncio.to_thread(
        memory_mgr.search_pages,
        q,
        scope_filter=scope or None,
        include_archive=archive,
        limit=limit,
    )
    return {"ok": True, "query": q, "results": hits}


@app.post("/api/memory/hydrate")
async def api_hydrate_memory(body: MemoryHydrateReq | None = None):
    assert memory_mgr is not None
    force = bool(body.force) if body else False
    sync = bool(body.sync) if body else False
    if sync:
        return await asyncio.to_thread(memory_mgr.trigger_hydrate, force=force, sync=True)
    return memory_mgr.trigger_hydrate(force=force, sync=False)


@app.patch("/api/memory/config")
async def api_patch_memory_config(body: MemoryConfigPatchReq):
    assert memory_mgr is not None
    return memory_mgr.update_config(body.model_dump(exclude_none=True))


@app.post("/api/memory/snapshots/{snap_id}/restore")
async def api_restore_memory_snapshot(snap_id: str):
    assert memory_mgr is not None
    try:
        snap = await asyncio.to_thread(memory_mgr.restore_snapshot, snap_id)
        return {"ok": True, "memory": snap}
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/memory/events")
async def api_ingest_memory_event(body: MemoryEventReq):
    assert memory_mgr is not None
    try:
        ev = await asyncio.to_thread(
            memory_mgr.ingest_event,
            source=body.source,
            text=body.text,
            kind=body.kind,
            topic_hint=body.topic_hint,
            entity=body.entity,
            ts=body.ts,
        )
        return {"ok": True, "event": ev}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# --- Read-Only Graphics & Media Preview API (works locally & remotely over WSS tunnel!) ---


_A2A_MEDIA_URI_RE = re.compile(r"^a2a://([^/?#]+)/([^/?#]+)$", re.IGNORECASE)


def _parse_a2a_media_uri(raw_path: str) -> tuple[str, str] | None:
    s = (raw_path or "").strip()
    if not s.lower().startswith("a2a://"):
        return None
    m = _A2A_MEDIA_URI_RE.match(s)
    if not m:
        raise ValueError("非法站内信附件路径")
    msg_id = unquote(m.group(1)).strip()
    att_id = unquote(m.group(2)).strip()
    if not msg_id or not att_id:
        raise ValueError("非法站内信附件路径")
    for part in (msg_id, att_id):
        if "/" in part or "\\" in part or ".." in part or "\x00" in part:
            raise ValueError("非法站内信附件路径")
    return msg_id, att_id


def _classify_filename_kind(name: str) -> str:
    suf = Path(str(name or "")).suffix.lower()
    if suf in HDR_SUFFIXES:
        return "hdr"
    if suf in IMAGE_SUFFIXES:
        return "image"
    if suf in HTML_SUFFIXES:
        return "html"
    if suf in VIDEO_SUFFIXES:
        return "video"
    if suf in PDF_SUFFIXES:
        return "pdf"
    if suf in SVG_SUFFIXES:
        return "svg"
    if suf in TEXT_SUFFIXES:
        return "text"
    return "other"


def _resolve_a2a_media(msg_id: str, att_id: str) -> tuple[Path, dict[str, Any], str]:
    if a2a_mgr is None:
        raise FileNotFoundError("站内信模块尚未初始化")
    try:
        fpath, att = a2a_mgr.get_attachment_file(msg_id, att_id)
    except KeyError as exc:
        raise FileNotFoundError(str(exc)) from exc
    canonical_uri = f"a2a://{quote(msg_id, safe='')}/{quote(att_id, safe='')}"
    return fpath, att, canonical_uri


def _resolve_media_path_maybe_remote(raw_path: str, ssh_host: str = "") -> tuple[str, str | None]:
    """Resolve a local path, `a2a://<msg_id>/<att_id>`, or `ssh://<host_id>/<remote_path>` URI to a local readable file path.

    Returns `(local_path, virtual_uri_or_None)`.
    """
    a2a_target = _parse_a2a_media_uri(raw_path)
    if a2a_target is not None:
        fpath, _att, canonical_uri = _resolve_a2a_media(*a2a_target)
        return str(fpath), canonical_uri

    from .ssh_hosts import fetch_remote_media_file, get_ssh_hosts_manager, parse_ssh_media_uri

    parsed = parse_ssh_media_uri(raw_path)
    host_id = ""
    remote_path = ""
    if parsed is not None:
        host_id, remote_path = parsed
    elif ssh_host and str(ssh_host).strip():
        host_id = str(ssh_host).strip().lower()
        remote_path = str(raw_path or "").strip()
    else:
        return raw_path, None

    host_cfg = get_ssh_hosts_manager().get_host(host_id)
    if host_cfg is None:
        raise FileNotFoundError(f"未找到远程 SSH 主机：{host_id}")
    cached_path = fetch_remote_media_file(host_cfg, remote_path)
    return str(cached_path), f"ssh://{host_id}{remote_path}"


@app.get("/api/media/inspect")
async def api_media_inspect(response: Response, path: str, ssh_host: str = ""):
    response.headers["Cache-Control"] = "private, no-store"
    try:
        a2a_target = _parse_a2a_media_uri(path)
        if a2a_target is not None:
            msg_id, att_id = a2a_target
            fpath, att, canonical_uri = await asyncio.to_thread(_resolve_a2a_media, msg_id, att_id)
            info = await asyncio.to_thread(inspect_media, str(fpath))
            info = dict(info)
            info["path"] = canonical_uri
            info["name"] = str(att.get("name") or fpath.name)
            info["parent"] = ""
            info["source"] = "a2a"
            siblings: list[dict[str, Any]] = []
            if a2a_mgr is not None:
                for s_att in await asyncio.to_thread(a2a_mgr.list_message_attachments, msg_id):
                    s_id = str(s_att.get("id") or "").strip()
                    s_name = str(s_att.get("name") or "").strip()
                    if not s_id or not s_name:
                        continue
                    s_kind = _classify_filename_kind(s_name)
                    if s_kind not in ("hdr", "image", "html", "video", "svg", "pdf"):
                        continue
                    entry: dict[str, Any] = {
                        "path": f"a2a://{quote(msg_id, safe='')}/{quote(s_id, safe='')}",
                        "name": s_name,
                        "kind": s_kind,
                        "size": int(s_att.get("local_size") or s_att.get("size") or 0),
                    }
                    if s_att.get("mtime"):
                        entry["mtime"] = s_att["mtime"]
                    siblings.append(entry)
            info["siblings"] = siblings[:80]
            return info

        from .ssh_hosts import get_ssh_hosts_manager, list_remote_media_dir, parse_ssh_media_uri

        parsed = parse_ssh_media_uri(path)
        remote_target: tuple[str, str] | None = (
            parsed
            if parsed is not None
            else ((ssh_host.strip().lower(), path.strip()) if ssh_host and ssh_host.strip() else None)
        )
        if remote_target is not None:
            hid, rpath = remote_target
            host_cfg = get_ssh_hosts_manager().get_host(hid)
            if host_cfg is None:
                raise FileNotFoundError(f"未找到远程 SSH 主机：{hid}")
            try:
                local_path, remote_uri = await asyncio.to_thread(_resolve_media_path_maybe_remote, path, ssh_host)
            except FileNotFoundError:
                # Remote path may be a directory -> fall back to remote directory gallery listing
                listing = await asyncio.to_thread(list_remote_media_dir, host_cfg, rpath)
                import posixpath as _pp

                clean_dir = str(listing.get("dir") or f"ssh://{hid}{rpath}")
                name = _pp.basename(rpath.rstrip("/")) or hid
                return {
                    "path": clean_dir,
                    "name": name,
                    "parent": str(listing.get("parent") or ""),
                    "kind": "dir",
                    "size": 0,
                    "mtime": 0,
                    "remote_host": hid,
                    "listing": listing,
                }
            info = await asyncio.to_thread(inspect_media, local_path)
            if remote_uri and isinstance(info, dict):
                import posixpath as _pp

                info = dict(info)
                info["path"] = remote_uri
                rparent = _pp.dirname(rpath)
                info["parent"] = f"ssh://{hid}{rparent}" if rparent and rparent != rpath else ""
                info["remote_host"] = hid
                try:
                    sib_listing = await asyncio.to_thread(list_remote_media_dir, host_cfg, rparent, limit=60)
                    info["siblings"] = sib_listing.get("items") or []
                except Exception:
                    info["siblings"] = []
            return info

        return await asyncio.to_thread(inspect_media, path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取结果信息失败：{exc}") from exc


@app.get("/api/media/list")
async def api_media_list(path: str, ssh_host: str = ""):
    try:
        from .ssh_hosts import get_ssh_hosts_manager, list_remote_media_dir, parse_ssh_media_uri

        parsed = parse_ssh_media_uri(path)
        if parsed is not None or (ssh_host and ssh_host.strip()):
            hid = parsed[0] if parsed is not None else ssh_host.strip().lower()
            rdir = parsed[1] if parsed is not None else path.strip()
            host_cfg = get_ssh_hosts_manager().get_host(hid)
            if host_cfg is None:
                raise FileNotFoundError(f"未找到远程 SSH 主机：{hid}")
            return await asyncio.to_thread(list_remote_media_dir, host_cfg, rdir)
        return await asyncio.to_thread(list_directory_media, path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取目录画廊失败：{exc}") from exc


@app.get("/api/media/render")
async def api_media_render(
    request: Request,
    path: str,
    ev: float = 0.0,
    tm: str = "aces",
    max_dim: int = 1440,
    fmt: str = "webp",
    quality: int = 82,
    ssh_host: str = "",
    v: str = "",
):
    t0 = time.perf_counter()
    try:
        local_path, _ = await asyncio.to_thread(_resolve_media_path_maybe_remote, path, ssh_host)
        data, mime, etag, cache_hit = await asyncio.to_thread(
            render_media_image_cached, local_path, ev, tm, max_dim, fmt, quality
        )
        dur_ms = (time.perf_counter() - t0) * 1000.0
        inm = (request.headers.get("if-none-match") or "").strip()
        cc = "private, max-age=300" if v.strip() else "private, no-cache"
        base_hdrs = {
            "Cache-Control": cc,
            "ETag": etag,
            "X-Swarmunity-Media-Cache": "hit" if cache_hit else "miss",
            "Server-Timing": f'render;dur={dur_ms:.1f};desc="{"hit" if cache_hit else "encode"}"',
        }
        if inm and inm == etag:
            return Response(status_code=304, headers=base_hdrs)
        return Response(content=data, media_type=mime, headers=base_hdrs)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"图像渲染失败：{exc}") from exc


@app.get("/api/media/diff")
async def api_media_diff(
    path_a: str,
    path_b: str,
    ev: float = 0.0,
    gain: float = 4.0,
    mode: str = "abs",
    max_dim: int = 1600,
    fmt: str = "webp",
    ssh_host_a: str = "",
    ssh_host_b: str = "",
    v: str = "",
):
    try:
        local_a, _ = await asyncio.to_thread(_resolve_media_path_maybe_remote, path_a, ssh_host_a)
        local_b, _ = await asyncio.to_thread(_resolve_media_path_maybe_remote, path_b, ssh_host_b)
        data, mime = await asyncio.to_thread(render_diff_image, local_a, local_b, ev, gain, mode, max_dim, fmt)
        cc = "private, max-age=60" if v.strip() else "private, no-cache"
        return Response(content=data, media_type=mime, headers={"Cache-Control": cc})
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"对比图生成失败：{exc}") from exc


@app.get("/api/media/diff-stats")
async def api_media_diff_stats(
    path_a: str,
    path_b: str,
    ev: float = 0.0,
    ssh_host_a: str = "",
    ssh_host_b: str = "",
):
    try:
        local_a, _ = await asyncio.to_thread(_resolve_media_path_maybe_remote, path_a, ssh_host_a)
        local_b, _ = await asyncio.to_thread(_resolve_media_path_maybe_remote, path_b, ssh_host_b)
        return await asyncio.to_thread(compute_diff_stats, local_a, local_b, ev)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"误差统计失败：{exc}") from exc


def _attachment_disposition(filename: str) -> str:
    from urllib.parse import quote as _url_quote

    raw = (filename or "download").replace("\r", "").replace("\n", "").replace("/", "_").replace("\\", "_")
    ascii_name = "".join(ch if 32 <= ord(ch) < 127 and ch not in ('"', "\\", ";") else "_" for ch in raw).strip() or "download"
    return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{_url_quote(raw, safe="")}'


@app.api_route("/api/media/raw", methods=["GET", "HEAD"])
async def api_media_raw(
    request: Request,
    path: str,
    download: bool = False,
    preview: bool = False,
    max_height: int = 720,
    ssh_host: str = "",
    v: str = "",
):
    t0 = time.perf_counter()
    try:
        range_hdr = request.headers.get("range")
        head_only = request.method == "HEAD"
        a2a_target = _parse_a2a_media_uri(path)
        a2a_display_name = ""
        if a2a_target is not None:
            fpath, att, _ = await asyncio.to_thread(_resolve_a2a_media, *a2a_target)
            local_path = str(fpath)
            a2a_display_name = str(att.get("name") or fpath.name)
        else:
            local_path, _ = await asyncio.to_thread(_resolve_media_path_maybe_remote, path, ssh_host)
        orig_p = await asyncio.to_thread(parse_media_path, local_path)
        display_name = a2a_display_name or orig_p.name
        is_a2a = a2a_target is not None
        # Untrusted A2A HTML attachments MUST be previewed via sandboxed /api/media/site/{token}/...
        # Never serve them inline on 3721 same-origin through /api/media/raw.
        download_eff = bool(download) or (is_a2a and orig_p.suffix.lower() in HTML_SUFFIXES)
        cc = "private, max-age=300" if (v.strip() and not download_eff) else "private, no-cache"
        serve_path = str(orig_p)
        preview_tag = ""
        if preview and not download_eff and orig_p.is_file() and classify_path(orig_p) == "video":
            pv_path, preview_tag = await asyncio.to_thread(get_or_build_video_preview, str(orig_p), max_height)
            serve_path = str(pv_path)

        if not range_hdr and not head_only:
            sp = Path(serve_path)
            if sp.is_file() and sp.stat().st_size > 16 * 1024 * 1024:
                resp_headers = {"Accept-Ranges": "bytes", "Cache-Control": cc}
                if is_a2a:
                    resp_headers["X-Content-Type-Options"] = "nosniff"
                    if not download_eff and orig_p.suffix.lower() in SVG_SUFFIXES:
                        resp_headers["Content-Security-Policy"] = "sandbox"
                if download_eff:
                    resp_headers["Content-Disposition"] = _attachment_disposition(display_name)
                if preview_tag:
                    resp_headers["X-Swarmunity-Preview"] = preview_tag
                    resp_headers["Server-Timing"] = f'video_preview;dur={(time.perf_counter() - t0) * 1000.0:.1f};desc="{preview_tag}"'
                return FileResponse(str(sp), headers=resp_headers)

        status_code, data, mime, headers = await asyncio.to_thread(
            read_raw_media_range, serve_path, range_hdr, head_only
        )
        headers = dict(headers)
        headers["Cache-Control"] = cc
        if is_a2a:
            headers["X-Content-Type-Options"] = "nosniff"
            if not download_eff and orig_p.suffix.lower() in SVG_SUFFIXES:
                headers["Content-Security-Policy"] = "sandbox"
        if preview_tag:
            headers["X-Swarmunity-Preview"] = preview_tag
            headers["Server-Timing"] = f'video_preview;dur={(time.perf_counter() - t0) * 1000.0:.1f};desc="{preview_tag}"'
        if download_eff:
            headers["Content-Disposition"] = _attachment_disposition(display_name)
        inm = (request.headers.get("if-none-match") or "").strip()
        etag = headers.get("ETag") or ""
        if not range_hdr and not download_eff and inm and etag and inm == etag:
            return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cc})
        return Response(content=data, status_code=status_code, media_type=mime, headers=headers)
    except RangeNotSatisfiableError as exc:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{exc.total_size}", "Accept-Ranges": "bytes"},
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取文件失败：{exc}") from exc


@app.api_route("/api/media/site/{token}/{rel_path:path}", methods=["GET", "HEAD"])
async def api_media_site(request: Request, token: str, rel_path: str):
    preview_headers = {
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store",
        "Content-Security-Policy": (
            "sandbox allow-scripts; default-src 'self'; script-src 'self' 'unsafe-inline'; "
            "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
            "font-src 'self' data:; connect-src 'none'; object-src 'none'; "
            "form-action 'none'; base-uri 'none'; frame-ancestors 'self'"
        ),
        "X-Content-Type-Options": "nosniff",
    }
    try:
        target = await asyncio.to_thread(resolve_site_asset, token, rel_path)
        range_hdr = request.headers.get("range")
        head_only = request.method == "HEAD"
        if not range_hdr and not head_only and target.is_file() and target.stat().st_size > 16 * 1024 * 1024:
            return FileResponse(str(target), headers=preview_headers)
        status_code, data, mime, headers = await asyncio.to_thread(
            read_raw_media_range, str(target), range_hdr, head_only
        )
        headers.update(preview_headers)
        return Response(content=data, status_code=status_code, media_type=mime, headers=headers)
    except RangeNotSatisfiableError as exc:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{exc.total_size}", "Accept-Ranges": "bytes"},
        )
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取报告资源失败：{exc}") from exc


# --- Zhongling Speaking-Style Persona ---


@app.get("/api/persona")
async def api_get_persona():
    assert persona_mgr is not None
    return persona_mgr.get_snapshot()


@app.put("/api/persona")
async def api_put_persona(body: PersonaUpdateReq):
    assert persona_mgr is not None
    patch = body.model_dump(exclude_none=True)
    return persona_mgr.update_persona(patch, source_label="手动定义")


@app.post("/api/persona/reset")
async def api_reset_persona():
    assert persona_mgr is not None
    return persona_mgr.reset_persona()


# --- Cached Usage & Quota Monitor (agy + Codex) ---


@app.get("/api/usage")
async def api_get_usage():
    assert usage_mgr is not None
    return await asyncio.to_thread(usage_mgr.get_usage, False)


@app.post("/api/usage/refresh")
async def api_refresh_usage():
    assert usage_mgr is not None
    return await asyncio.to_thread(usage_mgr.get_usage, True)


# --- Graceful Idle Auto-Restart (Drain 3722 Daemon when all tasks finish) ---


class DrainArmReq(BaseModel):
    quiet_window_sec: float | None = None


@app.get("/api/daemon/drain")
async def api_get_daemon_drain():
    assert drain_mgr is not None
    return drain_mgr.get_status()


@app.post("/api/daemon/drain/arm")
async def api_arm_daemon_drain(body: DrainArmReq | None = None):
    assert drain_mgr is not None
    quiet = body.quiet_window_sec if body is not None else None
    return await asyncio.to_thread(drain_mgr.arm, quiet)


@app.post("/api/daemon/drain/cancel")
async def api_cancel_daemon_drain():
    assert drain_mgr is not None
    return await asyncio.to_thread(drain_mgr.cancel)


# --- SSE Proxy: Slimmed + Incremental Diff (`snapshot_delta`) Daemon State Events ---

_SSE_WATCH_TTL_SEC = 300.0
_SSE_THROTTLE_SEC = 0.45
_sse_watch_lock = threading.Lock()
_sse_watch_registry: dict[str, tuple[str, float]] = {}  # client_key -> (work_id, expires_mono)
_sse_watch_wakers: set[asyncio.Event] = set()
_sse_clients_lock = threading.Lock()
_sse_clients: set[tuple[asyncio.AbstractEventLoop, asyncio.Queue[str], asyncio.Event]] = set()


def _broadcast_sse_event(event_name: str, payload: dict[str, Any]) -> None:
    """Thread-safe broadcast of a custom SSE event to all connected `/api/events` streams."""
    chunk = f"event: {event_name}\ndata: {json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}\n\n"
    with _sse_clients_lock:
        clients = list(_sse_clients)
    for loop, q, wake in clients:
        def _enqueue(q_ref=q, w_ref=wake, data_chunk=chunk) -> None:
            if q_ref.full():
                try:
                    q_ref.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            try:
                q_ref.put_nowait(data_chunk)
            except asyncio.QueueFull:
                pass
            w_ref.set()

        try:
            if not loop.is_closed():
                loop.call_soon_threadsafe(_enqueue)
        except Exception:
            pass

_STEP_TEXT_BURST_DEBOUNCE_SEC = 15.0
_step_text_lock = threading.Lock()
_step_text_tracker: dict[str, dict[str, Any]] = {}


def _utc_now_iso_ui() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _extract_step_text_sig(sm: dict[str, Any]) -> tuple[str, int, int, str, bool]:
    """Canonical signature of visible step/progress text inside streaming_message.

    Combines progress_logs + current text so moving narration from text -> progress_logs
    when a tool starts does NOT falsely look like new text output.
    """
    sm_id = str(sm.get("id") or "")
    progs = sm.get("progress_logs") or []
    parts: list[str] = []
    if isinstance(progs, list):
        for p in progs:
            s = str(p or "").strip()
            if s:
                parts.append(s)
    text_str = str(sm.get("text") or "").strip()
    if text_str:
        parts.append(text_str)
    has_text = bool(parts)
    total_len = sum(len(p) for p in parts)
    tail = parts[-1][-160:] if parts else ""
    return (sm_id, len(parts), total_len, tail, has_text)


def _enrich_step_text_timestamps(
    data: dict[str, Any],
    *,
    now_mono: float | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Attach `step_text_updated_at` to each snapshot item.

    For running sessions, this timestamp ONLY advances when visible step/progress
    text (`streaming_message.text` / `progress_logs`) is actually emitted (or a new
    turn begins), ignoring pure thinking / tool-call ticks so running cards stay calm.
    """
    items = data.get("items")
    if not isinstance(items, list):
        return data

    nm = time.monotonic() if now_mono is None else float(now_mono)
    ni = _utc_now_iso_ui() if now_iso is None else str(now_iso)
    out_items: list[Any] = []
    seen_running_ids: set[str] = set()

    with _step_text_lock:
        for item in items:
            if not isinstance(item, dict):
                out_items.append(item)
                continue
            wid = str(item.get("work_id") or "")
            state = str(item.get("state") or "")
            worker = item.get("worker") if isinstance(item.get("worker"), dict) else None
            mem = item.get("memory") if isinstance(item.get("memory"), dict) else None

            if not wid or state != "running":
                if wid:
                    _step_text_tracker.pop(wid, None)
                ts = str(
                    (worker.get("last_active_at") if worker else "")
                    or item.get("updated_at")
                    or item.get("created_at")
                    or (mem.get("created_at") if mem else "")
                    or ""
                )
                new_item = dict(item)
                new_item["step_text_updated_at"] = ts
                out_items.append(new_item)
                continue

            seen_running_ids.add(wid)
            sm = (
                worker.get("streaming_message")
                if worker and isinstance(worker.get("streaming_message"), dict)
                else None
            )
            prev = _step_text_tracker.get(wid)

            if sm is None:
                if prev is not None:
                    ts = prev["ts"]
                else:
                    ts = str(
                        (mem.get("updated_at") if mem else "")
                        or item.get("updated_at")
                        or item.get("created_at")
                        or ni
                    )
                    _step_text_tracker[wid] = {
                        "sm_id": "",
                        "parts": 0,
                        "total_len": 0,
                        "tail": "",
                        "has_text": False,
                        "ts": ts,
                        "last_bump_mono": 0.0,
                    }
            else:
                sm_id, parts_cnt, total_len, tail, has_text = _extract_step_text_sig(sm)
                sm_created = str(sm.get("created_at") or "")
                mem_updated = str((mem.get("updated_at") if mem else "") or "")
                if prev is None:
                    if has_text:
                        ts = str(
                            (worker.get("last_active_at") if worker else "")
                            or item.get("updated_at")
                            or sm_created
                            or mem_updated
                            or ni
                        )
                    else:
                        ts = str(sm_created or mem_updated or item.get("created_at") or ni)
                    _step_text_tracker[wid] = {
                        "sm_id": sm_id,
                        "parts": parts_cnt,
                        "total_len": total_len,
                        "tail": tail,
                        "has_text": has_text,
                        "ts": ts,
                        "last_bump_mono": nm if has_text else 0.0,
                    }
                elif sm_id and sm_id != prev["sm_id"]:
                    ts = str(ni if has_text else (sm_created or ni))
                    _step_text_tracker[wid] = {
                        "sm_id": sm_id,
                        "parts": parts_cnt,
                        "total_len": total_len,
                        "tail": tail,
                        "has_text": has_text,
                        "ts": ts,
                        "last_bump_mono": nm if has_text else 0.0,
                    }
                else:
                    text_changed = (
                        parts_cnt != prev["parts"]
                        or total_len != prev["total_len"]
                        or tail != prev["tail"]
                    )
                    if text_changed and has_text:
                        new_step_paragraph = parts_cnt > prev["parts"] or not prev["has_text"]
                        quiet_elapsed = (
                            nm - float(prev.get("last_bump_mono") or 0.0)
                        ) >= _STEP_TEXT_BURST_DEBOUNCE_SEC
                        if new_step_paragraph or quiet_elapsed:
                            prev["ts"] = ni
                            prev["last_bump_mono"] = nm
                        prev["parts"] = parts_cnt
                        prev["total_len"] = total_len
                        prev["tail"] = tail
                        prev["has_text"] = True
                    ts = prev["ts"]

            new_item = dict(item)
            new_item["step_text_updated_at"] = ts
            out_items.append(new_item)

        stale_ids = [wid for wid in _step_text_tracker if wid not in seen_running_ids]
        for wid in stale_ids:
            _step_text_tracker.pop(wid, None)

    attach_session_sizes(out_items)

    out = dict(data)
    out["items"] = out_items
    return out


class SSEWatchReq(BaseModel):
    work_id: str = ""
    client_id: str = ""


def _active_watched_work_ids(client_id: str = "") -> set[str]:
    now = time.monotonic()
    with _sse_watch_lock:
        expired = [k for k, (_, exp) in _sse_watch_registry.items() if exp <= now]
        for k in expired:
            _sse_watch_registry.pop(k, None)
        cid = str(client_id or "").strip()
        if cid and cid in _sse_watch_registry:
            wid = _sse_watch_registry[cid][0]
            return {wid} if wid else set()
        return {wid for wid, _ in _sse_watch_registry.values() if wid}


def _cap_streaming_message_for_sse(sm: dict[str, Any]) -> dict[str, Any]:
    out = dict(sm)
    thinking = str(out.get("thinking") or "")
    if len(thinking) > 6000:
        out["thinking"] = "…(前文思考已省略)\n" + thinking[-6000:]
    text = str(out.get("text") or "")
    if len(text) > 65536:
        out["text"] = text[-65536:]
    progs = out.get("progress_logs")
    if isinstance(progs, list) and progs:
        out["progress_logs"] = [str(p or "")[:800] for p in progs[-12:]]
    tools = out.get("tools")
    if isinstance(tools, list) and tools:
        capped_tools = []
        for t in tools[-28:]:
            if isinstance(t, dict):
                t2 = dict(t)
                title = str(t2.get("title") or "")
                if len(title) > 160:
                    t2["title"] = title[:159] + "…"
                capped_tools.append(t2)
        out["tools"] = capped_tools
    return out


def _slim_snapshot_for_sse(data: dict[str, Any], watched_ids: set[str]) -> dict[str, Any]:
    """Strip heavy streaming_message from non-watched cards and cap watched card streaming payload."""
    data = _enrich_step_text_timestamps(data)
    items = data.get("items")
    if not isinstance(items, list):
        return data
    slim_items = []
    for item in items:
        if not isinstance(item, dict):
            slim_items.append(item)
            continue
        wid = str(item.get("work_id") or "")
        worker = item.get("worker")
        if isinstance(worker, dict) and worker.get("streaming_message") is not None:
            new_worker = dict(worker)
            sm = worker.get("streaming_message")
            if wid and wid in watched_ids and isinstance(sm, dict):
                new_worker["streaming_message"] = _cap_streaming_message_for_sse(sm)
            else:
                new_worker["streaming_message"] = None
            new_item = dict(item)
            new_item["worker"] = new_worker
            slim_items.append(new_item)
        else:
            slim_items.append(item)
    out = dict(data)
    out["items"] = slim_items
    return out


def _item_canonical_for_diff(item: dict[str, Any], is_watched: bool) -> dict[str, Any]:
    """Normalize volatile timestamp/timer jitter so unchanged cards are never resent in deltas."""
    c = dict(item)
    if "waiting_seconds" in c:
        try:
            c["waiting_seconds"] = int(c.get("waiting_seconds") or 0) // 60
        except (TypeError, ValueError):
            c["waiting_seconds"] = 0
    if not is_watched:
        ua = str(c.get("updated_at") or "")
        if len(ua) >= 18:
            c["updated_at"] = ua[:18]
        w = c.get("worker")
        if isinstance(w, dict):
            w2 = dict(w)
            la = str(w2.get("last_active_at") or "")
            if len(la) >= 18:
                w2["last_active_at"] = la[:18]
            c["worker"] = w2
    return c


def _compute_snapshot_delta(
    prev: dict[str, Any],
    curr: dict[str, Any],
    watched_ids: set[str],
) -> tuple[dict[str, Any] | None, bool]:
    """Compute minimal incremental diff between two slimmed snapshots. Returns (delta_or_None, urgent)."""
    patch: dict[str, Any] = {}
    urgent = False
    for k, v in curr.items():
        if k in ("items", "generated_at"):
            continue
        if prev.get(k) != v:
            patch[k] = v
            if k in ("recent_alerts", "counts"):
                urgent = True

    prev_items = [it for it in (prev.get("items") or []) if isinstance(it, dict) and it.get("work_id")]
    curr_items = [it for it in (curr.get("items") or []) if isinstance(it, dict) and it.get("work_id")]
    prev_by_id = {str(it["work_id"]): it for it in prev_items}
    prev_order = [str(it["work_id"]) for it in prev_items]
    curr_order = [str(it["work_id"]) for it in curr_items]
    curr_ids = set(curr_order)

    removed = [wid for wid in prev_by_id if wid not in curr_ids]
    upsert: list[dict[str, Any]] = []
    for it in curr_items:
        wid = str(it["work_id"])
        pit = prev_by_id.get(wid)
        if pit is None:
            upsert.append(it)
            urgent = True
            continue
        is_w = wid in watched_ids
        if _item_canonical_for_diff(pit, is_w) != _item_canonical_for_diff(it, is_w):
            upsert.append(it)
            if (
                pit.get("state") != it.get("state")
                or (pit.get("worker") or {}).get("pending_permission") != (it.get("worker") or {}).get("pending_permission")
            ):
                urgent = True

    order_changed = curr_order != prev_order
    if not patch and not upsert and not removed and not order_changed:
        return None, False

    delta: dict[str, Any] = {"generated_at": curr.get("generated_at")}
    if patch:
        delta["patch"] = patch
    if order_changed:
        delta["order"] = curr_order
    if removed:
        delta["removed"] = removed
    if upsert:
        delta["upsert"] = upsert
    return delta, urgent


@app.post("/api/events/watch")
async def sse_set_watch(body: SSEWatchReq):
    """Register which running session drawer is open so SSE streams live updates ONLY for that session."""
    key = str(body.client_id or "").strip() or "default"
    wid = str(body.work_id or "").strip()
    now = time.monotonic()
    with _sse_watch_lock:
        if wid:
            _sse_watch_registry[key] = (wid, now + _SSE_WATCH_TTL_SEC)
        else:
            _sse_watch_registry.pop(key, None)
        # Keep registry bounded
        if len(_sse_watch_registry) > 64:
            oldest = min(_sse_watch_registry, key=lambda k: _sse_watch_registry[k][1])
            _sse_watch_registry.pop(oldest, None)
    for evt in list(_sse_watch_wakers):
        try:
            evt.set()
        except Exception:
            pass
    return {"ok": True, "watched": sorted(_active_watched_work_ids(key))}


@app.get("/api/events")
async def sse_multiplex(request: Request, delta: bool = True, client_id: str = ""):
    stop_evt = asyncio.Event()
    wake_evt = asyncio.Event()
    passthrough_q: asyncio.Queue[str] = asyncio.Queue(maxsize=16)
    latest_raw_holder: dict[str, Any] = {"snap": None, "seq": 0}
    is_dashboard = bool(str(client_id or "").strip())

    async def pump_daemon_sse() -> None:
        base = _get_daemon_url()
        while not stop_evt.is_set():
            try:
                async with httpx.AsyncClient(timeout=None, trust_env=False) as stream_client:
                    async with stream_client.stream("GET", f"{base}/api/events") as resp:
                        buf: list[str] = []
                        async for line in resp.aiter_lines():
                            if stop_evt.is_set():
                                break
                            if line == "":
                                if buf:
                                    ev_name = ""
                                    data_lines: list[str] = []
                                    for bl in buf:
                                        if bl.startswith("event:"):
                                            ev_name = bl[6:].strip()
                                        elif bl.startswith("data:"):
                                            data_lines.append(bl[5:].lstrip())
                                    chunk = "\n".join(buf) + "\n\n"
                                    buf.clear()
                                    if ev_name == "snapshot" and data_lines:
                                        try:
                                            parsed = json.loads("\n".join(data_lines))
                                            if isinstance(parsed, dict):
                                                latest_raw_holder["snap"] = parsed
                                                latest_raw_holder["seq"] += 1
                                                wake_evt.set()
                                                continue
                                        except Exception:
                                            pass
                                    if passthrough_q.full():
                                        try:
                                            passthrough_q.get_nowait()
                                        except asyncio.QueueEmpty:
                                            pass
                                    await passthrough_q.put(chunk)
                                    wake_evt.set()
                            else:
                                buf.append(line)
            except Exception:
                if stop_evt.is_set():
                    break
                if passthrough_q.full():
                    try:
                        passthrough_q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                await passthrough_q.put(
                    f"event: daemon_status\ndata: {json.dumps({'alive': False})}\n\n"
                )
                wake_evt.set()
                await asyncio.sleep(2.0)

    async def gen():
        loop = asyncio.get_running_loop()
        sse_client_entry = (loop, passthrough_q, wake_evt)
        _sse_watch_wakers.add(wake_evt)
        with _sse_clients_lock:
            _sse_clients.add(sse_client_entry)
        t_daemon = asyncio.create_task(pump_daemon_sse())
        if is_dashboard:
            _adjust_dashboard_clients(1)
        last_keepalive = time.monotonic()
        last_sent_slim: dict[str, Any] | None = None
        last_push_mono = 0.0
        last_seen_seq = 0
        last_watched_key: tuple[str, ...] = ()
        try:
            while True:
                if await request.is_disconnected():
                    break

                # Drain any non-snapshot passthrough events immediately (e.g. daemon_status)
                while not passthrough_q.empty():
                    try:
                        yield passthrough_q.get_nowait()
                        last_keepalive = time.monotonic()
                    except asyncio.QueueEmpty:
                        break

                raw_snap = latest_raw_holder["snap"]
                cur_seq = int(latest_raw_holder["seq"])
                watched_ids = _active_watched_work_ids(client_id)
                watched_key = tuple(sorted(watched_ids))
                has_new = (raw_snap is not None) and (cur_seq != last_seen_seq or watched_key != last_watched_key)

                if has_new and isinstance(raw_snap, dict):
                    slim = _slim_snapshot_for_sse(raw_snap, watched_ids)
                    now_m = time.monotonic()
                    if last_sent_slim is None or not delta:
                        payload_str = json.dumps(slim, ensure_ascii=False, separators=(",", ":"))
                        yield f"event: snapshot\ndata: {payload_str}\n\n"
                        last_sent_slim = slim
                        last_seen_seq = cur_seq
                        last_watched_key = watched_key
                        last_push_mono = now_m
                        last_keepalive = now_m
                    else:
                        diff, urgent = _compute_snapshot_delta(last_sent_slim, slim, watched_ids)
                        if diff is None:
                            last_seen_seq = cur_seq
                            last_watched_key = watched_key
                        elif urgent or watched_key != last_watched_key or (now_m - last_push_mono) >= _SSE_THROTTLE_SEC:
                            payload_str = json.dumps(diff, ensure_ascii=False, separators=(",", ":"))
                            yield f"event: snapshot_delta\ndata: {payload_str}\n\n"
                            last_sent_slim = slim
                            last_seen_seq = cur_seq
                            last_watched_key = watched_key
                            last_push_mono = now_m
                            last_keepalive = now_m
                        else:
                            # Coalesce rapid updates cleanly until throttle window expires
                            wait_s = max(0.05, _SSE_THROTTLE_SEC - (now_m - last_push_mono))
                            wake_evt.clear()
                            try:
                                await asyncio.wait_for(wake_evt.wait(), timeout=wait_s)
                            except asyncio.TimeoutError:
                                pass
                            continue

                wake_evt.clear()
                try:
                    await asyncio.wait_for(wake_evt.wait(), timeout=1.0)
                except asyncio.TimeoutError:
                    now = time.monotonic()
                    if now - last_keepalive >= 15.0:
                        last_keepalive = now
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            stop_evt.set()
            _sse_watch_wakers.discard(wake_evt)
            with _sse_clients_lock:
                _sse_clients.discard(sse_client_entry)
            if client_id:
                with _sse_watch_lock:
                    _sse_watch_registry.pop(client_id.strip(), None)
            if is_dashboard:
                _adjust_dashboard_clients(-1)
            t_daemon.cancel()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


# --- End-to-End Encryption (E2EE) Envelope & Config Endpoints ---

_E2EE_MAX_RPC_BYTES = 32 * 1024 * 1024


async def _read_bounded_e2ee_rpc_body(request: Request) -> bytes:
    content_length = str(request.headers.get("content-length") or "").strip()
    if content_length:
        try:
            declared = int(content_length)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="无效的 E2EE Content-Length") from exc
        if declared < 0:
            raise HTTPException(status_code=400, detail="无效的 E2EE Content-Length")
        if declared > _E2EE_MAX_RPC_BYTES:
            raise HTTPException(status_code=413, detail="E2EE 请求体超过上限")
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > _E2EE_MAX_RPC_BYTES:
            raise HTTPException(status_code=413, detail="E2EE 请求体超过上限")
        chunks.append(chunk)
    return b"".join(chunks)


_E2EE_ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"})
_E2EE_STRIP_REQ_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "x-swarmunity-via-bridge",
        "x-swarmunity-e2ee-verified",
        "x-swarmunity-bridge-push",
    }
)
_E2EE_FORWARD_RESP_HEADERS = (
    "content-type",
    "content-disposition",
    "accept-ranges",
    "content-range",
    "cache-control",
    "etag",
    "last-modified",
    "x-swarmunity-preview",
    "x-swarmunity-media-cache",
)


def _require_local_or_e2ee_verified(request: Request) -> None:
    via_bridge = request.headers.get("x-swarmunity-via-bridge") == "1"
    e2ee_ok = request.headers.get("x-swarmunity-e2ee-verified") == "1"
    if via_bridge and not e2ee_ok:
        raise HTTPException(
            status_code=403,
            detail="安全策略禁止通过中继明文修改全加密设置，请在本机 127.0.0.1:3721 或已解锁的全加密前端中操作",
        )


def _normalize_e2ee_inner_path(raw_path: str) -> str:
    s = str(raw_path or "").strip()
    if not s.startswith("/"):
        s = "/" + s
    norm = posixpath.normpath(s)
    if s.endswith("/") and norm != "/":
        norm += "/"
    if not (norm.startswith("/api/") or norm.startswith("/static/")):
        raise ValueError("E2EE 仅允许访问 /api/* 与 /static/* 接口")
    if norm in ("/api/e2ee/rpc", "/api/e2ee/events") or norm.startswith("/api/e2ee/rpc/") or norm.startswith("/api/e2ee/events/"):
        raise ValueError("不允许递归调用 E2EE 通道")
    return norm


@app.get("/api/engines/settings")
async def api_get_engine_settings(probe: bool = False):
    mgr = _get_engine_settings_mgr()
    snap: dict[str, Any] = {}
    if http_client is not None:
        try:
            sr = await http_client.get(f"{_get_daemon_url()}/api/snapshot", timeout=5.0)
            if sr.status_code == 200:
                snap = sr.json()
        except Exception:
            snap = {}
    st = mgr.get_settings()
    diag = await asyncio.to_thread(mgr.get_diagnostics, snapshot=snap, force_probe=bool(probe))
    return {"ok": True, **st, "diagnostics": diag}


@app.patch("/api/engines/settings")
async def api_patch_engine_settings(body: dict[str, Any]):
    mgr = _get_engine_settings_mgr()
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="配置格式无效")
    raw_engines = body.get("engines") if isinstance(body.get("engines"), dict) else body
    cur_settings = mgr.get_settings().get("engines") or {}

    # Anti-RCE atomic pre-check: reject forbidden command-override keys BEFORE calling 3722
    # so a malformed PATCH can never side-effect engine lifecycle state before returning 400.
    from .engine_base import FORBIDDEN_COMMAND_OVERRIDE_KEYS

    for eng_key, updates in raw_engines.items():
        if not isinstance(updates, dict):
            continue
        k = str(eng_key or "").strip().lower()
        if k not in cur_settings:
            continue
        bad_keys = [str(uk) for uk in updates.keys() if str(uk or "").strip().lower() in FORBIDDEN_COMMAND_OVERRIDE_KEYS]
        if bad_keys:
            raise HTTPException(
                status_code=400,
                detail=f"安全限制：不允许通过配置覆盖引擎可执行命令字段（{', '.join(bad_keys)}）",
            )

    # Dynamic enable/disable lifecycle: coordinate with 3722 Daemon FIRST so any running-session
    # guard (HTTP 409) refuses cleanly before `data/engine_settings.json` is mutated.
    enabled_changes: list[tuple[str, bool]] = []
    for eng_key, updates in raw_engines.items():
        if not isinstance(updates, dict) or "enabled" not in updates or updates["enabled"] is None:
            continue
        k = str(eng_key or "").strip().lower()
        if k not in cur_settings:
            continue
        target_enabled = bool(updates["enabled"])
        if bool(cur_settings[k].get("enabled", True)) != target_enabled:
            enabled_changes.append((k, target_enabled))

    if enabled_changes and http_client is not None and hasattr(http_client, "post"):
        for eng_id, target_enabled in enabled_changes:
            try:
                dr = await http_client.post(
                    f"{_get_daemon_url()}/api/engines/{eng_id}/enabled",
                    json={"enabled": target_enabled},
                    timeout=10.0,
                )
            except Exception as exc:
                raise HTTPException(status_code=502, detail=f"通知底层服务切换引擎状态失败：{exc}") from exc
            if dr.status_code >= 400:
                detail = f"切换引擎 {eng_id} 状态失败（HTTP {dr.status_code}）"
                try:
                    j = dr.json()
                    if isinstance(j, dict) and j.get("detail"):
                        detail = str(j["detail"])
                except Exception:
                    pass
                raise HTTPException(status_code=dr.status_code, detail=detail)

    try:
        st, changed_modes = await asyncio.to_thread(mgr.update_settings, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if changed_modes and http_client is not None:
        try:
            await http_client.patch(
                f"{_get_daemon_url()}/api/preferences",
                json={"default_modes": changed_modes},
                timeout=5.0,
            )
        except Exception:
            pass
    snap: dict[str, Any] = {}
    if enabled_changes and http_client is not None:
        try:
            sr = await http_client.get(f"{_get_daemon_url()}/api/snapshot", timeout=5.0)
            if sr.status_code == 200:
                snap = sr.json()
        except Exception:
            snap = {}
    out: dict[str, Any] = {"ok": True, **st}
    if enabled_changes:
        out["diagnostics"] = await asyncio.to_thread(mgr.get_diagnostics, snapshot=snap, force_probe=False)
    return out


_INSTALL_ASSIST_ALLOWED_KEYS: frozenset[str] = frozenset({"engine_id", "lang", "confirm"})


@app.get("/api/engines/{engine_id}/install-guide")
async def api_get_engine_install_guide(engine_id: str, lang: str = "zh"):
    """Return the strictly code-whitelisted official install guide for `engine_id`."""
    mgr = _get_engine_settings_mgr()
    clean_lang = "en" if str(lang or "zh").strip().lower().startswith("en") else "zh"
    try:
        guide = mgr.get_install_guide(engine_id, lang=clean_lang)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, **guide}


@app.post("/api/engines/install-assist")
async def api_dispatch_engine_install_assist(body: dict[str, Any]):
    """Send a strictly code-whitelisted installation prompt to the persistent assistant.

    Security boundaries (anti-RCE):
    - Rejects any field outside `{"engine_id", "lang", "confirm"}` with HTTP 400.
    - Never accepts custom commands, URLs, prompts, or shell arguments from clients.
    - Requires explicit `confirm: true` from the user preview dialog.
    - Never executes shell/install scripts silently in the background; delegates purely
      through the visible persistent assistant conversation.
    """
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求格式无效")

    extra_keys = sorted(str(k) for k in body.keys() if str(k) not in _INSTALL_ASSIST_ALLOWED_KEYS)
    if extra_keys:
        raise HTTPException(
            status_code=400,
            detail=f"安全拦截：安装指引接口仅接受白名单 engine_id，拒绝未授权参数（{', '.join(extra_keys)}）",
        )

    raw_engine = body.get("engine_id")
    if not isinstance(raw_engine, str) or not raw_engine.strip():
        raise HTTPException(status_code=400, detail="缺少有效的 engine_id")

    if body.get("confirm") is not True:
        raise HTTPException(status_code=400, detail="请先在预览框中确认安装指令后再发送给助理")

    raw_lang = body.get("lang", "zh")
    if not isinstance(raw_lang, str):
        raise HTTPException(status_code=400, detail="lang 参数格式无效")
    clean_lang = "en" if raw_lang.strip().lower().startswith("en") else "zh"

    mgr = _get_engine_settings_mgr()
    try:
        guide = mgr.get_install_guide(raw_engine, lang=clean_lang)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    prompt_text = str(guide.get("assistant_prompt") or "").strip()
    if assistant_mgr is None:
        raise HTTPException(status_code=503, detail="常驻助理当前未就绪，请复制提示词后手动发送")

    model = await _resolve_agentic_model(None)
    try:
        st = await asyncio.to_thread(
            assistant_mgr.send_message,
            prompt_text,
            attachments=[],
            model=model,
            voice_mode=False,
            interrupt_if_running=False,
            display_content="",
            handoff_meta=None,
            quiet_trigger=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"派发给常驻助理失败：{exc}") from exc

    return {
        "ok": True,
        "engine_id": guide["engine_id"],
        "dispatched": True,
        "prompt": prompt_text,
        "guide": guide,
        "chat": st,
    }


async def _notify_daemon_opencode_providers_reload() -> dict[str, Any]:
    """Coordinate safe OpenCode provider reload & model refresh with 3722 daemon."""
    if http_client is not None and hasattr(http_client, "post"):
        try:
            dr = await http_client.post(
                f"{_get_daemon_url()}/api/engines/opencode/providers/reload",
                timeout=12.0,
            )
            if dr.status_code == 200:
                data = dr.json()
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    # Fallback when 3722 daemon is offline or pre-restart: refresh local cache silently
    models = await asyncio.to_thread(_ui_fallback_opencode_models, True)
    return {
        "ok": True,
        "reloaded": False,
        "deferred": False,
        "running_sessions": 0,
        "models": models,
        "message": "已保存厂商配置（底层引擎服务将在下次连接时自动加载最新配置）。",
    }


@app.get("/api/engines/opencode/providers")
async def api_list_opencode_providers():
    """Return official presets + configured OpenCode providers (strictly masked keys only)."""
    pmgr = _get_opencode_provider_mgr()
    smgr = _get_engine_settings_mgr()
    diag = await asyncio.to_thread(smgr.get_diagnostics, snapshot=None, force_probe=False)
    oc_diag = diag.get("opencode") if isinstance(diag, dict) else {}
    providers = await asyncio.to_thread(pmgr.list_providers)
    _, updated_at = smgr.get_opencode_providers_raw()
    return {
        "ok": True,
        "presets": pmgr.list_presets(),
        "providers": providers,
        "opencode_installed": bool((oc_diag or {}).get("installed")),
        "opencode_enabled": smgr.is_enabled("opencode"),
        "updated_at": updated_at,
    }


@app.post("/api/engines/opencode/providers")
async def api_upsert_opencode_provider(body: dict[str, Any]):
    """Create or update an OpenCode custom API provider with isolated secret storage."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求格式无效")
    pmgr = _get_opencode_provider_mgr()
    try:
        saved = await asyncio.to_thread(pmgr.upsert_provider, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    reload_info = await _notify_daemon_opencode_providers_reload()
    providers = await asyncio.to_thread(pmgr.list_providers)
    return {
        "ok": True,
        "provider": saved,
        "providers": providers,
        "reload": reload_info,
        "models": list(reload_info.get("models") or []),
    }


@app.patch("/api/engines/opencode/providers/{provider_id}")
async def api_patch_opencode_provider(provider_id: str, body: dict[str, Any]):
    """Partially update or enable/disable an existing OpenCode custom API provider."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求格式无效")
    pmgr = _get_opencode_provider_mgr()
    try:
        saved = await asyncio.to_thread(pmgr.patch_provider, provider_id, body)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    reload_info = await _notify_daemon_opencode_providers_reload()
    providers = await asyncio.to_thread(pmgr.list_providers)
    return {
        "ok": True,
        "provider": saved,
        "providers": providers,
        "reload": reload_info,
        "models": list(reload_info.get("models") or []),
    }


@app.delete("/api/engines/opencode/providers/{provider_id}")
async def api_delete_opencode_provider(provider_id: str):
    """Delete an OpenCode custom API provider and scrub its isolated API key."""
    pmgr = _get_opencode_provider_mgr()
    try:
        deleted = await asyncio.to_thread(pmgr.delete_provider, provider_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"未找到 OpenCode 自定义厂商：{provider_id}")
    reload_info = await _notify_daemon_opencode_providers_reload()
    providers = await asyncio.to_thread(pmgr.list_providers)
    return {
        "ok": True,
        "deleted": True,
        "provider_id": provider_id.strip().lower(),
        "providers": providers,
        "reload": reload_info,
        "models": list(reload_info.get("models") or []),
    }


@app.post("/api/engines/opencode/providers/test")
async def api_test_opencode_provider(body: dict[str, Any]):
    """Safely test OpenAI-compatible `{base_url}/models` connectivity without leaking API keys."""
    if not isinstance(body, dict):
        raise HTTPException(status_code=400, detail="请求格式无效")
    pmgr = _get_opencode_provider_mgr()
    try:
        result = await asyncio.to_thread(pmgr.test_connection, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return result


@app.get("/api/ssh/hosts")
async def api_list_ssh_hosts():
    from .ssh_hosts import get_ssh_hosts_manager

    return {"ok": True, "hosts": get_ssh_hosts_manager().list_hosts()}


@app.post("/api/ssh/hosts")
async def api_upsert_ssh_host(body: dict[str, Any]):
    from .ssh_hosts import get_ssh_hosts_manager

    try:
        host = await asyncio.to_thread(get_ssh_hosts_manager().upsert_host, body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "host": host, "hosts": get_ssh_hosts_manager().list_hosts()}


@app.delete("/api/ssh/hosts/{host_id}")
async def api_delete_ssh_host(host_id: str):
    from .ssh_hosts import get_ssh_hosts_manager

    removed = await asyncio.to_thread(get_ssh_hosts_manager().delete_host, host_id)
    if not removed:
        raise HTTPException(status_code=404, detail="未找到该远程主机")
    return {"ok": True, "hosts": get_ssh_hosts_manager().list_hosts()}


@app.post("/api/ssh/hosts/{host_id}/test")
async def api_test_ssh_host(host_id: str):
    from .ssh_hosts import get_ssh_hosts_manager, probe_ssh_host

    host_cfg = get_ssh_hosts_manager().get_host(host_id)
    if not host_cfg:
        raise HTTPException(status_code=404, detail="未找到该远程主机")
    res = await asyncio.to_thread(probe_ssh_host, host_cfg)
    return {"host_id": host_cfg["id"], **res}


@app.get("/api/ssh/config-aliases")
async def api_ssh_config_aliases():
    from .ssh_hosts import parse_ssh_config_aliases

    aliases = await asyncio.to_thread(parse_ssh_config_aliases)
    return {"ok": True, "aliases": aliases}


@app.get("/api/e2ee/status")
async def api_e2ee_status():
    """Return non-secret KDF params + key_id so trusted E2EE frontend can derive & verify passphrase locally."""
    return JSONResponse(_get_e2ee_mgr().get_public_status(), headers={"Cache-Control": "no-store"})


@app.get("/api/e2ee/config")
async def api_e2ee_get_config(request: Request):
    _require_local_or_e2ee_verified(request)
    st = _get_e2ee_mgr().get_public_status()
    st["can_manage"] = True
    return JSONResponse(st, headers={"Cache-Control": "no-store"})


@app.post("/api/e2ee/config")
async def api_e2ee_set_config(body: E2EEConfigReq, request: Request):
    _require_local_or_e2ee_verified(request)
    mgr = _get_e2ee_mgr()
    try:
        if body.disable:
            st = await asyncio.to_thread(mgr.disable)
        else:
            st = await asyncio.to_thread(
                mgr.configure,
                passphrase=body.passphrase,
                enabled=body.enabled,
                strict=body.strict,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    st["can_manage"] = True
    return JSONResponse(st, headers={"Cache-Control": "no-store"})


@app.post("/api/e2ee/totp/setup")
async def api_e2ee_totp_setup(request: Request):
    _require_local_or_e2ee_verified(request)
    rc = load_bridge_config()
    account = str(rc.get("node_id") or "Swarmunity").strip() or "Swarmunity"
    try:
        res = await asyncio.to_thread(_get_e2ee_mgr().begin_totp_setup, account)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return JSONResponse(res, headers={"Cache-Control": "no-store"})


@app.post("/api/e2ee/totp/confirm")
async def api_e2ee_totp_confirm(body: E2EETotpCodeReq, request: Request):
    _require_local_or_e2ee_verified(request)
    try:
        st = await asyncio.to_thread(_get_e2ee_mgr().confirm_totp_setup, body.code)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    st["can_manage"] = True
    return JSONResponse(st, headers={"Cache-Control": "no-store"})


@app.post("/api/e2ee/totp/disable")
async def api_e2ee_totp_disable(request: Request):
    _require_local_or_e2ee_verified(request)
    st = await asyncio.to_thread(_get_e2ee_mgr().disable_totp)
    st["can_manage"] = True
    return JSONResponse(st, headers={"Cache-Control": "no-store"})


@app.post("/api/e2ee/verify-totp")
async def api_e2ee_verify_totp(body: E2EETotpCodeReq, request: Request):
    _require_local_or_e2ee_verified(request)
    try:
        tok = await asyncio.to_thread(_get_e2ee_mgr().verify_totp_and_issue_unlock_token, body.code)
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    return JSONResponse({"ok": True, "unlock_token": tok}, headers={"Cache-Control": "no-store"})


E2EE_TRUSTED_FRONTEND_URL = "https://swfly.github.io/Swarmunity/"


@app.post("/api/e2ee/handoff-link")
async def api_e2ee_handoff_link(request: Request):
    """Mint a passwordless Relay session token via local tunnel credentials and build a GitHub Pages #hash handoff URL.

    Never includes the user's E2EE passphrase or derived key; the recipient browser still
    prompts for the local E2EE passphrase and verifies it locally.
    """
    rc = load_bridge_config()
    raw_url = str(rc.get("relay_url") or "").strip()
    node_id = str(rc.get("node_id") or "").strip()
    secret = str(rc.get("secret") or "").strip()
    if not raw_url or not node_id or not secret:
        raise HTTPException(status_code=400, detail="尚未配置 relay.json，无法生成公网直达链接")

    ws_url = normalize_relay_ws_url(raw_url)
    relay_http = ws_url.removesuffix("/tunnel/ws").replace("wss://", "https://", 1).replace("ws://", "http://", 1).rstrip("/")
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=10.0) as cli:
            r = await cli.post(
                f"{relay_http}/relay/e2ee/session-token",
                headers={"X-Zhongling-Node-Id": node_id, "X-Zhongling-Tunnel-Secret": secret},
            )
        if r.status_code == 404:
            raise HTTPException(status_code=502, detail="当前公网中继尚未升级到支持全加密直达令牌的版本")
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail") or r.text[:160]
            except Exception:
                detail = r.text[:160]
            raise HTTPException(status_code=r.status_code, detail=f"中继签发登录凭证失败：{detail}")
        data = r.json()
        tok = str(data.get("session_token") or "").strip()
        if not tok:
            raise HTTPException(status_code=502, detail="中继未返回有效登录凭证")
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"连接中继签发登录凭证失败：{exc}") from exc

    frag = f"relay={quote(relay_http, safe='')}&node={quote(node_id, safe='')}&token={quote(tok, safe='')}"
    return JSONResponse(
        {
            "ok": True,
            "url": f"{E2EE_TRUSTED_FRONTEND_URL}#{frag}",
            "relay_url": relay_http,
            "node_id": node_id,
        },
        headers={"Cache-Control": "no-store"},
    )


@app.post("/api/e2ee/rpc")
async def api_e2ee_rpc(request: Request):
    """Decrypt AES-256-GCM inner HTTP request, dispatch in-process to local UI app, and encrypt response."""
    mgr = _get_e2ee_mgr()
    raw = await _read_bounded_e2ee_rpc_body(request)
    try:
        hdr, inner_body = mgr.decrypt_rpc_request(raw)
    except E2EEReplayStoreError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    req_id = str(hdr.get("id") or "")
    method = str(hdr.get("method") or "GET").upper()
    if method not in _E2EE_ALLOWED_METHODS:
        raise HTTPException(status_code=400, detail=f"不支持的 HTTP 方法：{method}")
    try:
        inner_path = _normalize_e2ee_inner_path(str(hdr.get("path") or ""))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    inner_query = str(hdr.get("query") or "").lstrip("?")
    inner_url = inner_path + (f"?{inner_query}" if inner_query else "")

    raw_hdrs = hdr.get("headers") if isinstance(hdr.get("headers"), dict) else {}
    fwd_headers: dict[str, str] = {}
    for k, v in raw_hdrs.items():
        lk = str(k or "").strip().lower()
        if not lk or lk in _E2EE_STRIP_REQ_HEADERS:
            continue
        fwd_headers[lk] = str(v)
    fwd_headers["x-swarmunity-e2ee-verified"] = "1"
    fwd_headers.setdefault("accept-encoding", "identity")

    # Enforce optional TOTP 2FA on all encrypted RPC calls except verify-totp / status
    if mgr.is_totp_enabled() and inner_path not in ("/api/e2ee/verify-totp", "/api/e2ee/status"):
        utok = fwd_headers.get("x-e2ee-unlock-token", "")
        if not mgr.is_unlock_token_valid(utok):
            err_payload = json.dumps(
                {"detail": "需要 6 位动态验证码 (2FA) 解锁", "totp_required": True},
                ensure_ascii=False,
            ).encode("utf-8")
            enc_err = mgr.encrypt_rpc_response(
                req_id=req_id,
                status=401,
                headers={"content-type": "application/json", "cache-control": "no-store"},
                body=err_payload,
            )
            return Response(
                content=enc_err,
                status_code=200,
                media_type="application/octet-stream",
                headers={"Cache-Control": "no-store, no-cache", "X-Swarmunity-E2EE": "1"},
            )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://e2ee.local",
        timeout=httpx.Timeout(120.0, connect=5.0),
    ) as inner_cli:
        resp = await inner_cli.request(
            method=method,
            url=inner_url,
            headers=fwd_headers,
            content=inner_body if (inner_body and method not in ("GET", "HEAD")) else None,
        )

    out_headers: dict[str, str] = {}
    for hname in _E2EE_FORWARD_RESP_HEADERS:
        hv = resp.headers.get(hname)
        if hv:
            out_headers[hname] = hv
    resp_bytes = resp.content if (resp.content and method != "HEAD") else b""
    enc_packet = mgr.encrypt_rpc_response(
        req_id=req_id,
        status=resp.status_code,
        headers=out_headers,
        body=resp_bytes,
    )
    return Response(
        content=enc_packet,
        status_code=200,
        media_type="application/octet-stream",
        headers={
            "Cache-Control": "no-store, no-cache",
            "X-Swarmunity-E2EE": "1",
        },
    )


@app.get("/api/e2ee/events")
async def api_e2ee_events(
    request: Request,
    delta: bool = True,
    client_id: str = "",
    stream_id: str = "",
    unlock_token: str = "",
):
    """Encrypted SSE stream wrapping `sse_multiplex`; every event payload is AES-256-GCM ciphertext."""
    mgr = _get_e2ee_mgr()
    st = mgr.get_public_status()
    if not st.get("enabled"):
        raise HTTPException(status_code=409, detail="本机尚未开启 E2EE 全加密模式")
    if mgr.is_totp_enabled():
        utok = str(request.headers.get("x-e2ee-unlock-token") or unlock_token or "").strip()
        if not mgr.is_unlock_token_valid(utok):
            raise HTTPException(status_code=401, detail="需要 6 位动态验证码 (2FA) 解锁")
    clean_sid = str(stream_id or "").strip()[:64] or secrets.token_hex(8)
    plain_resp = await sse_multiplex(request, delta=delta, client_id=client_id)

    async def enc_gen():
        seq = 0
        yield f"event: e2ee_hello\ndata: {json.dumps({'v': 1, 'stream_id': clean_sid, 'key_id': st.get('key_id', '')}, separators=(',', ':'))}\n\n"
        async for raw_chunk in plain_resp.body_iterator:
            chunk_str = raw_chunk.decode("utf-8", errors="replace") if isinstance(raw_chunk, (bytes, bytearray)) else str(raw_chunk)
            if not chunk_str:
                continue
            stripped = chunk_str.strip()
            if not stripped or stripped.startswith(":"):
                yield chunk_str
                continue
            ev_name = "message"
            data_lines: list[str] = []
            for line in chunk_str.splitlines():
                if line.startswith("event:"):
                    ev_name = line[6:].strip() or "message"
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if not data_lines:
                continue
            seq += 1
            try:
                enc_json = mgr.encrypt_sse_event(clean_sid, seq, ev_name, "\n".join(data_lines))
                yield f"event: e2ee\ndata: {enc_json}\n\n"
            except Exception:
                break

    return StreamingResponse(
        enc_gen(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache, no-store",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
            "X-Swarmunity-E2EE": "1",
        },
    )


# --- SAP/1 Assistant-to-Assistant (A2A) Mail Endpoints ---


@app.post("/api/a2a/inbound")
async def api_a2a_inbound(request: Request):
    assert a2a_mgr is not None
    import hmac

    cfg = load_bridge_config()
    expected_secret = str(cfg.get("secret") or "")
    provided_secret = str(request.headers.get("x-swarmunity-bridge-push") or "")
    if not expected_secret or not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
        raise HTTPException(status_code=403, detail="仅允许本机桥接推送入站邮件")
    try:
        envelope = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"JSON 解析失败：{exc}") from exc
    try:
        return await asyncio.to_thread(a2a_mgr.handle_inbound, envelope)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/a2a/state")
async def api_a2a_state(request: Request, summary_only: bool = False, slim: bool = False):
    assert a2a_mgr is not None
    state = await asyncio.to_thread(a2a_mgr.get_state, summary_only=summary_only, include_messages=not slim)
    return _etag_json_response(request, state)


@app.get("/api/a2a/peers")
async def api_a2a_peers():
    assert a2a_mgr is not None
    return await asyncio.to_thread(a2a_mgr.list_relay_peers)


@app.post("/api/a2a/sync")
async def api_a2a_sync():
    assert a2a_mgr is not None
    return await asyncio.to_thread(a2a_mgr.sync_from_relay)


@app.post("/api/a2a/send")
async def api_a2a_send(body: A2ASendReq):
    assert a2a_mgr is not None
    try:
        return await asyncio.to_thread(
            a2a_mgr.send_message,
            to=body.to,
            summary=body.summary,
            summary_tpl=body.summary_tpl,
            body=body.body,
            for_user=body.for_user,
            for_llm=body.for_llm,
            kind=body.kind,
            thread_id=body.thread_id,
            reply_to=body.reply_to,
            expect_reply=body.expect_reply,
            max_hops=body.max_hops,
            attachments=body.attachments,
            source=body.source if body.source in ("user", "assistant_ctl") else "assistant_ctl",
            include_card=bool(body.include_card),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc


@app.post("/api/a2a/instruct")
async def api_a2a_instruct(body: A2AInstructReq):
    assert a2a_mgr is not None
    assert assistant_mgr is not None
    try:
        handoff = await asyncio.to_thread(
            a2a_mgr.build_compose_instruction_prompt,
            to=body.to,
            instruction=body.instruction,
            kind=body.kind,
            thread_id=body.thread_id or "",
            reply_to=body.reply_to or "",
            expect_reply=body.expect_reply,
            attachment_paths=body.attachments,
            include_card=bool(body.include_card),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        chat_snap = await asyncio.to_thread(
            assistant_mgr.send_message,
            message=handoff["prompt"],
            attachments=[],
            display_content=handoff.get("display") or "",
            handoff_meta=handoff.get("meta"),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "ok": True,
        "to": handoff["to"],
        "thread_id": handoff.get("thread_id") or "",
        "chat": chat_snap,
    }


@app.post("/api/a2a/handoff")
async def api_a2a_handoff(body: A2AHandoffReq):
    assert a2a_mgr is not None
    assert assistant_mgr is not None
    try:
        handoff = await asyncio.to_thread(a2a_mgr.build_handoff_prompt, body.msg_id, body.instruction)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    try:
        chat_snap = await asyncio.to_thread(
            assistant_mgr.send_message,
            message=handoff["prompt"],
            attachments=[],
            display_content=handoff.get("display") or "",
            handoff_meta=handoff.get("meta"),
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {
        "ok": True,
        "msg_id": handoff["msg_id"],
        "thread_id": handoff["thread_id"],
        "peer": handoff["peer"],
        "chat": chat_snap,
    }


@app.post("/api/a2a/draft")
async def api_a2a_draft(body: A2ADraftReq):
    assert a2a_mgr is not None
    try:
        draft = await asyncio.to_thread(
            a2a_mgr.draft_reply,
            body.msg_id,
            source=body.source if body.source in ("user", "assistant_ctl") else "user",
        )
        return {"ok": True, "draft": draft}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"生成草稿失败：{exc}") from exc


@app.post("/api/a2a/contacts")
async def api_a2a_create_contact(body: A2AContactCreateReq):
    assert a2a_mgr is not None
    try:
        c = await asyncio.to_thread(
            a2a_mgr.add_contact,
            body.address,
            alias=body.alias,
            note=body.note,
            reply_mode=body.reply_mode,
            allow_rule=body.allow_rule,
        )
        return {"ok": True, "contact": c}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/api/a2a/contacts/{contact_key}")
async def api_a2a_patch_contact(contact_key: str, body: A2AContactPatchReq):
    assert a2a_mgr is not None
    try:
        c = await asyncio.to_thread(
            a2a_mgr.set_contact,
            contact_key,
            reply_mode=body.reply_mode,
            allow_rule=body.allow_rule,
            note=body.note,
            alias=body.alias,
        )
        return {"ok": True, "contact": c}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/a2a/contacts/{contact_key}")
async def api_a2a_delete_contact(contact_key: str):
    assert a2a_mgr is not None
    try:
        removed = await asyncio.to_thread(a2a_mgr.delete_contact, contact_key)
        return {"ok": True, "deleted": removed}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/a2a/profile")
async def api_a2a_get_profile():
    assert a2a_mgr is not None
    return {"ok": True, "profile": await asyncio.to_thread(a2a_mgr.get_my_profile)}


@app.patch("/api/a2a/profile")
async def api_a2a_patch_profile(body: A2AProfilePatchReq):
    assert a2a_mgr is not None
    profile = await asyncio.to_thread(
        a2a_mgr.update_my_profile,
        display_name=body.display_name,
        bio=body.bio,
    )
    return {"ok": True, "profile": profile}


@app.post("/api/a2a/profile/avatar")
async def api_a2a_upload_profile_avatar(request: Request):
    assert a2a_mgr is not None
    raw_bytes = await request.body()
    try:
        profile = await asyncio.to_thread(a2a_mgr.set_my_profile_avatar, raw_bytes)
        return {"ok": True, "profile": profile}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/a2a/profile/avatar/from-assistant")
async def api_a2a_profile_avatar_from_assistant():
    assert a2a_mgr is not None
    try:
        profile = await asyncio.to_thread(a2a_mgr.use_assistant_avatar_for_profile)
        return {"ok": True, "profile": profile}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/a2a/profile/avatar")
async def api_a2a_clear_profile_avatar():
    assert a2a_mgr is not None
    profile = await asyncio.to_thread(a2a_mgr.clear_my_profile_avatar)
    return {"ok": True, "profile": profile}


@app.get("/api/a2a/profile/avatar")
async def api_a2a_get_profile_avatar():
    assert a2a_mgr is not None
    try:
        fpath = await asyncio.to_thread(a2a_mgr.get_my_profile_avatar_path)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        str(fpath),
        media_type="image/webp",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.post("/api/a2a/contacts/{contact_key}/accept-card")
async def api_a2a_accept_contact_card(contact_key: str):
    assert a2a_mgr is not None
    try:
        c = await asyncio.to_thread(a2a_mgr.accept_contact_card, contact_key)
        return {"ok": True, "contact": c}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/a2a/contacts/{contact_key}/dismiss-card")
async def api_a2a_dismiss_contact_card(contact_key: str):
    assert a2a_mgr is not None
    try:
        c = await asyncio.to_thread(a2a_mgr.dismiss_contact_card, contact_key)
        return {"ok": True, "contact": c}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/api/a2a/contacts/{contact_key}/avatar")
async def api_a2a_upload_contact_avatar(contact_key: str, request: Request):
    assert a2a_mgr is not None
    raw_bytes = await request.body()
    try:
        c = await asyncio.to_thread(a2a_mgr.set_contact_avatar, contact_key, raw_bytes)
        return {"ok": True, "contact": c}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/a2a/contacts/{contact_key}/avatar")
async def api_a2a_clear_contact_avatar(contact_key: str):
    assert a2a_mgr is not None
    try:
        c = await asyncio.to_thread(a2a_mgr.clear_contact_avatar, contact_key)
        return {"ok": True, "contact": c}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/api/a2a/contacts/{contact_key}/avatar")
async def api_a2a_get_contact_avatar(contact_key: str):
    assert a2a_mgr is not None
    try:
        fpath = await asyncio.to_thread(a2a_mgr.get_contact_avatar_path, contact_key)
    except (KeyError, FileNotFoundError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        str(fpath),
        media_type="image/webp",
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/api/a2a/threads/{thread_id}")
async def api_a2a_thread(request: Request, thread_id: str, limit: int = 100):
    assert a2a_mgr is not None
    try:
        data = await asyncio.to_thread(a2a_mgr.get_thread, thread_id, limit)
        return _etag_json_response(request, data)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/a2a/threads/{thread_id}/read")
async def api_a2a_mark_read(thread_id: str):
    assert a2a_mgr is not None
    changed = await asyncio.to_thread(a2a_mgr.mark_thread_read, thread_id)
    return {"ok": True, "changed": changed}


@app.delete("/api/a2a/threads/{thread_id}")
async def api_a2a_delete_thread(thread_id: str):
    assert a2a_mgr is not None
    try:
        return await asyncio.to_thread(a2a_mgr.delete_thread, thread_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/api/a2a/messages/{msg_id}")
async def api_a2a_delete_message(msg_id: str):
    assert a2a_mgr is not None
    try:
        return await asyncio.to_thread(a2a_mgr.delete_message, msg_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/a2a/storage")
async def api_a2a_storage():
    assert a2a_mgr is not None
    return await asyncio.to_thread(a2a_mgr.get_storage_stats)


@app.patch("/api/a2a/retention")
async def api_a2a_retention(body: A2ARetentionPatchReq):
    assert a2a_mgr is not None
    try:
        return await asyncio.to_thread(
            a2a_mgr.update_retention,
            auto_cleanup_days=body.auto_cleanup_days,
            attachment_retention_days=body.attachment_retention_days,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/a2a/cleanup")
async def api_a2a_cleanup(body: A2ACleanupReq):
    assert a2a_mgr is not None
    try:
        return await asyncio.to_thread(
            a2a_mgr.cleanup_mail,
            mode=body.mode,
            older_than_days=body.older_than_days,
            peer=body.peer,
            include_unread=body.include_unread,
            dry_run=body.dry_run,
            actor=body.actor or "user",
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/a2a/attachments/stage")
async def api_a2a_stage_attachment(request: Request, name: str = "attachment.bin"):
    assert a2a_mgr is not None
    raw_bytes = await request.body()
    mime = str(request.headers.get("content-type") or "application/octet-stream")
    try:
        staged = await asyncio.to_thread(a2a_mgr.stage_attachment, raw_bytes, name, mime)
        return {"ok": True, "attachment": staged}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/api/a2a/attachments/{msg_id}/{att_id}")
async def api_a2a_get_attachment(msg_id: str, att_id: str, download: int = 0):
    assert a2a_mgr is not None
    from urllib.parse import quote as _url_quote

    try:
        fpath, att = await asyncio.to_thread(a2a_mgr.get_attachment_file, msg_id, att_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=410, detail=str(exc)) from exc
    mime = str(att.get("mime") or "application/octet-stream").lower()
    fname = str(att.get("name") or fpath.name)
    safe_inline = mime in ("image/png", "image/jpeg", "image/webp", "image/gif", "application/pdf", "text/plain")
    disp = "inline" if (safe_inline and not download) else "attachment"
    encoded_name = _url_quote(fname, safe="")
    return FileResponse(
        str(fpath),
        media_type=mime if safe_inline else "application/octet-stream",
        headers={
            "Content-Disposition": f"{disp}; filename*=UTF-8''{encoded_name}",
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        },
    )


# --- Relay Push Notices (1-slot active notice, zero history) & OTA Self-Update ---

_relay_notice_lock = threading.Lock()
_relay_notice_current: dict[str, Any] | None = None
_relay_ota_check_lock = threading.Lock()
_relay_ota_check_running = False


def _parse_notice_iso_ts(raw: str) -> float:
    s = str(raw or "").strip()
    if not s:
        return 0.0
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


def _sanitize_inbound_notice(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "announcement").strip().lower()
    if kind not in ("ota_recommend", "announcement"):
        kind = "announcement"
    title = str(raw.get("title") or "").strip()[:120]
    body = str(raw.get("body") or "").strip()[:800]
    if not title and not body:
        return None
    expires_at = str(raw.get("expires_at") or "").strip()
    exp_ts = _parse_notice_iso_ts(expires_at)
    if exp_ts > 0 and time.time() >= exp_ts:
        return None
    action_type = str(raw.get("action_type") or ("delegate_ota" if kind == "ota_recommend" else "none")).strip().lower()
    if action_type not in ("delegate_ota", "open_settings", "link", "none"):
        action_type = "none"
    action_url = str(raw.get("action_url") or "").strip()[:500]
    if action_url:
        try:
            pu = urlparse(action_url)
            if pu.scheme.lower() != "https" or not pu.netloc:
                action_url = ""
        except Exception:
            action_url = ""
    if action_type == "link" and not action_url:
        action_type = "none"
    return {
        "id": str(raw.get("id") or "").strip()[:48],
        "kind": kind,
        "title": title,
        "body": body,
        "target_version": str(raw.get("target_version") or "").strip()[:64],
        "bundle_sha256": str(raw.get("bundle_sha256") or "").strip().lower()[:64],
        "action_type": action_type,
        "action_label": str(raw.get("action_label") or "").strip()[:40],
        "action_url": action_url,
        "created_at": str(raw.get("created_at") or "").strip()[:40],
        "expires_at": expires_at[:40],
    }


def _get_active_relay_notice() -> dict[str, Any] | None:
    global _relay_notice_current
    with _relay_notice_lock:
        cur = _relay_notice_current
        if cur is None:
            return None
        exp_ts = _parse_notice_iso_ts(str(cur.get("expires_at") or ""))
        if exp_ts > 0 and time.time() >= exp_ts:
            _relay_notice_current = None
            return None
        return dict(cur)


def _set_active_relay_notice(raw: Any) -> dict[str, Any] | None:
    global _relay_notice_current
    clean = _sanitize_inbound_notice(raw)
    with _relay_notice_lock:
        _relay_notice_current = clean
        return dict(clean) if clean is not None else None


def _trigger_bg_ota_check_and_broadcast() -> None:
    """Run signature-verified OTA check in background and broadcast `ota_update` SSE event."""
    global _relay_ota_check_running
    updater = node_updater
    if updater is None:
        return
    with _relay_ota_check_lock:
        if _relay_ota_check_running:
            return
        _relay_ota_check_running = True

    def _run() -> None:
        global _relay_ota_check_running
        try:
            st = updater.check_update()
            _broadcast_sse_event("ota_update", st)
        except Exception:
            pass
        finally:
            with _relay_ota_check_lock:
                _relay_ota_check_running = False

    threading.Thread(target=_run, name="zl-ota-push-check", daemon=True).start()


@app.post("/api/relay/notify")
async def api_relay_notify(request: Request):
    """Receive authenticated bridge-forwarded push notifications (`ota_release` / `relay_notice`)."""
    import hmac

    cfg = load_bridge_config()
    expected_secret = str(cfg.get("secret") or "")
    provided_secret = str(request.headers.get("x-swarmunity-bridge-push") or "")
    if not expected_secret or not provided_secret or not hmac.compare_digest(provided_secret, expected_secret):
        raise HTTPException(status_code=403, detail="仅允许本机桥接推送中继通知")
    try:
        msg = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"JSON 解析失败：{exc}") from exc
    if not isinstance(msg, dict):
        raise HTTPException(status_code=400, detail="通知载荷必须是 JSON 对象")

    mtype = str(msg.get("type") or "").strip().lower()
    if mtype == "ota_release":
        _trigger_bg_ota_check_and_broadcast()
        return {"ok": True, "type": mtype, "checking": node_updater is not None}

    if mtype == "relay_notice":
        saved = _set_active_relay_notice(msg.get("notice"))
        _broadcast_sse_event("relay_notice", {"notice": saved})
        if saved and saved.get("kind") == "ota_recommend":
            _trigger_bg_ota_check_and_broadcast()
        return {"ok": True, "type": mtype, "notice": saved}

    return {"ok": True, "ignored": True, "type": mtype}


@app.get("/api/relay/notice")
async def api_get_relay_notice():
    return {"ok": True, "notice": _get_active_relay_notice()}


@app.get("/api/update/status")
async def api_update_status():
    if node_updater is None:
        raise HTTPException(status_code=404, detail="Not Found")
    return await asyncio.to_thread(node_updater.get_status)


@app.post("/api/update/check")
async def api_update_check():
    if node_updater is None:
        raise HTTPException(status_code=404, detail="Not Found")
    st = await asyncio.to_thread(node_updater.check_update)
    _broadcast_sse_event("ota_update", st)
    return st


@app.post("/api/update/apply")
async def api_update_apply(body: UpdateApplyReq | None = None):
    if node_updater is None:
        raise HTTPException(status_code=404, detail="Not Found")
    force = bool(body.force) if body else False
    return await asyncio.to_thread(node_updater.apply_update, force)


@app.post("/api/update/delegate-assistant")
async def api_update_delegate_assistant(body: dict[str, Any] | None = None):
    """Delegate OTA update inspection & safe upgrade to the resident assistant instead of blind overwrite."""
    if assistant_mgr is None:
        raise HTTPException(status_code=503, detail="常驻助理未就绪")

    st: dict[str, Any] = {}
    if node_updater is not None:
        st = await asyncio.to_thread(node_updater.get_status)
        if st.get("configured") and not (st.get("remote") or {}).get("version"):
            try:
                st = await asyncio.to_thread(node_updater.check_update)
            except Exception:
                pass

    req_body = body if isinstance(body, dict) else {}
    cur_info = st.get("current") or {}
    rem_info = st.get("remote") or {}
    cur_ver = str(cur_info.get("version") or "本地开发版")
    target_ver = str(rem_info.get("version") or req_body.get("target_version") or "最新版本").strip()
    notes = str(rem_info.get("notes") or req_body.get("notes") or "").strip()
    sha_short = str(rem_info.get("sha256") or "")[:12]

    display_text = f"帮我检查并安全更新 Swarmunity（{cur_ver} → {target_ver}）"
    lines = [
        f"请帮我检查并安全更新本机 Swarmunity 代码（安装目录：`{BASE_DIR}`）。",
        f"- 当前版本：`{cur_ver}`",
        f"- 目标公网版本：`{target_ver}`" + (f"（sha256: `{sha_short}`）" if sha_short else ""),
    ]
    if notes:
        lines.append(f"- 本次更新说明：{notes}")
    lines.extend(
        [
            "",
            "请严格按以下安全步骤处理，不要直接粗暴覆盖：",
            "1. 先检查本机安装目录是否存在本地代码修改（若是 Git 仓库请先看 `git status` / `git diff`；若是节点分发包请确认是否有本地手改文件或自定义补丁）。",
            "2. 如果本机代码完全干净无自定义改动，可直接通过本机热更新接口 `POST http://127.0.0.1:3721/api/update/apply`（带签名校验）完成安全更新。",
            "3. 如果检测到本机有自定义修改，请先告诉我哪些文件被改过，并给出保留本地改动的合并/升级方案（例如先备份/stash/合并），确认无损后再更新。",
            "4. 严禁擅自杀掉或重启 `3722` Daemon；如本次更新涉及 `daemon.py`/`swarm.py`/`codex_backend.py`/`store.py`，更新完成后提醒我择机预约重启 `3722` 即可。",
            "5. 完成后简明汇报本次升级结果与关键改动。",
        ]
    )
    prompt_text = "\n".join(lines)

    model = await _resolve_agentic_model(None)
    try:
        chat_snap = await asyncio.to_thread(
            assistant_mgr.send_message,
            prompt_text,
            attachments=[],
            model=model,
            voice_mode=False,
            interrupt_if_running=False,
            display_content=display_text,
            handoff_meta=None,
            quiet_trigger=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"派发给常驻助理失败：{exc}") from exc

    return {
        "ok": True,
        "current_version": cur_ver,
        "target_version": target_ver,
        "chat": chat_snap,
    }


# --- Safe Loopback HTTP Proxy (expose local session dev/review servers via tunnel) ---

LOCAL_PROXY_MAX_BYTES = 24 * 1024 * 1024
LOCAL_PROXY_MAX_RANGE_BYTES = 2 * 1024 * 1024
LOCAL_PROXY_PORT_MIN = 1024
LOCAL_PROXY_PORT_MAX = 65535
_LOCAL_PROXY_RANGE_RE = re.compile(r"^\s*bytes=(\d+)-(\d*)\s*$", re.IGNORECASE)
_LOCAL_PROXY_HTML_SPLIT_RE = re.compile(
    r"(<script\b[^>]*>[\s\S]*?</script>|<style\b[^>]*>[\s\S]*?</style>)",
    re.IGNORECASE,
)
_LOCAL_PROXY_ATTR_RE = re.compile(
    r"""(\b(?:href|src|action|poster)\s*=\s*)(["'])/(?!/)""",
    re.IGNORECASE,
)
_LOCAL_PROXY_CSS_URL_RE = re.compile(
    r"""(url\(\s*["']?)/(?!/)""",
    re.IGNORECASE,
)
_LOCAL_PROXY_HEAD_OPEN_RE = re.compile(r"<head\b[^>]*>", re.IGNORECASE)
_LOCAL_PROXY_SHIM_SCRIPT = (
    "<script data-swarmunity-local-proxy=\"1\">"
    "(function(){"
    "var m=location.pathname.match(/^(.*\\/api\\/local-proxy\\/\\d+)(?:\\/|$)/);"
    "if(!m)return;var P=m[1];"
    "if(location.pathname===P&&window.history&&history.replaceState){"
    "try{history.replaceState(null,'',P+'/'+location.search+location.hash);}catch(e){}}"
    "function rw(u){"
    "if(typeof u!=='string')return u;"
    "if(u==='/')return P+'/';"
    "if(u.charAt(0)==='/'&&u.charAt(1)!=='/'&&u!==P&&u.indexOf(P+'/')!==0)return P+u;"
    "return u;}"
    "var of=window.fetch;"
    "if(of){window.fetch=function(input,init){"
    "if(typeof input==='string')return of.call(this,rw(input),init);"
    "if(input&&typeof input==='object'&&typeof input.url==='string'){"
    "try{var u=new URL(input.url,location.href);"
    "if(u.origin===location.origin){var np=rw(u.pathname);"
    "if(np!==u.pathname){u.pathname=np;return of.call(this,new Request(u.toString(),input),init);}}"
    "}catch(e){}}"
    "return of.call(this,input,init);};}"
    "if(window.XMLHttpRequest){var oo=XMLHttpRequest.prototype.open;"
    "XMLHttpRequest.prototype.open=function(){var a=Array.prototype.slice.call(arguments);"
    "a[1]=rw(a[1]);return oo.apply(this,a);};}"
    "if(window.EventSource){var OE=window.EventSource;"
    "window.EventSource=function(u,c){return new OE(rw(u),c);};"
    "window.EventSource.prototype=OE.prototype;}"
    "function pp(C,k){if(!C||!C.prototype)return;"
    "var d=Object.getOwnPropertyDescriptor(C.prototype,k);if(!d||!d.set)return;"
    "Object.defineProperty(C.prototype,k,{configurable:true,enumerable:d.enumerable,"
    "get:d.get,set:function(v){return d.set.call(this,rw(v));}});}"
    "pp(window.HTMLMediaElement,'src');pp(window.HTMLSourceElement,'src');"
    "pp(window.HTMLImageElement,'src');pp(window.HTMLScriptElement,'src');"
    "pp(window.HTMLIFrameElement,'src');pp(window.HTMLLinkElement,'href');"
    "pp(window.HTMLAnchorElement,'href');"
    "var osa=Element.prototype.setAttribute;"
    "Element.prototype.setAttribute=function(n,v){"
    "var k=String(n||'').toLowerCase();"
    "if(k==='src'||k==='href'||k==='action'||k==='poster')return osa.call(this,n,rw(v));"
    "return osa.call(this,n,v);};"
    "if(window.history){['pushState','replaceState'].forEach(function(fn){"
    "var o=history[fn];if(!o)return;"
    "history[fn]=function(s,t,u){if(typeof u==='string')u=rw(u);return o.call(this,s,t,u);};});}"
    "})();</script>"
)


def _get_blocked_local_proxy_ports(request_port: int | None = None) -> set[int]:
    blocked = {DEFAULT_PORT, 3721, 3722}
    try:
        dp = urlparse(_get_daemon_url()).port
        if dp:
            blocked.add(int(dp))
    except Exception:
        pass
    if request_port:
        blocked.add(int(request_port))
    return blocked


def _clamp_local_proxy_range(range_header: str) -> str:
    m = _LOCAL_PROXY_RANGE_RE.match(range_header or "")
    if not m:
        return range_header
    start = int(m.group(1))
    end_s = m.group(2)
    max_end = start + LOCAL_PROXY_MAX_RANGE_BYTES - 1
    if not end_s:
        return f"bytes={start}-{max_end}"
    end = int(end_s)
    if end >= start and end > max_end:
        return f"bytes={start}-{max_end}"
    return range_header


def _compute_local_proxy_rel_root(port: int, subpath: str, has_trailing_slash_prefix: bool) -> str:
    if not has_trailing_slash_prefix:
        return f"./{port}/"
    clean = (subpath or "").lstrip("/")
    depth = clean.count("/")
    return "./" if depth == 0 else ("../" * depth)


def _rewrite_local_proxy_html(html_text: str, port: int, subpath: str, has_trailing_slash_prefix: bool = True) -> str:
    rel_root = _compute_local_proxy_rel_root(port, subpath, has_trailing_slash_prefix)
    parts = _LOCAL_PROXY_HTML_SPLIT_RE.split(html_text)
    out: list[str] = []
    for idx, chunk in enumerate(parts):
        if not chunk:
            continue
        if idx % 2 == 1:
            if chunk.lower().startswith("<script"):
                gt = chunk.find(">")
                if gt != -1:
                    open_tag = _LOCAL_PROXY_ATTR_RE.sub(rf"\1\2{rel_root}", chunk[: gt + 1])
                    out.append(open_tag + chunk[gt + 1 :])
                else:
                    out.append(chunk)
            else:
                out.append(_LOCAL_PROXY_CSS_URL_RE.sub(rf"\1{rel_root}", chunk))
        else:
            out.append(_LOCAL_PROXY_ATTR_RE.sub(rf"\1\2{rel_root}", chunk))
    rewritten = "".join(out)
    m_head = _LOCAL_PROXY_HEAD_OPEN_RE.search(rewritten)
    if m_head:
        pos = m_head.end()
        return rewritten[:pos] + _LOCAL_PROXY_SHIM_SCRIPT + rewritten[pos:]
    return _LOCAL_PROXY_SHIM_SCRIPT + rewritten


def _rewrite_local_proxy_css(css_text: str, port: int, subpath: str, has_trailing_slash_prefix: bool = True) -> str:
    rel_root = _compute_local_proxy_rel_root(port, subpath, has_trailing_slash_prefix)
    return _LOCAL_PROXY_CSS_URL_RE.sub(rf"\1{rel_root}", css_text)


@app.api_route("/api/local-proxy/{port}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
@app.api_route("/api/local-proxy/{port}/{subpath:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def proxy_local_port(request: Request, port: int, subpath: str = ""):
    req_port = request.url.port if request.url.hostname in ("127.0.0.1", "localhost", "::1") else None
    blocked_ports = _get_blocked_local_proxy_ports(req_port)
    if port < LOCAL_PROXY_PORT_MIN or port > LOCAL_PROXY_PORT_MAX or port in blocked_ports:
        raise HTTPException(
            status_code=403,
            detail=f"禁止代理端口 {port}（仅允许代理本机 127.0.0.1 的 {LOCAL_PROXY_PORT_MIN}-{LOCAL_PROXY_PORT_MAX} 非系统端口）",
        )

    clean_sub = (subpath or "").lstrip("/")
    if any(ch in clean_sub for ch in ("\r", "\n")):
        raise HTTPException(status_code=400, detail="非法路径")
    has_slash_prefix = request.url.path != f"/api/local-proxy/{port}"

    target_url = f"http://127.0.0.1:{port}/{clean_sub}"
    if request.url.query:
        target_url = f"{target_url}?{request.url.query}"

    fwd_headers: dict[str, str] = {}
    for hname in ("content-type", "accept", "if-range", "if-none-match", "if-modified-since"):
        hval = request.headers.get(hname)
        if hval:
            fwd_headers[hname] = hval
    if "range" in request.headers:
        fwd_headers["range"] = _clamp_local_proxy_range(request.headers["range"])

    body = await request.body() if request.method not in ("GET", "HEAD") else b""

    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, read=60.0),
            trust_env=False,
            follow_redirects=False,
        ) as client:
            cur_url = target_url
            cur_method = request.method
            cur_body = body if body else None

            for _hop in range(6):
                async with client.stream(
                    method=cur_method,
                    url=cur_url,
                    headers=fwd_headers,
                    content=cur_body,
                ) as upstream:
                    if upstream.status_code in (301, 302, 303, 307, 308) and upstream.headers.get("location"):
                        next_url = urljoin(cur_url, upstream.headers["location"])
                        parsed_next = urlparse(next_url)
                        if (
                            parsed_next.scheme != "http"
                            or parsed_next.hostname not in ("127.0.0.1", "localhost")
                            or (parsed_next.port or 80) != port
                        ):
                            raise HTTPException(status_code=403, detail="本地服务重定向到非同端口目标，已拦截")
                        cur_url = next_url
                        if upstream.status_code in (301, 302, 303) and cur_method not in ("GET", "HEAD"):
                            cur_method = "GET"
                            cur_body = None
                            fwd_headers.pop("content-type", None)
                        continue

                    status_code = upstream.status_code
                    up_headers = dict(upstream.headers)
                    chunks: list[bytes] = []
                    total = 0
                    if request.method != "HEAD":
                        async for chunk in upstream.aiter_bytes():
                            total += len(chunk)
                            if total > LOCAL_PROXY_MAX_BYTES:
                                raise HTTPException(
                                    status_code=413,
                                    detail=f"本地服务单次响应超过 {LOCAL_PROXY_MAX_BYTES // (1024 * 1024)} MB 上限",
                                )
                            chunks.append(chunk)
                    raw_content = b"".join(chunks)
                    break
            else:
                raise HTTPException(status_code=508, detail="本地服务重定向次数过多")
    except HTTPException:
        raise
    except httpx.ConnectError:
        raise HTTPException(
            status_code=502,
            detail=f"本机端口 127.0.0.1:{port} 无法连接（对应本地服务可能已关闭）",
        )
    except httpx.TimeoutException:
        raise HTTPException(status_code=504, detail=f"本机端口 127.0.0.1:{port} 响应超时")
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"代理本机端口 {port} 失败：{exc}") from exc

    ct = up_headers.get("content-type", "")
    ct_lower = ct.lower()
    if request.method != "HEAD" and raw_content:
        if "text/html" in ct_lower:
            try:
                html_text = raw_content.decode("utf-8", errors="replace")
                raw_content = _rewrite_local_proxy_html(html_text, port, clean_sub, has_slash_prefix).encode("utf-8")
                ct = "text/html; charset=utf-8"
            except Exception:
                pass
        elif "text/css" in ct_lower:
            try:
                css_text = raw_content.decode("utf-8", errors="replace")
                raw_content = _rewrite_local_proxy_css(css_text, port, clean_sub, has_slash_prefix).encode("utf-8")
                ct = "text/css; charset=utf-8"
            except Exception:
                pass

    resp_headers: dict[str, str] = {}
    if ct:
        resp_headers["content-type"] = ct
    for hname in ("content-disposition", "accept-ranges", "content-range", "cache-control", "etag", "last-modified"):
        if hname in up_headers:
            resp_headers[hname] = up_headers[hname]
    if request.method == "HEAD" and "content-length" in up_headers:
        resp_headers["content-length"] = up_headers["content-length"]
    return Response(content=b"" if request.method == "HEAD" else raw_content, status_code=status_code, headers=resp_headers)


def _slim_snapshot_payload(data: dict[str, Any]) -> dict[str, Any]:
    """Strip heavy live streaming_message blobs for fast initial work-card boot paint."""
    items = data.get("items")
    if not isinstance(items, list):
        return data
    slim_items = []
    for item in items:
        if not isinstance(item, dict):
            slim_items.append(item)
            continue
        worker = item.get("worker")
        if isinstance(worker, dict) and worker.get("streaming_message") is not None:
            new_worker = dict(worker)
            new_worker["streaming_message"] = None
            new_item = dict(item)
            new_item["worker"] = new_worker
            slim_items.append(new_item)
        else:
            slim_items.append(item)
    out = dict(data)
    out["items"] = slim_items
    out["slim"] = True
    return out


@app.get("/api/snapshot")
async def ui_get_snapshot(request: Request, slim: bool = False):
    assert http_client is not None
    try:
        upstream = await http_client.get(f"{_get_daemon_url()}/api/snapshot")
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503,
            detail=f"底层 Swarm Daemon ({_get_daemon_url()}) 未启动或正在重连",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"获取快照失败：{exc}") from exc

    if upstream.status_code == 200:
        try:
            payload = upstream.json()
            if isinstance(payload, dict):
                enriched = _enrich_step_text_timestamps(payload)
                out_payload = _slim_snapshot_payload(enriched) if slim else enriched
                raw = json.dumps(
                    out_payload,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode("utf-8")
                return Response(
                    content=raw,
                    status_code=200,
                    media_type="application/json",
                    headers={"Cache-Control": "no-store"},
                )
        except Exception:
            pass

    resp_headers: dict[str, str] = {"Cache-Control": "no-store"}
    ct = upstream.headers.get("content-type")
    if ct:
        resp_headers["content-type"] = ct
    return Response(content=upstream.content, status_code=upstream.status_code, headers=resp_headers)


@app.post("/api/managed/{work_id}/wake")
async def wake_managed_proxy(work_id: str):
    """Proxy explicit wake to 3722, invoking optional plugin wake-conflict hooks on HTTP 409."""
    assert http_client is not None
    url = f"{_get_daemon_url()}/api/managed/{work_id}/wake"

    async def _post_wake() -> httpx.Response:
        try:
            return await http_client.post(url)
        except httpx.ConnectError:
            raise HTTPException(
                status_code=503,
                detail=f"底层 Swarm Daemon ({_get_daemon_url()}) 未启动或正在重连",
            )
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"代理到守护进程失败：{exc}") from exc

    upstream = await _post_wake()
    mgr = plugin_mgr
    if upstream.status_code == 409 and mgr is not None and mgr.has_wake_conflict_handlers():
        detail_txt = ""
        try:
            payload = upstream.json()
            if isinstance(payload, dict):
                detail_txt = str(payload.get("detail") or "")
        except Exception:
            detail_txt = upstream.text[:300]
        engine_hint = "codex" if "codex" in detail_txt.lower() else ""
        action = await asyncio.to_thread(
            mgr.run_wake_conflict_handlers,
            work_id,
            engine=engine_hint,
            detail=detail_txt,
        )
        if isinstance(action, dict):
            act = str(action.get("action") or "").strip().lower()
            if act == "reject":
                code = int(action.get("status_code") or 409)
                msg = str(action.get("detail") or detail_txt or "会话正忙，暂无法唤醒")
                return JSONResponse({"detail": msg}, status_code=code)
            if act == "retry" or action.get("released"):
                max_wait = max(0.2, min(float(action.get("max_wait_sec") or 3.0), 5.0))
                deadline = time.monotonic() + max_wait
                delay = 0.05
                while True:
                    upstream = await _post_wake()
                    if upstream.status_code != 409 or time.monotonic() >= deadline:
                        break
                    await asyncio.sleep(min(delay, max(0.02, deadline - time.monotonic())))
                    delay = min(delay * 2.0, 0.4)

    resp_headers: dict[str, str] = {}
    if "no-store" in str(upstream.headers.get("cache-control") or "").lower():
        resp_headers["Cache-Control"] = "no-store"
    ct = upstream.headers.get("content-type")
    if ct:
        resp_headers["content-type"] = ct
    return Response(content=upstream.content, status_code=upstream.status_code, headers=resp_headers)


# --- Transparent Proxy for all remaining /api/* and /daemon/* routes ---


@app.api_route("/api/{path:path}", methods=["GET", "POST", "PUT", "PATCH", "DELETE"])
@app.api_route("/daemon/{path:path}", methods=["GET", "POST"])
async def proxy_to_daemon(request: Request, path: str):
    assert http_client is not None
    target_path = request.url.path
    query = request.url.query
    url = f"{_get_daemon_url()}{target_path}" + (f"?{query}" if query else "")
    body = await request.body()
    headers = {}
    if "content-type" in request.headers:
        headers["content-type"] = request.headers["content-type"]

    try:
        upstream = await http_client.request(
            method=request.method,
            url=url,
            content=body if body else None,
            headers=headers,
        )
    except httpx.ConnectError:
        raise HTTPException(
            status_code=503,
            detail=f"底层 Swarm Daemon ({_get_daemon_url()}) 未启动或正在重连",
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"代理到守护进程失败：{exc}") from exc

    resp_headers = {}
    if "no-store" in str(upstream.headers.get("cache-control") or "").lower():
        resp_headers["Cache-Control"] = "no-store"
    ct = upstream.headers.get("content-type")
    if ct:
        resp_headers["content-type"] = ct
    return Response(content=upstream.content, status_code=upstream.status_code, headers=resp_headers)


def main() -> None:
    parser = argparse.ArgumentParser(description="Swarmunity Web UI 服务")
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    args = parser.parse_args()
    os.environ["ZHONGLING_UI_PORT"] = str(args.port)
    uvicorn.run(
        "zhongling.ui_server:app",
        host=args.host,
        port=args.port,
        timeout_graceful_shutdown=1,
        log_level="info",
    )


if __name__ == "__main__":
    main()
