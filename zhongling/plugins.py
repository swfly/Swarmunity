"""Lightweight, OTA-safe Plugin Manager for Swarmunity (3721 Web UI side only).

Plugins live in `data/plugins/<plugin_id>/` (gitignored and permanently preserved
across OTA updates) and can be shared as `.swarmplugin.zip` bundles:

    data/plugins/<plugin_id>/
      plugin.json            # manifest: id, name, version, author, description, frontend, backend
      frontend/entry.js      # optional zero-build ES module using CUSTOM_UI_SDK
      frontend/style.css     # optional stylesheet
      backend.py             # optional 3721-only backend: `def register(router, ctx): ...`

Isolation & safety guarantees:
- NEVER touches 3722 Swarm Daemon.
- Each backend plugin is mounted into an isolated sub-FastAPI app dispatched dynamically
  under `/api/plugin-api/<plugin_id>/*`, so install/toggle/uninstall take effect immediately
  without restarting 3721.
- Syntax or runtime errors in any plugin are captured per-plugin (`backend_error`) and
  never crash 3721 or affect other plugins.
"""

from __future__ import annotations

import hashlib
import importlib.util
import inspect
import io
import json
import mimetypes
import os
import re
import shutil
import sys
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

from fastapi import APIRouter, FastAPI
from starlette.responses import JSONResponse
from starlette.types import Receive, Scope, Send

from .config import DATA_DIR

PLUGIN_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,47}$")
VALID_UI_TARGETS = ("all", "desktop_only")
MAX_PLUGIN_ZIP_BYTES = 25 * 1024 * 1024
MAX_PLUGIN_UNCOMPRESSED_BYTES = 40 * 1024 * 1024
MAX_PLUGIN_FILES = 500

_SKIP_ZIP_PREFIXES = ("__MACOSX/", ".git/", ".DS_Store")
_SKIP_EXPORT_PARTS = {"__pycache__", ".git", ".DS_Store", "node_modules"}


def _safe_rel_path(rel: str) -> str:
    raw = str(rel or "").strip().replace("\\", "/").lstrip("/")
    if not raw:
        return ""
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise ValueError(f"非法相对路径：{rel}")
    return "/".join(parts)


def _validate_plugin_id(pid: str) -> str:
    clean = str(pid or "").strip().lower()
    if not PLUGIN_ID_RE.match(clean):
        raise ValueError("插件 ID 仅支持小写字母、数字、连字符或下划线（1~48 字符，须以字母或数字开头）")
    return clean


def _parse_manifest_dict(raw: dict[str, Any], fallback_id: str = "") -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("plugin.json 必须是 JSON 对象")
    pid = _validate_plugin_id(raw.get("id") or fallback_id)
    name = str(raw.get("name") or pid).strip()[:64] or pid
    version = str(raw.get("version") or "0.1.0").strip()[:32] or "0.1.0"
    author = str(raw.get("author") or "").strip()[:64]
    description = str(raw.get("description") or "").strip()[:280]
    homepage = str(raw.get("homepage") or "").strip()[:240]

    fe_raw = raw.get("frontend")
    if isinstance(fe_raw, dict):
        fe_entry = _safe_rel_path(fe_raw.get("entry") or "")
        fe_style = _safe_rel_path(fe_raw.get("style") or "")
    else:
        fe_entry = _safe_rel_path(raw.get("entry") or "")
        fe_style = _safe_rel_path(raw.get("style") or "")

    be_raw = raw.get("backend")
    if isinstance(be_raw, dict):
        be_entry = _safe_rel_path(be_raw.get("entry") or "")
    elif isinstance(be_raw, str):
        be_entry = _safe_rel_path(be_raw)
    else:
        be_entry = ""

    asst_raw = raw.get("assistant")
    if isinstance(asst_raw, dict):
        asst_summary = str(asst_raw.get("summary") or "").strip()[:160]
        asst_prompt = str(asst_raw.get("prompt") or "").strip()[:1600]
    elif isinstance(asst_raw, str):
        asst_summary = ""
        asst_prompt = asst_raw.strip()[:1600]
    else:
        asst_summary = ""
        asst_prompt = ""

    raw_ui_target = str(raw.get("ui_target") or "").strip().lower()
    ui_target = raw_ui_target if raw_ui_target in VALID_UI_TARGETS else "all"

    return {
        "id": pid,
        "name": name,
        "version": version,
        "author": author,
        "description": description,
        "homepage": homepage,
        "ui_target": ui_target,
        "frontend_entry": fe_entry,
        "frontend_style": fe_style,
        "backend_entry": be_entry,
        "assistant_summary": asst_summary,
        "assistant_prompt": asst_prompt,
    }


