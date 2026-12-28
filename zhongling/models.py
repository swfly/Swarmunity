"""Pydantic data models for Zhongling (钟灵) — Managed ACP Swarm Dashboard."""

from __future__ import annotations

from typing import Any, Literal
from pydantic import BaseModel, Field


WorkState = Literal[
    "waiting_input",     # Turn finished, waiting for user's next input
    "waiting_approval",  # Waiting for user to approve a tool permission
    "error",             # Last turn errored
    "running",           # Actively streaming / executing tools
    "hibernated",        # Managed session saved & closed to free RAM (auto-resumes on send)
    "manual",            # Pure human task card (no agent attached)
]

UserStage = Literal["active", "paused", "done", "archived"]


class ChatMessage(BaseModel):
    id: str
    role: Literal["user", "assistant", "error"]
    text: str = ""
    progress_logs: list[str] = Field(default_factory=list)  # Intermediate turn narrations before final report
    images: list[dict[str, str]] = Field(default_factory=list)  # [{url, mime_type, name}]
    files: list[dict[str, Any]] = Field(default_factory=list)  # [{id, kind, url, name, mime_type, size}]
    thinking: str = ""
    tools: list[dict[str, Any]] = Field(default_factory=list)
    # Keep full commands out of snapshots, transcripts and shared previews.
    tool_details: dict[str, str] = Field(
        default_factory=dict, exclude=True, repr=False
    )
    created_at: str = ""
    streaming: bool = False


class IdeaItem(BaseModel):
    id: str
    text: str = ""
    images: list[dict[str, str]] = Field(default_factory=list)  # [{url, mime_type, name}]
    files: list[dict[str, Any]] = Field(default_factory=list)  # [{id, kind, url, name, mime_type, size}]
    status: Literal["draft", "ready", "sent", "done"] = "draft"
    created_at: str
    updated_at: str
    sent_at: str | None = None


class ManagedRecord(BaseModel):
    """Persisted metadata & memory for a session explicitly managed by Zhongling."""

    work_id: str
    source_type: Literal["agy", "codex", "opencode", "kiro", "manual"] = "agy"
    title: str = ""
    project: str = ""
    cwd: str = ""
    model: str | None = None
    mode: str = "auto"
    reasoning_effort: str | None = None
    user_stage: UserStage = "active"
    priority: Literal["high", "normal", "low"] = "normal"
    auto_approve: bool = True
    auto_queue_ideas: bool = False
    guest_readonly: bool = False
    recap_one_line: str = ""
    recap_paragraph: str = ""
    current_status_note: str = ""
    last_outcome: str = ""
    needs_decision: str = ""
    suggested_next: str = ""
    ideas: list[IdeaItem] = Field(default_factory=list)
    created_at: str = ""
    updated_at: str = ""
    last_distilled_at: str | None = None


class SwarmWorkerState(BaseModel):
    session_id: str
    engine: Literal["agy", "codex", "opencode", "kiro"] = "agy"
    cwd: str
    connected: bool = False
    status: Literal["idle", "running", "waiting_permission", "error", "hibernated"] = "hibernated"
    status_detail: str = ""
    status_tool_id: str | None = None
    auto_approve: bool = True
    auto_queue_ideas: bool = False
    guest_readonly: bool = False
    model: str | None = None
    mode: str = "auto"
    reasoning_effort: str | None = None
    available_models: list[dict[str, Any]] = Field(default_factory=list)
    available_modes: list[dict[str, str]] = Field(default_factory=list)
    available_efforts: list[dict[str, str]] = Field(default_factory=list)
    auto_title: str = ""
    turn_count: int = 0
    used_tokens: int = 0
    context_size: int = 0
    last_active_at: str = ""
    last_error: str | None = None
    live_plan: list[dict[str, Any]] = Field(default_factory=list)
    pending_permission: dict[str, Any] | None = None
    # Active in-flight turn (rendered live in the chat timeline)
    streaming_message: ChatMessage | None = None


class ManagedWorkSnapshot(BaseModel):
    work_id: str
    source_type: Literal["agy", "codex", "opencode", "kiro", "manual"] = "agy"
    title: str
    project: str
    cwd: str = ""
    state: WorkState = "hibernated"
    needs_attention: bool = False
    attention_reason: str = ""
    waiting_seconds: int = 0
    model: str | None = None
    mode: str = "auto"
    reasoning_effort: str | None = None
    connected: bool = False
    created_at: str = ""
    updated_at: str = ""
    last_user_preview: str = ""
    last_agent_preview: str = ""
    message_count: int = 0
    worker: SwarmWorkerState | None = None
    memory: ManagedRecord


class DashboardSnapshot(BaseModel):
    generated_at: str
    acp_alive: bool
    acp_pid: int | None = None
    codex_alive: bool = False
    codex_pid: int | None = None
    opencode_alive: bool = False
    opencode_pid: int | None = None
    kiro_alive: bool = False
    kiro_pid: int | None = None
    kiro_available: bool = False
    available_models: list[dict[str, str]] = Field(default_factory=list)
    available_modes: list[dict[str, str]] = Field(default_factory=list)
    available_efforts: list[dict[str, str]] = Field(default_factory=list)
    codex_models: list[dict[str, Any]] = Field(default_factory=list)
    codex_modes: list[dict[str, str]] = Field(default_factory=list)
    opencode_models: list[dict[str, str]] = Field(default_factory=list)
    opencode_modes: list[dict[str, str]] = Field(default_factory=list)
    opencode_efforts: list[dict[str, str]] = Field(default_factory=list)
    kiro_models: list[dict[str, str]] = Field(default_factory=list)
    kiro_modes: list[dict[str, str]] = Field(default_factory=list)
    kiro_efforts: list[dict[str, str]] = Field(default_factory=list)
    counts: dict[str, int]
    items: list[ManagedWorkSnapshot]
    projects: list[str]
    recent_alerts: list[dict[str, Any]] = Field(default_factory=list)


class DiscoveredSession(BaseModel):
    session_id: str
    engine: Literal["agy", "codex", "opencode", "kiro"] = "agy"
    title: str
    project: str
    cwd: str = ""
    updated_at: str = ""
    message_count: int = 0
    step_count: int = 0
    preview: str = ""
    is_subagent: bool = False
    already_managed: bool = False
    external_pid: int | None = None
    external_active: bool = False
    external_children: list[str] = Field(default_factory=list)
