"""Transparent, Scalable Personal Knowledge Memory System (`data/memory/`) for Swarmunity.

Orthogonal to `style_memory.py` (which models *how* the user decides & communicates):
`knowledge_memory.py` maintains a living, human-editable Markdown tree of *world state*:
- People & ongoing relationships (`people.md`, auto-splitting into `people/<slug>.md`)
- Code & non-code projects global progress (`projects.md`, auto-splitting into `projects/<slug>.md`)
- Commitments, promises & waiting-on items (`commitments.md`)
- Assistant self-identity & rapport (`assistant.md`)
- Lightweight personal profile & long-term preferences (`profile.md`)
- Personal life stories, crafted works, key essays & shared memories (`stories.md`, Preserve & Merge, splitting into `stories/<slug>.md`)
- Arbitrary user/hydrator-grown topic branches (e.g., `music/`, `papers/`, `health/`)

Design invariants:
1. O(1) L1 context cost: `INDEX.md` is deterministically rebuilt (<= 2.8 KB) for stable Prefix Caching.
2. Zero external DB dependencies: pure local Markdown + local 0-token search + monthly cold `archive/`.
3. Deterministic structural & security verifier: enforces page/index size budgets, path safety,
   `locked: true` write protection, and secret/credential leak scanning before any commit.
4. Pluggable multi-source incremental hydration with $0 watermark pre-check gate:
   built-in adapters (`assistant_chat`, `a2a_mail`, `sessions_and_handoffs`) + open `plugin_events` bus.
5. Explicit scope isolation (`assistant_only` default, `routines_read`, `workers_read`, `project:<slug>`).
   Collab rooms & chatgroups receive ZERO personal memory.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

import httpx

from .agentic import _has_agy_exe, run_structured_llm
from .config import DAEMON_URL, DATA_DIR, DEFAULT_AGENTIC_MODEL, ensure_data_dirs
from .lang import is_english

MEMORY_DIR = DATA_DIR / "memory"
PAGES_DIR_NAME = "pages"
ARCHIVE_DIR_NAME = "archive"
SNAPSHOTS_DIR_NAME = "snapshots"
INDEX_FILE_NAME = "INDEX.md"
META_FILE_NAME = "memory_meta.json"
EVENTS_FILE_NAME = "inbox_events.jsonl"

MAX_PAGE_CHARS = 10_000
SPLIT_RECOMMEND_CHARS = 6_500
MAX_INDEX_CHARS = 2_800
MAX_SNAPSHOTS = 20
MAX_RUN_HISTORY = 25
MAX_PATH_DEPTH = 3

VALID_SCOPES_STATIC = ("assistant_only", "routines_read", "workers_read")
DEFAULT_SOURCES = ("assistant_chat", "a2a_mail", "sessions_and_handoffs", "plugin_events")
CORE_MEMORY_PAGES = ("people.md", "projects.md", "commitments.md", "assistant.md", "profile.md", "stories.md")
CORE_BRANCH_LABELS: dict[str, tuple[str, str]] = {
    "people": ("人脉档案", "People"),
    "projects": ("项目进度", "Projects"),
    "commitments": ("约定与等待", "Commitments"),
    "assistant": ("助理与默契", "Assistant"),
    "profile": ("个人背景", "Profile"),
    "stories": ("人生片段与共同记忆", "Life Stories & Shared Memories"),
}

_SAFE_REL_PATH_RE = re.compile(r"^[a-z0-9][a-z0-9_-]*(?:/[a-z0-9][a-z0-9_-]*){0,2}\.md$")
_SCOPE_PROJECT_RE = re.compile(r"^project:[A-Za-z0-9_.\-\u4e00-\u9fff]{1,60}$")

# Deterministic secret / credential leak patterns (never store plaintext credentials in memory!)
_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|smup_[A-Za-z0-9_-]{16,})\b"),
    re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}"),
    re.compile(r"(?i)\b(?:access_password|tunnel_secret|api_key|secret_key|private_key)\s*[:=]\s*['\"]?[A-Za-z0-9!@#$%^&*._-]{8,}"),
)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _local_now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M")


def _slugify(raw: str) -> str:
    s = str(raw or "").strip().lower()
    s = re.sub(r"[^a-z0-9_-]+", "-", s).strip("-_")
    return s[:48] or "topic"


def normalize_page_path(raw: str) -> str:
    s = str(raw or "").strip().replace("\\", "/").lstrip("/")
    if s.startswith("pages/"):
        s = s[len("pages/") :]
    if not s.endswith(".md"):
        s = s + ".md"
    s = s.lower()
    if ".." in s.split("/") or not _SAFE_REL_PATH_RE.fullmatch(s):
        raise ValueError(
            "页面路径无效：仅允许小写字母/数字/连字符/下划线及最多 3 层目录，以 .md 结尾（如 people/alice.md）"
        )
    if s.count("/") >= MAX_PATH_DEPTH:
        raise ValueError(f"目录层级超过上限（最多 {MAX_PATH_DEPTH} 层）")
    return s


def normalize_scope(raw: str | None) -> str:
    s = str(raw or "").strip()
    if not s:
        return "assistant_only"
    if s in VALID_SCOPES_STATIC:
        return s
    if _SCOPE_PROJECT_RE.fullmatch(s):
        return s
    return "assistant_only"


def check_no_secrets(text: str) -> str | None:
    """Return a human reason if plaintext credentials/secrets are detected, else None."""
    body = str(text or "")
    for pat in _SECRET_PATTERNS:
        if pat.search(body):
            return "检测到疑似明文密钥/密码/私钥，已拦截写入以保护安全"
    return None


def parse_frontmatter(raw_text: str, *, fallback_title: str = "") -> tuple[dict[str, Any], str]:
    """Parse lightweight YAML-like frontmatter (`--- ... ---`) from a Markdown page."""
    text = str(raw_text or "").replace("\r\n", "\n")
    meta: dict[str, Any] = {
        "title": fallback_title,
        "summary": "",
        "enabled": True,
        "scope": "assistant_only",
        "locked": False,
        "tags": [],
        "updated_at": "",
    }
    if not text.startswith("---\n"):
        return meta, text.strip()
    end_idx = text.find("\n---", 4)
    if end_idx == -1:
        return meta, text.strip()
    header_block = text[4:end_idx]
    body = text[end_idx + 4 :]
    if body.startswith("\n"):
        body = body[1:]

    for line in header_block.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        key = k.strip().lower()
        val = v.strip()
        if not key:
            continue
        if key in ("enabled", "locked"):
            meta[key] = val.lower() in ("true", "1", "yes", "on")
        elif key == "scope":
            meta["scope"] = normalize_scope(val.strip("'\""))
        elif key == "tags":
            inner = val.strip()
            if inner.startswith("[") and inner.endswith("]"):
                inner = inner[1:-1]
            tags = [t.strip().strip("'\"") for t in re.split(r"[,，]", inner) if t.strip().strip("'\"")]
            meta["tags"] = tags[:12]
        elif key in ("title", "summary", "updated_at"):
            meta[key] = val.strip("'\"")
    if not meta["title"]:
        meta["title"] = fallback_title
    return meta, body.strip()


def render_frontmatter(meta: dict[str, Any], body: str) -> str:
    title = str(meta.get("title") or "Untitled").replace("\n", " ").strip()[:80]
    summary = str(meta.get("summary") or "").replace("\n", " ").strip()[:180]
    enabled = "true" if meta.get("enabled", True) else "false"
    scope = normalize_scope(meta.get("scope"))
    locked = "true" if meta.get("locked", False) else "false"
    tags = [
        str(t).replace(",", "").replace("\n", " ").strip()[:32]
        for t in (meta.get("tags") or [])
        if str(t).strip()
    ][:12]
    updated_at = str(meta.get("updated_at") or _utc_now_iso()).strip()
    tags_str = "[" + ", ".join(tags) + "]"
    lines = [
        "---",
        f"title: {title}",
        f"summary: {summary}",
        f"enabled: {enabled}",
        f"scope: {scope}",
        f"locked: {locked}",
        f"tags: {tags_str}",
        f"updated_at: {updated_at}",
        "---",
        "",
        str(body or "").replace("\r\n", "\n").strip(),
        "",
    ]
    return "\n".join(lines)


def _search_tokens(text: str) -> set[str]:
    s = str(text or "").lower()
    words = set(re.findall(r"[a-z0-9_@.-]{2,}", s))
    cjk_runs = re.findall(r"[\u4e00-\u9fff]+", s)
    for run in cjk_runs:
        if len(run) == 1:
            words.add(run)
        else:
            for i in range(len(run) - 1):
                words.add(run[i : i + 2])
    return words


def _default_seed_pages() -> list[tuple[str, dict[str, Any], str]]:
    now = _utc_now_iso()
    return [
        (
            "people.md",
            {
                "title": "人脉档案",
                "summary": "重要联系人的身份、联系方式、对方助理与长期沟通特点/禁忌（纯稳定名片，不记短期进度或主线；人数增多时自动拆分为 people/<名>.md）",
                "enabled": True,
                "scope": "assistant_only",
                "locked": False,
                "tags": ["people", "contacts", "a2a"],
                "updated_at": now,
            },
            "（尚未整理：点击「立即整理」或随口交代助理记住某位联系人即可开始沉淀。）",
        ),
        (
            "projects.md",
            {
                "title": "全局事务与项目进度",
                "summary": "代码项目与非代码大事的当前阶段、关键阻塞与下一步重点（大项目自动拆分为 projects/<名>.md）",
                "enabled": True,
                "scope": "assistant_only",
                "locked": False,
                "tags": ["projects", "progress"],
                "updated_at": now,
            },
            "（尚未整理：点击「立即整理」自动汇总当前所有活跃代码与非代码事务。）",
        ),
        (
            "commitments.md",
            {
                "title": "约定与等待清单",
                "summary": "答应别人的事、在等别人回复的事与重要时间节点（办完自动划掉归档）",
                "enabled": True,
                "scope": "assistant_only",
                "locked": False,
                "tags": ["commitments", "waiting"],
                "updated_at": now,
            },
            "（当前暂无记录的约定或等待项。）",
        ),
        (
            "assistant.md",
            {
                "title": "助理自我与相处记忆",
                "summary": "仅属于本机主仆之间的私有成长记忆：身份节点、相处默契、行为纠偏与外联助理印象（不随角色包导出）",
                "enabled": True,
                "scope": "assistant_only",
                "locked": False,
                "tags": ["assistant", "self", "rapport"],
                "updated_at": now,
            },
            "（尚未整理：将从主聊天与站内信中沉淀她自己的成长节点、你们之间的相处默契与分寸纠偏。）",
        ),
        (
            "profile.md",
            {
                "title": "个人背景与长期偏好",
                "summary": "轻量化个人环境、长期方向与核心偏好（顺手轻记，可手动编辑并锁定）",
                "enabled": True,
                "scope": "assistant_only",
                "locked": False,
                "tags": ["profile", "preferences"],
                "updated_at": now,
            },
            "（按需轻记个人长期背景与偏好。）",
        ),
        (
            "stories.md",
            {
                "title": "人生片段与共同记忆",
                "summary": "珍藏用户亲口分享的人生经历、器物作品、重要文章与思想，以及与助理之间的共同记忆（增量沉淀，严禁刷新器剪枝；超长时可按主题拆分为 stories/<名>.md）",
                "enabled": True,
                "scope": "assistant_only",
                "locked": False,
                "tags": ["stories", "memories", "milestones"],
                "updated_at": now,
            },
            "（尚未整理：这里采用增量沉淀，珍藏用户亲口分享的人生故事、亲手做的器物作品、重要随笔与思想，以及和助理之间有温度的共同记忆，绝不因时间久远而剪枝。）",
        ),
    ]


HYDRATE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "summary_note": {
            "type": "string",
            "description": "1~2 句话说明本次整理新增/更新/划掉了哪些关键事实；若无实质新事实写简短说明",
        },
        "operations": {
            "type": "array",
            "description": "要对 data/memory/pages/ 执行的页面更新或归档操作列表；无实质变化时返回空数组",
            "items": {
                "type": "object",
                "properties": {
                    "op": {"type": "string", "enum": ["upsert_page", "archive_page"]},
                    "path": {
                        "type": "string",
                        "description": "相对 pages/ 的路径（小写字母/数字/连字符/斜杠，最多3层，以 .md 结尾，如 people.md、people/elevenie.md、projects/radclamp.md）",
                    },
                    "title": {"type": "string", "description": "页面标题"},
                    "summary": {"type": "string", "description": "一句话概览（用于写入 INDEX.md 目录）"},
                    "scope": {
                        "type": "string",
                        "description": "可见范围：assistant_only（默认，私人/人脉）| routines_read | workers_read | project:<名>",
                    },
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "body": {
                        "type": "string",
                        "description": "upsert_page 时的完整 Markdown 正文（不含 frontmatter，<= 9000 字，每条关键事实附轻量溯源如 [src:owner 2026-12-27] / [src:a2a 2026-12-27] / [src:session 2026-12-27]）",
                    },
                    "reason": {"type": "string", "description": "archive_page 时的归档原因"},
                },
                "required": ["op", "path"],
            },
        },
    },
    "required": ["summary_note", "operations"],
}


_HANDOFF_PRIORITY_HEADING_RE = re.compile(
    r"(进展|基线|痛点|未决|下一步|行动|结论|现状|总结|status|progress|baseline|blocker|open|next|action|summary)",
    re.IGNORECASE,
)
_HANDOFF_BOILERPLATE_HEADING_RE = re.compile(
    r"(协作定位|铁律|环境|资产|目录|ground\s*rules|iron\s*rules|environment)",
    re.IGNORECASE,
)
_CHAT_NOISE_PREFIXES: tuple[str, ...] = (
    "⚡ **后台盯盘触发**",
    "✉️ 已发站内信",
    "✉️ 收到来自",
    "✉️ 指示回复",
    "✉️ 指示发信",
    "✉️ 转交来自",
    "⚡ 已自动回复对方助理",
    "⚠️ 协议回执",
    "⚠️ 外联自动回复失败",
)


def _extract_handoff_digest(text: str, max_chars: int = 900) -> str:
    """Extract title + high-signal progress/blockers/next-step sections from a handoff doc,
    skipping boilerplate Section 1 rules so hydration actually sees project progress."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    lines = raw.splitlines()
    doc_title = ""
    sections: list[tuple[str, str]] = []
    cur_heading = ""
    cur_buf: list[str] = []

    for ln in lines:
        s = ln.strip()
        if not doc_title and s.startswith("# "):
            doc_title = s
            continue
        if s.startswith("## "):
            if cur_heading or cur_buf:
                sections.append((cur_heading, "\n".join(cur_buf).strip()))
            cur_heading = s
            cur_buf = []
        else:
            cur_buf.append(ln)
    if cur_heading or cur_buf:
        sections.append((cur_heading, "\n".join(cur_buf).strip()))

    chosen: list[str] = []
    if doc_title:
        chosen.append(doc_title)

    priority_blocks = [
        f"{h}\n{b}".strip()
        for h, b in sections
        if h and b and _HANDOFF_PRIORITY_HEADING_RE.search(h)
    ]
    if priority_blocks:
        chosen.extend(priority_blocks)
    else:
        non_boiler = [
            f"{h}\n{b}".strip()
            for h, b in sections
            if b and not (h and _HANDOFF_BOILERPLATE_HEADING_RE.search(h))
        ]
        chosen.extend(non_boiler or [raw])

    out = "\n\n".join(part for part in chosen if part).strip()
    if len(out) > max_chars:
        out = out[: max_chars - 1].rstrip() + "…"
    return out


