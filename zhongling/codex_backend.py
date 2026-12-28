"""Native Codex App-Server Swarm Backend for Zhongling (钟灵).

Speaks official `codex app-server --stdio` JSON-RPC 2.0 to manage Codex threads
side-by-side with `agy acp` workers in Zhongling:
- Full-auto headless by default (`approvalPolicy="never"`, `sandbox="danger-full-access"`)
- Hidden console (`CREATE_NO_WINDOW`) on Windows — zero black popup windows
- Instant discovery of local `~/.codex` sessions via `thread/list` + `thread/read`
- Real-time streaming (`item/agentMessage/delta`, `item/reasoning/*`, `item/started|completed`)
- Native image attachment via `localImage` blocks, `turn/interrupt`, `thread/fork`, `thread/delete`
"""

from __future__ import annotations

import base64
import importlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import zhongling.codex_handoff as codex_handoff; importlib.reload(codex_handoff)

from .config import BASE_DIR, DATA_DIR, get_neutral_worker_cwd, image_ext_for_mime, sniff_image_mime
from .group_turns import GroupTurn, GroupTurnRequest, WorkerBusy
from .models import ChatMessage, DiscoveredSession, ManagedRecord, SwarmWorkerState
from .store import ManagedStore
from .uploads import format_files_prompt_block, resolve_session_files


DEFAULT_CODEX_EFFORTS: list[str] = ["low", "medium", "high", "xhigh"]

DEFAULT_CODEX_MODELS: list[dict[str, Any]] = [
    {"id": "gpt-6.3-astra", "name": "GPT-6.3 Astra", "efforts": list(DEFAULT_CODEX_EFFORTS), "default_effort": "medium"},
    {"id": "gpt-6.1-sol", "name": "GPT-6.1-Sol", "efforts": list(DEFAULT_CODEX_EFFORTS), "default_effort": "medium"},
    {"id": "gpt-5.2", "name": "GPT-5.2", "efforts": list(DEFAULT_CODEX_EFFORTS), "default_effort": "medium"},
]

DEFAULT_CODEX_MODES: list[dict[str, str]] = [
    {"id": "auto", "name": "全自动无沙箱 (Full Auto)"},
    {"id": "workspace-write", "name": "工作区写入 (Workspace)"},
    {"id": "read-only", "name": "只读模式 (Read Only)"},
]


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _epoch_to_iso(val: Any) -> str:
    try:
        ts = float(val)
        if ts > 1e12:  # ms -> s
            ts /= 1000.0
        if ts <= 0:
            return _utc_now_iso()
        return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except Exception:
        return _utc_now_iso()


def _find_windows_codex_app_resources() -> Path | None:
    """Locate the latest installed Microsoft Store OpenAI.Codex app/resources folder.

    Uses HKCU AppModel registry (instant <1ms, avoids WindowsApps dir-listing ACL).
    """
    if os.name != "nt":
        return None
    candidates: list[tuple[str, Path]] = []
    try:
        import winreg

        base_key = r"Software\Classes\Local Settings\Software\Microsoft\Windows\CurrentVersion\AppModel\Repository\Packages"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, base_key) as k:
            idx = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, idx)
                    idx += 1
                except OSError:
                    break
                if not sub.startswith("OpenAI.Codex_"):
                    continue
                try:
                    with winreg.OpenKey(k, sub) as sk:
                        root, _ = winreg.QueryValueEx(sk, "PackageRootFolder")
                    res = Path(str(root)) / "app" / "resources"
                    if (res / "codex.exe").is_file():
                        candidates.append((sub, res))
                except Exception:
                    continue
    except Exception:
        pass
    if candidates:
        candidates.sort(key=lambda pair: pair[0], reverse=True)
        return candidates[0][1]
    return None


def resolve_codex_runtime() -> tuple[str, list[str], dict[str, str]]:
    """Return (codex_exe, extra_cli_args, extra_env) with live cua_node/node_repl wiring.

    Automatically heals stale WindowsApps version paths in `~/.codex/config.toml` so
    native `computer-use` (`node_repl` + `@oai/sky`) works across Store auto-updates.
    """
    extra_args: list[str] = []
    extra_env: dict[str, str] = {}
    app_res = _find_windows_codex_app_resources()

    codex_exe = ""
    if app_res is not None:
        exe = app_res / "codex.exe"
        if exe.is_file():
            codex_exe = str(exe)
        cua_bin = app_res / "cua_node" / "bin"
        node_repl = cua_bin / "node_repl.exe"
        node_exe = cua_bin / "node.exe"
        node_mods = cua_bin / "node_modules"
        if node_repl.is_file() and node_exe.is_file() and node_mods.is_dir():
            codex_home = str(Path.home() / ".codex")
            trusted_paths = f"{codex_home};{node_mods}"
            # Override any stale WindowsApps version path inside ~/.codex/config.toml
            overrides = {
                "mcp_servers.node_repl.command": str(node_repl),
                "mcp_servers.node_repl.env.NODE_REPL_NODE_MODULE_DIRS": str(node_mods),
                "mcp_servers.node_repl.env.NODE_REPL_NODE_PATH": str(node_exe),
                "mcp_servers.node_repl.env.NODE_REPL_TRUSTED_CODE_PATHS": trusted_paths,
                "mcp_servers.node_repl.env.CODEX_CLI_PATH": codex_exe,
                # Headless app-server has no Electron Desktop named pipe; disable native pipe so @oai/sky uses direct local helper
                "mcp_servers.node_repl.env.SKY_CUA_NATIVE_PIPE": "0",
            }
            for k, v in overrides.items():
                extra_args.extend(["-c", f"{k}={json.dumps(v)}"])
            extra_env["PATH"] = f"{cua_bin};{app_res};{os.environ.get('PATH', '')}"
            extra_env["NODE_PATH"] = str(node_mods)

    if not codex_exe:
        for candidate in ("codex.CMD", "codex.cmd", "codex.exe", "codex"):
            found = shutil.which(candidate)
            if found:
                codex_exe = found
                break
    if not codex_exe:
        npm_cmd = Path.home() / "AppData" / "Roaming" / "npm" / "codex.CMD"
        codex_exe = str(npm_cmd) if npm_cmd.exists() else "codex"

    return codex_exe, extra_args, extra_env


def _find_codex_exe() -> str:
    return resolve_codex_runtime()[0]


def _mode_to_sandbox(mode: str) -> str:
    m = (mode or "auto").strip().lower()
    if m in ("read-only", "readonly", "plan"):
        return "read-only"
    if m in ("workspace-write", "accept-edits", "default"):
        return "workspace-write"
    return "danger-full-access"


def _mode_to_sandbox_policy(mode: str) -> dict[str, Any]:
    sb = _mode_to_sandbox(mode)
    if sb == "read-only":
        return {"type": "readOnly"}
    if sb == "workspace-write":
        return {"type": "workspaceWrite"}
    return {"type": "dangerFullAccess"}


def development_workspace(cwd: str, mode: str) -> Path:
    """Validate local approval scope for both the BFF and daemon. No path in errors."""
    if _mode_to_sandbox(mode) == "read-only":
        raise ValueError("只读会话无法执行开发任务")
    if not isinstance(cwd, str) or not cwd or cwd.startswith(("//", "\\\\")):
        raise ValueError("开发任务需要明确指定本机项目目录")
    path = Path(cwd)
    if not path.is_absolute() or ".." in path.parts or path.parent == path:
        raise ValueError("请使用本机项目的绝对路径，不能授权根目录")
    try:
        safe = path.resolve(strict=True) == path and path.is_dir()
        home = Path.home().resolve()
        protected = (BASE_DIR.resolve(), DATA_DIR.resolve())
    except (OSError, RuntimeError, ValueError):
        raise ValueError("本机项目目录不存在或无法访问") from None
    if not safe:
        raise ValueError("请使用实际项目目录，不能使用文件或目录链接")
    if path == home or path in home.parents:
        raise ValueError("请指定项目目录，不能授权整个用户目录")
    if any(path == root or path in root.parents or root in path.parents for root in protected):
        raise ValueError("开发目录不能与 Swarmunity 服务或数据目录重叠")
    return path


@dataclass
class _Development:
    turn: GroupTurn
    cwd: Path
    deadline: float
    proc: subprocess.Popen | None = None
    stop_requested: bool = False


