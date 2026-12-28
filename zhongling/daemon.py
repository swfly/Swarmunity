"""Decoupled Swarm Daemon for Zhongling (钟灵) — Port 3722.

Long-lived, minimal process that EXCLUSIVELY owns:
- `agy acp --stdio --process-per-session` and all running Workers
- Real-time conversation message timelines & SSE state stream
- Persistent managed session store & preferences in `data/`

UI server (port 3721) and web assets can be edited and hot-reloaded freely
without EVER interrupting or killing running `agy` workers here.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import json
import os
import signal
import string
import threading
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from .codex_backend import CodexSwarmBackend
from .group_turns import GroupTurnRequest, GroupTurns, WorkerBusy, local_turn_transport
from .config import DAEMON_HOST, DAEMON_PORT, DATA_DIR, ensure_data_dirs, image_ext_for_mime, sniff_image_mime
from .media_viewer import RangeNotSatisfiableError, read_raw_media_range
from .models import DashboardSnapshot, ManagedWorkSnapshot, WorkState
from .store import ManagedStore
from .swarm import KiroSwarmBackend, OpenCodeSwarmBackend, SwarmManager, discover_existing_sessions, preview_agy_session
from .uploads import (
    MAX_UPLOAD_BYTES,
    InvalidUploadError,
    resolve_session_files,
    resolve_upload_filename,
    save_general_upload,
)

AWAKE_SNAPSHOT_FILE = DATA_DIR / "last_awake_sessions.json"
MAX_AUTO_WAKE_SESSIONS = 24
DASHBOARD_GRACE_SECONDS = 5.0


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _parse_iso_ts(ts_str: str | None) -> float:
    if not ts_str:
        return 0.0
    try:
        s = ts_str.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        return datetime.fromisoformat(s).timestamp()
    except Exception:
        return 0.0


class NewManagedReq(BaseModel):
    cwd: str = ""
    engine: str = "agy"
    title: str = ""
    project: str = ""
    model: str | None = None
    mode: str = "auto"
    reasoning_effort: str | None = None
    prompt: str | None = None
    auto_approve: bool = True


class AdoptManagedReq(BaseModel):
    session_id: str = Field(min_length=1)
    engine: str = "agy"
    cwd: str = ""
    title: str = ""
    project: str = ""
    mode: str = "auto"
    auto_approve: bool = True
    release_pid: int | None = None


class ForkManagedReq(BaseModel):
    session_id: str = Field(min_length=1)
    engine: str = "agy"
    cwd: str = ""
    title: str = ""
    project: str = ""
    mode: str = "auto"
    auto_approve: bool = True
    guest_readonly: bool = False


class ImageInput(BaseModel):
    mime_type: str = "image/png"
    data: str = ""
    url: str = ""
    name: str = ""


class FileInput(BaseModel):
    id: str = ""
    kind: str = "file"
    name: str = ""
    url: str = ""
    mime_type: str = ""
    size: int = 0


class SendPromptReq(BaseModel):
    prompt: str = ""
    images: list[ImageInput] = Field(default_factory=list)
    files: list[FileInput] = Field(default_factory=list)
    model: str | None = None
    mode: str | None = None
    reasoning_effort: str | None = None
    idea_id: str | None = None
    auto_approve: bool | None = None


class MemoryPatchReq(BaseModel):
    title: str | None = None
    project: str | None = None
    cwd: str | None = None
    model: str | None = None
    mode: str | None = None
    reasoning_effort: str | None = None
    user_stage: str | None = None
    priority: str | None = None
    auto_approve: bool | None = None
    auto_queue_ideas: bool | None = None
    recap_one_line: str | None = None
    recap_paragraph: str | None = None
    current_status_note: str | None = None
    last_outcome: str | None = None
    needs_decision: str | None = None
    suggested_next: str | None = None
    last_distilled_at: str | None = None


class IdeaCreateReq(BaseModel):
    text: str = ""
    status: str = "draft"
    images: list[ImageInput] = Field(default_factory=list)
    files: list[FileInput] = Field(default_factory=list)


class IdeaPatchReq(BaseModel):
    text: str | None = None
    status: str | None = None
    images: list[ImageInput] | None = None
    files: list[FileInput] | None = None


class ManualTaskCreateReq(BaseModel):
    title: str = Field(min_length=1)
    project: str = "个人计划"
    current_status_note: str = ""
    first_idea: str = ""
    priority: str = "normal"


class PermissionResolveReq(BaseModel):
    perm_id: str
    option_id: str = ""
    answers: dict[str, list[str]] | None = None


class ChatAppendReq(BaseModel):
    role: str
    content: str
    actions: list[dict[str, Any]] = Field(default_factory=list)


class InternalIdReq(BaseModel):
    conv_id: str


class PrefsPatchReq(BaseModel):
    sound_enabled: bool | None = None
    notifications_enabled: bool | None = None
    theme: str | None = None
    agentic_model: str | None = None


class DaemonRuntime:
    def __init__(self) -> None:
        ensure_data_dirs()
        self.started_at = _utc_now_iso()
        self.shutting_down: bool = False
        self._shutdown_lock = threading.Lock()
        self.awake_snapshot_path: Path = AWAKE_SNAPSHOT_FILE
        self._last_saved_awake: tuple[str, ...] | None = None
        self._restoring_awake: bool = False
        self._restore_pending: list[str] = []
        self._restore_task: asyncio.Task[None] | None = None
        self.store = ManagedStore()
        self.group_turns = GroupTurns()
        self.loop: asyncio.AbstractEventLoop | None = None
        self.subscribers: set[asyncio.Queue[str]] = set()
        self._dashboards = 0
        self._away: threading.Event | None = None
        self._return_after = 0.0
        self._return_task: asyncio.Task[None] | None = None
        self.recent_alerts: list[dict[str, Any]] = []
        self._last_broadcast_mono: float = 0.0
        self._last_broadcast_digest: str = ""
        self._broadcast_timer: asyncio.TimerHandle | None = None
        self._broadcast_coalesce_sec: float = 0.45
        self.swarm = SwarmManager(
            self.store,
            on_update=self.schedule_broadcast,
            on_alert=self._push_alert,
        )
        self.codex = CodexSwarmBackend(
            self.store,
            on_update=self.schedule_broadcast,
            on_alert=self._push_alert,
        )
        self.opencode = OpenCodeSwarmBackend(
            self.store,
            on_update=self.schedule_broadcast,
            on_alert=self._push_alert,
        )
        self.kiro = KiroSwarmBackend(
            self.store,
            on_update=self.schedule_broadcast,
            on_alert=self._push_alert,
        )

    def is_codex(self, work_id: str) -> bool:
        rec = self.store.get(work_id)
        return bool(rec and rec.source_type == "codex")

    def backend_for(self, work_id: str):
        rec = self.store.get(work_id)
        if rec and rec.source_type == "codex":
            return self.codex
        if rec and rec.source_type == "opencode":
            return self.opencode
        if rec and rec.source_type == "kiro":
            return self.kiro
        return self.swarm

    def _push_alert(self, work_id: str, title: str, state: str, reason: str) -> None:
        self.recent_alerts.append(
            {
                "id": f"{work_id}-{int(time.time() * 1000)}",
                "work_id": work_id,
                "title": title,
                "state": state,
                "reason": reason,
                "at": _utc_now_iso(),
            }
        )
        if len(self.recent_alerts) > 30:
            self.recent_alerts = self.recent_alerts[-30:]

    def build_snapshot(self) -> DashboardSnapshot:
        now = time.time()
        records = self.store.list_managed()
        models_cat, modes_cat = self.swarm.get_catalog()
        codex_models, codex_modes = self.codex.get_catalog()
        items: list[ManagedWorkSnapshot] = []

        for rec in records:
            if rec.source_type == "manual":
                has_ideas = any(i.status in ("draft", "ready") for i in rec.ideas)
                items.append(
                    ManagedWorkSnapshot(
                        work_id=rec.work_id,
                        source_type="manual",
                        title=rec.title,
                        project=rec.project or "个人计划",
                        cwd=rec.cwd,
                        state="manual",
                        needs_attention=False,
                        attention_reason="有待推进的想法/计划" if (rec.user_stage == "active" and has_ideas) else "",
                        created_at=rec.created_at,
                        updated_at=rec.updated_at or rec.created_at,
                        memory=rec,
                    )
                )
                continue

            backend = self.backend_for(rec.work_id)
            w = backend.get_worker_state(rec.work_id)
            last_u, last_a, msg_count = backend.get_last_previews(rec.work_id)
            updated_at = max(
                [t for t in (rec.updated_at, w.last_active_at if w else "") if t],
                default=rec.created_at,
            )
            wait_sec = int(max(0.0, now - _parse_iso_ts(updated_at))) if updated_at else 0

            state: WorkState
            reason = ""
            if w and w.status == "running":
                state = "running"
                reason = w.status_detail or "正在运行中…"
                needs_attn = False
                wait_sec = 0
            elif rec.user_stage != "active":
                state = "hibernated"
                reason = (w.status_detail if w and w.status_detail else "") or "已休眠（发消息或唤醒自动回到活跃区）"
                needs_attn = False
            elif w and w.status == "waiting_permission":
                state = "waiting_approval"
                reason = w.status_detail or "等待你批准权限"
                needs_attn = True
            elif w and w.status == "error":
                state = "error"
                reason = w.status_detail or (w.last_error or "执行出错")
                needs_attn = True
            elif w and w.connected:
                state = "waiting_input"
                reason = w.status_detail or "等你下一步输入"
                needs_attn = True
            else:
                state = "hibernated"
                reason = (w.status_detail if w and w.status_detail else "") or "已休眠（发消息或唤醒自动回到活跃区）"
                needs_attn = False

            items.append(
                ManagedWorkSnapshot(
                    work_id=rec.work_id,
                    source_type=rec.source_type,
                    title=rec.title or (w.auto_title if w and w.auto_title else f"会话 {rec.work_id[:8]}"),
                    project=rec.project or "未归类",
                    cwd=rec.cwd,
                    state=state,
                    needs_attention=needs_attn,
                    attention_reason=reason,
                    waiting_seconds=wait_sec,
                    model=(w.model if w and w.model else rec.model),
                    mode=(w.mode if w and w.mode else rec.mode),
                    reasoning_effort=(w.reasoning_effort if w and w.reasoning_effort is not None else rec.reasoning_effort),
                    connected=bool(w and w.connected),
                    created_at=rec.created_at,
                    updated_at=updated_at,
                    last_user_preview=last_u,
                    last_agent_preview=last_a,
                    message_count=msg_count,
                    worker=w,
                    memory=rec,
                )
            )

        # Keep card order permanently stable by creation/adoption time so cards never jump around!
        items.sort(
            key=lambda it: (
                _parse_iso_ts(it.created_at or it.memory.created_at),
                it.work_id,
            )
        )

        counts = {
            "total": len(items),
            "connected": sum(1 for i in items if i.connected),
            "needs_attention": sum(1 for i in items if i.source_type != "manual" and i.needs_attention),
            "running": sum(1 for i in items if i.state == "running"),
            "hibernated": sum(1 for i in items if i.state == "hibernated"),
            "ideas_pending": sum(
                sum(1 for idea in i.memory.ideas if idea.status in ("draft", "ready"))
                for i in items
                if i.memory.user_stage != "archived"
            ),
        }
        projects = sorted({i.project for i in items if i.project})

        def _safe_efforts(backend: Any) -> list[dict[str, str]]:
            getter = getattr(backend, "get_efforts_catalog", None)
            if callable(getter):
                val = getter()
                if isinstance(val, list):
                    return val
            return []

        return DashboardSnapshot(
            generated_at=_utc_now_iso(),
            acp_alive=self.swarm.is_alive(),
            acp_pid=self.swarm.get_acp_pid(),
            codex_alive=self.codex.is_alive(),
            codex_pid=self.codex.get_pid(),
            opencode_alive=self.opencode.is_alive(),
            opencode_pid=self.opencode.get_acp_pid(),
            kiro_alive=self.kiro.is_alive(),
            kiro_pid=self.kiro.get_acp_pid(),
            kiro_available=self.kiro.is_available(),
            available_models=models_cat,
            available_modes=modes_cat,
            available_efforts=_safe_efforts(self.swarm),
            codex_models=codex_models,
            codex_modes=codex_modes,
            opencode_models=self.opencode.get_catalog()[0],
            opencode_modes=self.opencode.get_catalog()[1],
            opencode_efforts=_safe_efforts(self.opencode),
            kiro_models=self.kiro.get_catalog()[0],
            kiro_modes=self.kiro.get_catalog()[1],
            kiro_efforts=_safe_efforts(self.kiro),
            counts=counts,
            items=items,
            projects=projects,
            recent_alerts=self.recent_alerts[-15:],
        )

    def collect_awake_work_ids(self) -> list[str]:
        """Return currently awake non-manual active sessions ordered by most recently updated."""
        records = sorted(
            self.store.list_managed(),
            key=lambda r: _parse_iso_ts(r.updated_at or r.created_at),
            reverse=True,
        )
        awake: list[str] = []
        for rec in records:
            if rec.source_type == "manual" or rec.user_stage != "active":
                continue
            w = self.backend_for(rec.work_id).get_worker_state(rec.work_id)
            if w is not None and (w.connected or w.status in ("running", "waiting_input", "waiting_permission", "idle")):
                awake.append(rec.work_id)
        return awake[:MAX_AUTO_WAKE_SESSIONS]

    def save_awake_snapshot(self, *, force: bool = False, include_pending: bool = False) -> list[str]:
        """Persist currently awake session IDs atomically so they auto-wake after daemon restart."""
        if self._restoring_awake and not force:
            return []
        awake = self.collect_awake_work_ids()
        if include_pending and self._restore_pending:
            seen = set(awake)
            for wid in self._restore_pending:
                if wid not in seen:
                    rec = self.store.get(wid)
                    if rec is not None and rec.source_type != "manual" and rec.user_stage == "active":
                        awake.append(wid)
                        seen.add(wid)
            awake = awake[:MAX_AUTO_WAKE_SESSIONS]
        key = tuple(awake)
        if not force and self._last_saved_awake == key:
            return awake
        try:
            self.awake_snapshot_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.awake_snapshot_path.with_suffix(".tmp")
            payload = {"updated_at": _utc_now_iso(), "work_ids": awake}
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp, self.awake_snapshot_path)
            self._last_saved_awake = key
        except Exception:
            pass
        return awake

    def load_awake_snapshot(self) -> list[str]:
        """Load valid active non-manual session IDs from the previous run's awake snapshot."""
        if not self.awake_snapshot_path.is_file():
            return []
        try:
            raw = json.loads(self.awake_snapshot_path.read_text(encoding="utf-8"))
        except Exception:
            return []
        ids = raw.get("work_ids") if isinstance(raw, dict) else (raw if isinstance(raw, list) else [])
        if not isinstance(ids, list):
            return []
        valid: list[str] = []
        seen: set[str] = set()
        for item in ids:
            wid = str(item or "").strip()
            if not wid or wid in seen:
                continue
            rec = self.store.get(wid)
            if rec is None or rec.source_type == "manual" or rec.user_stage != "active":
                continue
            valid.append(wid)
            seen.add(wid)
            if len(valid) >= MAX_AUTO_WAKE_SESSIONS:
                break
        return valid

    async def _restore_awake_sessions(self, work_ids: list[str], *, initial_delay: float = 0.8, stagger_sec: float = 0.35) -> None:
        """Sequentially wake sessions that were active before the last daemon shutdown."""
        self._restore_pending = list(work_ids)
        try:
            if initial_delay > 0:
                await asyncio.sleep(initial_delay)
            for wid in list(work_ids):
                if self.shutting_down:
                    return
                rec = self.store.get(wid)
                if rec is not None and rec.source_type != "manual" and rec.user_stage == "active":
                    backend = self.backend_for(wid)
                    w = backend.get_worker_state(wid)
                    already_awake = bool(w is not None and (w.connected or w.status in ("running", "waiting_permission")))
                    if not already_awake:
                        try:
                            await asyncio.to_thread(backend.wake_worker, wid)
                            self.broadcast_now()
                        except Exception:
                            pass
                if wid in self._restore_pending:
                    self._restore_pending.remove(wid)
                if stagger_sec > 0 and self._restore_pending and not self.shutting_down:
                    await asyncio.sleep(stagger_sec)
        except asyncio.CancelledError:
            raise
        finally:
            self._restoring_awake = False
            if not self.shutting_down:
                self._restore_pending = []
                self.save_awake_snapshot(force=True)

    def _snapshot_dedup_digest(self, dump: dict[str, Any]) -> str:
        """Hash meaningful snapshot fields (ignoring volatile generated_at / wait_sec) to skip redundant SSE frames."""
        cleaned = dict(dump)
        cleaned.pop("generated_at", None)
        items = cleaned.get("items")
        if isinstance(items, list):
            cleaned["items"] = [{k: v for k, v in it.items() if k != "wait_sec"} for it in items]
        raw = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def broadcast_now(self, *, force: bool = True) -> DashboardSnapshot:
        if self._broadcast_timer is not None:
            try:
                self._broadcast_timer.cancel()
            except Exception:
                pass
            self._broadcast_timer = None
        if not self.shutting_down and not self._restoring_awake:
            self.save_awake_snapshot()
        snap = self.build_snapshot()
        if not self.subscribers:
            return snap
        dump = snap.model_dump()
        digest = self._snapshot_dedup_digest(dump)
        if not force and digest == self._last_broadcast_digest:
            return snap
        self._last_broadcast_digest = digest
        self._last_broadcast_mono = time.monotonic()
        payload = json.dumps(dump, ensure_ascii=False, separators=(",", ":"))
        dead: list[asyncio.Queue[str]] = []
        for q in list(self.subscribers):
            try:
                if q.full():
                    try:
                        q.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                q.put_nowait(payload)
            except Exception:
                dead.append(q)
        for q in dead:
            self.subscribers.discard(q)
        return snap

    def dashboard_opened(self):
        """
        Register one live browser stream, including mobile and relay clients.

        :return: None
        """
        # Each stream has its own lifetime, even if two tabs share a client ID.
        self._dashboards += 1
        if self._away is not None:
            self._away.set()
            self._away = None

    def dashboard_closed(self):
        """
        Schedule handback only after the last browser stream closes.

        :return: None
        """
        # Cancelling a to_thread task alone cannot stop an in-flight batch.
        self._dashboards -= 1
        if not self._dashboards and not self.shutting_down:
            self._return_after = time.monotonic() + DASHBOARD_GRACE_SECONDS
            self._away = threading.Event()
            self._schedule_handback()

    def _schedule_handback(self):
        """
        Coalesce disconnects and late worker completions on the event loop.

        :return: None
        """
        # Re-arm for late thread/start replies after a previous pass finished.
        if self.shutting_down or self._away is None:
            return
        if self._return_task is not None and not self._return_task.done():
            return
        self._return_task = asyncio.create_task(self._return_codex())

    async def _return_codex(self):
        """
        Give reloads a grace period and leave ongoing work uninterrupted.

        :return: None
        """
        # A reconnect invalidates the old batch even if its thread is running.
        while self._away is not None and not self.shutting_down:
            token = self._away
            delay = self._return_after - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            if token.is_set():
                continue

            # Release idle workers first and retry busy ones after completion.
            while not token.is_set() and not self.shutting_down:
                release = self.codex.release_idle_workers
                pending = await asyncio.to_thread(release, token)
                if not pending:
                    break
                await asyncio.sleep(1)
            if self._away is token:
                break

    def _schedule_broadcast_on_loop(self) -> None:
        self._schedule_handback()
        if self._broadcast_timer is not None:
            return
        elapsed = time.monotonic() - self._last_broadcast_mono
        delay = max(0.0, self._broadcast_coalesce_sec - elapsed)
        if delay <= 0.01:
            self.broadcast_now(force=False)
        elif self.loop and self.loop.is_running():
            def _fire() -> None:
                self._broadcast_timer = None
                self.broadcast_now(force=False)

            self._broadcast_timer = self.loop.call_later(delay, _fire)

    def schedule_broadcast(self) -> None:
        if self.loop and self.loop.is_running():
            self.loop.call_soon_threadsafe(self._schedule_broadcast_on_loop)

    async def start(self) -> None:
        self.loop = asyncio.get_running_loop()
        # Non-blockingly warm/refresh OpenCode model catalog from CLI if installed
        self.opencode.refresh_models_async()
        auto_wake = os.environ.get("SWARMUNITY_AUTO_WAKE", "1").strip().lower() not in ("0", "false", "no", "off")
        if auto_wake:
            # A service restart must never reclaim a returned desktop thread.
            saved = self.load_awake_snapshot()
            targets = [wid for wid in saved if not self.is_codex(wid)]
            if targets:
                self._restoring_awake = True
                self._restore_pending = list(targets)
                self._restore_task = asyncio.create_task(self._restore_awake_sessions(targets))

    async def stop(self) -> None:
        self.shutting_down = True
        if self._away is not None:
            self._away.set()
        if self._return_task is not None:
            self._return_task.cancel()
            await asyncio.gather(self._return_task, return_exceptions=True)

        self.save_awake_snapshot(force=True, include_pending=True)
        if self._restore_task is not None and not self._restore_task.done():
            self._restore_task.cancel()
            try:
                await self._restore_task
            except (asyncio.CancelledError, Exception):
                pass
        self._restore_task = None
        await asyncio.to_thread(self.codex.shutdown)
        await asyncio.to_thread(self.swarm.shutdown)
        await asyncio.to_thread(self.opencode.shutdown)
        await asyncio.to_thread(self.kiro.shutdown)