def _format_digest_entry(v: dict[str, Any]) -> tuple[str, str]:
    """Extract compact summary & date from either modern `session_digests.json`
    (`key_decisions`/`lessons`/`last_updated_at`) or legacy (`summary`/`chronicle`/`updated_at`)."""
    upd = str(v.get("last_updated_at") or v.get("updated_at") or "").strip()
    legacy = str(v.get("summary") or v.get("chronicle") or "").strip()
    if legacy:
        return legacy[:280], upd

    parts: list[str] = []
    for field, label in (("key_decisions", "决策"), ("lessons", "经验")):
        val = v.get(field)
        if isinstance(val, list):
            clean = [str(x).strip() for x in val if str(x).strip()]
            if clean:
                parts.append(f"{label}: " + "；".join(clean[:3]))
        elif isinstance(val, str) and val.strip():
            parts.append(f"{label}: {val.strip()}")
    return " | ".join(parts)[:280], upd


class KnowledgeMemoryManager:
    """Manages `data/memory/` tree, deterministic verification, search, snapshots, and multi-source hydration."""

    def __init__(
        self,
        *,
        memory_dir: Path | None = None,
        data_dir: Path | None = None,
        daemon_url_fn: Callable[[], str] | None = None,
        engine_cfg_fn: Callable[[], dict[str, Any]] | None = None,
        on_index_changed: Callable[[int], None] | None = None,
        start_background: bool = True,
    ) -> None:
        self._data_dir = data_dir or DATA_DIR
        self._memory_dir = memory_dir or (self._data_dir / "memory")
        self._pages_dir = self._memory_dir / PAGES_DIR_NAME
        self._archive_dir = self._memory_dir / ARCHIVE_DIR_NAME
        self._snapshots_dir = self._memory_dir / SNAPSHOTS_DIR_NAME
        self._index_file = self._memory_dir / INDEX_FILE_NAME
        self._meta_file = self._memory_dir / META_FILE_NAME
        self._events_file = self._memory_dir / EVENTS_FILE_NAME

        self._daemon_url_fn = daemon_url_fn or (lambda: DAEMON_URL)
        self._engine_cfg_fn = engine_cfg_fn or (lambda: {})
        self._on_index_changed = on_index_changed

        self._lock = threading.RLock()
        self._hydrating = False
        self._last_error = ""
        self._meta: dict[str, Any] = {}
        self._stop_event = threading.Event()
        self._bg_thread: threading.Thread | None = None

        self._ensure_initialized()

        if start_background:
            self._bg_thread = threading.Thread(
                target=self._background_loop,
                name="zl-knowledge-memory",
                daemon=True,
            )
            self._bg_thread.start()

    def shutdown(self) -> None:
        self._stop_event.set()

    # ------------------------------------------------------------------
    # Initialization & metadata persistence
    # ------------------------------------------------------------------

    def _default_meta(self) -> dict[str, Any]:
        return {
            "version": 1,
            "config": {
                "auto_hydrate": True,
                "hydrate_interval_hours": 12,
                "hydrate_model": "",
                "sources": {s: True for s in DEFAULT_SOURCES},
            },
            "watermarks": {
                "assistant_chat": "",
                "a2a_mail": "",
                "sessions_and_handoffs": "",
                "plugin_events": 0,
            },
            "last_hydrated_at": "",
            "last_run_summary": "",
            "runs": [],
        }

    def _ensure_initialized(self) -> None:
        with self._lock:
            if self._data_dir == DATA_DIR:
                ensure_data_dirs()
            self._pages_dir.mkdir(parents=True, exist_ok=True)
            self._archive_dir.mkdir(parents=True, exist_ok=True)
            self._snapshots_dir.mkdir(parents=True, exist_ok=True)

            loaded: dict[str, Any] = {}
            if self._meta_file.exists():
                try:
                    raw = json.loads(self._meta_file.read_text(encoding="utf-8"))
                    if isinstance(raw, dict):
                        loaded = raw
                except Exception:
                    loaded = {}
            base = self._default_meta()
            base["version"] = int(loaded.get("version") or 1)
            cfg = dict(base["config"])
            if isinstance(loaded.get("config"), dict):
                lcfg = loaded["config"]
                if "auto_hydrate" in lcfg:
                    cfg["auto_hydrate"] = bool(lcfg["auto_hydrate"])
                if "hydrate_interval_hours" in lcfg:
                    try:
                        cfg["hydrate_interval_hours"] = max(1, min(168, int(lcfg["hydrate_interval_hours"])))
                    except Exception:
                        pass
                if "hydrate_model" in lcfg:
                    cfg["hydrate_model"] = str(lcfg["hydrate_model"] or "").strip()[:80]
                if isinstance(lcfg.get("sources"), dict):
                    merged_s = dict(cfg["sources"])
                    for k, v in lcfg["sources"].items():
                        merged_s[str(k)] = bool(v)
                    cfg["sources"] = merged_s
            base["config"] = cfg
            if isinstance(loaded.get("watermarks"), dict):
                base["watermarks"].update(loaded["watermarks"])
            base["last_hydrated_at"] = str(loaded.get("last_hydrated_at") or "")
            base["last_run_summary"] = str(loaded.get("last_run_summary") or "")
            if isinstance(loaded.get("runs"), list):
                base["runs"] = loaded["runs"][-MAX_RUN_HISTORY:]
            self._meta = base

            # Seed initial starter pages ONLY when pages/ is completely empty
            if not any(self._pages_dir.rglob("*.md")):
                for rel, pmeta, body in _default_seed_pages():
                    p = self._pages_dir / rel
                    p.parent.mkdir(parents=True, exist_ok=True)
                    p.write_text(render_frontmatter(pmeta, body), encoding="utf-8")
                self._meta["assistant_page_seeded"] = True
                self._meta["stories_page_seeded"] = True
            else:
                # One-time gentle migrations for existing memory trees: add missing core pages without touching existing files
                seed_by_rel = {rel: (pmeta, body) for rel, pmeta, body in _default_seed_pages()}
                for rel, flag_key in (("assistant.md", "assistant_page_seeded"), ("stories.md", "stories_page_seeded")):
                    if not loaded.get(flag_key):
                        dst = self._pages_dir / rel
                        if not dst.exists() and rel in seed_by_rel:
                            pmeta, body = seed_by_rel[rel]
                            dst.write_text(render_frontmatter(pmeta, body), encoding="utf-8")
                    self._meta[flag_key] = True

            self._save_meta_locked()
            self._rebuild_index_locked()

    def _save_meta_locked(self) -> None:
        tmp = self._meta_file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self._meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._meta_file)

    # ------------------------------------------------------------------
    # Safe filesystem helpers & deterministic verifier
    # ------------------------------------------------------------------

    def _resolve_page_file(self, rel_path: str) -> tuple[str, Path]:
        norm = normalize_page_path(rel_path)
        target = (self._pages_dir / norm).resolve()
        root = self._pages_dir.resolve()
        if not str(target).startswith(str(root) + os.sep):
            raise ValueError("页面路径越界")
        if target.is_symlink():
            raise ValueError("拒绝访问符号链接页面")
        return norm, target

    def _read_page_entry_locked(self, rel_path: str, file_path: Path) -> dict[str, Any]:
        raw = file_path.read_text(encoding="utf-8", errors="replace")
        fallback_title = file_path.stem.replace("-", " ").replace("_", " ").title()
        meta, body = parse_frontmatter(raw, fallback_title=fallback_title)
        branch = rel_path.split("/", 1)[0] if "/" in rel_path else Path(rel_path).stem
        return {
            "path": rel_path,
            "branch": branch,
            "title": meta["title"],
            "summary": meta["summary"],
            "enabled": bool(meta["enabled"]),
            "scope": meta["scope"],
            "locked": bool(meta["locked"]),
            "tags": list(meta["tags"]),
            "updated_at": meta["updated_at"],
            "chars": len(body),
            "needs_split": len(body) >= SPLIT_RECOMMEND_CHARS,
            "body": body,
        }

    def list_pages(self, *, include_body: bool = False) -> list[dict[str, Any]]:
        with self._lock:
            entries: list[dict[str, Any]] = []
            for p in sorted(self._pages_dir.rglob("*.md")):
                if p.is_symlink() or not p.is_file():
                    continue
                rel = p.relative_to(self._pages_dir).as_posix()
                try:
                    entry = self._read_page_entry_locked(rel, p)
                except Exception:
                    continue
                if not include_body:
                    entry.pop("body", None)
                entries.append(entry)
            # Sort core pages first, then alphabetical by branch/path
            core_order = {p: i for i, p in enumerate(CORE_MEMORY_PAGES)}
            entries.sort(key=lambda e: (core_order.get(e["path"], 10), e["branch"], e["path"]))
            return entries

    def get_page(self, rel_path: str) -> dict[str, Any]:
        with self._lock:
            norm, target = self._resolve_page_file(rel_path)
            if not target.is_file():
                raise FileNotFoundError(f"记忆页面不存在：{norm}")
            return self._read_page_entry_locked(norm, target)

    def verify_page_write(
        self,
        rel_path: str,
        *,
        body: str,
        title: str = "",
        summary: str = "",
        actor: str = "user",
    ) -> list[str]:
        """Deterministic structural & security verifier (0 LLM tokens)."""
        errors: list[str] = []
        try:
            norm, target = self._resolve_page_file(rel_path)
        except ValueError as exc:
            return [str(exc)]

        body_str = str(body or "")
        if len(body_str) > MAX_PAGE_CHARS:
            errors.append(
                f"页面 {norm} 正文长度 {len(body_str)} 超过单页硬上限 {MAX_PAGE_CHARS} 字符，请压缩或拆分为子页"
            )
        combined = f"{title}\n{summary}\n{body_str}"
        secret_err = check_no_secrets(combined)
        if secret_err:
            errors.append(f"页面 {norm} {secret_err}")

        if actor != "user" and target.is_file():
            try:
                existing = self._read_page_entry_locked(norm, target)
                if existing.get("locked"):
                    errors.append(f"页面 {norm} 已被用户锁定（locked=true），自动整理禁止修改")
            except Exception:
                pass
        return errors

    def _create_snapshot_locked(self, reason: str) -> str:
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = _slugify(reason)[:24]
        snap_id = f"snap_{ts}_{slug}_{uuid.uuid4().hex[:4]}"
        dst = self._snapshots_dir / snap_id
        dst.mkdir(parents=True, exist_ok=True)
        shutil.copytree(self._pages_dir, dst / PAGES_DIR_NAME, dirs_exist_ok=True)
        if self._index_file.is_file():
            shutil.copy2(self._index_file, dst / INDEX_FILE_NAME)
        meta_info = {"id": snap_id, "reason": reason[:80], "created_at": _utc_now_iso()}
        (dst / "snapshot.json").write_text(json.dumps(meta_info, ensure_ascii=False, indent=2), encoding="utf-8")

        # Prune older snapshots beyond MAX_SNAPSHOTS
        snaps = sorted([d for d in self._snapshots_dir.iterdir() if d.is_dir()], key=lambda d: d.name)
        for old in snaps[:-MAX_SNAPSHOTS]:
            shutil.rmtree(old, ignore_errors=True)
        return snap_id

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            out: list[dict[str, Any]] = []
            for d in sorted(self._snapshots_dir.iterdir(), key=lambda x: x.name, reverse=True):
                if not d.is_dir():
                    continue
                mf = d / "snapshot.json"
                info: dict[str, Any] = {"id": d.name, "reason": "", "created_at": ""}
                if mf.is_file():
                    try:
                        parsed = json.loads(mf.read_text(encoding="utf-8"))
                        if isinstance(parsed, dict):
                            info.update(parsed)
                    except Exception:
                        pass
                out.append(info)
            return out[:MAX_SNAPSHOTS]

    def restore_snapshot(self, snap_id: str) -> dict[str, Any]:
        clean_id = str(snap_id or "").strip()
        if not clean_id or "/" in clean_id or "\\" in clean_id or ".." in clean_id:
            raise ValueError("无效的快照 ID")
        with self._lock:
            src_dir = self._snapshots_dir / clean_id / PAGES_DIR_NAME
            if not src_dir.is_dir():
                raise FileNotFoundError(f"快照不存在：{clean_id}")
            self._create_snapshot_locked("before_restore")
            for existing in list(self._pages_dir.iterdir()):
                if existing.is_dir():
                    shutil.rmtree(existing, ignore_errors=True)
                else:
                    existing.unlink(missing_ok=True)
            shutil.copytree(src_dir, self._pages_dir, dirs_exist_ok=True)
            self._meta["version"] = int(self._meta.get("version") or 1) + 1
            self._save_meta_locked()
            self._rebuild_index_locked()
            ver = int(self._meta["version"])
        self._emit_index_changed(ver)
        return self.get_snapshot()

    def _rebuild_index_locked(self) -> str:
        """Deterministically rebuild L1 `INDEX.md` (<= MAX_INDEX_CHARS) from all enabled pages."""
        pages = self.list_pages(include_body=False)
        active = [p for p in pages if p.get("enabled", True)]
        disabled_cnt = len(pages) - len(active)

        header = (
            f"# Personal Knowledge Memory Index (v{self._meta.get('version', 1)})\n"
            f"_Active pages: {len(active)} (disabled: {disabled_cnt}) · Updated: {_local_now_str()}_\n\n"
        )
        lines: list[str] = [header]
        budget = MAX_INDEX_CHARS - len(header) - 120
        used = 0
        omitted = 0

        for p in active:
            summary = str(p.get("summary") or "").strip()[:90]
            scope_tag = "" if p.get("scope") == "assistant_only" else f" [{p.get('scope')}]"
            lock_tag = " [locked]" if p.get("locked") else ""
            entry_line = f"- `{p['path']}` — **{p['title']}**{scope_tag}{lock_tag}: {summary or '(no summary)'}\n"
            if used + len(entry_line) > budget:
                omitted += 1
                continue
            lines.append(entry_line)
            used += len(entry_line)

        if omitted > 0:
            lines.append(f"\n_...and {omitted} more pages (use `memory-search <query>` to locate)._\n")

        index_text = "".join(lines)
        tmp = self._index_file.with_suffix(".md.tmp")
        tmp.write_text(index_text, encoding="utf-8")
        os.replace(tmp, self._index_file)
        return index_text

    def _emit_index_changed(self, version: int) -> None:
        if self._on_index_changed is not None:
            try:
                self._on_index_changed(version)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # CRUD operations (user UI / CLI / assistant ctl)
    # ------------------------------------------------------------------

    def upsert_page(
        self,
        rel_path: str,
        *,
        body: str | None = None,
        append_text: str | None = None,
        title: str | None = None,
        summary: str | None = None,
        enabled: bool | None = None,
        scope: str | None = None,
        locked: bool | None = None,
        tags: list[str] | None = None,
        actor: str = "user",
        snapshot_reason: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            norm, target = self._resolve_page_file(rel_path)
            existing = self._read_page_entry_locked(norm, target) if target.is_file() else None

            if existing is not None:
                eff_title = title.strip() if (title is not None and title.strip()) else existing["title"]
                eff_summary = summary.strip() if summary is not None else existing["summary"]
                eff_enabled = bool(enabled) if enabled is not None else bool(existing["enabled"])
                eff_scope = normalize_scope(scope) if scope is not None else existing["scope"]
                eff_locked = bool(locked) if locked is not None else bool(existing["locked"])
                eff_tags = list(tags) if tags is not None else list(existing["tags"])
                if append_text is not None and str(append_text).strip():
                    prev_b = existing["body"].strip()
                    if prev_b.startswith("（尚未整理") or prev_b.startswith("（当前暂无") or prev_b.startswith("（按需轻记"):
                        prev_b = ""
                    eff_body = (prev_b + "\n" + str(append_text).strip()).strip() if prev_b else str(append_text).strip()
                elif body is not None:
                    eff_body = str(body).strip()
                else:
                    eff_body = existing["body"]
            else:
                eff_title = (title or "").strip() or Path(norm).stem.replace("-", " ").replace("_", " ").title()
                eff_summary = (summary or "").strip()
                eff_enabled = True if enabled is None else bool(enabled)
                eff_scope = normalize_scope(scope)
                eff_locked = False if locked is None else bool(locked)
                eff_tags = list(tags or [])
                if append_text is not None and str(append_text).strip():
                    eff_body = str(append_text).strip()
                else:
                    eff_body = str(body or "").strip()

            errs = self.verify_page_write(norm, body=eff_body, title=eff_title, summary=eff_summary, actor=actor)
            if errs:
                raise ValueError("；".join(errs))

            if snapshot_reason:
                self._create_snapshot_locked(snapshot_reason)

            pmeta = {
                "title": eff_title,
                "summary": eff_summary,
                "enabled": eff_enabled,
                "scope": eff_scope,
                "locked": eff_locked,
                "tags": eff_tags,
                "updated_at": _utc_now_iso(),
            }
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".md.tmp")
            tmp.write_text(render_frontmatter(pmeta, eff_body), encoding="utf-8")
            os.replace(tmp, target)

            self._meta["version"] = int(self._meta.get("version") or 1) + 1
            self._save_meta_locked()
            self._rebuild_index_locked()
            ver = int(self._meta["version"])
            saved = self._read_page_entry_locked(norm, target)

        self._emit_index_changed(ver)
        return saved

    def archive_page(self, rel_path: str, *, reason: str = "", actor: str = "user") -> dict[str, Any]:
        with self._lock:
            norm, target = self._resolve_page_file(rel_path)
            if not target.is_file():
                raise FileNotFoundError(f"记忆页面不存在：{norm}")
            existing = self._read_page_entry_locked(norm, target)
            if actor != "user" and existing.get("locked"):
                raise ValueError(f"页面 {norm} 已锁定，自动整理禁止归档")
            if actor != "user" and norm == "stories.md":
                raise ValueError("核心故事页 stories.md 采用增量沉淀策略，自动整理禁止归档")
            self._create_snapshot_locked(f"archive_{Path(norm).stem}")
            ym = datetime.now().strftime("%Y-%m")
            arc_dir = self._archive_dir / ym
            arc_dir.mkdir(parents=True, exist_ok=True)
            flat_name = norm.replace("/", "__")
            arc_path = arc_dir / f"{int(time.time())}_{flat_name}"
            note_hdr = f"\n\n<!-- archived_at={_utc_now_iso()} reason={reason[:120]} -->\n"
            arc_path.write_text(target.read_text(encoding="utf-8") + note_hdr, encoding="utf-8")
            target.unlink(missing_ok=True)
            self._cleanup_empty_dirs_locked(self._pages_dir)

            self._meta["version"] = int(self._meta.get("version") or 1) + 1
            self._save_meta_locked()
            self._rebuild_index_locked()
            ver = int(self._meta["version"])
        self._emit_index_changed(ver)
        return {"ok": True, "archived_from": norm, "archived_to": arc_path.relative_to(self._memory_dir).as_posix()}

    def delete_page(self, rel_path: str) -> bool:
        with self._lock:
            norm, target = self._resolve_page_file(rel_path)
            if not target.is_file():
                return False
            self._create_snapshot_locked(f"delete_{Path(norm).stem}")
            target.unlink(missing_ok=True)
            self._cleanup_empty_dirs_locked(self._pages_dir)
            self._meta["version"] = int(self._meta.get("version") or 1) + 1
            self._save_meta_locked()
            self._rebuild_index_locked()
            ver = int(self._meta["version"])
        self._emit_index_changed(ver)
        return True

    @staticmethod
    def _cleanup_empty_dirs_locked(root: Path) -> None:
        for d in sorted([p for p in root.rglob("*") if p.is_dir()], key=lambda x: len(x.parts), reverse=True):
            try:
                if not any(d.iterdir()):
                    d.rmdir()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # Search & Prompt Formatting (0-token local retrieval + L1 Index)
    # ------------------------------------------------------------------

    def search_pages(
        self,
        query: str,
        *,
        scope_filter: str | None = None,
        include_disabled: bool = False,
        include_archive: bool = False,
        limit: int = 10,
    ) -> list[dict[str, Any]]:
        q_raw = str(query or "").strip()
        q_low = q_raw.lower()
        q_tokens = _search_tokens(q_raw)
        if not q_raw:
            return []

        candidates: list[tuple[float, dict[str, Any]]] = []
        with self._lock:
            pages = self.list_pages(include_body=True)
            for p in pages:
                if not include_disabled and not p.get("enabled", True):
                    continue
                if scope_filter and not self._scope_allows(p.get("scope", "assistant_only"), scope_filter):
                    continue
                score = self._score_entry(q_low, q_tokens, p)
                if score > 0:
                    candidates.append((score, {**p, "archived": False}))

            if include_archive and self._archive_dir.is_dir():
                for ap in sorted(self._archive_dir.rglob("*.md"), reverse=True)[:120]:
                    if ap.is_symlink() or not ap.is_file():
                        continue
                    try:
                        rel = ap.relative_to(self._memory_dir).as_posix()
                        entry = self._read_page_entry_locked(rel, ap)
                        if scope_filter and not self._scope_allows(entry.get("scope", "assistant_only"), scope_filter):
                            continue
                        score = self._score_entry(q_low, q_tokens, entry) * 0.75
                        if score > 0:
                            candidates.append((score, {**entry, "archived": True}))
                    except Exception:
                        continue

        candidates.sort(key=lambda pair: pair[0], reverse=True)
        out: list[dict[str, Any]] = []
        for score, item in candidates[: max(1, min(int(limit), 30))]:
            snippet = self._extract_snippet(item.get("body") or "", q_low)
            out.append(
                {
                    "path": item["path"],
                    "title": item["title"],
                    "summary": item["summary"],
                    "scope": item["scope"],
                    "enabled": item["enabled"],
                    "locked": item["locked"],
                    "archived": item["archived"],
                    "updated_at": item["updated_at"],
                    "score": round(score, 2),
                    "snippet": snippet,
                }
            )
        return out

    @staticmethod
    def _scope_allows(page_scope: str, consumer: str) -> bool:
        c = str(consumer or "").strip().lower()
        if c == "assistant":
            return True
        if c in ("collab", "chatgroup", "external"):
            return False
        if c == "routine":
            return page_scope in ("routines_read", "workers_read") or page_scope.startswith("project:")
        if c == "worker":
            return page_scope == "workers_read"
        if c.startswith("project:"):
            return page_scope == "workers_read" or page_scope.lower() == c
        return False

    @staticmethod
    def _score_entry(q_low: str, q_tokens: set[str], entry: dict[str, Any]) -> float:
        title = str(entry.get("title") or "").lower()
        summary = str(entry.get("summary") or "").lower()
        path = str(entry.get("path") or "").lower()
        tags = " ".join(str(t).lower() for t in (entry.get("tags") or []))
        body = str(entry.get("body") or "").lower()

        score = 0.0
        if q_low in title:
            score += 12.0
        if q_low in path:
            score += 10.0
        if q_low in tags:
            score += 8.0
        if q_low in summary:
            score += 6.0
        if q_low in body:
            score += 4.0

        if q_tokens:
            hdr_toks = _search_tokens(f"{title} {path} {tags} {summary}")
            body_toks = _search_tokens(body[:4000])
            hdr_hits = len(q_tokens & hdr_toks)
            body_hits = len(q_tokens & body_toks)
            score += hdr_hits * 2.5 + body_hits * 0.8
        return score

    @staticmethod
    def _extract_snippet(body: str, q_low: str, radius: int = 110) -> str:
        text = str(body or "").strip()
        if not text:
            return ""
        idx = text.lower().find(q_low)
        if idx == -1:
            return text[:220]
        start = max(0, idx - radius)
        end = min(len(text), idx + len(q_low) + radius)
        prefix = "…" if start > 0 else ""
        suffix = "…" if end < len(text) else ""
        return prefix + text[start:end].replace("\n", " ") + suffix

    def get_index_prompt(self) -> tuple[str, int]:
        """Return compact L1 `INDEX.md` text and version for stable Prefix Caching in assistant bootstrap."""
        with self._lock:
            ver = int(self._meta.get("version") or 1)
            if not self._index_file.is_file():
                self._rebuild_index_locked()
            txt = self._index_file.read_text(encoding="utf-8", errors="replace").strip()
            return txt[:MAX_INDEX_CHARS], ver

    def get_worker_context_for_project(self, project: str) -> str:
        """Return ONLY explicitly authorized `workers_read` / `project:<name>` pages for a work session."""
        proj = str(project or "").strip()
        consumer = f"project:{proj}" if proj else "worker"
        blocks: list[str] = []
        total = 0
        with self._lock:
            for p in self.list_pages(include_body=True):
                if not p.get("enabled", True):
                    continue
                if not self._scope_allows(p.get("scope", "assistant_only"), consumer):
                    continue
                body = str(p.get("body") or "").strip()
                if not body or body.startswith("（尚未整理"):
                    continue
                chunk = f"### {p['title']} (`{p['path']}`)\n{body[:2400]}"
                if total + len(chunk) > 6000:
                    break
                blocks.append(chunk)
                total += len(chunk)
        return "\n\n".join(blocks)

    # ------------------------------------------------------------------
    # Open Plugin Event Bus (`inbox_events.jsonl`)
    # ------------------------------------------------------------------

    def ingest_event(
        self,
        *,
        source: str,
        text: str,
        kind: str = "fact",
        topic_hint: str = "",
        entity: str = "",
        ts: str = "",
    ) -> dict[str, Any]:
        clean_src = _slugify(source or "plugin")
        clean_text = str(text or "").strip()[:1600]
        if not clean_text:
            raise ValueError("事件内容不能为空")
        sec = check_no_secrets(clean_text)
        if sec:
            raise ValueError(sec)
        ev = {
            "id": f"ev-{uuid.uuid4().hex[:10]}",
            "source": clean_src,
            "kind": str(kind or "fact").strip()[:32],
            "topic_hint": str(topic_hint or "").strip()[:64],
            "entity": str(entity or "").strip()[:64],
            "text": clean_text,
            "ts": str(ts or _utc_now_iso()),
        }
        with self._lock:
            with self._events_file.open("a", encoding="utf-8") as f:
                f.write(json.dumps(ev, ensure_ascii=False) + "\n")
        return ev

    # ------------------------------------------------------------------
    # Config & Snapshot for UI
    # ------------------------------------------------------------------

    def update_config(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            cfg = self._meta["config"]
            if "auto_hydrate" in patch and patch["auto_hydrate"] is not None:
                cfg["auto_hydrate"] = bool(patch["auto_hydrate"])
            if "hydrate_interval_hours" in patch and patch["hydrate_interval_hours"] is not None:
                cfg["hydrate_interval_hours"] = max(1, min(168, int(patch["hydrate_interval_hours"])))
            if "hydrate_model" in patch and patch["hydrate_model"] is not None:
                cfg["hydrate_model"] = str(patch["hydrate_model"]).strip()[:80]
            if isinstance(patch.get("sources"), dict):
                sources = dict(cfg.get("sources") or {})
                for k, v in patch["sources"].items():
                    sources[str(k)] = bool(v)
                cfg["sources"] = sources
            self._save_meta_locked()
        return self.get_snapshot()

    def get_snapshot(self) -> dict[str, Any]:
        with self._lock:
            pages = self.list_pages(include_body=False)
            index_md, ver = self.get_index_prompt()
            arc_count = sum(1 for p in self._archive_dir.rglob("*.md") if p.is_file()) if self._archive_dir.is_dir() else 0
            return {
                "ok": True,
                "version": ver,
                "memory_dir": str(self._memory_dir),
                "pages": pages,
                "page_count": len(pages),
                "enabled_count": sum(1 for p in pages if p.get("enabled", True)),
                "archived_count": arc_count,
                "index_md": index_md,
                "config": json.loads(json.dumps(self._meta.get("config") or {})),
                "watermarks": json.loads(json.dumps(self._meta.get("watermarks") or {})),
                "hydrating": self._hydrating,
                "last_hydrated_at": self._meta.get("last_hydrated_at") or "",
                "last_run_summary": self._meta.get("last_run_summary") or "",
                "last_error": self._last_error,
                "runs": list(self._meta.get("runs") or [])[-12:],
                "snapshots": self.list_snapshots(),
            }

    # ------------------------------------------------------------------
    # Multi-Source Fresh Snapshot Collectors ($0 Change Gate + Whole-Page Refresh!)
    # ------------------------------------------------------------------

    def _collect_source_deltas(self, *, force: bool = False) -> tuple[dict[str, Any], dict[str, Any], str]:
        """Check watermarks at $0; when any source changed (or force=True), return a
        compact fresh reality window across enabled sources for whole-page refresh.

        Returns `(snapshot_sections, next_watermarks, fingerprint_hash)`.
        """
        with self._lock:
            sources_cfg = dict((self._meta.get("config") or {}).get("sources") or {})
            wm = dict(self._meta.get("watermarks") or {})

        sections: dict[str, Any] = {}
        next_wm = dict(wm)
        changed_sources: list[str] = []

        # 1. Assistant Chat (`data/assistant_session.json`)
        if sources_cfg.get("assistant_chat", True):
            as_file = self._data_dir / "assistant_session.json"
            if as_file.is_file():
                try:
                    raw = json.loads(as_file.read_text(encoding="utf-8"))
                    msgs = [m for m in (raw.get("messages") or []) if isinstance(m, dict)]
                    last_id = str(wm.get("assistant_chat") or "")
                    newest_id = str(msgs[-1].get("id") or "") if msgs else ""
                    if newest_id and newest_id != last_id:
                        changed_sources.append("assistant_chat")
                    if newest_id:
                        next_wm["assistant_chat"] = newest_id
                    # Fresh sliding window (recent 60 meaningful turns, filtering mail/watcher noise)
                    cleaned_chat: list[str] = []
                    for m in msgs[-120:]:
                        role = str(m.get("role") or "")
                        content = str(m.get("content") or "").strip()
                        if not content or role not in ("user", "assistant"):
                            continue
                        if content.startswith(_CHAT_NOISE_PREFIXES):
                            continue
                        ts = str(m.get("created_at") or "")[:10]
                        cleaned_chat.append(f"[{ts} {role}] {content[:400]}")
                    if cleaned_chat:
                        sections["assistant_chat"] = cleaned_chat[-60:]
                except Exception:
                    pass

        # 2. A2A Mail & Contacts (`data/a2a_mail.json`)
        if sources_cfg.get("a2a_mail", True):
            a2a_file = self._data_dir / "a2a_mail.json"
            if a2a_file.is_file():
                try:
                    raw = json.loads(a2a_file.read_text(encoding="utf-8"))
                    contacts = raw.get("contacts") or {}
                    msgs = [m for m in (raw.get("messages") or []) if isinstance(m, dict)]
                    last_id = str(wm.get("a2a_mail") or "")
                    newest_id = str(msgs[-1].get("id") or "") if msgs else ""
                    if newest_id and newest_id != last_id:
                        changed_sources.append("a2a_mail")
                    if newest_id:
                        next_wm["a2a_mail"] = newest_id
                    contact_lines: list[str] = []
                    known_keys: set[str] = set()
                    for ck, c in (contacts.items() if isinstance(contacts, dict) else []):
                        if not isinstance(c, dict):
                            continue
                        known_keys.add(str(ck))
                        alias = str(c.get("alias") or "").strip()
                        aname = str(c.get("assistant_name") or "").strip()
                        addr = str(c.get("address") or ck).strip()
                        note = str(c.get("note") or "").strip()
                        mode = str(c.get("reply_mode") or "manual")
                        contact_lines.append(
                            f"- {alias or ck} (addr={addr}, assistant={aname or '?'}, mode={mode}"
                            + (f", note={note}" if note else "")
                            + ")"
                        )

                    # Stratified per-peer sampling so high-volume peers never drown out quieter correspondents
                    by_peer: dict[str, list[tuple[int, dict[str, Any]]]] = {}
                    for idx, m in enumerate(msgs):
                        ck = str(m.get("contact_key") or m.get("from") or m.get("to") or "").strip() or "unknown"
                        by_peer.setdefault(ck, []).append((idx, m))

                    # Surface any peers that appear in mail history even if not in `contacts`
                    for ck, peer_entries in sorted(
                        by_peer.items(), key=lambda kv: kv[1][-1][0], reverse=True
                    )[:20]:
                        if ck not in known_keys and ck != "unknown":
                            last_ts = str(peer_entries[-1][1].get("received_at") or "")[:10]
                            contact_lines.append(f"- {ck} (history_only, msgs={len(peer_entries)}, last={last_ts})")

                    selected_by_idx: dict[int, dict[str, Any]] = {}
                    # Guarantee latest 3 messages for every peer (up to 20 most recently active peers)
                    for _ck, peer_entries in sorted(
                        by_peer.items(), key=lambda kv: kv[1][-1][0], reverse=True
                    )[:20]:
                        for idx, m in peer_entries[-3:]:
                            selected_by_idx[idx] = m
                    # Plus latest 20 messages globally
                    start_global = max(0, len(msgs) - 20)
                    for idx in range(start_global, len(msgs)):
                        selected_by_idx[idx] = msgs[idx]

                    mail_lines: list[str] = []
                    for idx in sorted(selected_by_idx.keys())[-65:]:
                        m = selected_by_idx[idx]
                        d = str(m.get("direction") or "")
                        ck = str(m.get("contact_key") or "")
                        ts = str(m.get("received_at") or "")[:10]
                        st = str(m.get("local_status") or "")
                        summ = str(m.get("summary") or m.get("for_user") or m.get("body") or "").strip()[:280]
                        if summ:
                            mail_lines.append(f"[{ts} {d} peer={ck} status={st}] {summ}")
                    if contact_lines or mail_lines:
                        sections["a2a_mail"] = {
                            "contacts": contact_lines,
                            "recent_messages": mail_lines,
                        }
                except Exception:
                    pass

        # 3. Managed Sessions + Style Session Digests + Handoffs
        if sources_cfg.get("sessions_and_handoffs", True):
            sess_lines: list[str] = []
            fp_parts: list[str] = []
            # 3a. Live daemon snapshot (read-only, active sessions prioritized over hibernated!)
            try:
                base = self._daemon_url_fn().rstrip("/")
                with httpx.Client(trust_env=False, timeout=5.0) as c:
                    r = c.get(f"{base}/api/snapshot")
                    if r.status_code == 200:
                        raw_items = [it for it in (r.json().get("items") or []) if isinstance(it, dict)]

                        def _item_sort_key(it: dict[str, Any]) -> tuple[int, str]:
                            mem_d = it.get("memory") if isinstance(it.get("memory"), dict) else {}
                            is_hib = bool(mem_d.get("hibernated")) or str(it.get("state") or "") == "hibernated"
                            return (0 if is_hib else 1, str(it.get("updated_at") or ""))

                        raw_items.sort(key=_item_sort_key, reverse=True)
                        for it in raw_items[:30]:
                            title = str(it.get("title") or "")
                            proj = str(it.get("project") or "")
                            st = str(it.get("state") or "")
                            upd = str(it.get("updated_at") or "")[:10]
                            mem = it.get("memory") or {}
                            recap = str(mem.get("recap_one_line") or it.get("last_agent_preview") or "").strip()[:180]
                            sess_lines.append(f"- [{st}] {title} (proj={proj or '-'}, {upd}): {recap}")
                            fp_parts.append(f"{it.get('work_id')}:{st}:{upd}:{recap[:36]}")
            except Exception:
                pass

            # 3b. Style memory session digests (compact historical project summaries, sorted by recency)
            dig_file = self._data_dir / "style_memory" / "session_digests.json"
            digest_lines: list[str] = []
            if dig_file.is_file():
                try:
                    digs = json.loads(dig_file.read_text(encoding="utf-8"))
                    if isinstance(digs, dict):
                        parsed_digs: list[tuple[str, str, str, str]] = []
                        for k, v in digs.items():
                            if not isinstance(v, dict):
                                continue
                            summ, upd_full = _format_digest_entry(v)
                            if not summ:
                                continue
                            pj = str(v.get("project") or v.get("title") or k)[:48]
                            parsed_digs.append((upd_full, str(k), pj, summ))
                        parsed_digs.sort(key=lambda x: x[0], reverse=True)
                        for upd_full, k, pj, summ in parsed_digs[:20]:
                            upd_day = upd_full[:10]
                            digest_lines.append(f"- [{upd_day}] {pj}: {summ}")
                            fp_parts.append(f"dig:{k}:{upd_day}")
                except Exception:
                    pass

            # 3c. Recent handoff docs (section-aware digest: progress/baseline/blockers/next steps)
            handoff_lines: list[str] = []
            hdir = self._data_dir / "handoffs"
            if hdir.is_dir():
                try:
                    hfiles = sorted(hdir.glob("*.md"), key=lambda x: x.stat().st_mtime, reverse=True)[:6]
                    for hf in hfiles:
                        mtime = int(hf.stat().st_mtime)
                        fp_parts.append(f"ho:{hf.name}:{mtime}")
                        txt = hf.read_text(encoding="utf-8", errors="replace")
                        digest_txt = _extract_handoff_digest(txt, max_chars=900)
                        if digest_txt:
                            handoff_lines.append(f"### {hf.name}\n{digest_txt}")
                except Exception:
                    pass

            sess_fp = hashlib.sha256("\n".join(sorted(fp_parts)).encode("utf-8")).hexdigest()[:16] if fp_parts else ""
            prev_fp = str(wm.get("sessions_and_handoffs") or "")
            if sess_fp and sess_fp != prev_fp:
                changed_sources.append("sessions_and_handoffs")
            if sess_fp:
                next_wm["sessions_and_handoffs"] = sess_fp
            if sess_lines or digest_lines or handoff_lines:
                sections["sessions_and_handoffs"] = {
                    "live_sessions": sess_lines,
                    "session_digests": digest_lines,
                    "recent_handoffs": handoff_lines,
                }

        # 4. Open Plugin Events Bus (`data/memory/inbox_events.jsonl`)
        if sources_cfg.get("plugin_events", True) and self._events_file.is_file():
            try:
                all_lines = [l for l in self._events_file.read_text(encoding="utf-8", errors="replace").splitlines() if l.strip()]
                last_line_no = int(wm.get("plugin_events") or 0)
                if len(all_lines) > last_line_no:
                    changed_sources.append("plugin_events")
                next_wm["plugin_events"] = len(all_lines)
                parsed_evs: list[str] = []
                for l in all_lines[-30:]:
                    try:
                        ev = json.loads(l)
                        parsed_evs.append(
                            f"[{str(ev.get('ts') or '')[:10]} src={ev.get('source')} kind={ev.get('kind')} "
                            f"entity={ev.get('entity') or '-'} topic={ev.get('topic_hint') or '-'}] {str(ev.get('text') or '')[:260]}"
                        )
                    except Exception:
                        continue
                if parsed_evs:
                    sections["plugin_events"] = parsed_evs
            except Exception:
                pass

        # $0 pre-check gate: if nothing changed since last run and not forced, skip LLM!
        if not force and not changed_sources:
            return {}, next_wm, ""
        if not sections:
            return {}, next_wm, ""

        fp = hashlib.sha256(json.dumps(sections, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:16]
        return sections, next_wm, fp

    def _resolve_hydrate_engine(self) -> tuple[bool, str, str]:
        cfg = self._meta.get("config") or {}
        explicit_model = str(cfg.get("hydrate_model") or "").strip()
        ecfg = self._engine_cfg_fn() or {}
        eff = str(ecfg.get("effective_engine") or "agy").strip().lower()
        prefer_codex = eff == "codex" or not _has_agy_exe()
        codex_model = explicit_model if (prefer_codex and explicit_model) else str(ecfg.get("codex_model") or "")
        agy_model = explicit_model if (not prefer_codex and explicit_model) else "gemini-4-neon-low"
        return prefer_codex, agy_model, codex_model

    def _build_hydration_prompt(self, sections: dict[str, Any]) -> str:
        index_md, _ = self.get_index_prompt()
        existing_pages = self.list_pages(include_body=True)
        existing_blocks: list[str] = []
        locked_paths: list[str] = []
        total_chars = 0
        for p in existing_pages:
            if p.get("locked"):
                locked_paths.append(p["path"])
                existing_blocks.append(f"### `{p['path']}` [LOCKED - DO NOT MODIFY] ({p['title']})\n{p['summary']}")
                continue
            body_preview = str(p.get("body") or "")[:3200]
            blk = (
                f"### `{p['path']}` | title={p['title']} | scope={p['scope']} | chars={p['chars']}"
                f"{' [NEEDS_SPLIT]' if p.get('needs_split') else ''}\n{body_preview}"
            )
            if total_chars + len(blk) > 22_000:
                continue
            existing_blocks.append(blk)
            total_chars += len(blk)

        delta_json = json.dumps(sections, ensure_ascii=False, indent=2)
        if len(delta_json) > 42_000:
            delta_json = delta_json[:42_000] + "\n... (truncated)"

        en = is_english()
        if en:
            locked_note_en = f"\n- Strictly NEVER modify locked pages: {', '.join(locked_paths)}" if locked_paths else ""
            return f"""You are Swarmunity's Personal Knowledge Memory Refresher.
Your job is to update `data/memory/pages/` based on the latest global state snapshot using TWO distinct strategies:
- **Work pages (`projects.md`, `commitments.md`)**: Whole-page **Refresh & Prune** (coarse, crisp, active forgetting).
- **Personal stories & shared memories (`stories.md`, `stories/<slug>.md`)**: **Preserve & Merge** (incremental preservation — NEVER prune due to age!).

Do NOT call external tools. Output strictly valid JSON matching the schema. Write clean, concise English.

[Core Rules: Separate Work Pruning from Permanent Story Preservation]
1. **Work Pages (`projects.md` / `commitments.md`) — Whole-Page Refresh & Active Pruning**:
   - Rewrite target work pages as a crisp current-state snapshot, NOT an append-only changelog.
   - Actively delete completed, expired, superseded items, or one-off work hiccups (no "recently completed archive" dump).
   - **Strictly FORBID transient work noise**:
     * NO commit hashes, PR numbers, OTA/package build numbers, or single-run sample filenames.
     * NO minute-level timestamps, message counts (e.g. "102 mails"), or ephemeral daily errands.
     * NO transient runtime/network/API/proxy/SSH errors or one-off cleanup chores — live dashboard cards already show runtime state.
     * NO duplicating coding-style preferences from `style_memory`, and NO copying developer rules from `AGENTS.md` / system prompts.
2. **Personal Stories & Shared Memories (`stories.md`) — Preserve & Merge (NEVER Prune Old Stories!)**:
   - Dedicated permanent home for: life experiences & turning points shared directly by the user, handcrafted artifacts/creations/works, important essays & personal philosophy, deep friendships & past memories, and warm shared milestones/memorable moments with the assistant.
   - **HARD IRON RULE**: When updating `stories.md`, **NEVER delete existing personal stories or shared memories that remain true** — never treat previously shared stories as "outdated logs" or "trivial anecdotes"!
   - Only append newly shared stories, merge duplicate wording, or condense/split into `stories/<slug>.md` when the page approaches its size limit, so the user never has to repeat the same personal story twice.
3. **Per-Page Responsibilities & Size Budgets (6 Core Pages)**:
   - **`people.md` (target 250~700 chars)**: Pure stable rolodex — at most 2 concise bullets per person (identity/address/assistant + relationship & communication traits/boundaries). **Preserve stable long-term personal traits** (e.g., high-school classmate, department/org, typical work-rest schedule) and never wash them out as transient info. Still **forbid** "current mainline", last-message logs, one-off reminders, or short-term project status.
   - **`projects.md` (target 400~1000 chars)**: Only **currently active mainline projects**, 1~2 sentences each (stage + core direction/main blocker). Delete finished or long-dormant work.
   - **`commitments.md` (target 150~500 chars)**: Only real cross-person/cross-session promises, waiting-on replies, or major user-held items (typically 3~8 items). Never copy every `waiting_input` card from the dashboard. Delete once closed.
   - **`assistant.md` (target 250~550 chars)**: Distilled long-term identity & rapport — concise origin/role, 3~5 durable collaboration principles distilled from user corrections, and 1-sentence impressions of peer assistants.
   - **`profile.md` (target 200~500 chars)**: Long-term stable objective background (handles/identifiers, communication tone baseline, education/career roots, enduring hobbies/preferences). Do not duplicate `assistant.md` or `stories.md`.
   - **`stories.md` (target 400~1500 chars, Preserve & Merge)**: User-shared life stories, handcrafted works/artifacts, key essays/ideas, cherished past relationships, and warm shared milestones with the assistant. If exceeding single-page budget, split by theme into `stories/<slug>.md` rather than deleting older entries.
4. **Split-on-Grow (only when truly large)**:
   - Split subpages (`people/<slug>.md`, `projects/<slug>.md`, `stories/<slug>.md`) only when marked `[NEEDS_SPLIT]` or when `stories.md` exceeds its single-page budget; keep the 6 core pages tidy otherwise.
5. **Boundaries & Security Red Lines**:
   - Attach compact provenance tags where helpful (`[src:owner]`, `[src:a2a]`, `[src:session]`) without spamming timestamps.
   - **NEVER record a peer's A2A proposal as "approved by the user"**. **NEVER write plaintext passwords, SSH credentials, API keys, tokens, or internal secrets!**{locked_note_en}
   - Default `scope` is `assistant_only` (preserve existing non-default scope on existing pages).

[Current L1 Index (`INDEX.md`)]
{index_md}

[Current Existing Pages (Refresh & Prune work pages; Preserve & Merge `stories.md` — NEVER delete existing true stories)]
{chr(10).join(existing_blocks)}

[Latest Global State Snapshot]
{delta_json}
"""

        locked_note = f"\n- 严格禁止修改已锁定页面：{', '.join(locked_paths)}" if locked_paths else ""

        return f"""你是 Swarmunity 的个人知识档案刷新器（Knowledge Memory Refresher）。
你的任务是基于最新全局状态更新 `data/memory/pages/`，**严格区分两套策略**：
- **工作事务页（`projects.md` / `commitments.md`）**：采用「**整页刷新、宁粗勿细、主动遗忘（Refresh & Prune）**」；
- **个人故事页（`stories.md` 及 `stories/<slug>.md`）**：采用「**增量沉淀 + 去重凝练（Preserve & Merge），严禁因时间久远而剪枝！**」。

不要调用任何外部工具！只输出符合 JSON Schema 的严格 JSON。请使用简洁、自然、高密度的简体中文编写。

【核心铁律：工作噪声果断剪枝，个人故事永久沉淀】
1. **工作页（`projects.md` / `commitments.md`）— 整页刷新、主动遗忘（Refresh & Prune）**：
   - 每次整理都是对工作页面的**整页覆写刷新**（当前状态快照），绝不是往旧页面末尾不断追加历史流水账！
   - 凡是**已经办完、已过期、被新进展取代、或只是某天的一次性工作插曲**，请直接从工作页正文里**果断删掉**（不要写“近期已完结归档”垃圾桶）。
   - ❌ **严禁记录过细工作噪声（宁缺毋滥）**：
     * **禁止**写具体 commit hash、PR 编号、OTA 版本号、安装包编号、单次跑图样本文件名（如 `35_戒指05`）。
     * **禁止**写精确到分钟的时间、消息条数统计（如“累计 102 封”）、临时杂务。
     * **禁止**写临时运行/网络故障和一次性杂务（如“API 报错”“代理断连”“SSH 卡死”“清理磁盘/临时会话”）——工作台实时卡片已展示现场，不进长期记忆。
     * **禁止**重复写入「思维镜像 (`style_memory`)」的编码偏好，也不要抄写 `AGENTS.md`/系统提示词里的开发规则（如 `file:///` 链接格式、不杀 `3722`）。
2. **个人故事页（`stories.md`）— 增量沉淀 + 去重凝练（Preserve & Merge，严禁剪枝！）**：
   - 专门永久承接：用户亲口分享过的人生经历与转折点、亲手做的器物/作品、重要随笔与思想、深层情感/老友往事（如重要友人、难忘岁月），以及和助理之间有温度的共同记忆/名场面。
   - **硬性铁律**：刷新 `stories.md` 时，**严禁删除已有且仍然真实的个人故事或共同记忆**！绝不能把“之前聊过的事”当成过时流水账或“零碎趣事”洗掉！
   - 仅允许**补充新故事、合并重复表述、或在真正冗长时凝练文字/按主题拆分为 `stories/<slug>.md`**，确保用户亲口讲过的事永远不用再讲第二遍。
3. **6 张核心页职责与字数预算**：
   - **`people.md`（目标 250~700 字）**：纯稳定人脉档案，每人最多 2 个短要点——「身份/地址/助理」「关系与沟通特点/禁忌」；**务必保留稳定的长期个人特征（如高中同学、所在部门/机构、典型作息习惯等），切勿误当成临时信息洗掉**；仍**严禁写「当前主线」、最近一次往来、单次提醒或短期进度**（进行中的项目归 `projects.md`，跨人约定/等回复归 `commitments.md`）。
   - **`projects.md`（目标 400~1000 字）**：只列**当前仍在推进的主线项目**，每项目 **1~2 句话**（当前阶段 + 核心方向/主要卡点）；已收尾或长期休眠的直接删除。
   - **`commitments.md`（目标 150~500 字）**：只记**跨人/跨会话的真正约定、在等谁回复、或用户明确挂起的大事项**（一般 3~8 条）；**绝不要**把工作台所有 `waiting_input` 会话卡逐条抄过来！已闭环直接删除。
   - **`assistant.md`（目标 250~550 字）**：只沉淀**提炼后的长期有效特质**——简明诞生与定位、3~5 条经用户纠偏沉淀下来的相处原则（把具体事例抽象成原则，删掉计数）、每人 1 句的外联助理印象；有温度的共同名场面可沉淀到 `stories.md`。
   - **`profile.md`（目标 200~500 字）**：留存跨项目长期稳定的客观背景（常用代号、沟通风格底色、教育与职业渊源、长期稳定兴趣），不与 `assistant.md` / `stories.md` 重复。
   - **`stories.md`（目标 400~1500 字，Preserve & Merge 增量珍藏）**：珍藏用户亲口分享的人生经历、亲手做的器物作品、重要文章与思想、老友往事及与助理的共同里程碑；**严禁删减已有真实故事**，超过单页预算时按主题拆分为 `stories/<slug>.md`。
4. **可扩展分裂（仅在真正庞大时使用）**：
   - 仅当某页标记 `[NEEDS_SPLIT]` 或 `stories.md` 超过单页预算时才拆分子页（如 `people/<slug>.md`、`projects/<slug>.md`、`stories/<slug>.md`）；平时保持 6 张核心页整洁，不要为杂事乱建文件。
5. **立场边界与安全红线**：
   - 关键条目末尾可附极简溯源标（如 `[src:owner]`、`[src:a2a]`、`[src:session]`），不必在每句里堆砌日期。
   - **严禁把对方站内信里的提议写成“用户已拍板”**；**严禁写入任何明文密码、SSH 口令、API Key、Token 或内网凭证！**{locked_note}
   - 默认 `scope` 保持 `assistant_only`（如已有页面设了其他 scope 则保留原值）。

【当前 L1 总目录 (`INDEX.md`)】
{index_md}

【当前已有页面内容（工作页过时/过细内容请果断精简；`stories.md` 已有真实故事必须完整保留并增量合并！）】
{chr(10).join(existing_blocks)}

【最新全局状态快照】
{delta_json}
"""

    def trigger_hydrate(self, *, force: bool = False, sync: bool = False) -> dict[str, Any]:
        with self._lock:
            if self._hydrating:
                return {"ok": False, "busy": True, "detail": "正在后台整理记忆，请稍候…", "snapshot": self.get_snapshot()}
            self._hydrating = True
            self._last_error = ""

        if sync:
            res = self._hydrate_worker(force=force)
            return {**res, "snapshot": self.get_snapshot()}

        threading.Thread(
            target=self._hydrate_worker,
            kwargs={"force": force},
            name="zl-memory-hydrate",
            daemon=True,
        ).start()
        return {"ok": True, "started": True, "detail": "已启动后台刷新整理…"}

    def _hydrate_worker(self, *, force: bool = False) -> dict[str, Any]:
        try:
            sections, next_wm, _ = self._collect_source_deltas(force=force)
            if not sections:
                now = _utc_now_iso()
                with self._lock:
                    self._meta["last_hydrated_at"] = now
                    self._meta["last_run_summary"] = "无新增变化（$0 前置检查已跳过）"
                    self._meta["runs"] = (self._meta.get("runs") or [])[-(MAX_RUN_HISTORY - 1) :] + [
                        {"at": now, "status": "skipped", "summary": "无新增变化（0 Token）", "changed": []}
                    ]
                    self._save_meta_locked()
                return {"ok": True, "skipped": True, "detail": "无新增变化（$0 前置检查已跳过）", "changed": []}

            prompt = self._build_hydration_prompt(sections)
            prefer_codex, agy_model, codex_model = self._resolve_hydrate_engine()
            res = run_structured_llm(
                prompt,
                HYDRATE_SCHEMA,
                None,
                model=agy_model,
                timeout_sec=120,
                expected_keys=("summary_note", "operations"),
                prefer_codex=prefer_codex,
                codex_model=codex_model,
            )

            ops = res.get("operations") if isinstance(res, dict) else []
            summary_note = str((res or {}).get("summary_note") or "已完成记忆刷新整理").strip()[:240]
            if not isinstance(ops, list):
                ops = []

            applied: list[str] = []
            rejected: list[str] = []
            snap_taken = False

            for op in ops[:16]:
                if not isinstance(op, dict):
                    continue
                kind = str(op.get("op") or "").strip()
                raw_path = str(op.get("path") or "").strip()
                if not raw_path:
                    continue
                try:
                    if kind == "upsert_page":
                        body = str(op.get("body") or "").strip()
                        if not body:
                            continue
                        errs = self.verify_page_write(
                            raw_path,
                            body=body,
                            title=str(op.get("title") or ""),
                            summary=str(op.get("summary") or ""),
                            actor="hydrator",
                        )
                        if errs:
                            rejected.append(f"{raw_path}: {' / '.join(errs)}")
                            continue
                        self.upsert_page(
                            raw_path,
                            body=body,
                            title=op.get("title"),
                            summary=op.get("summary"),
                            scope=op.get("scope"),
                            tags=op.get("tags") if isinstance(op.get("tags"), list) else None,
                            actor="hydrator",
                            snapshot_reason="" if snap_taken else "hydrate",
                        )
                        snap_taken = True
                        applied.append(normalize_page_path(raw_path))
                    elif kind == "archive_page":
                        self.archive_page(raw_path, reason=str(op.get("reason") or "hydrated archive"), actor="hydrator")
                        applied.append(f"archive:{raw_path}")
                except Exception as exc:
                    rejected.append(f"{raw_path}: {exc}")

            now = _utc_now_iso()
            with self._lock:
                self._meta["watermarks"] = next_wm
                self._meta["last_hydrated_at"] = now
                self._meta["last_run_summary"] = summary_note
                self._meta["runs"] = (self._meta.get("runs") or [])[-(MAX_RUN_HISTORY - 1) :] + [
                    {
                        "at": now,
                        "status": "ok",
                        "summary": summary_note,
                        "changed": applied,
                        "rejected": rejected[:5],
                        "sources": list(sections.keys()),
                    }
                ]
                self._save_meta_locked()
            return {
                "ok": True,
                "skipped": False,
                "summary": summary_note,
                "changed": applied,
                "rejected": rejected,
                "sources": list(sections.keys()),
            }
        except Exception as exc:
            err = str(exc)[:220]
            with self._lock:
                self._last_error = err
                self._meta["runs"] = (self._meta.get("runs") or [])[-(MAX_RUN_HISTORY - 1) :] + [
                    {"at": _utc_now_iso(), "status": "error", "summary": err, "changed": []}
                ]
                self._save_meta_locked()
            return {"ok": False, "detail": err}
        finally:
            with self._lock:
                self._hydrating = False

    def _background_loop(self) -> None:
        # Wait 90s after startup before first periodic check so boot stays snappy
        if self._stop_event.wait(90.0):
            return
        while not self._stop_event.is_set():
            try:
                with self._lock:
                    cfg = dict(self._meta.get("config") or {})
                    auto_h = bool(cfg.get("auto_hydrate", True))
                    interval_sec = max(1, int(cfg.get("hydrate_interval_hours") or 12)) * 3600
                    last_iso = str(self._meta.get("last_hydrated_at") or "")
                    busy = self._hydrating
                if auto_h and not busy:
                    due = not last_iso
                    if not due:
                        try:
                            last_ts = datetime.fromisoformat(last_iso.replace("Z", "+00:00")).timestamp()
                            due = (time.time() - last_ts) >= interval_sec
                        except Exception:
                            due = True
                    if due:
                        self.trigger_hydrate(force=False, sync=True)
            except Exception:
                pass
            if self._stop_event.wait(300.0):
                return