def _start_project_process(cwd: Path, output: Path, model: str):
    # Use the same executable checks and environment allowlist as the isolated
    # assistant. Avoid the private app-server's thread, MCP and approval state.
    from .group_assistant import _CONFIG, _RUNTIME_ENV, _executable

    exe = _executable()
    if not exe or (model and not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9._:/-]{0,127}", model)):
        raise ValueError("独立 Codex 开发进程不可用")
    cmd = [*exe, "-a", "never"]
    for setting in (*_CONFIG, "sandbox_workspace_write.writable_roots=[]",
                    "sandbox_workspace_write.network_access=false",
                    "sandbox_workspace_write.exclude_tmpdir_env_var=true",
                    "sandbox_workspace_write.exclude_slash_tmp=true",
                    'shell_environment_policy.inherit="core"'):
        if not setting.startswith(("project_doc_max_bytes=", "features.apply_patch_freeform=")):
            cmd.extend(["-c", setting])
    cmd.extend(["exec", "--ephemeral", "--sandbox", "workspace-write", "--skip-git-repo-check",
                "--output-last-message", str(output)])
    if model:
        cmd.extend(["--model", model])
    return subprocess.Popen(
        [*cmd, "-"], cwd=str(cwd), env={k: v for k, v in os.environ.items() if k.upper() in _RUNTIME_ENV},
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _item_to_tool_title(item: dict[str, Any]) -> str:
    """
    Format a Codex tool description without shortening the command or query.

    :param item: dict, Codex tool event, e.g. {'type': 'webSearch', 'query': 'USD'}

    :return: str, full display text
    """
    # Preserve line breaks and indentation for the expanded view.
    itype = str(item.get("type") or "")
    if itype == "commandExecution":
        cmd = str(item.get("command") or "").strip()
        return f'执行命令: {cmd}' if cmd else '执行命令'

    if itype == "fileChange":
        changes = item.get("changes") or []
        if isinstance(changes, list) and changes:
            paths = [str(c.get("path") or "") for c in changes if isinstance(c, dict)]
            names = [Path(p).name for p in paths if p]
            if names:
                return f"修改文件: {', '.join(names)}"
        return "修改文件"
    if itype == "mcpToolCall":
        srv = str(item.get("server") or "")
        tool = str(item.get("tool") or "")
        return f"MCP: {srv}.{tool}" if srv else (tool or "MCP 工具")
    if itype == "webSearch":
        q = str(item.get("query") or "").strip()
        return f'搜索: {q}' if q else '网页搜索'
    if itype == "collabAgentToolCall":
        return f"子 Agent: {item.get('tool') or '协作'}"
    return itype or "工具调用"


def _tool_preview(message, item, tool_id, status):
    """
    Store full titles on their owning message and publish small previews.

    :param message: ChatMessage, owning assistant message, e.g. worker.streaming_message
    :param item: dict, Codex event, e.g. {'type': 'commandExecution', 'command': 'ls'}
    :param tool_id: str, Codex tool call ID, e.g. 'call_123'
    :param status: str, current tool state, e.g. 'in_progress'

    :return: dict, public metadata for the tool row
    """
    # Keep the compact status line and the tool list on the same source.
    title = _item_to_tool_title(item)
    preview = {'id': tool_id, 'title': title, 'status': status}
    if len(title) > 60:
        message.tool_details[tool_id] = title
        preview['has_detail'] = True
        preview['title'] = title[:60] + '…'
    else:
        message.tool_details.pop(tool_id, None)
    return preview


def _turns_to_messages(turns: list[dict[str, Any]], limit: int = 80) -> list[ChatMessage]:
    messages: list[ChatMessage] = []
    for turn in turns:
        if not isinstance(turn, dict):
            continue
        t_ts = _epoch_to_iso(turn.get("startedAt") or turn.get("completedAt") or 0)
        items = turn.get("items") or []
        cur_assistant: ChatMessage | None = None

        def _flush() -> None:
            nonlocal cur_assistant
            if cur_assistant is not None:
                if cur_assistant.text.strip() or cur_assistant.tools or cur_assistant.thinking.strip():
                    cur_assistant.text = cur_assistant.text.strip()
                    messages.append(cur_assistant)
                cur_assistant = None

        for it in items:
            if not isinstance(it, dict):
                continue
            itype = str(it.get("type") or "")
            it_ts = _epoch_to_iso(it.get("completedAtMs") or it.get("startedAtMs") or 0) if (it.get("startedAtMs") or it.get("completedAtMs")) else t_ts

            if itype == "userMessage":
                _flush()
                parts: list[str] = []
                images: list[dict[str, str]] = []
                for c in it.get("content") or []:
                    if not isinstance(c, dict):
                        continue
                    ct = c.get("type")
                    if ct == "text" and c.get("text"):
                        parts.append(str(c["text"]))
                    elif ct == "localImage" and c.get("path"):
                        p = Path(str(c["path"]))
                        if p.parent.name == "uploads" and p.exists():
                            images.append({"url": f"/api/uploads/{p.name}", "mime_type": "image/png", "name": p.name})
                        else:
                            parts.append(f"[图片: {p.name}]")
                    elif ct == "image" and c.get("url"):
                        images.append({"url": str(c["url"]), "mime_type": "image/png", "name": "图片"})
                txt = "\n".join(parts).strip()
                if txt or images:
                    messages.append(
                        ChatMessage(
                            id=str(it.get("id") or f"u-{len(messages)}"),
                            role="user",
                            text=txt,
                            images=images,
                            created_at=it_ts,
                        )
                    )
            elif itype == "agentMessage":
                if cur_assistant is None:
                    cur_assistant = ChatMessage(
                        id=str(it.get("id") or f"a-{len(messages)}"),
                        role="assistant",
                        text="",
                        created_at=it_ts,
                    )
                txt = str(it.get("text") or "").strip()
                if txt:
                    if cur_assistant.text:
                        cur_assistant.progress_logs.append(cur_assistant.text)
                    cur_assistant.text = txt
            elif itype == "reasoning":
                if cur_assistant is None:
                    cur_assistant = ChatMessage(
                        id=f"a-{len(messages)}",
                        role="assistant",
                        text="",
                        created_at=it_ts,
                    )
                summary = it.get("summary") or []
                content = it.get("content") or []
                r_parts: list[str] = []
                for chunk in summary if isinstance(summary, list) else [summary]:
                    if isinstance(chunk, str) and chunk.strip():
                        r_parts.append(chunk.strip())
                    elif isinstance(chunk, dict) and chunk.get("text"):
                        r_parts.append(str(chunk["text"]).strip())
                if not r_parts:
                    for chunk in content if isinstance(content, list) else [content]:
                        if isinstance(chunk, str) and chunk.strip():
                            r_parts.append(chunk.strip())
                if r_parts:
                    joined = "\n".join(r_parts)
                    cur_assistant.thinking = (cur_assistant.thinking + "\n" + joined).strip()
            elif itype in ("commandExecution", "fileChange", "mcpToolCall", "webSearch", "collabAgentToolCall"):
                if cur_assistant is None:
                    cur_assistant = ChatMessage(
                        id=f"a-{len(messages)}",
                        role="assistant",
                        text="",
                        created_at=it_ts,
                    )
                raw_st = str(it.get("status") or "completed").lower()
                st = "completed" if raw_st in ("completed", "succeeded", "ok") else ("failed" if raw_st in ("failed", "declined", "error") else "in_progress")
                # History and live events expose identical tool previews.
                tool_id = str(it.get('id') or uuid.uuid4().hex[:6])
                preview = _tool_preview(cur_assistant, it, tool_id, st)
                cur_assistant.tools.append(preview)

        _flush()
        err = turn.get("error")
        if isinstance(err, dict) and err.get("message"):
            messages.append(
                ChatMessage(
                    id=f"e-{len(messages)}",
                    role="error",
                    text=str(err["message"]),
                    created_at=t_ts,
                )
            )

    return messages[-limit:]


class _CodexWorkerRuntime:
    def __init__(self, thread_id: str, cwd: str, rec: ManagedRecord) -> None:
        self.session_id = thread_id
        self.cwd = cwd
        self.connected = False
        self.status: str = "hibernated"
        self.status_detail: str = "已休眠（发消息或点「⚡ 唤醒」自动热连接）"
        self.status_tool_id: str | None = None
        self.mode: str = rec.mode or "auto"
        self.model: str = rec.model or ""
        self.reasoning_effort: str | None = (rec.reasoning_effort or "").strip() or None
        self.auto_approve: bool = False if rec.guest_readonly else rec.auto_approve
        self.guest_readonly: bool = bool(rec.guest_readonly)
        self.auto_title: str = rec.title or ""
        self.last_active_at: str = rec.updated_at or _utc_now_iso()
        self.last_error: str | None = None
        self.used_tokens: int = 0
        self.context_size: int = 0
        self.pending_permission: dict[str, Any] | None = None
        self.active_turn_id: str | None = None
        self.group_turn: GroupTurn | None = None
        self.messages: list[ChatMessage] = []
        self.streaming_message: ChatMessage | None = None
        self.history_loaded: bool = False

    def to_state(self, models: list[dict[str, Any]], modes: list[dict[str, str]]) -> SwarmWorkerState:
        return SwarmWorkerState(
            session_id=self.session_id,
            engine="codex",
            cwd=self.cwd,
            connected=self.connected,
            status=self.status,  # type: ignore[arg-type]
            status_detail=self.status_detail,
            status_tool_id=(
                self.status_tool_id
                if self.streaming_message and self.status_detail.startswith('调用工具：')
                else None
            ),
            mode=self.mode,
            model=self.model,
            reasoning_effort=self.reasoning_effort,
            auto_approve=self.auto_approve,
            guest_readonly=self.guest_readonly,
            auto_title=self.auto_title,
            last_active_at=self.last_active_at,
            last_error=self.last_error,
            used_tokens=self.used_tokens,
            context_size=self.context_size,
            pending_permission=self.pending_permission,
            streaming_message=self.streaming_message.model_copy(deep=True) if self.streaming_message else None,
            available_models=models,
            available_modes=modes,
        )


class CodexSwarmBackend:
    """Persistent `codex app-server --stdio` backend for Zhongling."""

    def __init__(
        self,
        store: ManagedStore,
        on_update: Callable[[], None] | None = None,
        on_alert: Callable[[str, str, str, str], None] | None = None,
    ) -> None:
        self._store = store
        self._on_update = on_update
        self._on_alert = on_alert
        self._lock = threading.RLock()
        self._start_lock = threading.Lock()
        self._transitions: set[str] = set()
        self._stopping = False
        self._write_lock = threading.Lock()
        self._proc: subprocess.Popen[str] | None = None
        self._next_rpc_id = 1
        self._pending_rpc: dict[int, Future[dict[str, Any]]] = {}
        self._pending_perm_rpc: dict[str, tuple[int, str]] = {}  # perm_id -> (rpc_id, method)
        self._hibernated_msgs_cache: dict[str, tuple[float, list[ChatMessage]]] = {}
        self._workers: dict[str, _CodexWorkerRuntime] = {}
        self._development: dict[str, _Development] = {}
        self._initialized = False
        self._available_models: list[dict[str, Any]] = list(DEFAULT_CODEX_MODELS)
        self._available_modes: list[dict[str, str]] = list(DEFAULT_CODEX_MODES)
        self._last_stderr: list[str] = []
        self._last_notify_ts = 0.0

        # Pre-populate persisted managed Codex sessions in hibernated state (instant startup)
        for rec in self._store.list_managed():
            if rec.source_type == "codex":
                self._workers[rec.work_id] = _CodexWorkerRuntime(rec.work_id, rec.cwd, rec)

    def is_alive(self) -> bool:
        # Lock-free read so `/daemon/health` never blocks behind busy Codex lock holders.
        proc = self._proc
        return proc is not None and proc.poll() is None and bool(self._initialized)

    def get_pid(self) -> int | None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            return proc.pid
        return None

    def get_catalog(self) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
        with self._lock:
            return list(self._available_models), list(self._available_modes)

    def get_worker_state(self, session_id: str) -> SwarmWorkerState | None:
        with self._lock:
            w = self._workers.get(session_id)
            if w is None:
                return None
            state = w.to_state(list(self._available_models), list(self._available_modes))
            if session_id in self._development:
                state.status = "running"
                state.status_detail = "群聊开发中（独立 Codex 进程，已授权项目写入）"
            return state

    def get_last_previews(self, session_id: str) -> tuple[str, str, int]:
        with self._lock:
            w = self._workers.get(session_id)
            if w is None:
                return "", "", 0
            all_msgs = list(w.messages) + ([w.streaming_message] if w.streaming_message else [])
            last_u = ""
            last_a = ""
            for m in reversed(all_msgs):
                if m.role == "user" and not last_u:
                    last_u = m.text or (
                        f"[文件: {', '.join(str(f.get('name') or '附件') for f in m.files[:2])}]"
                        if m.files
                        else (f"[图片×{len(m.images)}]" if m.images else "")
                    )
                elif m.role in ("assistant", "error") and not last_a:
                    last_a = m.text or (m.tools[-1]["title"] if m.tools else "")
                if last_u and last_a:
                    break
            return last_u[:200], last_a[:320], len(all_msgs)

    def _notify(self, force: bool = False) -> None:
        if not self._on_update:
            return
        now = time.time()
        if not force and (now - self._last_notify_ts) < 0.12:
            return
        self._last_notify_ts = now
        try:
            self._on_update()
        except Exception:
            pass

    def ensure_started(self) -> None:
        with self._start_lock:
            with self._lock:
                if self._stopping:
                    raise RuntimeError('Codex 服务正在停止')
                if self._proc is not None and self._proc.poll() is None and self._initialized:
                    return
                self._start_process_locked()

            self._rpc_call(
                "initialize",
                {"clientInfo": {"name": "zhongling", "version": "0.3.0"}},
                timeout=20.0,
            )
            self._send_json({"jsonrpc": "2.0", "method": "initialized", "params": {}})
            with self._lock:
                self._initialized = True

            # Fetch real Codex model catalog once (including supportedReasoningEfforts)
            try:
                mres = self._rpc_call("model/list", {"limit": 50}, timeout=10.0)
                raw_models = mres.get("data") or []
                parsed: list[dict[str, Any]] = []
                for m in raw_models:
                    if not (isinstance(m, dict) and m.get("id") and not m.get("hidden")):
                        continue
                    efforts = [
                        str(e.get("reasoningEffort") or "").strip()
                        for e in (m.get("supportedReasoningEfforts") or [])
                        if isinstance(e, dict) and str(e.get("reasoningEffort") or "").strip()
                    ]
                    entry: dict[str, Any] = {
                        "id": str(m.get("id") or ""),
                        "name": str(m.get("displayName") or m.get("id") or ""),
                    }
                    if efforts:
                        entry["efforts"] = efforts
                    def_eff = str(m.get("defaultReasoningEffort") or "").strip()
                    if def_eff:
                        entry["default_effort"] = def_eff
                    if m.get("isDefault"):
                        entry["is_default"] = True
                    parsed.append(entry)
                if parsed:
                    with self._lock:
                        self._available_models = parsed
            except Exception:
                pass

        self._notify(force=True)

    def _start_process_locked(self) -> None:
        self._cleanup_process_locked()
        codex, extra_args, extra_env = resolve_codex_runtime()

        # Release the OS writer promptly after the last unsubscribe.
        args = [*extra_args, '-c', codex_handoff.UNLOAD_CONFIG]
        cmd = [codex, *args, 'app-server', '--stdio']

        env = os.environ.copy()
        env.update(extra_env)
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(get_neutral_worker_cwd()),
            env=env,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0,
        )

        # Both readers must retain the same process even if stdout closes first.
        self._proc = proc
        self._initialized = False
        threading.Thread(target=self._stdout_reader_loop, args=(proc,), daemon=True).start()
        threading.Thread(target=self._stderr_reader_loop, args=(proc,), daemon=True).start()

    def _cleanup_process_locked(self) -> None:
        proc = self._proc
        self._proc = None
        self._initialized = False
        for fut in self._pending_rpc.values():
            if not fut.done():
                fut.set_exception(RuntimeError("Codex app-server 连接已断开"))
        self._pending_rpc.clear()
        self._pending_perm_rpc.clear()
        for w in self._workers.values():
            if w.group_turn and w.group_turn.sent:
                w.group_turn.finish("unknown")
                w.group_turn = None
            w.active_turn_id = None
            w.connected = False
            if w.status == "running":
                w.status = "error"
                w.last_error = "Codex app-server 进程意外退出"
                w.status_detail = "进程中断，请重试发送"
            elif w.status != "hibernated":
                w.status = "hibernated"
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def shutdown(self) -> None:
        """
        Close our own stdio connection and let Codex release all its writers.

        :return: None
        """
        # Prevent catalog and history readers from restarting the server.
        with self._lock:
            self._stopping = True
            for wid in list(self._development):
                self._stop_development_locked(wid)
            proc = self._proc

        # EOF reaches the native server even through the npm launcher.
        if proc is not None and proc.stdin is not None:
            try:
                with self._write_lock:
                    proc.stdin.close()
                proc.wait(timeout=4.0)
            except (OSError, subprocess.TimeoutExpired):
                pass

        # Retain the existing cleanup fallback if graceful shutdown failed.
        with self._lock:
            if self._proc is proc:
                self._cleanup_process_locked()

    def _send_json(self, obj: dict[str, Any]) -> None:
        with self._lock:
            proc = self._proc
        if proc is None or proc.stdin is None or proc.poll() is not None:
            raise RuntimeError("Codex app-server 进程未启动")
        line = json.dumps(obj, ensure_ascii=False)
        with self._write_lock:
            proc.stdin.write(line + "\n")
            proc.stdin.flush()

    def _rpc_call(self, method: str, params: dict[str, Any], timeout: float = 30.0) -> dict[str, Any]:
        with self._lock:
            rpc_id = self._next_rpc_id
            self._next_rpc_id += 1
            fut: Future[dict[str, Any]] = Future()
            self._pending_rpc[rpc_id] = fut

        try:
            self._send_json({"jsonrpc": "2.0", "id": rpc_id, "method": method, "params": params})
            return fut.result(timeout=timeout)
        except Exception:
            with self._lock:
                self._pending_rpc.pop(rpc_id, None)
            raise

    def _stderr_reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stderr is not None
        for raw in proc.stderr:
            line = raw.strip()
            if not line:
                continue
            with self._lock:
                self._last_stderr.append(line[:400])
                if len(self._last_stderr) > 80:
                    self._last_stderr = self._last_stderr[-80:]

    def _stdout_reader_loop(self, proc: subprocess.Popen[str]) -> None:
        assert proc.stdout is not None
        try:
            for raw in proc.stdout:
                line = raw.strip()
                if not line or not line.startswith("{"):
                    continue
                try:
                    msg = json.loads(line)
                except json.JSONDecodeError:
                    continue
                self._dispatch_incoming(msg)
        finally:
            with self._lock:
                if self._proc is proc:
                    self._cleanup_process_locked()
            self._notify(force=True)

    def _dispatch_incoming(self, msg: dict[str, Any]) -> None:
        has_id = "id" in msg and msg["id"] is not None
        method = msg.get("method")

        if has_id and method is None:
            rpc_id = msg["id"]
            with self._lock:
                fut = self._pending_rpc.pop(rpc_id, None)
            if fut and not fut.done():
                if "error" in msg and msg["error"] is not None:
                    err = msg["error"]
                    emsg = err.get("message") if isinstance(err, dict) else str(err)
                    fut.set_exception(RuntimeError(f"Codex RPC Error: {emsg}"))
                else:
                    fut.set_result(msg.get("result") or {})
            return

        if has_id and method is not None:
            self._handle_server_request(msg["id"], str(method), msg.get("params") or {})
            return

        if method is not None:
            self._handle_notification(str(method), msg.get("params") or {})

    def _handle_server_request(self, rpc_id: Any, method: str, params: dict[str, Any]) -> None:
        tid = str(params.get("threadId") or params.get("conversationId") or "")
        with self._lock:
            w = self._workers.get(tid)
            guest_readonly = bool(w and w.guest_readonly)
            auto_approve = (w.auto_approve and not w.group_turn and not guest_readonly) if w else True

        approval_methods = (
            "item/commandExecution/requestApproval",
            "item/fileChange/requestApproval",
            "execCommandApproval",
            "applyPatchApproval",
        )
        if method in approval_methods:
            if guest_readonly:
                is_legacy = method in ("execCommandApproval", "applyPatchApproval")
                self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": "denied" if is_legacy else "decline"}})
                return
            if auto_approve:
                decision = "approved_for_session" if method in ("execCommandApproval", "applyPatchApproval") else "acceptForSession"
                self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": decision}})
                return

            perm_id = uuid.uuid4().hex[:10]
            title = str(params.get("command") or params.get("reason") or ("执行命令" if "Command" in method or "command" in method else "修改文件"))
            is_legacy = method in ("execCommandApproval", "applyPatchApproval")
            options = [
                {"option_id": "approved" if is_legacy else "accept", "name": "允许一次", "kind": "allow_once"},
                {"option_id": "approved_for_session" if is_legacy else "acceptForSession", "name": "本会话全部允许", "kind": "allow_always"},
                {"option_id": "denied" if is_legacy else "decline", "name": "拒绝", "kind": "reject_once"},
            ]
            with self._lock:
                self._pending_perm_rpc[perm_id] = (rpc_id, method)
                if w:
                    w.status = "waiting_permission"
                    w.status_detail = f"等待你批准：{title[:80]}"
                    w.pending_permission = {"perm_id": perm_id, "tool_title": title[:120], "options": options}
            self._notify(force=True)
            return

        if method == "item/tool/requestUserInput":
            raw_qs = params.get("questions") or []
            questions: list[dict[str, Any]] = []
            for idx, q in enumerate(raw_qs):
                if not isinstance(q, dict):
                    continue
                qid = str(q.get("id") or f"q{idx + 1}").strip()
                qtext = str(q.get("question") or "").strip()
                opts: list[dict[str, str]] = []
                for o in (q.get("options") or []):
                    if isinstance(o, dict):
                        lbl = str(o.get("label") or "").strip()
                        desc = str(o.get("description") or "").strip()
                        if lbl:
                            opts.append({"label": lbl, "description": desc})
                    elif str(o or "").strip():
                        opts.append({"label": str(o).strip(), "description": ""})
                if qtext:
                    questions.append(
                        {
                            "id": qid,
                            "header": str(q.get("header") or "").strip(),
                            "question": qtext,
                            "is_multi_select": bool(q.get("isMultiSelect") or q.get("is_multi_select")),
                            "is_other": bool(q.get("isOther", True)),
                            "is_secret": bool(q.get("isSecret", False)),
                            "options": opts,
                        }
                    )
            perm_id = uuid.uuid4().hex[:10]
            first_q = questions[0]["question"] if questions else "请回答问题"
            alert_title = ""
            with self._lock:
                self._pending_perm_rpc[perm_id] = (rpc_id, method)
                if w:
                    w.status = "waiting_permission"
                    w.status_detail = f"等待你选择：{first_q[:80]}"
                    w.pending_permission = {
                        "perm_id": perm_id,
                        "kind": "user_input",
                        "tool_title": first_q[:120],
                        "questions": questions,
                        "options": [],
                    }
                    rec = self._store.get(tid)
                    alert_title = (rec.title if rec else w.auto_title) or tid[:8]
            self._notify(force=True)
            if self._on_alert and alert_title:
                self._on_alert(tid, alert_title, "waiting_approval", f"等待你选择：{first_q[:60]}")
            return

        if method == "item/permissions/requestApproval":
            if guest_readonly:
                self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"permissions": {}, "scope": "turn"}})
                return
            if auto_approve:
                self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"permissions": params.get("permissions") or {}, "scope": "session"}})
                return

        if method == "mcpServer/elicitation/request":
            if guest_readonly:
                self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"action": "decline", "content": {}}})
                return
            if auto_approve:
                self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"action": "accept", "content": {}}})
                return

        self._send_json(
            {
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"Unsupported client method: {method}"},
            }
        )

    def resolve_permission(
        self,
        session_id: str,
        perm_id: str,
        option_id: str = "",
        answers: dict[str, list[str]] | None = None,
    ) -> bool:
        with self._lock:
            entry = self._pending_perm_rpc.pop(perm_id, None)
            w = self._workers.get(session_id)
            if w and w.pending_permission and w.pending_permission.get("perm_id") == perm_id:
                is_user_input = w.pending_permission.get("kind") == "user_input"
                w.pending_permission = None
                w.status = "running"
                w.status_detail = "已收到你的选择，继续执行中…" if is_user_input else "已批准，继续执行中…"
        if entry is None:
            return False
        rpc_id, method = entry
        if method == "item/tool/requestUserInput":
            formatted: dict[str, dict[str, list[str]]] = {}
            for qid, vals in (answers or {}).items():
                clean_vals = [str(v).strip() for v in (vals or []) if str(v).strip()]
                formatted[str(qid)] = {"answers": clean_vals}
            self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"answers": formatted}})
        else:
            self._send_json({"jsonrpc": "2.0", "id": rpc_id, "result": {"decision": option_id}})
        self._notify(force=True)
        return True

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        tid = str(params.get("threadId") or "")
        if not tid:
            th = params.get("thread")
            if isinstance(th, dict):
                tid = str(th.get("id") or "")
        if not tid:
            return

        should_force = False
        alert_payload: tuple[str, str, str, str] | None = None
        auto_queue_next: tuple[str, str] | None = None

        with self._lock:
            w = self._workers.get(tid)
            if w is None:
                return
            group = w.group_turn
            if group and method in ("turn/started", "turn/completed"):
                native_id = str((params.get("turn") or {}).get("id") or "")
                if not group.sent or not native_id or (w.active_turn_id and native_id != w.active_turn_id):
                    return
                if method == "turn/completed" and not w.active_turn_id:
                    return
            if group and method.startswith("item/"):
                if not w.active_turn_id or params.get("turnId") != w.active_turn_id:
                    return
            if not group and method.startswith("item/"):
                if not w.active_turn_id and w.status not in ("running", "waiting_permission"):
                    return
                if w.active_turn_id and params.get("turnId") and str(params.get("turnId")) != w.active_turn_id:
                    return
            now = _utc_now_iso()
            w.last_active_at = now

            if method == "thread/name/updated":
                name = str(params.get("threadName") or "").strip()
                if name:
                    w.auto_title = name
                    rec = self._store.get(tid)
                    if rec and (not rec.title or rec.title.startswith("会话 ") or rec.title in ("新会话", "Codex 会话")):
                        self._store.patch_record(tid, {"title": name})
                        should_force = True

            elif method == "thread/tokenUsage/updated":
                tu = params.get("tokenUsage") or {}
                last = tu.get("last") or tu.get("total") or {}
                if isinstance(last, dict):
                    tot = last.get("totalTokens")
                    if tot is not None:
                        w.used_tokens = int(tot)
                ctx_w = tu.get("modelContextWindow")
                if ctx_w:
                    w.context_size = int(ctx_w)

            elif method == "turn/started":
                turn = params.get("turn") or {}
                w.active_turn_id = str(turn.get("id") or "")
                w.status = "running"
                w.status_detail = "正在思考…"
                if w.streaming_message is None:
                    w.streaming_message = ChatMessage(
                        id=f"a-{uuid.uuid4().hex[:8]}",
                        role="assistant",
                        text="",
                        created_at=now,
                        streaming=True,
                    )
                should_force = True

            elif method == "item/agentMessage/delta":
                delta = str(params.get("delta") or "")
                if delta:
                    if w.streaming_message is None:
                        w.streaming_message = ChatMessage(
                            id=f"a-{uuid.uuid4().hex[:8]}",
                            role="assistant",
                            text="",
                            created_at=now,
                            streaming=True,
                        )
                    w.streaming_message.text += delta
                    w.status_detail = "正在流式回复中…"

            elif method in ("item/reasoning/summaryTextDelta", "item/reasoning/textDelta"):
                delta = str(params.get("delta") or "")
                if delta:
                    if w.streaming_message is None:
                        w.streaming_message = ChatMessage(
                            id=f"a-{uuid.uuid4().hex[:8]}",
                            role="assistant",
                            text="",
                            created_at=now,
                            streaming=True,
                        )
                    w.streaming_message.thinking += delta
                    w.status_detail = "正在推理思考中…"

            elif method in ("item/started", "item/completed"):
                it = params.get("item") or {}
                itype = str(it.get("type") or "")
                if group:
                    # Only the final completed item. UI streaming buffers also
                    # contain tool narration and are never used as room output.
                    if method == "item/started":
                        group.text = ""
                    elif itype == "agentMessage" and it.get("phase") in (None, "final_answer"):
                        group.text = str(it.get("text") or "")
                if itype == "agentMessage" and method == "item/completed":
                    full_text = str(it.get("text") or "").strip()
                    if full_text:
                        if w.streaming_message is None:
                            w.streaming_message = ChatMessage(
                                id=str(it.get("id") or f"a-{uuid.uuid4().hex[:8]}"),
                                role="assistant",
                                text=full_text,
                                created_at=now,
                                streaming=True,
                            )
                        elif not w.streaming_message.text.strip():
                            w.streaming_message.text = full_text
                elif itype in ("commandExecution", "fileChange", "mcpToolCall", "webSearch", "collabAgentToolCall"):
                    if w.streaming_message is None:
                        w.streaming_message = ChatMessage(
                            id=f"a-{uuid.uuid4().hex[:8]}",
                            role="assistant",
                            text="",
                            created_at=now,
                            streaming=True,
                        )
                    elif method == "item/started" and w.streaming_message.text.strip():
                        w.streaming_message.progress_logs.append(w.streaming_message.text.strip())
                        w.streaming_message.text = ""
                    tc_id = str(it.get("id") or uuid.uuid4().hex[:6])
                    raw_st = str(it.get("status") or ("in_progress" if method == "item/started" else "completed")).lower()
                    st = "completed" if raw_st in ("completed", "succeeded", "ok") else ("failed" if raw_st in ("failed", "declined", "error") else "in_progress")

                    # A status-only completion must preserve the command.
                    stream = w.streaming_message
                    matches = (t for t in stream.tools if t['id'] == tc_id)
                    existing = next(matches, None)
                    command = itype == 'commandExecution'
                    if existing and command and not it.get('command'):
                        existing['status'] = st
                        preview = existing
                    else:
                        preview = _tool_preview(stream, it, tc_id, st)
                        if existing:
                            existing.clear()
                            existing.update(preview)
                        else:
                            stream.tools.append(preview)

                    # Match the status bar to the exact event for parallel tools.
                    w.status_tool_id = tc_id if preview.get('has_detail') else None
                    w.status_detail = f"调用工具：{preview['title']}"
                    should_force = True

            elif method == "error":
                if not params.get("willRetry"):
                    if group:
                        if not w.active_turn_id or params.get("turnId") != w.active_turn_id:
                            return
                        group.finish("failed")
                        w.group_turn = None
                    err_obj = params.get("error") or {}
                    emsg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj or "Codex 执行出错")
                    w.last_error = emsg
                    w.status = "error"
                    w.status_detail = f"报错：{emsg[:80]}"
                    if w.streaming_message is not None:
                        if w.streaming_message.text.strip() or w.streaming_message.tools:
                            w.streaming_message.streaming = False
                            w.messages.append(w.streaming_message)
                        w.streaming_message = None
                    w.messages.append(
                        ChatMessage(id=f"e-{uuid.uuid4().hex[:8]}", role="error", text=emsg, created_at=now)
                    )
                    should_force = True

            elif method == "turn/completed":
                turn = params.get("turn") or {}
                t_status = str(turn.get("status") or ("failed" if group else "completed")).lower()
                if group:
                    outcome = {"completed": "done", "interrupted": "cancelled"}.get(t_status, "failed")
                    if not group.native_id:
                        # The RPC reader can complete a short turn before the
                        # sending thread gets scheduled to verify turn/start.
                        group.early_completion = (native_id, outcome)
                    else:
                        group.finish(outcome, group.text)
                    w.group_turn = None
                w.active_turn_id = None
                w.pending_permission = None
                if w.streaming_message is not None:
                    w.streaming_message.streaming = False
                    if w.streaming_message.text.strip() or w.streaming_message.tools or w.streaming_message.thinking.strip():
                        w.messages.append(w.streaming_message)
                    w.streaming_message = None

                rec = self._store.get(tid)
                rec_title = (rec.title if rec else w.auto_title) or tid[:8]

                if t_status == "failed":
                    err_obj = turn.get("error") or {}
                    emsg = str(err_obj.get("message") if isinstance(err_obj, dict) else err_obj or "执行失败")
                    w.status = "error"
                    w.last_error = emsg
                    w.status_detail = f"报错：{emsg[:80]}"
                    w.messages.append(
                        ChatMessage(id=f"e-{uuid.uuid4().hex[:8]}", role="error", text=emsg, created_at=now)
                    )
                    self._store.revert_ready_ideas_to_draft(tid)
                    alert_payload = (tid, rec_title, "error", "Codex 执行报错，需要查看")
                elif t_status == "interrupted":
                    w.status = "idle"
                    w.status_detail = "已打断，等你下一步输入"
                    self._store.revert_ready_ideas_to_draft(tid)
                else:
                    w.status = "idle"
                    w.status_detail = "已回复完成，等你下一步输入"
                    if rec:
                        next_ready = next((i for i in rec.ideas if i.status == "ready"), None)
                        if next_ready:
                            auto_queue_next = (
                                next_ready.id,
                                next_ready.text,
                                list(next_ready.images or []),
                                list(next_ready.files or []),
                            )
                    if not auto_queue_next:
                        alert_payload = (tid, rec_title, "waiting_input", "Codex 已回复完成，等你下一步输入")
                should_force = True

        self._notify(force=should_force)

        if auto_queue_next:
            idea_id, idea_text, idea_images, idea_files = auto_queue_next
            try:
                self.send_prompt(tid, idea_text, idea_id=idea_id, images=idea_images, files=idea_files)
            except Exception:
                pass
        elif alert_payload and self._on_alert:
            try:
                self._on_alert(*alert_payload)
            except Exception:
                pass

    # --- Discovery & History ---

    def discover_sessions(
        self,
        managed_ids: set[str],
        limit: int = 40,
        hidden_ids: set[str] | None = None,
    ) -> list[DiscoveredSession]:
        try:
            self.ensure_started()
            # Fetch slightly extra so filtering out internal assistant threads still fills `limit`
            res = self._rpc_call("thread/list", {"limit": min(100, int(limit) + 20)}, timeout=15.0)
        except Exception:
            return []

        hidden = hidden_ids or set()
        out: list[DiscoveredSession] = []
        for th in res.get("data") or []:
            if not isinstance(th, dict) or not th.get("id"):
                continue
            tid = str(th["id"])
            if tid in hidden:
                continue
            name = str(th.get("name") or "").strip()
            preview = str(th.get("preview") or "").strip().replace("\n", " ")
            if (
                "[ZHONGLING_ASSISTANT_BOOTSTRAP]" in preview
                or "[ZHONGLING_VOICE_CALL]" in preview
                or "[ZHONGLING_ASSISTANT_BOOTSTRAP]" in name
                or "[ZHONGLING_VOICE_CALL]" in name
            ):
                continue
            title = name or (preview[:42] if preview else f"Codex {tid[:8]}")
            cwd = str(th.get("cwd") or "")
            updated_iso = _epoch_to_iso(th.get("updatedAt") or th.get("createdAt") or 0)
            st_obj = th.get("status") or {}
            st_type = str(st_obj.get("type") or "") if isinstance(st_obj, dict) else ""
            out.append(
                DiscoveredSession(
                    session_id=tid,
                    engine="codex",
                    title=title,
                    project=(Path(cwd).name if cwd else "") or "未归类",
                    cwd=cwd,
                    updated_at=updated_iso,
                    step_count=0,
                    preview=preview[:160],
                    already_managed=tid in managed_ids,
                    external_active=(st_type == "active"),
                )
            )
            if len(out) >= int(limit):
                break
        return out

    def get_tool_detail(self, session_id, tool_id):
        """
        Look up an expanded command without waking or loading any session.

        :param session_id: str, managed session identifier, e.g. 'session-a'
        :param tool_id: str, requested tool call identifier, e.g. 'call_123'

        :return: str or None, full title if this session owns the tool call
        """
        # A tool may finish between painting its status and the user's click.
        with self._lock:
            worker = self._workers.get(session_id)
            if worker is None:
                return None

            current = worker.streaming_message
            if current and tool_id in current.tool_details:
                return current.tool_details[tool_id]

            for message in reversed(worker.messages):
                if tool_id in message.tool_details:
                    return message.tool_details[tool_id]
        return None

    def get_messages(self, session_id: str) -> list[ChatMessage]:
        with self._lock:
            w = self._workers.get(session_id)
            if w is not None and (w.history_loaded or w.messages or w.streaming_message):
                msgs = [m.model_copy(deep=True) for m in w.messages]
                if w.streaming_message is not None:
                    msgs.append(w.streaming_message.model_copy(deep=True))
                return msgs
            cached = self._hibernated_msgs_cache.get(session_id)
            if cached is not None and (time.monotonic() - cached[0]) < 60.0:
                return [m.model_copy(deep=True) for m in cached[1]]

        # Lazy-hydrate history from `thread/read`
        try:
            self.ensure_started()
            res = self._rpc_call("thread/read", {"threadId": session_id, "includeTurns": True}, timeout=20.0)
            th = res.get("thread") or {}
            turns = th.get("turns") or []
            msgs = _turns_to_messages(turns)
            with self._lock:
                self._hibernated_msgs_cache[session_id] = (time.monotonic(), [m.model_copy(deep=True) for m in msgs])
                if len(self._hibernated_msgs_cache) > 48:
                    oldest_sid = min(self._hibernated_msgs_cache, key=lambda k: self._hibernated_msgs_cache[k][0])
                    self._hibernated_msgs_cache.pop(oldest_sid, None)
                w = self._workers.get(session_id)
                if w is not None:
                    if not w.messages:
                        w.messages = msgs
                    w.history_loaded = True
                    res_msgs = [m.model_copy(deep=True) for m in w.messages]
                    if w.streaming_message is not None:
                        res_msgs.append(w.streaming_message.model_copy(deep=True))
                    return res_msgs
            return msgs
        except Exception:
            return []

    def preview_session(self, session_id: str, limit: int = 30) -> dict[str, Any]:
        """Read-only inspection of ANY Codex thread (managed or unmanaged) via `thread/read`."""
        self.ensure_started()
        res = self._rpc_call("thread/read", {"threadId": session_id, "includeTurns": True}, timeout=20.0)
        th = res.get("thread") or {}
        if not th:
            raise FileNotFoundError(f"未找到 Codex 会话：{session_id}")
        turns = th.get("turns") or []
        msgs = _turns_to_messages(turns, limit=max(limit, 80))
        cwd = str(th.get("cwd") or "")
        project = (Path(cwd).name if cwd else "") or "未归类"
        first_u = next((m.text for m in msgs if m.role == "user" and m.text), "")
        last_a = next((m.text for m in reversed(msgs) if m.role == "assistant" and m.text), "")
        name = str(th.get("name") or "").strip()
        preview = str(th.get("preview") or "").strip().replace("\n", " ")
        title = name or (preview[:48] if preview else f"Codex {session_id[:8]}")
        sliced = msgs[-limit:] if limit > 0 else msgs
        return {
            "session_id": session_id,
            "engine": "codex",
            "title": title,
            "project": project,
            "cwd": cwd,
            "is_subagent": False,
            "step_count": len(turns),
            "message_count": len(msgs),
            "first_user": first_u[:500],
            "last_assistant": last_a[:800],
            "messages": [m.model_dump() for m in sliced],
        }

    # --- Lifecycle Operations ---

    def _save_uploaded_images(self, images: list[dict[str, str]]) -> tuple[list[dict[str, str]], list[dict[str, Any]]]:
        uploads_dir = DATA_DIR / "uploads"
        uploads_dir.mkdir(parents=True, exist_ok=True)
        ui_refs: list[dict[str, str]] = []
        codex_blocks: list[dict[str, Any]] = []
        for idx, img in enumerate(images):
            mime = str(img.get("mime_type") or "image/png").strip() or "image/png"
            existing_url = str(img.get("url") or "").strip()
            if existing_url.startswith("/api/uploads/"):
                fname = existing_url[len("/api/uploads/"):]
                if fname and "/" not in fname and "\\" not in fname and ".." not in fname:
                    fpath = uploads_dir / fname
                    if fpath.is_file():
                        try:
                            real_mime = sniff_image_mime(fpath.read_bytes(), mime)
                        except Exception:
                            real_mime = mime
                        name = str(img.get("name") or fname)
                        ui_refs.append({"url": f"/api/uploads/{fname}", "mime_type": real_mime, "name": name})
                        codex_blocks.append({"type": "localImage", "path": str(fpath.resolve())})
                        continue
            raw_b64 = str(img.get("data") or "").strip()
            if "," in raw_b64 and raw_b64.startswith("data:"):
                raw_b64 = raw_b64.split(",", 1)[1]
            if not raw_b64:
                continue
            try:
                raw_bytes = base64.b64decode(raw_b64)
            except Exception:
                continue
            real_mime = sniff_image_mime(raw_bytes, mime)
            ext = image_ext_for_mime(real_mime)
            fname = f"img-{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}{ext}"
            fpath = uploads_dir / fname
            try:
                fpath.write_bytes(raw_bytes)
            except Exception:
                continue
            name = str(img.get("name") or f"图片{idx + 1}{ext}")
            ui_refs.append({"url": f"/api/uploads/{fname}", "mime_type": real_mime, "name": name})
            codex_blocks.append({"type": "localImage", "path": str(fpath.resolve())})
        return ui_refs, codex_blocks

    def create_fresh_managed(
        self,
        cwd: str,
        title: str = "",
        project: str = "",
        initial_prompt: str = "",
        mode: str = "auto",
        model: str = "",
        auto_approve: bool = True,
        reasoning_effort: str | None = None,
    ) -> ManagedRecord:
        run_cwd = cwd.strip() if cwd.strip() else str(Path.home())
        if not Path(run_cwd).is_dir():
            raise ValueError(f"工作目录不存在：{run_cwd}")

        self.ensure_started()
        params: dict[str, Any] = {
            "cwd": run_cwd,
            "approvalPolicy": "on-request",
            "sandbox": _mode_to_sandbox(mode),
        }
        if model and model.strip():
            params["model"] = model.strip()

        res = self._rpc_call("thread/start", params, timeout=30.0)
        th = res.get("thread") or {}
        tid = str(th.get("id") or "")
        if not tid:
            raise RuntimeError("Codex thread/start 未返回 thread.id")

        clean_effort = (reasoning_effort or "").strip() or None
        rec = self._store.register_managed(
            work_id=tid,
            cwd=run_cwd,
            title=title.strip() or f"Codex · {Path(run_cwd).name}",
            project=project.strip(),
            mode=mode or "auto",
            model=model.strip() or str(res.get("model") or ""),
            reasoning_effort=clean_effort,
            auto_approve=auto_approve,
            source_type="codex",
        )
        w = _CodexWorkerRuntime(tid, run_cwd, rec)
        w.connected = True
        w.history_loaded = True
        w.status = "idle"
        w.status_detail = "Codex 已就绪（全自动无头），直接发消息即可"
        with self._lock:
            self._workers[tid] = w

        self._store.log_journal(f"[Codex] 新建托管会话 {tid[:8]} ({run_cwd})")
        self._notify(force=True)

        if initial_prompt.strip():
            self.send_prompt(
                tid,
                initial_prompt.strip(),
                mode=mode,
                model=model,
                auto_approve=auto_approve,
                reasoning_effort=clean_effort,
            )
        return self._store.get(tid) or rec

    def adopt_existing_managed(
        self,
        session_id: str,
        cwd: str = "",
        title: str = "",
        project: str = "",
        auto_approve: bool = True,
        mode: str = "auto",
    ) -> ManagedRecord:
        self.ensure_started()
        params: dict[str, Any] = {
            "threadId": session_id,
            "approvalPolicy": "on-request",
            "sandbox": _mode_to_sandbox(mode),
        }
        if cwd and Path(cwd.strip()).is_dir():
            params["cwd"] = cwd.strip()

        res = self._rpc_call("thread/resume", params, timeout=30.0)
        th = res.get("thread") or {}
        run_cwd = str(th.get("cwd") or cwd or Path.home())
        th_name = str(th.get("name") or "").strip()
        th_preview = str(th.get("preview") or "").strip().replace("\n", " ")
        final_title = title.strip() or th_name or (th_preview[:40] if th_preview else f"Codex {session_id[:8]}")

        rec = self._store.register_managed(
            work_id=session_id,
            cwd=run_cwd,
            title=final_title,
            project=project.strip(),
            mode=mode or "auto",
            model=str(res.get("model") or ""),
            auto_approve=auto_approve,
            source_type="codex",
        )
        w = _CodexWorkerRuntime(session_id, run_cwd, rec)
        w.connected = True
        w.status = "idle"
        w.status_detail = "已接管并热连接，可以直接继续聊"
        turns = th.get("turns") or []
        if turns:
            w.messages = _turns_to_messages(turns)
            w.history_loaded = True
        with self._lock:
            self._workers[session_id] = w

        self._store.log_journal(f"[Codex] 接管历史会话 {session_id[:8]} ({run_cwd})")
        self._notify(force=True)
        return self._store.get(session_id) or rec

    def fork_existing_managed(
        self,
        session_id: str,
        cwd: str = "",
        title: str = "",
        project: str = "",
        auto_approve: bool = True,
        mode: str = "auto",
        *,
        guest_readonly: bool = False,
    ) -> ManagedRecord:
        self.ensure_started()
        eff_mode = "read-only" if guest_readonly else (mode or "auto")
        params: dict[str, Any] = {
            "threadId": session_id,
            "approvalPolicy": "on-request",
            "sandbox": _mode_to_sandbox(eff_mode),
        }
        if cwd and Path(cwd.strip()).is_dir():
            params["cwd"] = cwd.strip()

        res = self._rpc_call("thread/fork", params, timeout=30.0)
        th = res.get("thread") or {}
        new_tid = str(th.get("id") or "")
        if not new_tid:
            raise RuntimeError("Codex thread/fork 未返回新的 thread.id")

        run_cwd = str(th.get("cwd") or cwd or Path.home())
        fork_title = (
            title.strip()
            if (guest_readonly and title.strip())
            else (f"{title.strip()} (Fork)" if title.strip() else f"Codex Fork {session_id[:8]}")
        )
        rec = self._store.register_managed(
            work_id=new_tid,
            cwd=run_cwd,
            title=fork_title,
            project=project.strip(),
            mode=eff_mode,
            model=str(res.get("model") or ""),
            auto_approve=False if guest_readonly else auto_approve,
            guest_readonly=guest_readonly,
            source_type="codex",
        )
        w = _CodexWorkerRuntime(new_tid, run_cwd, rec)
        w.connected = True
        w.status = "idle"
        w.status_detail = f"已从 {session_id[:8]} 分叉独立 Codex 会话"
        turns = th.get("turns") or []
        if turns:
            w.messages = _turns_to_messages(turns)
            w.history_loaded = True
        with self._lock:
            self._workers[new_tid] = w

        self._store.log_journal(f"[Codex] 从 {session_id[:8]} Fork 出 {new_tid[:8]} ({run_cwd})")
        self._notify(force=True)
        return self._store.get(new_tid) or rec

    def _resume_for_wake(self, params):
        """
        Transfer one idle writer only after an explicit wake conflicts.

        :param params: dict, resume options, e.g. {'threadId': 'abc'}

        :return: dict, original resume response including current history
        """
        # Ordinary wakes never contact the desktop. Match the exact thread.
        thread_id = params['threadId']
        conflict = f'thread {thread_id} already has an active writer'
        try:
            return self._rpc_call('thread/resume', params, timeout=30.0)
        except RuntimeError as exc:
            if str(exc) != 'Codex RPC Error: ' + conflict:
                raise

        # Ask the owner once. An active or unknown owner must keep control.
        outcome = codex_handoff.request_release(thread_id)
        if outcome == 'busy':
            raise WorkerBusy('Codex 正在执行或等待确认，请等当前任务结束后再唤醒')
        if outcome == 'missing':
            raise WorkerBusy('该会话由其他 Codex 进程占用，桌面端无法交还')
        if outcome != 'released':
            raise WorkerBusy('无法确认持锁端空闲，请检查 Codex 桌面端的会话交接服务')

        # Unloading completes asynchronously even with a zero idle delay.
        deadline = time.monotonic() + 3.0
        delay = 0.04
        while True:
            try:
                return self._rpc_call('thread/resume', params, timeout=30.0)
            except RuntimeError as exc:
                if str(exc) != 'Codex RPC Error: ' + conflict:
                    raise
                if time.monotonic() >= deadline:
                    raise WorkerBusy('会话仍被占用，请稍后重新唤醒') from exc

                time.sleep(delay)
                delay = min(delay * 2, 0.4)

    def _ensure_worker_connected(
        self, session_id: str, *, takeover: bool = False
    ) -> _CodexWorkerRuntime:
        """
        Load the managed worker, optionally asking an idle desktop to yield.

        :param session_id: str, managed thread identifier, e.g. 'abc'
        :param takeover: bool, permit explicit handoff on conflict, e.g. True

        :return: _CodexWorkerRuntime, connected worker
        """
        rec = self._store.get(session_id)
        if rec is None:
            raise ValueError("该 Codex 会话尚未加入 Swarmunity 管理列表")
        with self._lock:
            w = self._workers.get(session_id)
            if w is None:
                w = _CodexWorkerRuntime(session_id, rec.cwd, rec)
                self._workers[session_id] = w
            if w.connected and self.is_alive():
                return w

        self.ensure_started()
        params: dict[str, Any] = {
            "threadId": session_id,
            "approvalPolicy": "on-request",
            "sandbox": _mode_to_sandbox(w.mode),
        }
        if w.cwd and Path(w.cwd).is_dir():
            params["cwd"] = w.cwd

        # Implicit sends and background work cannot take over a desktop.
        if takeover:
            res = self._resume_for_wake(params)
        else:
            res = self._rpc_call('thread/resume', params, timeout=30.0)

        th = res.get('thread') or {}
        turns = th.get('turns') or []
        with self._lock:
            if self._stopping:
                raise RuntimeError('Codex 服务正在停止')
            self._hibernated_msgs_cache.pop(session_id, None)
            w.connected = True
            if w.status != "running":
                w.status = "idle"
            if turns and (takeover or not w.history_loaded):
                loaded_msgs = _turns_to_messages(turns)

                # Only implicit sends have new input queued before resume.
                if not takeover:
                    pending_local = [
                        m for m in w.messages
                        if m.role == 'user' and str(m.id or '').startswith('u-')
                    ]
                    tail_user_texts = {m.text.strip() for m in loaded_msgs[-3:] if m.role == "user"}
                    for lm in pending_local:
                        if lm.text.strip() not in tail_user_texts or lm.images or lm.files:
                            loaded_msgs.append(lm)
                w.messages = loaded_msgs
                w.history_loaded = True
            if res.get("model") and not w.model:
                w.model = str(res["model"])
        return w

    def wake_worker(self, session_id: str) -> SwarmWorkerState:
        """
        Reserve a single worker while the desktop handoff is in progress.

        :param session_id: str, managed thread identifier, e.g. 'abc'

        :return: SwarmWorkerState, worker snapshot after resume
        """
        # A second click must not unsubscribe a newly acquired thread.
        with self._lock:
            if session_id in self._transitions:
                raise WorkerBusy('会话正在交接，请稍后重试')
            self._transitions.add(session_id)

        try:
            return self._wake_reserved(session_id)
        finally:
            with self._lock:
                self._transitions.discard(session_id)

    def _wake_reserved(self, session_id):
        """
        Refresh the worker state after a user-initiated resume.

        :param session_id: str, reserved thread identifier, e.g. 'abc'

        :return: SwarmWorkerState, connected or already running worker
        """
        # Preserve running tasks and outstanding approval requests.
        with self._lock:
            if session_id in self._development:
                raise WorkerBusy("群聊开发任务执行中")
            w = self._workers.get(session_id)
            if w and w.status in ('running', 'waiting_permission'):
                return w.to_state(list(self._available_models), list(self._available_modes))
            if w is not None and not (w.connected and self.is_alive()):
                w.status_detail = "正在唤醒休眠 Codex Worker…"
                w.last_error = None
        self._notify(force=True)
        try:
            w = self._ensure_worker_connected(session_id, takeover=True)
        except Exception as exc:
            with self._lock:
                cur = self._workers.get(session_id)
                if cur is not None and cur.status != "running":
                    cur.connected = False
                    cur.status = "hibernated"
                    cur.last_error = str(exc)
                    cur.status_detail = f"唤醒失败：{str(exc)[:80]}"
            self._notify(force=True)
            raise
        with self._lock:
            if w.status != "running":
                w.status = "idle"
                w.status_detail = "Codex 已热唤醒，等你下一步输入"
                w.last_active_at = _utc_now_iso()
            st = w.to_state(list(self._available_models), list(self._available_modes))
        self._notify(force=True)
        return st

    def send_prompt(
        self,
        session_id: str,
        prompt: str = "",
        mode: str | None = None,
        model: str | None = None,
        idea_id: str | None = None,
        auto_approve: bool | None = None,
        images: list[dict[str, str]] | None = None,
        files: list[dict[str, Any]] | None = None,
        *,
        reasoning_effort: str | None = None,
        group_turn: GroupTurn | None = None,
    ) -> SwarmWorkerState:
        clean_prompt = (prompt or "").strip()
        with self._lock:
            self._hibernated_msgs_cache.pop(session_id, None)
        ui_images, codex_image_blocks = ([], []) if group_turn else self._save_uploaded_images(images or [])
        ui_files, resolved_files = ([], []) if group_turn else resolve_session_files(files, uploads_dir=DATA_DIR / "uploads")
        if not clean_prompt and not (codex_image_blocks or (group_turn and images)) and not ui_files:
            raise ValueError("请输入文字、粘贴图片或附带至少一个文件")

        rec = self._store.get(session_id)
        if rec is None:
            raise ValueError("该 Codex 会话尚未加入 Swarmunity 管理列表")

        now = _utc_now_iso()
        input_blocks: list[dict[str, Any]] = []
        file_prompt_block = format_files_prompt_block(resolved_files)
        text_parts: list[str] = []
        if file_prompt_block:
            text_parts.append(file_prompt_block)
        if clean_prompt:
            text_parts.append(clean_prompt)
        elif file_prompt_block and not (codex_image_blocks or (group_turn and images)):
            text_parts.append("请查看并处理以上附带的本地文件。")
        if text_parts:
            input_blocks.append({"type": "text", "text": "\n\n".join(text_parts)})

        if group_turn and (group_turn.engine != "codex" or rec.source_type != group_turn.engine):
            raise ValueError("群聊授权的引擎已变更")
        with self._lock:
            w = self._workers.get(session_id)
            if w is None:
                w = _CodexWorkerRuntime(session_id, rec.cwd, rec)
                self._workers[session_id] = w
            if session_id in self._transitions:
                raise WorkerBusy('会话正在交接，请稍后重试')
            if session_id in self._development or w.status in ("running", "waiting_permission") or w.group_turn:
                raise WorkerBusy("当前轮次还在执行中，请等它说完或先点「打断」")
            # Busy attempts are retried. Persist only once the worker accepts
            # this validated batch and never submit a partial visual prompt.
            if group_turn and images:
                if any("url" in image for image in images):
                    raise ValueError("群聊图片仅接受本轮上传的数据")
                ui_images, codex_image_blocks = self._save_uploaded_images(images)
                if len(codex_image_blocks) != len(images):
                    raise ValueError("群聊图片未能完整保存")
            input_blocks.extend(codex_image_blocks)
            w.group_turn = group_turn
            w.active_turn_id = None
            if auto_approve is not None:
                w.auto_approve = auto_approve
            if mode:
                w.mode = mode
            if model is not None and model.strip():
                w.model = model.strip()
            if reasoning_effort is not None:
                w.reasoning_effort = reasoning_effort.strip() or None
            eff_effort = w.reasoning_effort
            needs_wake = not (w.connected and self.is_alive())
            w.status = "running"
            w.status_detail = "正在唤醒休眠 Codex Worker…" if needs_wake else "Codex 正在思考…"
            w.last_error = None
            w.last_active_at = now
            w.messages.append(
                ChatMessage(
                    id=f"u-{uuid.uuid4().hex[:8]}",
                    role="user",
                    text=clean_prompt,
                    images=ui_images,
                    files=ui_files,
                    created_at=now,
                )
            )
            w.streaming_message = ChatMessage(
                id=f"a-{uuid.uuid4().hex[:8]}",
                role="assistant",
                text="",
                created_at=now,
                streaming=True,
            )
            st = w.to_state(list(self._available_models), list(self._available_modes))

        if idea_id:
            self._store.update_idea(session_id, idea_id, status="sent")
        if not group_turn:
            self._store.patch_record(
                session_id,
                {
                    "mode": w.mode,
                    "model": w.model,
                    "reasoning_effort": w.reasoning_effort or "",
                    "auto_approve": w.auto_approve,
                },
            )
        self._notify(force=True)

        threading.Thread(
            target=self._run_turn_start,
            args=(session_id, input_blocks, w.mode, w.model, w.auto_approve, group_turn, eff_effort),
            daemon=True,
        ).start()
        return st

    def _run_turn_start(
        self,
        session_id: str,
        input_blocks: list[dict[str, Any]],
        mode: str,
        model: str,
        auto_approve: bool,
        group_turn: GroupTurn | None = None,
        reasoning_effort: str | None = None,
    ) -> None:
        try:
            with self._lock:
                w = self._workers.get(session_id)
                needs_wake = w is None or not (w.connected and self.is_alive())
            if needs_wake:
                w = self._ensure_worker_connected(session_id)
                with self._lock:
                    if w.group_turn is not group_turn:
                        return
                    w.status = "running"
                    w.status_detail = "已唤醒，Codex 正在思考…"
                self._notify(force=True)
            if w is None:
                if group_turn:
                    group_turn.finish("failed")
                return

            params: dict[str, Any] = {
                "threadId": session_id,
                "input": input_blocks,
                "approvalPolicy": "never" if group_turn else "on-request",
                "sandboxPolicy": _mode_to_sandbox_policy("read-only" if (group_turn or w.guest_readonly) else mode),
            }
            if model and model.strip():
                params["model"] = model.strip()
            if not group_turn and reasoning_effort and reasoning_effort.strip():
                params["effort"] = reasoning_effort.strip()
            if w.cwd and Path(w.cwd).is_dir():
                params["cwd"] = w.cwd

            if group_turn:
                with self._lock:
                    if w.group_turn is not group_turn:
                        group_turn.finish("failed")
                        return
                    if group_turn.state == "cancelled":
                        w.group_turn = None
                        w.streaming_message = None
                        w.status = "idle"
                        w.status_detail = "群聊投递已撤销"
                        return
                    group_turn.sent = True
            res = self._rpc_call("turn/start", params, timeout=45.0)
            turn = res.get("turn") or {}
            with self._lock:
                if group_turn:
                    native_id = str(turn.get("id") or "")
                    if group_turn.early_completion:
                        completed_id, outcome = group_turn.early_completion
                        group_turn.finish(outcome if completed_id == native_id else "failed", group_turn.text)
                        return
                    if w.group_turn is not group_turn:
                        return
                    if not native_id or (w.active_turn_id and native_id != w.active_turn_id):
                        raise ValueError("Codex 返回的轮次标识与当前任务不符")
                    group_turn.native_id = native_id
                if w.group_turn is group_turn and turn.get("id") and w.status in ("running", "waiting_permission"):
                    w.active_turn_id = str(turn["id"])
        except Exception as exc:
            now = _utc_now_iso()
            with self._lock:
                w = self._workers.get(session_id)
                if group_turn:
                    group_turn.finish("unknown" if isinstance(exc, TimeoutError) else "failed")
                if not w or w.group_turn is not group_turn:
                    return
                if group_turn:
                    w.group_turn = None
                w.status = "error"
                w.last_error = str(exc)
                w.status_detail = f"发送失败：{str(exc)[:80]}"
                w.streaming_message = None
                w.messages.append(
                    ChatMessage(id=f"e-{uuid.uuid4().hex[:8]}", role="error", text=str(exc), created_at=now)
                )
            self._notify(force=True)

    def _approved_project(self, wid: str, turn: GroupTurn) -> tuple[Path, str]:
        rec = self._store.get(wid)
        worker = self._workers.get(wid)
        if (not rec or rec.source_type != "codex" or rec.user_stage != "active" or not worker
                or worker.cwd != turn.development_cwd or rec.cwd != turn.development_cwd
                or _mode_to_sandbox(worker.mode) == "read-only"):
            raise ValueError("开发授权与托管会话不匹配")
        return development_workspace(rec.cwd, rec.mode), (rec.model or "").strip()

    def recheck_development(self, wid: str) -> bool:
        """A paused, moved or newly read-only record revokes the active edit."""
        with self._lock:
            job = self._development.get(wid)
            if job:
                try:
                    self._approved_project(wid, job.turn)
                except ValueError:
                    return self._stop_development_locked(wid)
            return True

    def start_development(self, req: GroupTurnRequest, turn: GroupTurn) -> None:
        """Reserve this worker and workspace without changing private thread state."""
        wid = req.work_id
        with self._lock:
            if not req.development or turn.engine != "codex":
                raise ValueError("开发授权已失效")
            cwd, _ = self._approved_project(wid, turn)
            worker = self._workers[wid]
            if wid in self._transitions:
                raise WorkerBusy('会话正在交接，请稍后重试')
            if (worker.group_turn or worker.status in ("running", "waiting_permission")
                    or worker.active_turn_id or wid in self._development
                    or any(cwd == j.cwd or cwd in j.cwd.parents or j.cwd in cwd.parents
                           for j in self._development.values())):
                raise WorkerBusy("会话或项目正在执行其他任务")
            job = _Development(turn, cwd, time.monotonic() + req.development_timeout)
            self._development[wid] = job
            try:
                threading.Thread(target=self._run_development, args=(wid, job, req.prompt), daemon=True).start()
            except Exception:
                self._development.pop(wid)
                raise
        self._notify(force=True)

    def _run_development(self, wid: str, job: _Development, prompt: str) -> None:
        # No transcript fallback. Only a successful process's final message can
        # become a local draft. Failure and timeout never expose diagnostics.
        from .group_assistant import _terminate

        state, draft = "failed", ""
        try:
            with tempfile.TemporaryDirectory(prefix="group-dev-", dir=DATA_DIR) as tmp:
                output = Path(tmp) / "draft.txt"
                with self._lock:
                    if self._development.get(wid) is not job or job.deadline <= time.monotonic():
                        return
                    cwd, model = self._approved_project(wid, job.turn)
                    if cwd != job.cwd:
                        return
                    proc = job.proc = _start_project_process(job.cwd, output, model)
                    job.turn.sent = True
                try:
                    proc.communicate(prompt.encode("utf8"), timeout=max(0, job.deadline - time.monotonic()))
                    if (proc.returncode == 0 and output.is_file() and not output.is_symlink()
                            and output.stat().st_size <= 128000):
                        draft = output.read_text(encoding="utf8")
                        state = "done"
                finally:
                    with self._lock:
                        if proc.poll() is None:
                            try:
                                _terminate(proc)
                            except (OSError, subprocess.TimeoutExpired):
                                # Keep the reservation until the process has
                                # actually exited. Allow subsequent stop calls.
                                job.stop_requested = True
                    if proc.poll() is None:
                        proc.wait()
        except subprocess.TimeoutExpired:
            state = "unknown"
        except Exception:
            state = "failed"
        finally:
            with self._lock:
                if self._development.get(wid) is job:
                    job.turn.finish("cancelled" if job.stop_requested else state, draft)
                    del self._development[wid]
            self._notify(force=True)

    def _stop_development_locked(self, wid: str) -> bool:
        from .group_assistant import _terminate

        job = self._development[wid]
        job.stop_requested = True
        if job.proc is not None:
            try:
                _terminate(job.proc)
            except (OSError, subprocess.TimeoutExpired):
                return False
        job.turn.finish("cancelled")
        del self._development[wid]
        return True

    def control_group_turn(self, group: GroupTurn, req: GroupTurnRequest) -> str:
        steer = req.op == "steer"
        with self._lock:
            if group.development_cwd:
                if steer:
                    return "unsupported"
                job = self._development.get(req.work_id)
                if not job or job.turn is not group:
                    return "cancelled"
                return "cancelled" if self._stop_development_locked(req.work_id) else "running"
            w = self._workers.get(req.work_id)
            if not w or w.group_turn is not group:
                return "unsupported" if steer else "cancelled"
            if not steer and not group.sent:
                group.finish("cancelled")
                return "cancelled"
            native_id = group.native_id
            if not native_id:
                return "running"
            if native_id != w.active_turn_id:
                return "unknown"
            if steer:
                # A timeout is not permission to repeat a potentially accepted steer.
                group.rejected_revision = req.revision
                group.text = ""
        try:
            if steer:
                result = self._rpc_call("turn/steer", {
                    "threadId": req.work_id, "expectedTurnId": native_id,
                    "input": [{"type": "text", "text": req.prompt}],
                }, timeout=10.0)
                if result.get("turnId") != native_id:
                    return "unsupported"
                with self._lock:
                    if w.group_turn is not group or group.state != "running":
                        return "unsupported"
                    # An old final item can arrive while turn/steer is in flight.
                    group.text = ""
                    group.last_steer = group.revision = req.revision
                    group.last_prompt = req.prompt
                return "steered"
            self._rpc_call("turn/interrupt", {"threadId": req.work_id, "turnId": native_id}, timeout=10.0)
            with self._lock:
                group.finish("cancelled")
            return "cancelled"
        except Exception:
            return "unsupported" if steer else "unknown"

    def interrupt(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._development:
                return self._stop_development_locked(session_id)
            w = self._workers.get(session_id)
            if w is None or not w.connected or not self.is_alive():
                return False
            turn_id = w.active_turn_id
        if not turn_id:
            return False
        try:
            self._rpc_call("turn/interrupt", {"threadId": session_id, "turnId": turn_id}, timeout=10.0)
            with self._lock:
                if w:
                    w.status_detail = "正在打断当前轮次…"
            self._notify(force=True)
            return True
        except Exception:
            return False

    def release_idle_workers(self, cancelled):
        """
        Yield connected Codex sessions after the last dashboard leaves.

        :param cancelled: threading.Event, set on reconnect, e.g. reconnected

        :return: bool, whether a pending or busy worker needs another pass
        """
        # Never wait on an RPC under the lock used by the response reader.
        with self._lock:
            sessions = list(self._workers)

        for sid in sessions:
            with self._lock:
                if cancelled.is_set() or self._stopping:
                    return False

                worker = self._workers.get(sid)
                if not worker or not worker.connected:
                    continue
                if sid in self._transitions or sid in self._development:
                    continue
                if worker.status in ('running', 'waiting_permission'):
                    continue
                if worker.active_turn_id or worker.pending_permission or worker.group_turn:
                    continue
                self._transitions.add(sid)

            # A failed unsubscribe keeps the worker connected for a later try.
            try:
                params = {'threadId': sid}
                reply = self._rpc_call('thread/unsubscribe', params, timeout=3)
                if reply.get('status') not in codex_handoff.RELEASED:
                    continue

                with self._lock:
                    if self._workers.get(sid) is worker:
                        worker.connected = False
                        worker.status = 'hibernated'
                        worker.status_detail = '已交还 Codex，点击「唤醒」可重新接管'
                        worker.history_loaded = False
                        worker.messages.clear()
                        self._hibernated_msgs_cache.pop(sid, None)
                self._notify(force=True)
            except (RuntimeError, TimeoutError, OSError, ValueError):
                continue
            finally:
                with self._lock:
                    self._transitions.discard(sid)

        # Keep watching in-flight wakes, prompts and approvals until idle.
        with self._lock:
            if self._transitions:
                return True
            return any(
                w.connected or w.status in ('running', 'waiting_permission')
                for w in self._workers.values()
            )

    def hibernate_worker(self, session_id: str) -> bool:
        with self._lock:
            if session_id in self._transitions:
                raise WorkerBusy('会话正在交接，请稍后重试')
            if session_id in self._development and not self._stop_development_locked(session_id):
                raise WorkerBusy("群聊开发进程尚未停止")
            w = self._workers.get(session_id)
            if w is None:
                return False
            was_connected = w.connected
            if w.group_turn:
                w.group_turn.finish("unknown")
                w.group_turn = None
            w.connected = False
            w.status = "hibernated"
            w.status_detail = "已休眠（历史保留，随时可唤醒）"
            w.streaming_message = None
            w.pending_permission = None
            w.active_turn_id = None
        if was_connected and self.is_alive():
            try:
                self._rpc_call("thread/unsubscribe", {"threadId": session_id}, timeout=8.0)
            except Exception:
                pass
        self._notify(force=True)
        return True

    def remove_worker(self, session_id: str) -> bool:
        self.hibernate_worker(session_id)
        with self._lock:
            self._workers.pop(session_id, None)
        removed = self._store.remove_managed(session_id)
        self._notify(force=True)
        return removed

    def delete_session_permanently(self, session_id: str) -> dict[str, Any]:
        sid = session_id.strip()
        if not sid:
            raise ValueError("无效的 session_id")
        self.hibernate_worker(sid)
        with self._lock:
            self._workers.pop(sid, None)
        self._store.remove_managed(sid)

        deleted_ok = False
        err_msg = ""
        try:
            self.ensure_started()
            self._rpc_call("thread/delete", {"threadId": sid}, timeout=20.0)
            deleted_ok = True
        except Exception as exc:
            err_msg = str(exc)

        self._store.log_journal(f"[Codex] 永久删除会话 {sid[:8]} (ok={deleted_ok})")
        self._notify(force=True)
        return {"deleted": deleted_ok, "session_id": sid, "detail": err_msg}