daemon_runtime = DaemonRuntime()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    await daemon_runtime.start()
    try:
        yield
    finally:
        await daemon_runtime.stop()


app = FastAPI(title="Swarmunity Swarm Daemon", version=__version__, lifespan=lifespan)


@app.get("/daemon/health")
async def daemon_health():
    payload = {
        "status": "shutting_down" if daemon_runtime.shutting_down else "ok",
        "shutting_down": bool(daemon_runtime.shutting_down),
        "role": "swarm_daemon",
        "chatgroup_turns": 1,
        "chatgroup_development": 1,
        "chatgroup_vision": 1,
        "pid": os.getpid(),
        "started_at": daemon_runtime.started_at,
        "acp_alive": daemon_runtime.swarm.is_alive(),
        "acp_pid": daemon_runtime.swarm.get_acp_pid(),
        "codex_alive": daemon_runtime.codex.is_alive(),
        "codex_pid": daemon_runtime.codex.get_pid(),
        "opencode_alive": daemon_runtime.opencode.is_alive(),
        "opencode_pid": daemon_runtime.opencode.get_acp_pid(),
        "kiro_alive": daemon_runtime.kiro.is_alive(),
        "kiro_pid": daemon_runtime.kiro.get_acp_pid(),
        "kiro_available": daemon_runtime.kiro.is_available(),
        "managed_count": len(daemon_runtime.store.list_managed()),
        "restoring_awake": len(daemon_runtime._restore_pending),
    }
    if daemon_runtime.shutting_down:
        return JSONResponse(status_code=503, content=payload)
    return payload