def _file_version_token(p: Path) -> str:
    try:
        st = p.stat()
        return f"{int(st.st_mtime_ns)}-{st.st_size}"
    except OSError:
        return str(int(time.time()))


class PluginManager:
    """Manages discovery, zip import/export, enable/disable, static assets, and 3721 backend apps."""

    def __init__(
        self,
        plugins_dir: Path | None = None,
        *,
        daemon_url_getter: Callable[[], str] | None = None,
        ui_url_getter: Callable[[], str] | None = None,
        dashboard_client_count_getter: Callable[[], int] | None = None,
        data_dir: Path | None = None,
    ) -> None:
        self._plugins_dir = (plugins_dir or (DATA_DIR / "plugins")).resolve()
        self._data_dir = (data_dir or DATA_DIR).resolve()
        self._daemon_url_getter = daemon_url_getter or (lambda: "http://127.0.0.1:3722")
        self._ui_url_getter = ui_url_getter or (lambda: "http://127.0.0.1:3721")
        self._dashboard_client_count_getter = dashboard_client_count_getter or (lambda: 0)
        self._state_path = self._plugins_dir / "_state.json"
        self._lock = threading.RLock()
        self._enabled_map: dict[str, bool] = {}
        self._records: dict[str, dict[str, Any]] = {}
        self._backend_apps: dict[str, FastAPI] = {}
        self._backend_errors: dict[str, str] = {}
        self._unload_hooks: dict[str, list[Callable[[], Any]]] = {}
        self._wake_conflict_handlers: dict[str, list[Callable[..., Any]]] = {}
        self._dashboard_client_listeners: dict[str, list[Callable[[int], Any]]] = {}
        self._bootstrap_digest_providers: dict[str, list[Callable[..., Any]]] = {}
        self._load_state()
        self.reload()

    @property
    def plugins_dir(self) -> Path:
        return self._plugins_dir

    def _load_state(self) -> None:
        if not self._state_path.is_file():
            self._enabled_map = {}
            return
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            en = raw.get("enabled") if isinstance(raw, dict) else {}
            if isinstance(en, dict):
                self._enabled_map = {str(k): bool(v) for k, v in en.items()}
        except Exception:
            self._enabled_map = {}

    def _save_state_locked(self) -> None:
        self._plugins_dir.mkdir(parents=True, exist_ok=True)
        payload = {"enabled": self._enabled_map}
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp, self._state_path)

    def _resolve_inside(self, plugin_dir: Path, rel: str) -> Path | None:
        if not rel:
            return None
        try:
            clean = _safe_rel_path(rel)
            if not clean:
                return None
            base = plugin_dir.resolve()
            target = (base / clean).resolve()
            if target != base and not str(target).startswith(str(base) + os.sep):
                return None
            return target
        except Exception:
            return None

    def _run_unload_hooks_locked(self, pid: str) -> None:
        self._wake_conflict_handlers.pop(pid, None)
        self._dashboard_client_listeners.pop(pid, None)
        self._bootstrap_digest_providers.pop(pid, None)
        hooks = self._unload_hooks.pop(pid, None)
        if not hooks:
            return
        for fn in reversed(hooks):
            try:
                fn()
            except Exception:
                pass

    def _run_all_unload_hooks_locked(self) -> None:
        for pid in list(
            set(self._unload_hooks.keys())
            | set(self._wake_conflict_handlers.keys())
            | set(self._dashboard_client_listeners.keys())
            | set(self._bootstrap_digest_providers.keys())
        ):
            self._run_unload_hooks_locked(pid)

    def has_wake_conflict_handlers(self) -> bool:
        with self._lock:
            return any(bool(v) for v in self._wake_conflict_handlers.values())

    def run_wake_conflict_handlers(
        self,
        work_id: str,
        *,
        engine: str = "",
        detail: str = "",
    ) -> dict[str, Any] | None:
        """Invoke plugin-registered wake-conflict handlers sequentially until one returns an action dict."""
        with self._lock:
            handlers = [fn for fns in self._wake_conflict_handlers.values() for fn in fns]
        for fn in handlers:
            try:
                res = fn(work_id, engine, detail)
                if isinstance(res, dict) and res:
                    return res
            except Exception:
                continue
        return None

    def notify_dashboard_clients_changed(self, count: int) -> None:
        """Notify plugin listeners whenever active frontend dashboard SSE stream count changes."""
        with self._lock:
            listeners = [fn for fns in self._dashboard_client_listeners.values() for fn in fns]
        if not listeners:
            return
        safe_count = max(0, int(count))

        def _dispatch() -> None:
            for fn in listeners:
                try:
                    fn(safe_count)
                except Exception:
                    pass

        threading.Thread(target=_dispatch, name="zl-plugin-dash-ev", daemon=True).start()

    def _build_plugin_context(
        self,
        pid: str,
        plugin_dir: Path,
        *,
        on_unload: Callable[[Callable[[], Any]], None] | None = None,
    ) -> dict[str, Any]:
        plugin_data = self._data_dir / "plugin_data" / pid
        plugin_data.mkdir(parents=True, exist_ok=True)

        def _noop_unload(_fn: Callable[[], Any]) -> None:
            return None

        def _register_wake_conflict(fn: Callable[..., Any]) -> None:
            if callable(fn):
                with self._lock:
                    self._wake_conflict_handlers.setdefault(pid, []).append(fn)

        def _register_dashboard_listener(fn: Callable[[int], Any]) -> None:
            if callable(fn):
                with self._lock:
                    self._dashboard_client_listeners.setdefault(pid, []).append(fn)

        def _register_bootstrap_digest(fn: Callable[..., Any]) -> None:
            if callable(fn):
                with self._lock:
                    self._bootstrap_digest_providers.setdefault(pid, []).append(fn)

        def _get_dashboard_count() -> int:
            try:
                return max(0, int(self._dashboard_client_count_getter()))
            except Exception:
                return 0

        return {
            "plugin_id": pid,
            "plugin_dir": plugin_dir,
            "plugin_data_dir": plugin_data,
            "data_dir": self._data_dir,
            "daemon_url": self._daemon_url_getter,
            "ui_url": self._ui_url_getter,
            "on_unload": on_unload or _noop_unload,
            "register_wake_conflict_handler": _register_wake_conflict,
            "get_dashboard_client_count": _get_dashboard_count,
            "on_dashboard_clients_change": _register_dashboard_listener,
            "register_bootstrap_digest": _register_bootstrap_digest,
        }

    @staticmethod
    def _invoke_bootstrap_digest_provider(fn: Callable[..., Any], max_chars: int) -> str:
        try:
            sig = inspect.signature(fn)
            params = list(sig.parameters.values())
            accepts_max_chars = any(
                p.name == "max_chars"
                and p.kind in (inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY)
                for p in params
            )
            has_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
            has_pos = any(
                p.kind
                in (
                    inspect.Parameter.POSITIONAL_ONLY,
                    inspect.Parameter.POSITIONAL_OR_KEYWORD,
                    inspect.Parameter.VAR_POSITIONAL,
                )
                for p in params
            )
            if accepts_max_chars or has_var_kw:
                res = fn(max_chars=max_chars)
            elif has_pos:
                res = fn(max_chars)
            else:
                res = fn()
        except (TypeError, ValueError):
            try:
                res = fn(max_chars)
            except TypeError:
                res = fn()
        return res.strip() if isinstance(res, str) else ""

    def build_assistant_bootstrap_digests(
        self,
        max_per_plugin: int = 1200,
        max_total_chars: int = 2400,
    ) -> str:
        """Collect compact cross-slim/startup state digests from enabled plugins (fail-open, strictly bounded)."""
        per_limit = int(max_per_plugin or 0)
        total_limit = int(max_total_chars or 0)
        if per_limit <= 0 or total_limit <= 0:
            return ""

        with self._lock:
            snapshot: list[tuple[str, list[Callable[..., Any]]]] = []
            for pid in sorted(self._bootstrap_digest_providers.keys()):
                if not self._enabled_map.get(pid, True):
                    continue
                providers = list(self._bootstrap_digest_providers.get(pid) or [])
                if providers:
                    snapshot.append((pid, providers))

        if not snapshot:
            return ""

        sections: list[str] = []
        used = 0
        for pid, providers in snapshot:
            chunks: list[str] = []
            for fn in providers:
                try:
                    txt = self._invoke_bootstrap_digest_provider(fn, per_limit)
                except Exception:
                    continue
                if txt:
                    chunks.append(txt)
            if not chunks:
                continue
            body = "\n".join(chunks).strip()
            if len(body) > per_limit:
                body = (body[: per_limit - 1].rstrip() + "…") if per_limit > 1 else "…"
            section = f"[{pid}]\n{body}"
            sep = "\n\n" if sections else ""
            if used + len(sep) + len(section) > total_limit:
                rem = total_limit - used - len(sep)
                if rem <= len(f"[{pid}]\n") + 1:
                    break
                section = section[: rem - 1].rstrip() + "…"
                sections.append(section)
                used += len(sep) + len(section)
                break
            sections.append(section)
            used += len(sep) + len(section)

        return "\n\n".join(sections)

    def _load_backend_locked(self, pid: str, plugin_dir: Path, backend_rel: str) -> None:
        self._run_unload_hooks_locked(pid)
        self._backend_apps.pop(pid, None)
        self._backend_errors.pop(pid, None)
        if not backend_rel:
            return
        target = self._resolve_inside(plugin_dir, backend_rel)
        if target is None or not target.is_file():
            self._backend_errors[pid] = f"未找到后端入口文件：{backend_rel}"
            return
        mod_name = f"zhongling_plugin_{pid.replace('-', '_')}_{int(time.time() * 1000)}"
        hooks: list[Callable[[], Any]] = []

        def _register_unload(fn: Callable[[], Any]) -> None:
            if callable(fn):
                hooks.append(fn)

        try:
            spec = importlib.util.spec_from_file_location(mod_name, str(target))
            if spec is None or spec.loader is None:
                raise RuntimeError(f"无法加载插件模块：{backend_rel}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[mod_name] = mod
            spec.loader.exec_module(mod)
            reg_fn = getattr(mod, "register", None)
            if not callable(reg_fn):
                raise RuntimeError("backend.py 必须导出 register(router, ctx) 函数")
            router = APIRouter()
            ctx = self._build_plugin_context(pid, plugin_dir, on_unload=_register_unload)
            reg_fn(router, ctx)
            mod_unload = getattr(mod, "unload", None) or getattr(mod, "shutdown", None)
            if callable(mod_unload) and mod_unload not in hooks:
                hooks.append(mod_unload)
            sub_app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
            sub_app.include_router(router)
            self._backend_apps[pid] = sub_app
            if hooks:
                self._unload_hooks[pid] = hooks
        except Exception as exc:
            for fn in reversed(hooks):
                try:
                    fn()
                except Exception:
                    pass
            self._backend_errors[pid] = f"{type(exc).__name__}: {exc}"
        finally:
            sys.modules.pop(mod_name, None)

    def _scan_one_dir(self, pdir: Path) -> dict[str, Any] | None:
        manifest_file = pdir / "plugin.json"
        if not manifest_file.is_file():
            return None
        try:
            raw = json.loads(manifest_file.read_text(encoding="utf-8"))
            meta = _parse_manifest_dict(raw, fallback_id=pdir.name)
        except Exception as exc:
            pid = pdir.name
            return {
                "id": pid,
                "name": pid,
                "version": "0.0.0",
                "author": "",
                "description": "",
                "homepage": "",
                "ui_target": "all",
                "dir": pdir,
                "enabled": False,
                "manifest_error": str(exc),
                "frontend_entry": "",
                "frontend_style": "",
                "backend_entry": "",
                "has_frontend": False,
                "has_style": False,
                "has_backend": False,
            }

        pid = meta["id"]
        # Auto-discover conventional paths if omitted in manifest
        fe_entry = meta["frontend_entry"]
        if not fe_entry:
            for cand in ("frontend/entry.js", "entry.js"):
                if (pdir / cand).is_file():
                    fe_entry = cand
                    break
        fe_style = meta["frontend_style"]
        if not fe_style:
            for cand in ("frontend/style.css", "style.css"):
                if (pdir / cand).is_file():
                    fe_style = cand
                    break
        be_entry = meta["backend_entry"]
        if not be_entry and (pdir / "backend.py").is_file():
            be_entry = "backend.py"

        fe_path = self._resolve_inside(pdir, fe_entry)
        st_path = self._resolve_inside(pdir, fe_style)
        be_path = self._resolve_inside(pdir, be_entry)

        has_fe = bool(fe_path and fe_path.is_file())
        has_st = bool(st_path and st_path.is_file())
        has_be = bool(be_path and be_path.is_file())

        enabled = self._enabled_map.get(pid, True)
        return {
            **meta,
            "dir": pdir,
            "enabled": enabled,
            "manifest_error": "",
            "frontend_entry": fe_entry if has_fe else "",
            "frontend_style": fe_style if has_st else "",
            "backend_entry": be_entry if has_be else "",
            "has_frontend": has_fe,
            "has_style": has_st,
            "has_backend": has_be,
            "entry_ver": _file_version_token(fe_path) if has_fe and fe_path else "",
            "style_ver": _file_version_token(st_path) if has_st and st_path else "",
        }

    def reload(self) -> list[dict[str, Any]]:
        with self._lock:
            self._run_all_unload_hooks_locked()
            self._records.clear()
            self._backend_apps.clear()
            self._backend_errors.clear()
            if self._plugins_dir.is_dir():
                for child in sorted(self._plugins_dir.iterdir(), key=lambda p: p.name.lower()):
                    if not child.is_dir() or child.name.startswith((".", "_")):
                        continue
                    rec = self._scan_one_dir(child)
                    if rec is None:
                        continue
                    pid = rec["id"]
                    self._records[pid] = rec
                    if rec["enabled"] and rec["has_backend"] and not rec["manifest_error"]:
                        self._load_backend_locked(pid, child, rec["backend_entry"])
            return self.list_plugins()

    def _public_record_locked(self, rec: dict[str, Any]) -> dict[str, Any]:
        pid = rec["id"]
        entry_url = (
            f"/api/plugins/files/{pid}/{rec['frontend_entry']}?v={rec['entry_ver']}"
            if rec.get("has_frontend") and rec.get("frontend_entry")
            else ""
        )
        style_url = (
            f"/api/plugins/files/{pid}/{rec['frontend_style']}?v={rec['style_ver']}"
            if rec.get("has_style") and rec.get("frontend_style")
            else ""
        )
        return {
            "id": pid,
            "name": rec["name"],
            "version": rec["version"],
            "author": rec["author"],
            "description": rec["description"],
            "homepage": rec["homepage"],
            "ui_target": rec.get("ui_target") if rec.get("ui_target") in VALID_UI_TARGETS else "all",
            "enabled": bool(rec["enabled"]),
            "manifest_error": rec.get("manifest_error") or "",
            "has_frontend": bool(rec.get("has_frontend")),
            "has_style": bool(rec.get("has_style")),
            "has_backend": bool(rec.get("has_backend")),
            "entry_url": entry_url,
            "style_url": style_url,
            "backend_prefix": f"/api/plugin-api/{pid}" if rec.get("has_backend") else "",
            "backend_loaded": pid in self._backend_apps,
            "backend_error": self._backend_errors.get(pid, ""),
            "has_assistant": bool(rec.get("assistant_prompt")),
            "assistant_summary": rec.get("assistant_summary") or "",
        }

    def get_assistant_guide(self, plugin_id: str) -> dict[str, Any] | None:
        """Return full assistant capability guide for an enabled plugin (progressive disclosure)."""
        pid = str(plugin_id or "").strip().lower()
        with self._lock:
            rec = self._records.get(pid)
            if not rec or not rec.get("enabled") or rec.get("manifest_error"):
                return None
            prompt = str(rec.get("assistant_prompt") or "").strip()
            if not prompt:
                return None
            return {
                "plugin_id": pid,
                "name": str(rec.get("name") or pid),
                "version": str(rec.get("version") or "0.1.0"),
                "enabled": True,
                "has_backend": bool(rec.get("has_backend")),
                "backend_prefix": f"/api/plugin-api/{pid}" if rec.get("has_backend") else "",
                "assistant_summary": str(rec.get("assistant_summary") or "").strip(),
                "assistant_prompt": prompt,
            }

    def build_assistant_plugins_prompt(self) -> tuple[str, str]:
        """Build a compact progressive-disclosure catalog of enabled plugins & deterministic fingerprint."""
        with self._lock:
            catalog_lines: list[str] = []
            fp_parts: list[str] = []
            for pid in sorted(self._records.keys()):
                rec = self._records[pid]
                if not rec.get("enabled") or rec.get("manifest_error"):
                    continue
                prompt = str(rec.get("assistant_prompt") or "").strip()
                if not prompt:
                    continue
                name = str(rec.get("name") or pid)
                summary = str(rec.get("assistant_summary") or "").strip()
                if not summary:
                    first_line = next((ln.strip().lstrip("#-* ") for ln in prompt.splitlines() if ln.strip()), "")
                    summary = first_line[:90] or "已启用助理插件能力"
                catalog_lines.append(f"- `{pid}`（{name}）：{summary}")
                fp_parts.append(f"{pid}|{name}|{summary}|{prompt}")
            if not catalog_lines:
                return "", ""
            header = "命中对应需求时先运行 `python -m zhongling.ctl plugin-help <plugin_id>` 获取完整调用指南再执行："
            block = header + "\n" + "\n".join(catalog_lines)
            fp = hashlib.sha256("\n".join(fp_parts).encode("utf-8")).hexdigest()[:16]
            return block, fp

    def list_plugins(self) -> list[dict[str, Any]]:
        with self._lock:
            return [self._public_record_locked(self._records[k]) for k in sorted(self._records)]

    def get_backend_app(self, plugin_id: str) -> FastAPI | None:
        with self._lock:
            rec = self._records.get(plugin_id)
            if not rec or not rec.get("enabled"):
                return None
            return self._backend_apps.get(plugin_id)

    def resolve_static_file(self, plugin_id: str, file_path: str) -> tuple[Path, str] | None:
        with self._lock:
            rec = self._records.get(plugin_id)
            if not rec:
                return None
            pdir = rec["dir"]
        target = self._resolve_inside(pdir, file_path)
        if target is None or not target.is_file():
            return None
        # Never expose backend Python source or hidden files via static file endpoint
        if target.suffix.lower() in (".py", ".pyc", ".pyo") or target.name.startswith("."):
            return None
        mime, _ = mimetypes.guess_type(target.name)
        if target.suffix.lower() in (".js", ".mjs"):
            mime = "application/javascript; charset=utf-8"
        elif target.suffix.lower() == ".css":
            mime = "text/css; charset=utf-8"
        elif target.suffix.lower() == ".json":
            mime = "application/json; charset=utf-8"
        return target, (mime or "application/octet-stream")

    def set_enabled(self, plugin_id: str, enabled: bool) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件：{plugin_id}")
            flag = bool(enabled)
            self._enabled_map[plugin_id] = flag
            rec["enabled"] = flag
            self._save_state_locked()
            if flag and rec.get("has_backend") and not rec.get("manifest_error"):
                self._load_backend_locked(plugin_id, rec["dir"], rec["backend_entry"])
            else:
                self._run_unload_hooks_locked(plugin_id)
                self._backend_apps.pop(plugin_id, None)
                if not flag:
                    self._backend_errors.pop(plugin_id, None)
            return self._public_record_locked(rec)

    def uninstall(self, plugin_id: str) -> dict[str, Any]:
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件：{plugin_id}")
            pdir: Path = rec["dir"]
            self._run_unload_hooks_locked(plugin_id)
            self._backend_apps.pop(plugin_id, None)
            self._backend_errors.pop(plugin_id, None)
            self._records.pop(plugin_id, None)
            self._enabled_map.pop(plugin_id, None)
            self._save_state_locked()
            if pdir.is_dir():
                shutil.rmtree(pdir, ignore_errors=True)
            return {"ok": True, "id": plugin_id}

    def shutdown(self) -> None:
        """Run all plugin unload callbacks cleanly when 3721 Web UI shuts down."""
        with self._lock:
            self._run_all_unload_hooks_locked()
            self._backend_apps.clear()

    def import_zip(self, zip_bytes: bytes) -> dict[str, Any]:
        if not zip_bytes:
            raise ValueError("上传的插件包为空")
        if len(zip_bytes) > MAX_PLUGIN_ZIP_BYTES:
            raise ValueError("插件包体积超过 25MB 上限")

        try:
            zf = zipfile.ZipFile(io.BytesIO(zip_bytes), "r")
        except zipfile.BadZipFile as exc:
            raise ValueError("不是有效的 .swarmplugin.zip 压缩包") from exc

        with zf:
            entries: list[tuple[zipfile.ZipInfo, str]] = []
            total_uncompressed = 0
            for info in zf.infolist():
                raw_name = info.filename.replace("\\", "/")
                if not raw_name or raw_name.endswith("/"):
                    continue
                if any(raw_name.startswith(pref) or f"/{pref}" in raw_name for pref in _SKIP_ZIP_PREFIXES):
                    continue
                # Reject symlinks
                unix_mode = (info.external_attr >> 16) & 0o170000
                if unix_mode == 0o120000:
                    raise ValueError(f"插件包不允许包含符号链接：{raw_name}")
                clean = _safe_rel_path(raw_name)
                if not clean:
                    continue
                total_uncompressed += int(info.file_size or 0)
                if total_uncompressed > MAX_PLUGIN_UNCOMPRESSED_BYTES:
                    raise ValueError("插件包解压后体积超过 40MB 上限")
                entries.append((info, clean))

            if not entries:
                raise ValueError("插件包中没有任何有效文件")
            if len(entries) > MAX_PLUGIN_FILES:
                raise ValueError(f"插件包文件数量超过上限 ({MAX_PLUGIN_FILES})")

            # Support both flat root `plugin.json` and single wrapper dir `<dir>/plugin.json`
            prefix = ""
            manifest_info: zipfile.ZipInfo | None = None
            for info, clean in entries:
                if clean == "plugin.json":
                    manifest_info = info
                    prefix = ""
                    break
            if manifest_info is None:
                top_dirs = {clean.split("/", 1)[0] for _, clean in entries if "/" in clean}
                if len(top_dirs) == 1:
                    cand_dir = next(iter(top_dirs))
                    for info, clean in entries:
                        if clean == f"{cand_dir}/plugin.json":
                            manifest_info = info
                            prefix = f"{cand_dir}/"
                            break

            if manifest_info is None:
                raise ValueError("插件包缺少 plugin.json 清单文件")

            try:
                manifest_raw = json.loads(zf.read(manifest_info).decode("utf-8"))
            except Exception as exc:
                raise ValueError(f"plugin.json 解析失败：{exc}") from exc

            meta = _parse_manifest_dict(manifest_raw)
            pid = meta["id"]

            self._plugins_dir.mkdir(parents=True, exist_ok=True)
            stage_dir = self._plugins_dir / f".stage_{pid}_{int(time.time() * 1000)}"
            dest_dir = self._plugins_dir / pid
            try:
                stage_dir.mkdir(parents=True, exist_ok=True)
                for info, clean in entries:
                    rel = clean[len(prefix) :] if prefix and clean.startswith(prefix) else clean
                    rel = _safe_rel_path(rel)
                    if not rel:
                        continue
                    out_path = self._resolve_inside(stage_dir, rel)
                    if out_path is None:
                        raise ValueError(f"非法解压路径：{rel}")
                    out_path.parent.mkdir(parents=True, exist_ok=True)
                    out_path.write_bytes(zf.read(info))

                with self._lock:
                    was_enabled = self._enabled_map.get(pid, True)
                    if dest_dir.exists():
                        shutil.rmtree(dest_dir)
                    os.replace(stage_dir, dest_dir)
                    self._enabled_map[pid] = was_enabled
                    self._save_state_locked()
            finally:
                if stage_dir.exists():
                    shutil.rmtree(stage_dir, ignore_errors=True)

        self.reload()
        with self._lock:
            rec = self._records.get(pid)
            if rec is None:
                raise RuntimeError("插件导入后扫描失败")
            return self._public_record_locked(rec)

    def export_zip(self, plugin_id: str) -> tuple[bytes, str]:
        with self._lock:
            rec = self._records.get(plugin_id)
            if rec is None:
                raise KeyError(f"未找到插件：{plugin_id}")
            pdir: Path = rec["dir"]
            version = re.sub(r"[^A-Za-z0-9._-]+", "-", str(rec.get("version") or "0.1.0")).strip("-") or "0.1.0"

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for p in sorted(pdir.rglob("*")):
                if not p.is_file():
                    continue
                rel_parts = p.relative_to(pdir).parts
                if any(part in _SKIP_EXPORT_PARTS or part.endswith(".pyc") for part in rel_parts):
                    continue
                zf.write(p, arcname="/".join(rel_parts))
        filename = f"{plugin_id}-{version}.swarmplugin.zip"
        return buf.getvalue(), filename


class PluginBackendASGI:
    """Dynamic ASGI dispatcher mounted at `/api/plugin-api` that routes `/<plugin_id>/*` to isolated sub-apps."""

    def __init__(self, manager_or_getter: PluginManager | Callable[[], PluginManager | None]) -> None:
        self._manager_or_getter = manager_or_getter

    def _get_manager(self) -> PluginManager | None:
        if callable(self._manager_or_getter):
            return self._manager_or_getter()
        return self._manager_or_getter

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            return
        mgr = self._get_manager()
        root_path = str(scope.get("root_path") or "").rstrip("/")
        path = str(scope.get("path") or "")
        if root_path and path.startswith(root_path):
            path = path[len(root_path) :]
        trimmed = path.lstrip("/")
        if "/" in trimmed:
            pid, rest = trimmed.split("/", 1)
            sub_path = "/" + rest
        else:
            pid, sub_path = trimmed, "/"

        sub_app = mgr.get_backend_app(pid) if mgr is not None else None
        if sub_app is None:
            if scope["type"] == "http":
                resp = JSONResponse(
                    status_code=404,
                    content={"detail": f"插件后端未启用或不存在：{pid}"},
                )
                await resp(scope, receive, send)
            return

        new_scope = dict(scope)
        new_scope["root_path"] = ""
        new_scope["path"] = sub_path
        new_scope["raw_path"] = sub_path.encode("utf-8")

        is_http_get = scope["type"] == "http" and str(scope.get("method") or "").upper() == "GET"
        if not is_http_get:
            try:
                await sub_app(new_scope, receive, send)
            except Exception as exc:
                if scope["type"] == "http":
                    resp = JSONResponse(
                        status_code=500,
                        content={"detail": f"插件 {pid} 后端执行出错：{type(exc).__name__}: {exc}"},
                    )
                    await resp(scope, receive, send)
            return

        # Auto weak-ETag / 304 for plugin GET JSON responses (<= 2 MiB) lacking an explicit ETag
        req_inm = ""
        for k, v in scope.get("headers") or ():
            if k.lower() == b"if-none-match":
                req_inm = v.decode("latin-1", errors="ignore").strip()
                break

        max_etag_bytes = 2 * 1024 * 1024
        started = False
        buffering = False
        start_msg: dict[str, Any] | None = None
        buf_chunks: list[bytes] = []
        buf_size = 0

        async def _etag_send(message: dict[str, Any]) -> None:
            nonlocal started, buffering, start_msg, buf_size
            mtype = message.get("type")
            if mtype == "http.response.start":
                status = int(message.get("status") or 200)
                hdrs = list(message.get("headers") or ())
                ct = ""
                has_etag = False
                for hk, hv in hdrs:
                    lk = hk.lower()
                    if lk == b"content-type":
                        ct = hv.decode("latin-1", errors="ignore").lower()
                    elif lk == b"etag":
                        has_etag = True
                if status == 200 and not has_etag and "application/json" in ct:
                    buffering = True
                    start_msg = {"type": "http.response.start", "status": status, "headers": hdrs}
                    return
                started = True
                await send(message)
                return

            if mtype == "http.response.body" and buffering:
                chunk = bytes(message.get("body") or b"")
                more = bool(message.get("more_body"))
                if chunk:
                    buf_chunks.append(chunk)
                    buf_size += len(chunk)
                if buf_size > max_etag_bytes:
                    buffering = False
                    started = True
                    assert start_msg is not None
                    await send(start_msg)
                    await send({"type": "http.response.body", "body": b"".join(buf_chunks), "more_body": more})
                    buf_chunks.clear()
                    return
                if more:
                    return
                buffering = False
                started = True
                body = b"".join(buf_chunks)
                buf_chunks.clear()
                etag = f'W/"{hashlib.sha256(body).hexdigest()[:20]}"'
                matched = bool(
                    req_inm
                    and (
                        req_inm == etag
                        or etag in [p.strip() for p in req_inm.split(",") if p.strip()]
                    )
                )
                assert start_msg is not None
                orig_hdrs = list(start_msg["headers"])
                if matched:
                    keep = [
                        (hk, hv)
                        for hk, hv in orig_hdrs
                        if hk.lower() not in (b"content-length", b"content-type", b"content-encoding", b"etag", b"cache-control")
                    ]
                    keep.append((b"etag", etag.encode("latin-1")))
                    keep.append((b"cache-control", b"no-cache"))
                    await send({"type": "http.response.start", "status": 304, "headers": keep})
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                    return
                has_cc = any(hk.lower() == b"cache-control" for hk, _ in orig_hdrs)
                out_hdrs = list(orig_hdrs)
                out_hdrs.append((b"etag", etag.encode("latin-1")))
                if not has_cc:
                    out_hdrs.append((b"cache-control", b"no-cache"))
                await send({"type": "http.response.start", "status": 200, "headers": out_hdrs})
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return

            await send(message)

        try:
            await sub_app(new_scope, receive, _etag_send)
        except Exception as exc:
            if not started:
                resp = JSONResponse(
                    status_code=500,
                    content={"detail": f"插件 {pid} 后端执行出错：{type(exc).__name__}: {exc}"},
                )
                await resp(scope, receive, send)