@app.post("/daemon/shutdown")
async def daemon_shutdown():
    """Gracefully shut down Swarm Daemon and all its ACP workers."""
    with daemon_runtime._shutdown_lock:
        already_stopping = daemon_runtime.shutting_down
        if not already_stopping:
            daemon_runtime.save_awake_snapshot(force=True, include_pending=True)
        daemon_runtime.shutting_down = True

    if not already_stopping:
        def _exit_soon() -> None:
            time.sleep(0.25)
            for fn in (
                daemon_runtime.codex.shutdown,
                daemon_runtime.swarm.shutdown,
                daemon_runtime.opencode.shutdown,
                daemon_runtime.kiro.shutdown,
            ):
                try:
                    fn()
                except Exception:
                    pass
            os.kill(os.getpid(), signal.SIGTERM)

        threading.Thread(target=_exit_soon, daemon=True).start()
    return {"shutting_down": True, "pid": os.getpid()}


@app.get("/api/snapshot")
async def get_snapshot():
    snap = await asyncio.to_thread(daemon_runtime.build_snapshot)
    return snap.model_dump()


@app.get("/api/events")
async def sse_events(request: Request, dashboard: bool = False):
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=8)

    async def gen():
        # Register only when the response stream actually starts.
        daemon_runtime.subscribers.add(queue)
        if dashboard:
            daemon_runtime.dashboard_opened()

        try:
            snap = await asyncio.to_thread(daemon_runtime.build_snapshot)
            yield f"event: snapshot\ndata: {json.dumps(snap.model_dump(), ensure_ascii=False, separators=(',', ':'))}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: snapshot\ndata: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            daemon_runtime.subscribers.discard(queue)
            if dashboard:
                daemon_runtime.dashboard_closed()

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


def _list_dirs_payload(path: str, recent: list[str], is_windows: bool | None = None) -> dict[str, Any]:
    win = (os.name == "nt") if is_windows is None else bool(is_windows)
    home = str(Path.home())
    raw = (path or "").strip()

    if not raw:
        if win:
            drives = [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
            return {"current": "", "parent": "", "home": home, "entries": drives, "recent": recent}
        p = Path.home()
    else:
        p = Path(raw).expanduser()
        # If partially typed / missing path, walk up to the nearest existing directory instead of erroring
        if not p.exists() or not p.is_dir():
            cand = p.parent
            while cand != cand.parent and (not cand.exists() or not cand.is_dir()):
                cand = cand.parent
            if cand.exists() and cand.is_dir():
                p = cand
            elif win:
                drives = [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
                return {"current": "", "parent": "", "home": home, "entries": drives, "recent": recent}
            else:
                p = Path.home()

    entries: list[str] = []
    try:
        for child in sorted(p.iterdir(), key=lambda c: c.name.lower()):
            try:
                if child.is_dir() and not child.name.startswith("."):
                    entries.append(str(child))
            except OSError:
                continue
    except OSError:
        pass

    if p.parent != p:
        parent = str(p.parent)
    else:
        # On Windows, stepping up from C:\ goes back to drive-list root (""); on macOS/Linux, "/" is the top!
        parent = ""
    return {
        "current": str(p),
        "parent": parent,
        "can_go_up": bool(parent) or (win and bool(str(p))),
        "home": home,
        "entries": entries[:120],
        "recent": recent,
    }


@app.get("/api/fs/dirs")
async def list_dirs(path: str = ""):
    recent = daemon_runtime.store.get_recent_cwds()
    return await asyncio.to_thread(_list_dirs_payload, path, recent)


@app.get("/api/opencode/models")
async def get_opencode_models(refresh: bool = False):
    models, modes = daemon_runtime.opencode.get_catalog()
    if refresh or not models:
        models = await asyncio.to_thread(daemon_runtime.opencode.refresh_models, force=refresh)
        _, modes = daemon_runtime.opencode.get_catalog()
    return {
        "ok": True,
        "models": models,
        "modes": modes,
        "alive": daemon_runtime.opencode.is_alive(),
    }


@app.get("/api/discover/sessions")
async def discover_sessions(limit: int = 60, engine: str = "all"):
    eng = (engine or "all").strip().lower()
    managed_ids = {r.work_id for r in daemon_runtime.store.list_managed()}
    hidden_ids = daemon_runtime.store.get_internal_ids()
    combined = []
    if eng in ("all", "agy"):
        owned = daemon_runtime.swarm.get_owned_pids()
        agy_items = await asyncio.to_thread(discover_existing_sessions, daemon_runtime.store, owned, limit)
        combined.extend(agy_items)
    if eng in ("all", "codex"):
        codex_items = await asyncio.to_thread(
            daemon_runtime.codex.discover_sessions, managed_ids, limit, hidden_ids
        )
        combined.extend(codex_items)
    if eng == "opencode" or (eng == "all" and daemon_runtime.opencode.is_alive()):
        opencode_items = await asyncio.to_thread(
            daemon_runtime.opencode.discover_sessions, managed_ids, limit, hidden_ids
        )
        combined.extend(opencode_items)
    if (eng == "kiro" and daemon_runtime.kiro.is_available()) or (
        eng == "all" and daemon_runtime.kiro.is_alive()
    ):
        kiro_items = await asyncio.to_thread(
            daemon_runtime.kiro.discover_sessions, managed_ids, limit, hidden_ids
        )
        combined.extend(kiro_items)
    combined.sort(key=lambda s: _parse_iso_ts(s.updated_at), reverse=True)
    return {"sessions": [s.model_dump() for s in combined[: limit * 2 if eng == "all" else limit]]}


@app.post("/api/managed/new")
async def create_managed_new(body: NewManagedReq):
    try:
        if body.engine == "codex":
            rec = await asyncio.to_thread(
                daemon_runtime.codex.create_fresh_managed,
                body.cwd,
                body.title,
                body.project,
                body.prompt or "",
                body.mode,
                body.model or "",
                body.auto_approve,
                body.reasoning_effort,
            )
        elif body.engine == "opencode":
            rec = await asyncio.to_thread(
                daemon_runtime.opencode.create_new_managed,
                body.cwd,
                body.title,
                body.project,
                body.model,
                body.mode,
                body.prompt,
                body.auto_approve,
                body.reasoning_effort,
            )
        elif body.engine == "kiro":
            rec = await asyncio.to_thread(
                daemon_runtime.kiro.create_new_managed,
                body.cwd,
                body.title,
                body.project,
                body.model,
                body.mode,
                body.prompt,
                body.auto_approve,
                body.reasoning_effort,
            )
        else:
            rec = await asyncio.to_thread(
                daemon_runtime.swarm.create_new_managed,
                body.cwd,
                body.title,
                body.project,
                body.model,
                body.mode,
                body.prompt,
                body.auto_approve,
                body.reasoning_effort,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    daemon_runtime.broadcast_now()
    return rec.model_dump()


@app.post("/api/managed/adopt")
async def adopt_managed_existing(body: AdoptManagedReq):
    try:
        if body.engine == "codex":
            rec = await asyncio.to_thread(
                daemon_runtime.codex.adopt_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
            )
        elif body.engine == "opencode":
            rec = await asyncio.to_thread(
                daemon_runtime.opencode.adopt_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
            )
        elif body.engine == "kiro":
            rec = await asyncio.to_thread(
                daemon_runtime.kiro.adopt_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
            )
        else:
            rec = await asyncio.to_thread(
                daemon_runtime.swarm.adopt_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
                body.release_pid,
            )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    daemon_runtime.broadcast_now()
    return rec.model_dump()


@app.post("/api/managed/fork")
async def fork_managed_existing(body: ForkManagedReq):
    try:
        if body.engine == "codex":
            rec = await asyncio.to_thread(
                daemon_runtime.codex.fork_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
                guest_readonly=body.guest_readonly,
            )
        elif body.engine == "opencode":
            rec = await asyncio.to_thread(
                daemon_runtime.opencode.fork_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
                guest_readonly=body.guest_readonly,
            )
        elif body.engine == "kiro":
            rec = await asyncio.to_thread(
                daemon_runtime.kiro.fork_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
                guest_readonly=body.guest_readonly,
            )
        else:
            rec = await asyncio.to_thread(
                daemon_runtime.swarm.fork_existing_managed,
                body.session_id,
                body.cwd,
                body.title,
                body.project,
                body.auto_approve,
                body.mode,
                guest_readonly=body.guest_readonly,
            )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    daemon_runtime.broadcast_now()
    return rec.model_dump()


@app.delete("/api/managed/{work_id}")
async def remove_managed(work_id: str):
    ok = await asyncio.to_thread(daemon_runtime.backend_for(work_id).remove_worker, work_id)
    if not ok:
        ok = daemon_runtime.store.remove_managed(work_id)
    if not ok:
        raise HTTPException(status_code=404, detail="未找到该托管项")
    daemon_runtime.broadcast_now()
    return {"removed": True, "work_id": work_id}


@app.get("/api/sessions/{session_id}/preview")
async def preview_any_session(session_id: str, engine: str = "", limit: int = 30):
    """Read-only preview of ANY managed or unmanaged agy/Codex session (for UI & Zhongling Assistant)."""
    sid = session_id.strip()
    if not sid:
        raise HTTPException(status_code=400, detail="无效的 session_id")
    eng = (engine or "").strip().lower()
    rec = daemon_runtime.store.get(sid)
    if not eng and rec is not None and rec.source_type in ("agy", "codex", "opencode", "kiro"):
        eng = rec.source_type

    async def _try_agy() -> dict[str, Any]:
        return await asyncio.to_thread(preview_agy_session, sid, limit)

    async def _try_codex() -> dict[str, Any]:
        return await asyncio.to_thread(daemon_runtime.codex.preview_session, sid, limit)

    async def _try_opencode() -> dict[str, Any]:
        return await asyncio.to_thread(daemon_runtime.opencode.preview_session, sid, limit)

    async def _try_kiro() -> dict[str, Any]:
        return await asyncio.to_thread(daemon_runtime.kiro.preview_session, sid, limit)

    try:
        if eng == "codex":
            data = await _try_codex()
        elif eng == "agy":
            data = await _try_agy()
        elif eng == "opencode":
            data = await _try_opencode()
        elif eng == "kiro":
            data = await _try_kiro()
        else:
            try:
                data = await _try_agy()
            except FileNotFoundError:
                try:
                    data = await _try_codex()
                except FileNotFoundError:
                    if daemon_runtime.opencode.is_alive():
                        try:
                            data = await _try_opencode()
                        except FileNotFoundError:
                            if daemon_runtime.kiro.is_alive():
                                data = await _try_kiro()
                            else:
                                raise
                    elif daemon_runtime.kiro.is_alive():
                        data = await _try_kiro()
                    else:
                        raise
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取会话内容失败：{exc}") from exc

    data["already_managed"] = rec is not None
    if rec is not None and rec.title:
        data["title"] = rec.title
    return data


@app.delete("/api/sessions/{session_id}")
async def delete_session_permanently(session_id: str, engine: str = ""):
    eng = (engine or "").strip().lower()
    if not eng:
        rec = daemon_runtime.store.get(session_id)
        eng = rec.source_type if rec and rec.source_type in ("codex", "opencode", "kiro") else "agy"
    try:
        if eng == "codex":
            backend = daemon_runtime.codex
        elif eng == "opencode":
            backend = daemon_runtime.opencode
        elif eng == "kiro":
            backend = daemon_runtime.kiro
        else:
            backend = daemon_runtime.swarm
        res = await asyncio.to_thread(backend.delete_session_permanently, session_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    daemon_runtime.broadcast_now()
    return res


@app.get('/api/managed/{work_id}/tool-detail')
async def get_managed_tool_detail(work_id: str, tool_id: str):
    """
    Return just the selected tool text for a managed Codex session.

    :param work_id: str, managed session identifier, e.g. 'session-a'
    :param tool_id: str, Codex tool call identifier, e.g. 'call_123'

    :return: JSONResponse, uncached text for the expanded row
    """
    # No arbitrary thread reads or unscoped searches across workers.
    detail = None
    if daemon_runtime.is_codex(work_id):
        detail = daemon_runtime.codex.get_tool_detail(work_id, tool_id)
    if detail is None:
        raise HTTPException(status_code=404, detail='工具详情已不可用')

    headers = {'Cache-Control': 'no-store'}
    return JSONResponse({'text': detail}, headers=headers)


@app.get("/api/managed/{work_id}/messages")
async def get_managed_messages(work_id: str, limit: int = 0):
    rec = daemon_runtime.store.get(work_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="未找到该托管项")
    backend = daemon_runtime.backend_for(work_id)
    msgs = await asyncio.to_thread(backend.get_messages, work_id)
    w = backend.get_worker_state(work_id)

    first_u = next((m.text for m in msgs if m.role == "user" and m.text), "")
    last_u = next((m.text for m in reversed(msgs) if m.role == "user" and m.text), "")
    if rec.recap_one_line.strip():
        recap_one = rec.recap_one_line.strip()
        recap_source = "memory"
    elif first_u:
        one = " ".join(first_u.splitlines()).strip()
        recap_one = f"起初需求：{one[:52]}{'…' if len(one) > 52 else ''}"
        recap_source = "mechanical"
    else:
        recap_one = "新会话，尚未开始对话（可直接发消息，或点「✨ 提炼前情」）"
        recap_source = "mechanical"

    if rec.recap_paragraph.strip():
        recap_para = rec.recap_paragraph.strip()
    else:
        parts = []
        if rec.current_status_note.strip():
            parts.append(f"当前状态：{rec.current_status_note.strip()}")
        if first_u:
            parts.append(f"起初目标：{' '.join(first_u.splitlines()).strip()[:200]}")
        if last_u and last_u != first_u:
            parts.append(f"上一轮指令：{' '.join(last_u.splitlines()).strip()[:200]}")
        if msgs:
            parts.append(f"当前共 {len(msgs)} 条消息记录。")
        recap_para = "\n".join(parts) or "点击「✨ 提炼前情」可自动生成一段话前情回顾。"

    total_messages = len(msgs)
    eff_limit = max(0, int(limit or 0))
    if eff_limit > 0 and total_messages > eff_limit:
        out_msgs = msgs[-eff_limit:]
        has_more = True
    else:
        out_msgs = msgs
        has_more = False

    return {
        "work_id": work_id,
        "memory": rec.model_dump(),
        "worker": w.model_dump() if w else None,
        "recap_one_line": recap_one,
        "recap_paragraph": recap_para,
        "recap_source": recap_source,
        "total_messages": total_messages,
        "has_more": has_more,
        "messages": [m.model_dump() for m in out_msgs],
    }


@app.post("/api/uploads/file")
async def upload_general_file(request: Request, filename: str = "upload.bin"):
    raw = await request.body()
    mime = request.headers.get("content-type") or ""
    try:
        meta = await asyncio.to_thread(
            save_general_upload,
            raw,
            filename,
            mime,
            uploads_dir=DATA_DIR / "uploads",
        )
        return {"ok": True, "file": meta}
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"上传失败：{exc}") from exc


@app.api_route("/api/uploads/{filename}", methods=["GET", "HEAD"])
async def get_uploaded_file(request: Request, filename: str):
    try:
        target = resolve_upload_filename(filename, uploads_dir=DATA_DIR / "uploads")
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError:
        raise HTTPException(status_code=404, detail="文件不存在")
    try:
        range_hdr = request.headers.get("range")
        head_only = request.method == "HEAD"
        status_code, data, mime, headers = await asyncio.to_thread(
            read_raw_media_range,
            str(target),
            range_hdr,
            head_only,
            max_raw_bytes=MAX_UPLOAD_BYTES,
        )
        return Response(content=data, status_code=status_code, media_type=mime, headers=headers)
    except RangeNotSatisfiableError as exc:
        return Response(
            status_code=416,
            headers={"Content-Range": f"bytes */{exc.total_size}", "Accept-Ranges": "bytes"},
        )
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取附件失败：{exc}") from exc


@app.post("/internal/chatgroup-vision")
@app.post("/internal/chatgroup-development")
@app.post("/internal/chatgroup-turn")
async def chatgroup_turn(body: GroupTurnRequest, request: Request):
    # Outside /api and /daemon so the generic UI proxy cannot forward it.
    if not request.client or not local_turn_transport(request.client.host, request.headers):
        raise HTTPException(403, "群聊轮次仅接受本机节点直连")
    # An older daemon ignores new JSON fields on the ordinary turn endpoint.
    # Keep workspace and visual starts on distinct routes so a downgraded
    # daemon cannot silently submit a different text-only prompt.
    development = request.url.path == "/internal/chatgroup-development"
    if development != body.development or (development and body.op != "start"):
        raise HTTPException(409, "开发任务与轮次类型不符")
    if (request.url.path == "/internal/chatgroup-vision") != bool(body.images):
        raise HTTPException(409, "图片与轮次类型不符")
    if body.op == "start" and daemon_runtime.shutting_down:
        return {"state": "busy"}
    return await asyncio.to_thread(daemon_runtime.group_turns.request, daemon_runtime, body)


@app.post("/api/managed/{work_id}/send")
async def send_managed_prompt(work_id: str, body: SendPromptReq):
    try:
        img_dicts = [i.model_dump() for i in body.images]
        file_dicts = [f.model_dump() for f in body.files]
        backend = daemon_runtime.backend_for(work_id)
        st = await asyncio.to_thread(
            backend.send_prompt,
            work_id,
            body.prompt,
            body.mode,
            body.model,
            body.idea_id,
            body.auto_approve,
            img_dicts,
            file_dicts,
            reasoning_effort=body.reasoning_effort,
        )
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    rec = daemon_runtime.store.get(work_id)
    if rec is not None and rec.user_stage != "active":
        daemon_runtime.store.patch_record(work_id, {"user_stage": "active"})
    daemon_runtime.broadcast_now()
    return st.model_dump()


@app.post("/api/managed/{work_id}/wake")
async def wake_managed(work_id: str):
    rec = daemon_runtime.store.get(work_id)
    if rec is not None and rec.source_type == "manual":
        daemon_runtime.store.patch_record(work_id, {"user_stage": "active"})
        daemon_runtime.broadcast_now()
        return {"woken": True, "work_id": work_id}
    try:
        backend = daemon_runtime.backend_for(work_id)
        st = await asyncio.to_thread(backend.wake_worker, work_id)
    except WorkerBusy as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc
    if rec is not None and rec.user_stage != "active":
        daemon_runtime.store.patch_record(work_id, {"user_stage": "active"})
    daemon_runtime.broadcast_now()
    return st.model_dump()


@app.post("/api/managed/{work_id}/cancel")
async def cancel_managed(work_id: str):
    backend = daemon_runtime.backend_for(work_id)
    ok = await asyncio.to_thread(backend.interrupt if backend is daemon_runtime.codex else backend.cancel_worker, work_id)
    if not ok:
        raise HTTPException(status_code=404, detail="当前没有运行中的轮次")
    daemon_runtime.broadcast_now()
    return {"cancelled": True}


@app.post("/api/managed/{work_id}/hibernate")
async def hibernate_managed(work_id: str):
    rec = daemon_runtime.store.get(work_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="未找到该托管项")
    if rec.source_type != "manual":
        backend = daemon_runtime.backend_for(work_id)
        await asyncio.to_thread(backend.hibernate_worker, work_id)
    daemon_runtime.store.patch_record(work_id, {"user_stage": "paused"})
    daemon_runtime.broadcast_now()
    return {"hibernated": True}


@app.post("/api/managed/{work_id}/permission")
async def resolve_managed_permission(work_id: str, body: PermissionResolveReq):
    backend = daemon_runtime.backend_for(work_id)
    ok = backend.resolve_permission(work_id, body.perm_id, body.option_id, answers=body.answers)
    if not ok:
        raise HTTPException(status_code=404, detail="权限请求已过期")
    daemon_runtime.broadcast_now()
    return {"resolved": True}


@app.patch("/api/managed/{work_id}/memory")
async def patch_memory(work_id: str, body: MemoryPatchReq):
    patch = body.model_dump(exclude_none=True)
    rec = daemon_runtime.store.patch_record(work_id, patch)
    if rec is None:
        raise HTTPException(status_code=404, detail="未找到该托管项")
    for live_backend in (daemon_runtime.swarm, daemon_runtime.codex, daemon_runtime.opencode, daemon_runtime.kiro):
        with live_backend._lock:
            w = live_backend._workers.get(work_id)
            if w is not None:
                if body.auto_approve is not None:
                    w.auto_approve = body.auto_approve
                if body.auto_queue_ideas is not None:
                    w.auto_queue_ideas = body.auto_queue_ideas
                if body.model is not None:
                    w.model = body.model
                if body.mode is not None:
                    w.mode = body.mode
                if body.reasoning_effort is not None and hasattr(w, "reasoning_effort"):
                    w.reasoning_effort = body.reasoning_effort.strip() or None
    if rec.source_type in ("agy", "opencode", "kiro") and (
        body.model is not None or body.mode is not None or body.reasoning_effort is not None
    ):
        backend = daemon_runtime.backend_for(work_id)
        if hasattr(backend, "update_worker_config"):
            await asyncio.to_thread(
                backend.update_worker_config,
                work_id,
                mode=body.mode,
                model=body.model,
                reasoning_effort=body.reasoning_effort,
            )
            rec = daemon_runtime.store.get(work_id) or rec
    if rec.source_type == "codex" and {"cwd", "mode", "user_stage"}.intersection(patch):
        if not await asyncio.to_thread(daemon_runtime.codex.recheck_development, work_id):
            raise HTTPException(409, "会话已更新，尚未确认群聊开发任务停止")
    if body.user_stage in ("paused", "archived", "done") and rec.source_type != "manual":
        backend = daemon_runtime.backend_for(work_id)
        with backend._lock:
            w = backend._workers.get(work_id)
            should_hibernate = bool(w and w.status != "running" and (w.connected or w.status != "hibernated"))
        if should_hibernate:
            await asyncio.to_thread(backend.hibernate_worker, work_id)
    daemon_runtime.broadcast_now()
    return rec.model_dump()


def _persist_idea_images(images: list[ImageInput]) -> list[dict[str, str]]:
    """Save queued/draft images into data/uploads/ and return lightweight UI refs."""
    if not images:
        return []
    uploads_dir = DATA_DIR / "uploads"
    uploads_dir.mkdir(parents=True, exist_ok=True)
    refs: list[dict[str, str]] = []
    for idx, img in enumerate(images[:4]):
        mime = (img.mime_type or "image/png").strip() or "image/png"
        existing_url = (img.url or "").strip()
        if existing_url.startswith("/api/uploads/"):
            fname = existing_url[len("/api/uploads/"):]
            if fname and "/" not in fname and "\\" not in fname and ".." not in fname:
                fpath = uploads_dir / fname
                if fpath.is_file():
                    try:
                        real_mime = sniff_image_mime(fpath.read_bytes(), mime)
                    except Exception:
                        real_mime = mime
                    refs.append(
                        {
                            "url": f"/api/uploads/{fname}",
                            "mime_type": real_mime,
                            "name": (img.name or fname).strip(),
                        }
                    )
                    continue
        raw_b64 = (img.data or "").strip()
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
        try:
            (uploads_dir / fname).write_bytes(raw_bytes)
        except Exception:
            continue
        name = (img.name or f"图片{idx + 1}{ext}").strip()
        refs.append({"url": f"/api/uploads/{fname}", "mime_type": real_mime, "name": name})
    return refs


@app.post("/api/managed/{work_id}/ideas")
async def create_idea(work_id: str, body: IdeaCreateReq):
    saved_images = _persist_idea_images(body.images)
    try:
        saved_files, _ = resolve_session_files(
            [f.model_dump() for f in body.files],
            uploads_dir=DATA_DIR / "uploads",
        )
    except InvalidUploadError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not body.text.strip() and not saved_images and not saved_files:
        raise HTTPException(status_code=400, detail="内容、图片与文件不能同时为空")
    res = daemon_runtime.store.add_idea(work_id, body.text, body.status, images=saved_images, files=saved_files)
    if res is None:
        raise HTTPException(status_code=404, detail="未找到该托管项")
    rec, idea = res
    daemon_runtime.broadcast_now()
    return {"memory": rec.model_dump(), "idea": idea.model_dump()}


@app.patch("/api/managed/{work_id}/ideas/{idea_id}")
async def patch_idea(work_id: str, idea_id: str, body: IdeaPatchReq):
    saved_images = _persist_idea_images(body.images) if body.images is not None else None
    saved_files = None
    if body.files is not None:
        try:
            saved_files, _ = resolve_session_files(
                [f.model_dump() for f in body.files],
                uploads_dir=DATA_DIR / "uploads",
            )
        except InvalidUploadError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    rec = daemon_runtime.store.update_idea(
        work_id,
        idea_id,
        text=body.text,
        status=body.status,
        images=saved_images,
        files=saved_files,
    )
    if rec is None:
        raise HTTPException(status_code=404, detail="未找到该想法")
    daemon_runtime.broadcast_now()
    return rec.model_dump()


@app.delete("/api/managed/{work_id}/ideas/{idea_id}")
async def remove_idea(work_id: str, idea_id: str):
    rec = daemon_runtime.store.delete_idea(work_id, idea_id)
    if rec is None:
        raise HTTPException(status_code=404, detail="未找到该想法")
    daemon_runtime.broadcast_now()
    return rec.model_dump()


@app.post("/api/manual-tasks")
async def create_manual_task(body: ManualTaskCreateReq):
    rec = daemon_runtime.store.create_manual_task(
        title=body.title,
        project=body.project,
        current_status_note=body.current_status_note,
        first_idea=body.first_idea,
        priority=body.priority,
    )
    daemon_runtime.broadcast_now()
    return rec.model_dump()


@app.get("/api/chat")
async def get_chat():
    return {"messages": daemon_runtime.store.get_chat_history()}


@app.post("/daemon/chat/append")
async def append_chat(body: ChatAppendReq):
    return daemon_runtime.store.append_chat(body.role, body.content, body.actions)


@app.delete("/api/chat")
async def clear_chat():
    daemon_runtime.store.clear_chat()
    return {"cleared": True}


@app.post("/daemon/internal-id")
async def add_internal_id(body: InternalIdReq):
    daemon_runtime.store.add_internal_id(body.conv_id)
    return {"ok": True}


@app.get("/api/preferences")
async def get_prefs():
    return daemon_runtime.store.get_preferences()


@app.patch("/api/preferences")
async def patch_prefs(body: PrefsPatchReq):
    return daemon_runtime.store.update_preferences(body.model_dump(exclude_none=True))


def main() -> None:
    parser = argparse.ArgumentParser(description="Swarmunity 底层 Swarm Daemon")
    parser.add_argument("--host", default=DAEMON_HOST)
    parser.add_argument("--port", type=int, default=DAEMON_PORT)
    args = parser.parse_args()
    uvicorn.run(
        "zhongling.daemon:app",
        host=args.host,
        port=args.port,
        timeout_graceful_shutdown=1,
        log_level="info",
    )


if __name__ == "__main__":
    main()
