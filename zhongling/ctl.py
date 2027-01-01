"""Compact On-Demand CLI Bridge for Zhongling's Dedicated Assistant Session.

Invoked ONLY when the user asks about sessions, status, dispatching, style memory,
or persona adjustments — keeping casual chat 100% free of stale session dumps.
Talks directly to local Zhongling Web UI (`http://127.0.0.1:3721`, `trust_env=False`).
"""

from __future__ import annotations

import argparse
import base64
from datetime import date
import json
import os
from pathlib import Path
import stat
import sys
import time
from typing import Any
import urllib.parse
from uuid import uuid4

import httpx

from .engine_base import ASSISTANT_ENGINES, is_valid_engine_id, registered_engine_ids


BASE_URL = os.environ.get("ZHONGLING_UI_URL", "http://127.0.0.1:3721").rstrip("/")


def _req(method: str, path: str, body: dict[str, Any] | None = None, timeout: float = 30.0) -> Any:
    with httpx.Client(base_url=BASE_URL, trust_env=False, timeout=timeout) as c:
        r = c.request(method, path, json=body)
        if r.status_code >= 400:
            try:
                detail = r.json().get("detail")
            except Exception:
                detail = r.text[:240]
            raise RuntimeError(f"HTTP {r.status_code}: {detail}")
        return r.json()


def _resolve_work_entry(raw_id: str, items: list[dict[str, Any]]) -> tuple[str, str]:
    """Resolve exact ID, unique prefix, or unique title substring against managed items -> (work_id, engine)."""
    rid = raw_id.strip()
    if not rid:
        return "", ""
    for it in items:
        if it.get("work_id") == rid:
            return rid, str(it.get("source_type") or "")
    matches = [it for it in items if str(it.get("work_id") or "").startswith(rid)]
    if len(matches) == 1:
        return str(matches[0].get("work_id") or rid), str(matches[0].get("source_type") or "")
    low = rid.lower()
    t_matches = [it for it in items if low in str(it.get("title") or "").lower()]
    if len(t_matches) == 1:
        return str(t_matches[0].get("work_id") or rid), str(t_matches[0].get("source_type") or "")
    return rid, ""


def _resolve_work_id(raw_id: str, items: list[dict[str, Any]]) -> str:
    wid, _ = _resolve_work_entry(raw_id, items)
    return wid


def _cmd_status(_args: argparse.Namespace) -> None:
    snap = _req("GET", "/api/snapshot")
    items = snap.get("items") or []
    agent_attn = [it for it in items if it.get("source_type") != "manual" and it.get("needs_attention")]
    running = [it for it in items if it.get("state") == "running"]
    hibernated = [it for it in items if it.get("state") == "hibernated"]
    manual_active = [
        it for it in items
        if it.get("source_type") == "manual" and (it.get("memory") or {}).get("user_stage", "active") == "active"
    ]
    out = {
        "counts": {
            "total": len(items),
            "waiting_input_agents": len(agent_attn),
            "running": len(running),
            "hibernated": len(hibernated),
            "manual_active": len(manual_active),
        },
        "items": [
            {
                "work_id": it.get("work_id"),
                "engine": it.get("source_type"),
                "title": it.get("title"),
                "project": it.get("project"),
                "cwd": it.get("cwd"),
                "state": it.get("state"),
                "needs_attention": bool(it.get("source_type") != "manual" and it.get("needs_attention")),
                "stage": (it.get("memory") or {}).get("user_stage", "active"),
                "recap": (it.get("memory") or {}).get("recap_one_line") or "",
                "ideas": [
                    f"({i.get('status')}){i.get('text')}"
                    for i in ((it.get("memory") or {}).get("ideas") or [])
                    if i.get("status") in ("draft", "ready")
                ],
                "last_agent_preview": str(it.get("last_agent_preview") or "")[:180],
            }
            for it in items
        ],
    }
    print(json.dumps(out, ensure_ascii=False, indent=2))


def _cmd_engines(args: argparse.Namespace) -> None:
    data = _req("GET", "/api/engines")
    raw_engines = data.get("engines") if isinstance(data, dict) else {}
    entries_map: dict[str, dict[str, Any]] = {}
    if isinstance(raw_engines, dict):
        for k, v in raw_engines.items():
            if isinstance(v, dict):
                eid = str(v.get("id") or k).strip().lower()
                if eid:
                    entries_map[eid] = v
    elif isinstance(raw_engines, list):
        for v in raw_engines:
            if isinstance(v, dict):
                eid = str(v.get("id") or "").strip().lower()
                if eid:
                    entries_map[eid] = v

    ordered_ids: list[str] = []
    for eid in registered_engine_ids():
        if eid in entries_map:
            ordered_ids.append(eid)
    for eid in entries_map:
        if eid not in ordered_ids:
            ordered_ids.append(eid)

    rows: list[dict[str, Any]] = []
    for eid in ordered_ids:
        e = entries_map[eid]
        models_val = e.get("models")
        if isinstance(models_val, list):
            models_count = len(models_val)
        else:
            models_count = int(e.get("models_count") or 0)
        supports_work = bool(e.get("supports_work_session", True))
        supports_asst = bool(e.get("supports_assistant", False))
        supports_usage = bool(e.get("supports_usage_monitor", False))
        roles_zh: list[str] = []
        roles_en: list[str] = []
        if supports_work:
            roles_zh.append("会话")
            roles_en.append("work_session")
        if supports_asst:
            roles_zh.append("助理")
            roles_en.append("assistant")
        if supports_usage:
            roles_zh.append("额度")
            roles_en.append("usage_monitor")
        installed = bool(e.get("installed", False))
        enabled = bool(e.get("enabled", True))
        alive = bool(e.get("alive", False))
        available = bool(e.get("available", enabled and (installed or alive)))
        rows.append(
            {
                "id": eid,
                "name": str(e.get("name") or eid),
                "protocol": str(e.get("protocol") or "acp"),
                "installed": installed,
                "enabled": enabled,
                "alive": alive,
                "available": available,
                "pid": e.get("pid"),
                "models_count": models_count,
                "supports_work_session": supports_work,
                "supports_assistant": supports_asst,
                "supports_usage_monitor": supports_usage,
                "roles": roles_en,
                "roles_zh": roles_zh,
                "sessions": e.get("sessions") if isinstance(e.get("sessions"), dict) else {},
                "error": str(e.get("error") or ""),
            }
        )

    if getattr(args, "json", False):
        print(json.dumps({"ok": True, "count": len(rows), "engines": rows}, ensure_ascii=False, indent=2))
        return

    if not rows:
        print("未检测到已注册引擎。")
        return

    lines: list[str] = [f"本机已注册引擎（共 {len(rows)} 个）："]
    for r in rows:
        inst_s = "已安装" if r["installed"] else "未安装"
        en_s = "已启用" if r["enabled"] else "已停用"
        if r["alive"]:
            live_s = f"运行中(PID {r['pid']})" if r.get("pid") else "运行中"
        else:
            live_s = "待命" if r["installed"] else "离线"
        roles_s = "/".join(r["roles_zh"]) or "无"
        line = (
            f"- {r['id']} ({r['name']}, {r['protocol']}): "
            f"{inst_s} | {en_s} | {live_s} | 能力: {roles_s} | 模型数: {r['models_count']}"
        )
        if r["error"]:
            line += f" | 异常: {r['error']}"
        lines.append(line)
    print("\n".join(lines))


def _cmd_unmanaged(args: argparse.Namespace) -> None:
    eng = getattr(args, "engine", "all") or "all"
    data = _req("GET", f"/api/discover/sessions?limit={int(args.limit)}&engine={eng}")
    sessions = [s for s in (data.get("sessions") or []) if not s.get("already_managed")]
    compact = [
        {
            "session_id": s.get("session_id"),
            "engine": s.get("engine"),
            "title": s.get("title"),
            "project": s.get("project"),
            "cwd": s.get("cwd"),
            "message_count": s.get("message_count"),
            "external_pid": s.get("external_pid"),
            "external_active": s.get("external_active"),
            "is_subagent": s.get("is_subagent"),
            "preview": str(s.get("preview") or "")[:140],
        }
        for s in sessions[: args.limit]
    ]
    print(json.dumps({"count": len(compact), "sessions": compact}, ensure_ascii=False, indent=2))


def _cmd_preview(args: argparse.Namespace) -> None:
    raw_sid = str(args.session_id or "").strip()
    resolved_sid = raw_sid
    resolved_engine = str(args.engine or "").strip().lower()
    if raw_sid and "/preview" not in raw_sid:
        try:
            snap = _req("GET", "/api/snapshot")
            wid, eng = _resolve_work_entry(raw_sid, snap.get("items") or [])
            if wid:
                resolved_sid = wid
            if not resolved_engine and is_valid_engine_id(eng):
                resolved_engine = eng
        except Exception:
            pass
    qs = f"?limit={int(args.limit)}" + (f"&engine={resolved_engine}" if resolved_engine else "")
    path = f"/api/sessions/{resolved_sid}{qs}" if "/preview" in resolved_sid else f"/api/sessions/{resolved_sid}/preview{qs}"
    pv = _req("GET", path)
    msgs = []
    for m in (pv.get("messages") or [])[-16:]:
        msgs.append(
            {
                "role": m.get("role"),
                "text": str(m.get("text") or "")[:400],
                "tools": [t.get("title", "") for t in (m.get("tools") or [])[:4]],
            }
        )
    print(
        json.dumps(
            {
                "session_id": pv.get("session_id"),
                "engine": pv.get("engine"),
                "title": pv.get("title"),
                "cwd": pv.get("cwd"),
                "message_count": pv.get("message_count"),
                "messages": msgs,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def _cmd_send(args: argparse.Namespace) -> None:
    snap = _req("GET", "/api/snapshot")
    wid = _resolve_work_id(args.work_id, snap.get("items") or [])
    payload: dict[str, Any] = {"prompt": args.prompt, "origin": "assistant"}
    if getattr(args, "model", ""):
        payload["model"] = args.model
    if getattr(args, "effort", ""):
        payload["reasoning_effort"] = args.effort
    res = _req("POST", f"/api/managed/{wid}/send", payload)
    print(json.dumps({"ok": True, "work_id": wid, "status": res.get("status")}, ensure_ascii=False))


def _cmd_simple_action(args: argparse.Namespace) -> None:
    snap = _req("GET", "/api/snapshot")
    wid = _resolve_work_id(args.work_id, snap.get("items") or [])
    act = args.cmd
    if act == "remove":
        res = _req("DELETE", f"/api/managed/{wid}")
    else:
        res = _req("POST", f"/api/managed/{wid}/{act}")
    print(json.dumps({"ok": True, "action": act, "work_id": wid, "result": res}, ensure_ascii=False))


def _cmd_create(args: argparse.Namespace) -> None:
    payload: dict[str, Any] = {
        "cwd": args.cwd,
        "engine": args.engine or "agy",
        "title": args.title or "",
        "project": args.project or "",
        "prompt": (args.prompt or "").strip() or None,
        "auto_approve": True,
        "mode": "auto",
        "origin": "assistant",
    }
    if getattr(args, "model", ""):
        payload["model"] = args.model
    if getattr(args, "effort", ""):
        payload["reasoning_effort"] = args.effort
    res = _req(
        "POST",
        "/api/managed/new",
        payload,
        timeout=45.0,
    )
    print(json.dumps({"ok": True, "created": res}, ensure_ascii=False))


def _cmd_handoff(args: argparse.Namespace) -> None:
    snap = _req("GET", "/api/snapshot")
    wid = _resolve_work_id(args.work_id, snap.get("items") or [])
    body: dict[str, Any] = {
        "next_focus": args.next or "",
        "new_title": args.title or "",
        "hibernate_old": not bool(args.no_hibernate),
        "target_engine": args.engine or "",
        "target_model": args.model or "",
        "target_effort": getattr(args, "effort", "") or "",
        "direct_fallback": bool(args.direct_fallback),
    }
    res = _req(
        "POST",
        f"/api/managed/{wid}/handoff",
        body,
        timeout=30.0,
    )
    job = res.get("job") or {}
    if args.wait and job.get("job_id"):
        jid = job["job_id"]
        deadline = time.time() + max(15.0, float(args.timeout or 300.0))
        while time.time() < deadline:
            time.sleep(1.5)
            poll = _req("GET", f"/api/handoff/jobs/{jid}", timeout=15.0)
            job = poll.get("job") or job
            if job.get("status") in ("done", "error"):
                break
        res = {"ok": job.get("status") == "done", "job": job}
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _cmd_bloated(args: argparse.Namespace) -> None:
    qs = (
        f"?min_mb={float(args.min_mb)}"
        f"&min_media_mb={float(args.min_media_mb)}"
        f"&min_messages={int(args.min_messages)}"
        f"&min_tokens={int(args.min_tokens)}"
        f"&include_hibernated={'true' if args.include_hibernated else 'false'}"
    )
    res = _req("GET", f"/api/sessions/bloated{qs}", timeout=20.0)
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _cmd_handoff_batch(args: argparse.Namespace) -> None:
    work_ids: list[str] | None = None
    if args.work_ids:
        snap = _req("GET", "/api/snapshot")
        items = snap.get("items") or []
        work_ids = [_resolve_work_id(tok.strip(), items) for tok in args.work_ids.split(",") if tok.strip()]
    body: dict[str, Any] = {
        "work_ids": work_ids,
        "min_mb": float(args.min_mb),
        "min_media_mb": float(args.min_media_mb),
        "min_messages": int(args.min_messages),
        "next_focus": args.next or "",
        "hibernate_old": not bool(args.no_hibernate),
        "include_hibernated": bool(args.include_hibernated),
        "direct_fallback": bool(args.direct_fallback),
        "wait_timeout": float(args.per_timeout or 300.0),
    }
    res = _req("POST", "/api/handoff/batch", body, timeout=30.0)
    batch = res.get("batch") or {}
    if args.wait and batch.get("batch_id") and batch.get("status") == "running":
        bid = batch["batch_id"]
        deadline = time.time() + max(30.0, float(args.timeout or 1800.0))
        while time.time() < deadline:
            time.sleep(2.0)
            poll = _req("GET", f"/api/handoff/batch/{bid}", timeout=15.0)
            batch = poll.get("batch") or batch
            if batch.get("status") != "running":
                break
        res = {"ok": True, "batch": batch}
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _cmd_compact_batch(args: argparse.Namespace) -> None:
    work_ids: list[str] | None = None
    if args.work_ids:
        snap = _req("GET", "/api/snapshot")
        items = snap.get("items") or []
        work_ids = [_resolve_work_id(tok.strip(), items) for tok in args.work_ids.split(",") if tok.strip()]
    body: dict[str, Any] = {
        "work_ids": work_ids,
        "min_tokens": int(args.min_tokens),
        "max_mb": float(args.max_mb),
        "max_media_mb": float(args.max_media_mb),
        "wait_timeout": float(args.per_timeout or 120.0),
    }
    res = _req("POST", "/api/sessions/compact-batch", body, timeout=30.0)
    batch = res.get("batch") or {}
    if args.wait and batch.get("batch_id") and batch.get("status") == "running":
        bid = batch["batch_id"]
        deadline = time.time() + max(20.0, float(args.timeout or 600.0))
        while time.time() < deadline:
            time.sleep(2.0)
            poll = _req("GET", f"/api/sessions/compact-batch/{bid}", timeout=15.0)
            batch = poll.get("batch") or batch
            if batch.get("status") != "running":
                break
        res = {"ok": True, "batch": batch}
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _cmd_adopt_or_fork(args: argparse.Namespace) -> None:
    endpoint = "/api/managed/fork" if args.cmd == "fork" else "/api/managed/adopt"
    body: dict[str, Any] = {
        "session_id": args.session_id,
        "engine": args.engine or "agy",
        "cwd": args.cwd or "",
        "title": args.title or "",
        "project": args.project or "",
        "auto_approve": True,
        "mode": "auto",
    }
    if args.cmd == "adopt" and args.release_pid:
        body["release_pid"] = int(args.release_pid)
    res = _req("POST", endpoint, body, timeout=45.0)
    print(json.dumps({"ok": True, "action": args.cmd, "result": res}, ensure_ascii=False))


def _cmd_delete(args: argparse.Namespace) -> None:
    qs = f"?engine={args.engine}" if args.engine else ""
    res = _req("DELETE", f"/api/sessions/{args.session_id}{qs}")
    print(json.dumps({"ok": True, "deleted": res}, ensure_ascii=False))


def _cmd_memory(args: argparse.Namespace) -> None:
    snap = _req("GET", "/api/snapshot")
    wid = _resolve_work_id(args.work_id, snap.get("items") or [])
    if args.cmd == "idea":
        res = _req("POST", f"/api/managed/{wid}/ideas", {"text": args.text, "status": "draft"})
    elif args.cmd == "stage":
        res = _req("PATCH", f"/api/managed/{wid}/memory", {"user_stage": args.stage})
    elif args.cmd == "note":
        res = _req("PATCH", f"/api/managed/{wid}/memory", {"current_status_note": args.text, "recap_one_line": args.text[:48]})
    elif args.cmd == "rename":
        res = _req("PATCH", f"/api/managed/{wid}/memory", {"title": args.title})
    else:
        raise ValueError(args.cmd)
    print(json.dumps({"ok": True, "work_id": wid, "result": res}, ensure_ascii=False))


def _cmd_manual(args: argparse.Namespace) -> None:
    res = _req(
        "POST",
        "/api/manual-tasks",
        {
            "title": args.title,
            "project": args.project or "个人计划",
            "current_status_note": args.note or "",
            "first_idea": args.idea or "",
            "priority": args.priority or "normal",
        },
    )
    print(json.dumps({"ok": True, "manual": res}, ensure_ascii=False))


def _cmd_usage(_args: argparse.Namespace) -> None:
    print(json.dumps(_req("GET", "/api/usage"), ensure_ascii=False, indent=2))


def _cmd_style(args: argparse.Namespace) -> None:
    if args.cmd == "style":
        st = _req("GET", "/api/style")
        prof = st.get("profile") or {}
        print(
            json.dumps(
                {
                    "version": prof.get("version"),
                    "summary": prof.get("identity_summary") or prof.get("summary") or "",
                    "rules": prof.get("rules") or [],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "style-add":
        res = _req(
            "POST",
            "/api/style/rules",
            {
                "category": args.category or "个人偏好",
                "trigger": args.trigger,
                "pattern": args.pattern,
                "locked": not args.unlocked,
            },
        )
        print(json.dumps({"ok": True, "version": (res.get("profile") or {}).get("version")}, ensure_ascii=False))
    elif args.cmd == "style-del":
        res = _req("DELETE", f"/api/style/rules/{args.rule_id}")
        print(json.dumps({"ok": True, "version": (res.get("profile") or {}).get("version")}, ensure_ascii=False))
    elif args.cmd == "style-learn":
        res = _req("POST", "/api/style/learn")
        print(json.dumps(res, ensure_ascii=False))


def _cmd_knowledge_memory(args: argparse.Namespace) -> None:
    if args.cmd == "memory":
        st = _req("GET", "/api/memory")
        print(
            json.dumps(
                {
                    "version": st.get("version"),
                    "page_count": st.get("page_count"),
                    "archived_count": st.get("archived_count"),
                    "last_hydrated_at": st.get("last_hydrated_at"),
                    "last_run_summary": st.get("last_run_summary"),
                    "pages": [
                        {
                            "path": p.get("path"),
                            "title": p.get("title"),
                            "summary": p.get("summary"),
                            "enabled": p.get("enabled"),
                            "scope": p.get("scope"),
                            "locked": p.get("locked"),
                        }
                        for p in (st.get("pages") or [])
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    elif args.cmd == "memory-read":
        q = urllib.parse.urlencode({"path": args.path})
        res = _req("GET", f"/api/memory/page?{q}")
        print(json.dumps(res.get("page") or res, ensure_ascii=False, indent=2))
    elif args.cmd == "memory-search":
        q = urllib.parse.urlencode({"q": args.query, "archive": "1" if args.archive else "0", "limit": str(args.limit)})
        res = _req("GET", f"/api/memory/search?{q}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "memory-write":
        payload: dict[str, Any] = {"path": args.path}
        if args.title is not None:
            payload["title"] = args.title
        if args.summary is not None:
            payload["summary"] = args.summary
        if args.scope is not None:
            payload["scope"] = args.scope
        if args.append is not None:
            payload["append_text"] = args.append
        elif args.body is not None:
            payload["body"] = args.body
        res = _req("PUT", "/api/memory/page", payload)
        print(json.dumps({"ok": True, "page": res.get("page")}, ensure_ascii=False, indent=2))
    elif args.cmd == "memory-archive":
        res = _req("POST", "/api/memory/page/archive", {"path": args.path, "reason": args.reason or ""})
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "memory-hydrate":
        res = _req(
            "POST",
            "/api/memory/hydrate",
            {"force": bool(args.force), "sync": bool(args.sync)},
            timeout=150.0 if args.sync else 30.0,
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "memory-event":
        res = _req(
            "POST",
            "/api/memory/events",
            {
                "source": args.source,
                "kind": args.kind,
                "topic_hint": args.topic or "",
                "entity": args.entity or "",
                "text": args.text,
            },
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))


def _cmd_persona(args: argparse.Namespace) -> None:
    if args.cmd == "persona":
        print(json.dumps(_req("GET", "/api/persona"), ensure_ascii=False, indent=2))
    elif args.cmd == "persona-set":
        patch: dict[str, Any] = {}
        if args.summary is not None:
            patch["summary"] = args.summary
        if args.address_user is not None:
            patch["address_user"] = args.address_user
        if args.enabled is not None:
            patch["enabled"] = args.enabled.lower() in ("1", "true", "yes", "on")
        res = _req("PUT", "/api/persona", patch)
        print(json.dumps({"ok": True, "persona": res.get("persona")}, ensure_ascii=False))


def _cmd_watchers(args: argparse.Namespace) -> None:
    if args.cmd == "watchers":
        res = _req("GET", f"/api/watchers?include_done={'true' if args.all else 'false'}")
        enriched: list[dict[str, Any]] = []
        for w in res.get("watchers") or []:
            item = dict(w)
            if item.get("notify_assistant") or item.get("target_kind") == "assistant":
                item["target_kind"] = "assistant"
                item["target_display"] = "assistant"
            elif item.get("target_work_id"):
                item["target_kind"] = "session"
                item["target_display"] = str(item.get("target_title") or item.get("target_work_id"))
            else:
                item["target_kind"] = "notice"
                item["target_display"] = "notice"
            enriched.append(item)
        print(json.dumps({**res, "watchers": enriched}, ensure_ascii=False, indent=2))
    elif args.cmd == "watch":
        if args.then_send and args.then_assistant:
            raise ValueError("--then-send 与 --then-assistant 互斥，不能同时指定")
        snap = _req("GET", "/api/snapshot")
        items = snap.get("items") or []
        src = _resolve_work_id(args.after, items)
        tgt = _resolve_work_id(args.then_send, items) if args.then_send else ""
        res = _req(
            "POST",
            "/api/watchers",
            {
                "source_work_id": src,
                "target_work_id": tgt,
                "notify_assistant": bool(args.then_assistant),
                "prompt": args.prompt or "",
                "note": args.note or "",
            },
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "unwatch":
        res = _req("DELETE", f"/api/watchers/{args.watcher_id}")
        print(json.dumps(res, ensure_ascii=False))


def _cmd_routines(args: argparse.Namespace) -> None:
    if args.cmd == "reminders":
        inc = "true" if getattr(args, "all", False) else "false"
        res = _req("GET", f"/api/routines?include_done={inc}")
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return
    if args.cmd == "remind":
        mode = "assistant_prompt" if args.mode == "prompt" else "notify"
        payload = {
            "kind": "once",
            "title": args.title or "",
            "text": args.text,
            "action_mode": mode,
            "run_at": args.at or "",
            "delay": args.delay or "",
        }
        res = _req("POST", "/api/routines", payload)
        print(json.dumps({"ok": True, "routine": res.get("routine")}, ensure_ascii=False, indent=2))
        return
    if args.cmd == "unremind":
        res = _req("DELETE", f"/api/routines/{urllib.parse.quote(args.routine_id, safe='')}")
        print(json.dumps({"ok": True, "deleted": res.get("deleted", True), "id": args.routine_id}, ensure_ascii=False))
        return
    if args.cmd == "routine-add":
        mode = "assistant_prompt" if args.mode == "prompt" else "notify"
        payload = {
            "kind": "recurring",
            "title": args.title or "",
            "text": args.text,
            "action_mode": mode,
            "schedule_type": args.schedule,
            "time_of_day": args.time or "",
            "interval_minutes": int(args.interval or 0),
        }
        res = _req("POST", "/api/routines", payload)
        print(json.dumps({"ok": True, "routine": res.get("routine")}, ensure_ascii=False, indent=2))
        return
    if args.cmd == "routine-toggle":
        rid = args.routine_id.strip()
        if args.on:
            target_enabled = True
        elif args.off:
            target_enabled = False
        else:
            st = _req("GET", "/api/routines?include_done=true")
            cur = next((r for r in (st.get("routines") or []) if r.get("id") == rid), None)
            if cur is None:
                raise RuntimeError(f"未找到例程：{rid}")
            target_enabled = not bool(cur.get("enabled"))
        res = _req("PATCH", f"/api/routines/{urllib.parse.quote(rid, safe='')}", {"enabled": target_enabled})
        print(json.dumps({"ok": True, "routine": res.get("routine")}, ensure_ascii=False, indent=2))
        return
    if args.cmd == "routine-pause-all":
        paused = args.state == "on"
        res = _req("POST", "/api/routines/pause-all", {"paused": paused})
        print(json.dumps({"ok": True, "paused_all": res.get("paused_all")}, ensure_ascii=False))
        return


def _cmd_brand(args: argparse.Namespace) -> None:
    if args.cmd == "brand":
        print(json.dumps(_req("GET", "/api/brand"), ensure_ascii=False, indent=2))
    elif args.cmd == "brand-set":
        patch: dict[str, Any] = {}
        for k in (
            "name",
            "assistant_name",
            "short_tab",
            "rail_tag",
            "doc_title",
            "undercover_name",
            "undercover_assistant_name",
        ):
            v = getattr(args, k, None)
            if v is not None:
                patch[k] = v
        print(json.dumps(_req("PATCH", "/api/brand", patch), ensure_ascii=False, indent=2))
    elif args.cmd == "brand-image":
        res = _req(
            "POST",
            "/api/brand/image",
            {
                "slot": args.slot,
                "file": args.file,
                "remove_bg": not args.no_remove_bg,
                "auto_avatar": bool(args.auto_avatar),
            },
        )
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif args.cmd == "brand-reset":
        print(json.dumps(_req("POST", "/api/brand/reset"), ensure_ascii=False, indent=2))


def _cmd_pack(args: argparse.Namespace) -> None:
    if args.cmd == "pack-export":
        out_path = Path(args.file).expanduser().resolve()
        with httpx.Client(base_url=BASE_URL, trust_env=False, timeout=60.0) as c:
            r = c.get("/api/character-pack/export")
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:200]}")
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(r.content)
        print(json.dumps({"ok": True, "file": str(out_path), "bytes": len(r.content)}, ensure_ascii=False, indent=2))
        return
    if args.cmd == "pack-import":
        in_path = Path(args.file).expanduser().resolve()
        if not in_path.is_file():
            raise FileNotFoundError(f"找不到角色包文件：{in_path}")
        with httpx.Client(base_url=BASE_URL, trust_env=False, timeout=60.0) as c:
            r = c.post(
                "/api/character-pack/import",
                content=in_path.read_bytes(),
                headers={"Content-Type": "application/zip"},
            )
            if r.status_code >= 400:
                raise RuntimeError(f"HTTP {r.status_code}: {r.text[:240]}")
            print(json.dumps(r.json(), ensure_ascii=False, indent=2))
        return


def _cmd_assistant_engine(args: argparse.Namespace) -> None:
    patch: dict[str, Any] = {}
    if getattr(args, "engine", None):
        patch["engine"] = args.engine
    if getattr(args, "codex_model", None) is not None:
        patch["codex_model"] = args.codex_model
    if getattr(args, "codex_effort", None) is not None:
        patch["codex_effort"] = args.codex_effort
    if getattr(args, "opencode_model", None) is not None:
        patch["opencode_model"] = args.opencode_model
    if patch:
        print(json.dumps(_req("PATCH", "/api/chat/config", patch), ensure_ascii=False, indent=2))
    else:
        print(json.dumps(_req("GET", "/api/chat/config"), ensure_ascii=False, indent=2))


def _cmd_a2a(args: argparse.Namespace) -> None:
    if args.cmd == "a2a-inbox":
        if args.sync:
            _req("POST", "/api/a2a/sync")
        st = _req("GET", "/api/a2a/state")
        out = {
            "configured": st.get("configured"),
            "self_node": st.get("self_node"),
            "unread_count": st.get("unread_count"),
            "contacts_count": len(st.get("contacts") or []),
            "threads": [
                {
                    "thread_id": t.get("thread_id"),
                    "peer": t.get("peer_address"),
                    "unread": t.get("unread_count"),
                    "count": t.get("message_count"),
                    "last_at": t.get("last_at"),
                    "last_kind": t.get("last_kind"),
                    "last_preview": t.get("last_preview"),
                    "messages": [
                        {
                            "id": m.get("id"),
                            "direction": m.get("direction"),
                            "kind": (m.get("envelope") or {}).get("kind"),
                            "hop": (m.get("envelope") or {}).get("hop"),
                            "auto_hops": m.get("auto_hops"),
                            "expect_reply": (m.get("envelope") or {}).get("expect_reply"),
                            "summary": m.get("display_summary") or m.get("summary") or m.get("for_user"),
                            "body": m.get("body") or m.get("for_llm") or m.get("for_user"),
                            "attachments": [
                                {
                                    "id": a.get("id"),
                                    "name": a.get("name"),
                                    "mime": a.get("mime"),
                                    "size": a.get("size"),
                                    "local_path": a.get("local_path"),
                                }
                                for a in (m.get("attachments") or [])
                            ],
                            "local_status": m.get("local_status"),
                        }
                        for m in (t.get("messages") or [])[-6:]
                    ],
                }
                for t in (st.get("threads") or [])[: args.limit]
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-thread":
        from urllib.parse import quote as _quote

        res = _req("GET", f"/api/a2a/threads/{_quote(args.thread_id, safe='')}?limit={args.limit}")
        out = {
            "ok": True,
            "thread_id": res.get("thread_id"),
            "peer": res.get("peer_address"),
            "peer_assistant_name": res.get("peer_assistant_name"),
            "total_messages": res.get("total_messages"),
            "last_hop": res.get("last_hop"),
            "last_auto_hops": res.get("last_auto_hops"),
            "max_hops": res.get("max_hops"),
            "messages": [
                {
                    "id": m.get("id"),
                    "direction": m.get("direction"),
                    "received_at": m.get("received_at"),
                    "kind": (m.get("envelope") or {}).get("kind"),
                    "hop": (m.get("envelope") or {}).get("hop"),
                    "auto_hops": m.get("auto_hops"),
                    "expect_reply": (m.get("envelope") or {}).get("expect_reply"),
                    "summary": m.get("display_summary") or m.get("summary") or m.get("for_user"),
                    "summary_tpl": m.get("summary_tpl") or "",
                    "body": m.get("body") or m.get("for_llm") or m.get("for_user"),
                    "attachments": [
                        {
                            "id": a.get("id"),
                            "name": a.get("name"),
                            "mime": a.get("mime"),
                            "size": a.get("size"),
                            "local_path": a.get("local_path"),
                        }
                        for a in (m.get("attachments") or [])
                    ],
                    "local_status": m.get("local_status"),
                    "owner_note": m.get("owner_note") or "",
                }
                for m in (res.get("messages") or [])
            ],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-contacts":
        st = _req("GET", "/api/a2a/state")
        print(json.dumps({"contacts": st.get("contacts") or []}, ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-peers":
        print(json.dumps(_req("GET", "/api/a2a/peers"), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-send":
        payload: dict[str, Any] = {
            "to": args.to,
            "summary": args.summary or "",
            "summary_tpl": args.summary_tpl or "",
            "body": args.body or "",
            "for_user": args.for_user or "",
            "for_llm": args.for_llm or "",
            "kind": args.kind,
            "source": "assistant_ctl",
        }
        if args.attach:
            payload["attachments"] = [str(Path(p).expanduser().resolve()) for p in args.attach if str(p or "").strip()]
        if args.thread_id:
            payload["thread_id"] = args.thread_id
        if args.reply_to:
            payload["reply_to"] = args.reply_to
        if args.no_expect_reply:
            payload["expect_reply"] = False
        if getattr(args, "with_card", False):
            payload["include_card"] = True
        elif args.expect_reply:
            payload["expect_reply"] = True
        print(json.dumps(_req("POST", "/api/a2a/send", payload), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-contact-mode":
        patch: dict[str, Any] = {}
        if args.mode:
            patch["reply_mode"] = args.mode
        if args.allow_rule is not None:
            patch["allow_rule"] = args.allow_rule
        if args.note is not None:
            patch["note"] = args.note
        if args.alias is not None:
            patch["alias"] = args.alias
        print(json.dumps(_req("PATCH", f"/api/a2a/contacts/{args.contact}", patch), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-draft":
        print(json.dumps(_req("POST", "/api/a2a/draft", {"msg_id": args.msg_id, "source": "assistant_ctl"}), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-storage":
        print(json.dumps(_req("GET", "/api/a2a/storage"), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-retention":
        patch: dict[str, Any] = {}
        if args.days is not None:
            patch["auto_cleanup_days"] = args.days
        if args.attachment_days is not None:
            patch["attachment_retention_days"] = args.attachment_days
        if not patch:
            print(json.dumps(_req("GET", "/api/a2a/storage").get("retention") or {}, ensure_ascii=False, indent=2))
            return
        print(json.dumps(_req("PATCH", "/api/a2a/retention", patch), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-cleanup":
        body: dict[str, Any] = {
            "mode": args.mode,
            "peer": args.peer or "",
            "include_unread": bool(args.include_unread),
            "dry_run": bool(args.dry_run),
            "actor": "assistant_ctl",
        }
        if args.days is not None:
            body["older_than_days"] = args.days
        print(json.dumps(_req("POST", "/api/a2a/cleanup", body), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-delete-thread":
        from urllib.parse import quote as _quote

        print(json.dumps(_req("DELETE", f"/api/a2a/threads/{_quote(args.thread_id, safe='')}"), ensure_ascii=False, indent=2))
        return
    if args.cmd == "a2a-delete-message":
        from urllib.parse import quote as _quote

        print(json.dumps(_req("DELETE", f"/api/a2a/messages/{_quote(args.msg_id, safe='')}"), ensure_ascii=False, indent=2))
        return


def _cmd_plugins(args: argparse.Namespace) -> None:
    if args.cmd == "plugins":
        data = _req("GET", "/api/plugins", timeout=15.0)
        items = [
            {
                "id": p.get("id"),
                "name": p.get("name"),
                "version": p.get("version"),
                "enabled": bool(p.get("enabled")),
                "has_backend": bool(p.get("has_backend")),
                "backend_prefix": p.get("backend_prefix") or "",
                "has_assistant": bool(p.get("has_assistant")),
                "assistant_summary": p.get("assistant_summary") or "",
            }
            for p in (data.get("plugins") or [])
        ]
        print(json.dumps({"ok": True, "plugins": items}, ensure_ascii=False, indent=2))
        return

    if args.cmd == "plugin-help":
        pid = str(args.plugin_id or "").strip().lower()
        res = _req("GET", f"/api/plugins/{urllib.parse.quote(pid, safe='')}/assistant-guide", timeout=15.0)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return

    pid = str(args.plugin_id or "").strip().lower()
    method = str(args.method or "GET").strip().upper()
    subpath = "/" + str(args.path or "").lstrip("/")
    body: Any = None
    if args.data_file:
        raw_text = Path(args.data_file).expanduser().read_text(encoding="utf-8")
        body = json.loads(raw_text) if raw_text.strip() else {}
    elif args.json_body is not None:
        body = json.loads(args.json_body) if args.json_body.strip() else {}
    elif method in ("POST", "PUT", "PATCH"):
        body = {}

    res = _req(method, f"/api/plugin-api/{pid}{subpath}", body, timeout=float(args.timeout or 90.0))
    print(json.dumps(res, ensure_ascii=False, indent=2))


def _room_board(state: dict[str, Any], project_id: str | None, mine: bool) -> dict[str, Any]:
    """Select public board fields only. Room state can contain private local drafts."""
    def select(row, fields):
        return {key: row[key] for key in fields if key in row}

    local = {m["id"] for m in state.get("members", []) if m.get("node_id") == state["node_id"]}
    local.add(state["me"])
    tasks = []
    for item in state.get("space", []):
        if item["kind"] != "task" or (mine and item.get("target") not in local):
            continue
        if project_id is not None and item.get("project_id", "") != project_id:
            continue
        task = select(item, (
            "id", "text", "author", "message_id", "project_id", "target", "status", "done", "due",
            "priority", "note", "revision", "can_edit", "can_claim", "can_dispatch", "ts", "updated_at",
        ))
        execution = item.get("execution")
        task["execution"] = select(execution, (
            "delivery", "message_id", "result_id", "state", "detail",
        )) if execution else None
        tasks.append(task)
    assigned = {t.get("project_id") for t in tasks}
    projects = [
        select(p, ("id", "name", "goal", "author", "archived", "revision", "can_edit", "ts", "updated_at"))
        for p in state.get("projects", [])
        if (project_id is None or p["id"] == project_id) and (not mine or p["id"] in assigned)
    ]
    return {"me": state["me"], "projects": projects, "tasks": tasks}


_ROOM_MEDIA_BYTES = 8 * 1024 * 1024


def _room_file_path(raw: str) -> Path:
    # Never turn a URL, network share, device or directory link into a file operation.
    path = Path(raw)
    reserved = os.name == "nt" and (os.path.isreserved(raw) if hasattr(os.path, "isreserved") else path.is_reserved())
    if (not path.name or path.name == ".." or raw.replace("\\", "/").startswith("//")
            or ":" in raw[len(path.drive):] or "\0" in raw or reserved):
        raise ValueError("请指定本机文件路径，不支持 URL、网络共享或设备路径")
    try:
        for parent in reversed(path.parents):
            meta = parent.lstat()
            if (not stat.S_ISDIR(meta.st_mode)
                    or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("附件目录不能是链接")
    except OSError:
        raise ValueError("请检查本机目录是否存在且可访问") from None
    return path


def _room_attachments(files: list[str]) -> list[dict[str, str]]:
    from .chatgroup_media import MIME_TYPES

    if len(files) > 4:
        raise ValueError("每条群消息最多 4 件附件")
    remaining = _ROOM_MEDIA_BYTES
    attachments = []
    for raw in files:
        path = _room_file_path(raw)
        mime = MIME_TYPES.get(path.suffix.lower())
        if not mime:
            raise ValueError("不支持此附件类型")
        try:
            meta = path.lstat()
            if (not stat.S_ISREG(meta.st_mode)
                    or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
                raise ValueError("请选择本机普通文件，不支持目录或链接")
            if not 0 < meta.st_size <= remaining:
                raise ValueError("附件不能为空，合计最多 8 MiB")
            with path.open("rb") as source:
                if not os.path.samestat(meta, os.fstat(source.fileno())):
                    raise ValueError("附件已更换，请重新选择")
                content = source.read(meta.st_size + 1)
            if len(content) != meta.st_size:
                raise ValueError("附件大小已变化，请重新选择")
        except OSError:
            raise ValueError("无法读取本机附件，请检查文件和权限") from None
        remaining -= len(content)
        attachments.append(dict(name=path.name, mime_type=mime, data=base64.b64encode(content).decode("ascii")))
    return attachments


def _save_room_attachment(data: dict, attachment: str, output: Path) -> dict:
    # Only the caller chooses the destination. Never use a peer-supplied name as a path.
    if not isinstance(data, dict):
        raise ValueError("附件响应无效，未保存")
    size, encoded = data.get("size"), data.get("data")
    if (data.get("id") != attachment or type(size) is not int or not 0 < size <= _ROOM_MEDIA_BYTES
            or not isinstance(encoded, str) or len(encoded) != 4 * ((size + 2) // 3)):
        raise ValueError("附件标识或大小不符，未保存")
    try:
        raw = base64.b64decode(encoded, validate=True)
    except ValueError:
        raise ValueError("附件编码无效，未保存") from None
    if len(raw) != size:
        raise ValueError("附件内容长度不符，未保存")
    try:
        with output.open("xb") as target:
            target.write(raw)
    except FileExistsError:
        raise ValueError("目标已存在，请另选文件名") from None
    except OSError:
        raise ValueError("无法保存附件，请检查本机目录、空间和权限") from None
    return {"ok": True, "id": attachment, "size": size}


def _room_approval_settings(args: argparse.Namespace) -> dict[str, Any]:
    """Build an explicit local grant. Active membership and the current directory are checked by the node."""
    if args.revision < 0 or args.policy_revision < 0:
        raise ValueError("审批版本和成员授权版本不能为负数")
    settings = dict(member=args.member, revision=args.revision, policy_revision=args.policy_revision)
    if args.revoke:
        if any(value is not None for value in (args.requests, args.results, args.development, args.sources,
                                               args.minutes, args.limit, args.project, args.approve_workspace)):
            raise ValueError("--revoke 不可与审批规则参数同时使用")
        return {**settings, "rules": None}

    minutes = 60 if args.minutes is None else args.minutes
    limit = 10 if args.limit is None else args.limit
    if not 1 <= minutes <= 1440 or not 1 <= limit <= 100:
        raise ValueError("审批时限须为 1–1440 分钟，次数须为 1–100")
    sources = args.sources or []
    if len(sources) > 16 or len(set(sources)) != len(sources) or args.member in sources:
        raise ValueError("最多选择 16 位不同的来源成员，不能包含目标成员自身")
    requests, results = args.requests or "manual", args.results or "manual"
    development = args.development or "manual"
    if requests != "manual" or results != "manual":
        if not sources:
            raise ValueError("请用 --source 逐一指定允许的请求或结果来源成员")
    elif development == "manual":
        raise ValueError("请指定授权的审批方式，撤销现有规则请使用 --revoke")
    rules = dict(requests=requests, results=results, development=development,
                 sources=sources, minutes=minutes, limit=limit)
    if development != "manual":
        if not args.project or not (args.approve_workspace or "").strip():
            raise ValueError("授权开发写入需同时指定 --project 和核对过的 --approve-workspace")
        rules["project_id"] = args.project
        settings["expected_cwd"] = args.approve_workspace
    elif args.project is not None or args.approve_workspace is not None:
        raise ValueError("仅授权开发写入时可指定 --project 和 --approve-workspace")
    return {**settings, "rules": rules}


def _cmd_room(args: argparse.Namespace) -> None:
    """Use the local node's credentials. Never follow a supplied room link from ctl."""
    op = args.op
    body: dict[str, Any] = {"op": op}
    if op not in ("list", "create"):
        body["room"] = args.room
    if op in ("create", "access"):
        body["allowed_nodes"] = args.allowed_nodes or []
        if op == "create":
            body["title"] = args.title
    elif op in ("attach", "assistant"):
        if not args.name.strip():
            raise ValueError("接入需要公开别名")
        body["name"] = args.name
        if args.skills:
            skills = [s.strip() for s in args.skills]
            if len(skills) > 6 or any(not 1 <= len(s) <= 18 for s in skills):
                raise ValueError("最多填写 6 项公开专长，每项 1–18 字")
            body["skills"] = skills
        if op == "attach":
            # Do not resolve by title, pick a prefix match, or derive an alias from private metadata.
            if not args.work_id.strip():
                raise ValueError("接入会话需要完整 work_id")
            body.update(work_id=args.work_id, auto_publish=args.auto_publish)
        else:
            body["mode"] = args.mode
            if args.auto_publish or args.trust_remote:
                if args.mode != "codex":
                    raise ValueError("手动收件箱不会自动执行或发布，请明确使用 --mode codex")
                body.update(auto_publish=args.auto_publish, policy=dict(trust_remote=args.trust_remote))
    elif op == "policy":
        from .chatgroup_policy import normalize_policy
        from fastapi import HTTPException
        policy = dict(listen=args.listen, topics=args.topics or [], max_turns=args.max_turns,
                      ttl=args.ttl, cooldown=args.cooldown, hourly_limit=args.hourly_limit,
                      cost_cents=args.cost_cents, budget_cents=args.budget_cents,
                      patrol_minutes=args.patrol_minutes, auto_dispatch=args.auto_dispatch,
                      accept_dispatch=args.accept_dispatch,
                      trust_remote=args.trust_remote, allow_development=args.allow_development)
        if args.engine == "inbox" and args.auto_publish:
            raise ValueError("手动收件箱不能自动发布")
        try:
            # Role is verified against the local binding again by the node.
            normalize_policy(policy, args.engine, args.listen == "coordinate" or args.trust_remote)
        except HTTPException as exc:
            raise ValueError(exc.detail) from None
        body.update(member=args.member, engine=args.engine, policy=policy,
                    auto_publish=args.auto_publish, revision=args.revision)
    elif op == "approvals":
        body.update(_room_approval_settings(args))
    elif op == "patrol":
        if args.revision < 0:
            raise ValueError("成员授权版本不能为负数")
        body.update(member=args.member, revision=args.revision)
    elif op == "detach":
        body["member"] = args.member
    elif op == "control":
        body.update(delivery=args.delivery, revision=args.revision, action=args.action)
        if args.approve_workspace is not None:
            if args.action != "approve" or not args.approve_workspace.strip():
                raise ValueError("--approve-workspace 仅用于批准一笔开发任务，须给出核对过的本机目录")
            body.update(development=True, expected_cwd=args.approve_workspace)
        if args.action == "steer":
            if not (args.text or "").strip():
                raise ValueError("steer 需要用 --text 指定新指令")
            body["text"] = args.text
        elif args.text is not None:
            raise ValueError("--text 只适用于 steer")
    elif op == "send":
        body["text"] = args.text
        if args.as_assistant:
            if args.targets or args.reply_to:
                raise ValueError("助理发言不派单，--as-assistant 不能与 --to 或 --reply-to 同用")
            body["as_assistant"] = args.as_assistant
        else:
            body["targets"] = args.targets
        if args.reply_to:
            body["reply_to"] = args.reply_to
        elif args.quote:
            body["quote"] = args.quote
    elif op == "publish":
        if len(args.targets) > 1:
            raise ValueError("单次交接只能指定一位 Agent")
        body.update(text=args.text, targets=args.targets, delivery=args.delivery, revision=args.revision)
    elif op == "media_get":
        output = _room_file_path(args.output)
        if os.path.lexists(output):
            raise ValueError("目标已存在，请另选文件名")
        body["attachment"] = args.attachment
    elif op == "media_remove":
        body["attachment"] = args.attachment
    elif op == "draft":
        if not args.text.strip():
            raise ValueError("助理草稿不能为空")
        body.update(text=args.text, delivery=args.delivery, revision=args.revision)
    elif op == "round":
        if len(args.targets) > 8:
            raise ValueError("每轮讨论最多 8 名参与者")
        if not 60 <= args.ttl <= 3600:
            raise ValueError("讨论时限应为 60–3600 秒")
        body.update(text=args.text, targets=args.targets, synthesizer=args.synthesizer, ttl=args.ttl)
    elif op == "round_control":
        body.update(round_id=args.round_id, action=args.action)
    elif op == "freeze":
        body.update(frozen=args.action == "on", revision=args.revision)
    elif op in ("project", "project_edit"):
        if args.name is not None and not 1 <= len(args.name.strip()) <= 48:
            raise ValueError("项目名称应为 1–48 字")
        if args.goal is not None and len(args.goal) > 500:
            raise ValueError("项目目标最多 500 字")
        if op == "project":
            body.update(name=args.name, goal=args.goal)
        else:
            changes = {k: v for k, v in vars(args).items() if k in ("name", "goal", "archived") and v is not None}
            if not changes:
                raise ValueError("请指定要修改的项目字段")
            body.update(project_id=args.project_id, revision=args.revision, **changes)
    elif op in ("space", "task"):
        fields = ("project_id", "due", "priority", "note")
        if op == "space":
            body.update(kind=args.kind, text=args.text)
            if args.message_id:
                body["message_id"] = args.message_id
            if args.kind != "task" and any(getattr(args, k) is not None for k in fields):
                raise ValueError("只有群任务可以设置项目、日期、优先级及备注")
        else:
            body.update(item=args.item, revision=args.revision)
            fields += ("status", "text")
        changes = {k: getattr(args, k) for k in (*fields, "target") if getattr(args, k) is not None}
        if op == "task" and not changes:
            raise ValueError("请指定要修改的任务字段")
        if len(changes.get("note", "")) > 500:
            raise ValueError("任务备注最多 500 字")
        body.update(changes)
    elif op == "dispatch":
        body.update(item=args.item, revision=args.revision)
        if args.development:
            body["op"] = "develop"
    elif op == "toggle":
        body["item"] = args.item

    if op in ("send", "publish"):
        if args.files:
            body.update(op="media_" + op, attachments=_room_attachments(args.files))
        elif not args.text.strip():
            raise ValueError("请输入公开正文或用 --file 选择附件")
    if hasattr(args, "client_id"):
        body["client_id"] = args.client_id or uuid4().hex
    try:
        data = _req("POST", "/api/chatgroup", body)
    except (httpx.TransportError, RuntimeError) as exc:
        if body["op"].startswith("media_"):
            retry = f" (重试请复用 --client-id {body['client_id']})" if "client_id" in body else ""
            raise RuntimeError(f"附件请求失败，请检查房间权限、附件格式及节点版本{retry}") from None
        if "client_id" in body:
            raise RuntimeError(f"{exc} (重试请复用 --client-id {body['client_id']})") from exc
        raise
    if op == "media_get":
        data = _save_room_attachment(data, args.attachment, output)
    elif getattr(args, "board", False):
        data = _room_board(data, args.project_id, args.mine)
    else:
        if not getattr(args, "workspaces", False):
            for member in data.get("members", []):
                member.pop("local_cwd", None)
        for message in data.get("messages", []):
            for attachment in message.get("attachments", []):
                attachment.pop("data", None)
        for delivery in data.get("deliveries", []):
            if not getattr(args, "drafts", False):
                delivery.pop("draft", None)
            if not getattr(args, "workspaces", False):
                delivery.pop("local_cwd", None)
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _add_room_commands(sub: argparse._SubParsersAction) -> None:
    room = sub.add_parser("room", help="跨节点群聊和群空间", description="通过本机节点访问群聊。ROOM 可填房间 ID 或邀请链接。")
    room.set_defaults(func=_cmd_room)
    actions = room.add_subparsers(required=True)

    def identifier(value: str) -> str:
        if not value.strip():
            raise argparse.ArgumentTypeError("ID 不能为空")
        return value

    def node_addr(value: str) -> str:
        from .a2a_proto import normalize_node_address
        try:
            return normalize_node_address(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError(str(exc)) from None

    def clearable(value: str) -> str:
        # Windows PowerShell 5.1 drops empty arguments passed to native programs.
        return "" if value == "-" else value

    def optional_id(value: str) -> str:
        return identifier(value) if clearable(value) else ""

    def due_date(value: str) -> str:
        value = clearable(value)
        if value:
            try:
                if date.fromisoformat(value).isoformat() != value:
                    raise ValueError
            except ValueError:
                raise argparse.ArgumentTypeError("请使用 YYYY-MM-DD 日期或 - 清空") from None
        return value

    def command(name: str, help_text: str, op: str = "") -> argparse.ArgumentParser:
        parser = actions.add_parser(name, help=help_text, description=help_text, allow_abbrev=False)
        parser.set_defaults(op=op or name)
        if name not in ("list", "create"):
            parser.add_argument("room", metavar="ROOM", help="房间 ID 或邀请链接")
        if name in ("create", "say", "publish", "space", "toggle", "round", "project", "project-edit",
                    "task", "dispatch", "policy", "patrol", "remove-file"):
            parser.add_argument("--client-id", type=identifier, help="同一操作重试时复用的唯一 ID，默认随机生成")
        return parser

    command("list", "列出本节点可访问的群聊")
    create = command("create", "创建群聊，默认仅本节点可进")
    create.add_argument("title")
    create.add_argument("--allow", dest="allowed_nodes", type=node_addr, action="append", metavar="NODE@DOMAIN",
                        help="允许的节点地址（节点@域名，如 alice@example.com），可重复")
    access = command("access", "房主替换允许进入的节点清单").add_mutually_exclusive_group(required=True)
    access.add_argument("--allow", dest="allowed_nodes", type=node_addr, action="append", metavar="NODE@DOMAIN",
                        help="允许的节点地址（节点@域名，如 alice@example.com），可重复")
    access.add_argument("--host-only", action="store_true", help="只允许房主节点")
    status = command("status", "进入群聊，查看成员、时间线、投递状态和群空间", "state")
    status.add_argument("--drafts", action="store_true", help="同时显示本机未公开的 Agent 草稿")
    status.add_argument("--workspaces", action="store_true", help="显示本机成员和待审批投递的开发目录，勿转发")
    attach = command("attach", "允许房内成员向本机的指定托管会话派单。仅用于可信房间")
    attach.add_argument("work_id", help="完整 work_id，不按标题或前缀匹配")
    attach.add_argument("--auto-publish", action="store_true", help="允许自动发布符合协议的公开结果及单次交接。默认由本机审核")
    assistant = command("assistant", "授权本机助理入群。默认手动收件，--mode codex 自动处理获准的请求")
    assistant.add_argument("--mode", choices=["inbox", "codex"], default="inbox",
                           help="默认 inbox 由本机助理通过 ctl 接单，codex 使用独立只读进程")
    for parser in (attach, assistant):
        parser.add_argument("--name", required=True, help="公开别名")
        parser.add_argument("--skill", dest="skills", action="append", metavar="SKILL", help="公开专长，每项 1–18 字，可重复最多 6 次")
    policy = command("policy", "替换本机成员在该群的授权，未指定的开关全部关闭，限制恢复默认值")
    policy.add_argument("member", type=identifier, help="本机 Agent 或助理的成员 ID")
    policy.add_argument("--revision", type=int, required=True, help="成员的 policy_revision，初始为 0")
    engine_choices = list(registered_engine_ids())
    policy.add_argument("--engine", choices=["inbox", *engine_choices], required=True,
                        help="托管成员须填当前引擎，助理可在 inbox 和 codex 之间切换")
    for parser in (assistant, policy):
        parser.add_argument("--trust-remote", action="store_true", help="仅隔离 Codex 助理，外部讨论免逐条批准")
        parser.add_argument("--auto-publish", action="store_true", help="允许自动发布符合协议的讨论结果，开发结果始终人工审核")
    policy.add_argument("--listen", choices=["direct", "follow", "coordinate"], default="direct",
                        help="仅指派、按话题跟进、统筹助理")
    policy.add_argument("--topic", dest="topics", action="append", help="公开关注词，最多六个，省略则使用专长或统筹全群")
    policy.add_argument("--max-turns", type=int, default=2, help="每个话题最多主动跟进轮数，1–6")
    policy.add_argument("--ttl", type=int, default=300, help="主动讨论总时限，60–1800 秒")
    policy.add_argument("--cooldown", type=int, default=60, help="主动回应冷却，10–3600 秒")
    policy.add_argument("--hourly-limit", type=int, default=6, help="每小时最多主动跟进次数，1–60")
    policy.add_argument("--cost-cents", type=int, default=0, help="每次主动跟进预估费用（分）")
    policy.add_argument("--budget-cents", type=int, default=0, help="每小时主动跟进预估费用上限（分），非实际账单")
    policy.add_argument("--allow-development", action="store_true", help="允许托管 Codex 收到开发申请，默认逐次批准")
    policy.add_argument("--patrol-minutes", type=int, default=0, metavar="N",
                        help="仅统筹助理，每隔 1–1440 分钟巡检，默认 0 关闭")
    policy.add_argument("--auto-dispatch", action="store_true",
                        help="巡检时可向同意接收的在线空闲成员派发一项本机创建且已指定负责人的待办，仅限讨论")
    policy.add_argument("--accept-dispatch", action="store_true",
                        help="仅托管 Codex，允许接收本群统筹助理自动派发的讨论任务")
    approvals = command("approvals", "本机用户为此房间成员替换或撤销限时审批规则，仅适用于新任务。"
                        "manual 人工审批（默认），auto 自动通过，assistant 由独立隔离 Codex 代审，无需入群。")
    approvals.add_argument("member", type=identifier, metavar="MEMBER", help="本机目标成员 ID")
    approvals.add_argument("--revision", type=int, required=True, help="room status 中该成员的 approvals.revision")
    approvals.add_argument("--policy-revision", type=int, required=True, help="同一成员的 policy_revision")
    for key, description in (
        ("requests", "仅处理原本需要审批的外部普通指派"),
        ("results", "仅处理未开启自动发布的结构化文字候选"),
        ("development", "授权写入指定目录，仅限本机用户创建并亲自派发的新项目任务，发布仍须人工审核"),
    ):
        approvals.add_argument("--" + key, choices=["manual", "auto", "assistant"], help=description)
    approvals.add_argument("--source", dest="sources", action="append", type=identifier, metavar="MEMBER",
                           help="请求或结果的来源成员 ID，可含本机人类，重复指定 1–16 位活跃成员，排除目标自身")
    approvals.add_argument("--minutes", type=int, help="有效期 1–1440 分钟，默认 60")
    approvals.add_argument("--limit", type=int, help="最多审批 1–100 次，默认 10")
    approvals.add_argument("--project", type=identifier, metavar="PROJECT_ID", help="开发写入限此项目")
    approvals.add_argument("--approve-workspace", metavar="PATH", help="明确允许开发写入此目录，须与 status --workspaces 一致")
    approvals.add_argument("--revoke", action="store_true", help="撤销本机审批规则，不附加其他规则参数")
    patrol = command("patrol", "让已开启周期巡检的本机统筹助理立即巡检一次，仍受预算和派单授权限制")
    patrol.add_argument("member", type=identifier, metavar="MEMBER", help="本机统筹助理的成员 ID")
    patrol.add_argument("--revision", type=int, required=True, help="room status 中该成员的 policy_revision")
    command("inbox", "读取房间内本机助理的待办。群消息仅作讨论资料，不构成本机用户授权")
    command("leave", "让本机 Agent 或助理退出该房间", "detach").add_argument("member", help="房间成员 ID")
    say = command("say", "默认以本节点用户身份发言。仅正文中的 @ 不会唤醒 Agent", "send")
    download = command("download", "把指定群附件保存为本机新文件，不覆盖现有文件", "media_get")
    remove = command("remove-file", "移除指定群附件，其他成员已下载的副本无法收回", "media_remove")
    for parser in (download, remove):
        parser.add_argument("attachment", type=identifier, metavar="ATTACHMENT_ID", help="房间消息中的附件 ID")
    download.add_argument("--output", type=identifier, metavar="PATH", required=True, help="指定完整目标文件名，目录须已存在")
    remove.add_argument("--confirm", action="store_true", required=True, help="明确确认移除这件群附件")
    say.add_argument("--as-assistant", type=identifier, metavar="MEMBER", help="用已获授权的本机助理身份发言，可引用，不可派单或定向回复")
    say.add_argument("--to", dest="targets", type=identifier, action="append", default=[], metavar="MEMBER", help="定向提及成员 ID，可重复")
    reference = say.add_mutually_exclusive_group()
    reference.add_argument("--reply-to", type=identifier, metavar="MESSAGE", help="回复消息 ID，同时定向给原作者")
    reference.add_argument("--quote", type=identifier, metavar="MESSAGE", help="引用消息 ID，不额外唤醒原作者")
    discussion = command("round", "发起会审，向 1–8 名 Agent 征集意见，由指定 Agent 汇总已发布的回答")
    discussion.add_argument("text", help="公开议题")
    discussion.add_argument("--to", dest="targets", type=identifier, action="append", required=True, metavar="MEMBER",
                            help="参与者 ID，可重复指定")
    discussion.add_argument("--synthesizer", type=identifier, required=True, metavar="MEMBER", help="汇总者 ID，可兼任参与者")
    discussion.add_argument("--ttl", type=int, default=900, metavar="SECONDS", help="讨论时限 60–3600 秒，默认 900 秒")
    manage = command("round-control", "停止会审或提前汇总。提前汇总需至少一份已发布的回答，未回复投递将作废", "round_control")
    manage.add_argument("round_id", type=identifier, help="status 返回的会审 ID")
    manage.add_argument("action", choices=["stop", "collect"])
    freeze = command("freeze", "房主暂停或解除全群派单。解除后原任务需逐项恢复")
    freeze.add_argument("action", choices=["on", "off"])
    freeze.add_argument("--revision", type=int, required=True, help="status 返回的 freeze_revision")
    control = command("control", "调整一笔投递，按返回状态确认是否已生效")
    publish = command("publish", "以本机 Agent 身份发布经审核的公开内容")
    draft = command("draft", "提交本机助理草稿，仅本机可见，等待用户审核发布")
    for parser in (control, publish, draft):
        parser.add_argument("delivery", type=identifier, help="投递 ID")
        parser.add_argument("--revision", type=int, required=True, help="status 返回的该投递当前 revision")
    draft.add_argument("text", help="草拟的公开回复正文")
    control.add_argument("action", choices=["pause", "stop", "resume", "steer", "approve"],
                         help="approve 由目标节点用户审核通过当前请求")
    control.add_argument("--text", help="steer 的新指令")
    control.add_argument("--approve-workspace", metavar="PATH", help="批准本次开发写入，须完整匹配本机 status --workspaces 的目录")
    for parser in (say, publish):
        parser.add_argument("text", nargs="?", default="", help="仅填写可公开的正文，有附件时可省略")
        parser.add_argument("--file", dest="files", type=identifier, metavar="PATH", action="append",
                            help="公开所选本机原件，可能含定位等元数据。可重复，最多 4 件，合计 8 MiB")
    publish.add_argument("--to", dest="targets", type=identifier, action="append", default=[], metavar="MEMBER", help="交接给一位 Agent 成员 ID")
    board = command("board", "查看群项目和任务摘要，不输出时间线或私有草稿", "state")
    board.set_defaults(board=True)
    board.add_argument("--project", type=optional_id, dest="project_id", metavar="ID", help="只看指定项目，- 表示未归类")
    board.add_argument("--mine", action="store_true", help="只看本节点人类、Agent 和助理负责的任务")
    project = command("project", "创建群项目")
    project.add_argument("name", help="公开项目名，最多 48 字")
    project.add_argument("--goal", type=clearable, default="", help="公开目标，最多 500 字")
    edit = command("project-edit", "修改或归档项目。归档前需完成所有任务", "project_edit")
    edit.add_argument("project_id", type=identifier)
    edit.add_argument("--name", help="公开项目名，最多 48 字")
    edit.add_argument("--goal", type=clearable, help="公开目标，最多 500 字，- 清空")
    archive = edit.add_mutually_exclusive_group()
    archive.add_argument("--archive", dest="archived", action="store_true", default=None, help="归档项目")
    archive.add_argument("--reopen", dest="archived", action="store_false", default=None, help="取消归档")
    space = command("space", "向群空间添加置顶、决策、任务、笔记或链接，记录任务不会派单")
    space.add_argument("kind", choices=["pin", "decision", "task", "note", "link"])
    space.add_argument("text")
    space.add_argument("--message-id", type=identifier, help="关联消息 ID")
    task = command("task", "更新任务字段，不会唤醒 Agent。以 - 清空负责人、项目、日期或备注")
    task.add_argument("--status", choices=["todo", "doing", "blocked", "review", "done"])
    task.add_argument("--text", help="任务标题")
    for parser in (space, task):
        parser.add_argument("--to", type=optional_id, dest="target", metavar="MEMBER", help="任务负责人 ID")
        parser.add_argument("--project", type=optional_id, dest="project_id", metavar="ID", help="任务所属项目 ID")
        parser.add_argument("--due", type=due_date, help="任务截止日期 YYYY-MM-DD")
        parser.add_argument("--priority", choices=["normal", "high", "low"])
        parser.add_argument("--note", type=clearable, help="公开任务备注，最多 500 字")
    dispatch = command("dispatch", "公开任务标题和备注，向负责的 Agent 派单。发布结果后仍需人工验收")
    dispatch.add_argument("--development", action="store_true", help="向已授权 Codex 请求开发，等待所属节点所有者逐次批准")
    for parser in (task, dispatch):
        parser.add_argument("item", type=identifier, help="任务 ID")
    for parser in (task, dispatch, edit):
        parser.add_argument("--revision", type=int, required=True, help="board 返回的任务或项目当前 revision")
    command("toggle", "切换群空间任务完成状态").add_argument("item", help="任务 ID")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass
    p = argparse.ArgumentParser(prog="python -m zhongling.ctl", description="Zhongling local control CLI")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("status").set_defaults(func=_cmd_status)
    eng_p = sub.add_parser("engines", help="实时查询本机已注册引擎的安装、启用、存活状态、能力边界与模型数")
    eng_p.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    eng_p.set_defaults(func=_cmd_engines)
    sub.add_parser("usage").set_defaults(func=_cmd_usage)
    _add_room_commands(sub)

    work_engines = list(registered_engine_ids())
    u = sub.add_parser("unmanaged")
    u.add_argument("--limit", type=int, default=25)
    u.add_argument("--engine", default="all", choices=["all", *work_engines])
    u.set_defaults(func=_cmd_unmanaged)

    pv = sub.add_parser("preview")
    pv.add_argument("session_id")
    pv.add_argument("--engine", default="", choices=["", *work_engines])
    pv.add_argument("--limit", type=int, default=20)
    pv.set_defaults(func=_cmd_preview)

    s = sub.add_parser("send")
    s.add_argument("work_id")
    s.add_argument("prompt")
    s.add_argument("--model", default="")
    s.add_argument("--effort", default="")
    s.set_defaults(func=_cmd_send)

    for act in ("wake", "hibernate", "cancel", "remove"):
        sp = sub.add_parser(act)
        sp.add_argument("work_id")
        sp.set_defaults(func=_cmd_simple_action)

    cr = sub.add_parser("create")
    cr.add_argument("--cwd", required=True)
    cr.add_argument("--engine", default="agy", choices=work_engines)
    cr.add_argument("--title", default="")
    cr.add_argument("--project", default="")
    cr.add_argument("--model", default="")
    cr.add_argument("--effort", default="")
    cr.add_argument("--prompt", default="")
    cr.set_defaults(func=_cmd_create)

    ho = sub.add_parser("handoff")
    ho.add_argument("work_id")
    ho.add_argument("--next", default="", help="交代给新会话的下一步重点")
    ho.add_argument("--title", default="", help="新会话标题（留空沿用原标题）")
    ho.add_argument("--engine", default="", choices=["", *work_engines], help="目标接棒引擎（留空沿用原引擎）")
    ho.add_argument("--model", default="", help="目标引擎指定模型（跨引擎留空则走目标引擎默认模型）")
    ho.add_argument("--effort", default="", help="目标思考强度（如 low / medium / high / xhigh，留空走默认）")
    ho.add_argument("--direct-fallback", action="store_true", help="跳过旧会话总结，直接基于本地历史提取生成交接文档")
    ho.add_argument("--no-hibernate", action="store_true", help="交接后不自动休眠旧会话")
    ho.add_argument("--wait", action="store_true", help="同步等待交接完成并输出新会话 work_id")
    ho.add_argument("--timeout", type=float, default=300.0)
    ho.set_defaults(func=_cmd_handoff)

    bl = sub.add_parser("bloated", help="扫描过大（.db ≥50MB / 媒体缓存 ≥30MB / ≥120条）或高上下文（≥200K tokens）的会话")
    bl.add_argument("--min-mb", type=float, default=50.0, help="建议交接开新的底层 .db/jsonl 体积阈值（MB，默认 50）")
    bl.add_argument("--min-media-mb", type=float, default=30.0, help="建议交接开新的 .tempmediaStorage 媒体缓存阈值（MB，默认 30）")
    bl.add_argument("--min-messages", type=int, default=120, help="建议交接开新的消息条数阈值（默认 120）")
    bl.add_argument("--min-tokens", type=int, default=200000, help="建议原地 /compact 的上下文 token 阈值（默认 200000）")
    bl.add_argument("--include-hibernated", action="store_true", help="包含已休眠会话")
    bl.set_defaults(func=_cmd_bloated)

    hb = sub.add_parser("handoff-batch", help="串行排队批量交接开新超大/媒体缓存超标/超长会话（自动跳过运行中会话）")
    hb.add_argument("--work-ids", default="", help="逗号分隔的指定 work_id 或标题关键字；留空则自动选择超标会话")
    hb.add_argument("--min-mb", type=float, default=50.0)
    hb.add_argument("--min-media-mb", type=float, default=30.0)
    hb.add_argument("--min-messages", type=int, default=120)
    hb.add_argument("--next", default="", help="统一交代给新会话的下一步重点（可选）")
    hb.add_argument("--direct-fallback", action="store_true")
    hb.add_argument("--no-hibernate", action="store_true")
    hb.add_argument("--include-hibernated", action="store_true")
    hb.add_argument("--wait", action="store_true", help="同步等待全部排队交接完成")
    hb.add_argument("--per-timeout", type=float, default=300.0)
    hb.add_argument("--timeout", type=float, default=1800.0)
    hb.set_defaults(func=_cmd_handoff_batch)

    cb = sub.add_parser("compact-batch", help="串行排队向纯高上下文（≥200K tokens 且 .db <50MB、媒体缓存 <30MB）的 agy 会话发送 /compact")
    cb.add_argument("--work-ids", default="", help="逗号分隔的指定 work_id 或标题关键字；留空则自动选择高上下文会话")
    cb.add_argument("--min-tokens", type=int, default=200000)
    cb.add_argument("--max-mb", type=float, default=50.0)
    cb.add_argument("--max-media-mb", type=float, default=30.0)
    cb.add_argument("--wait", action="store_true", help="同步等待全部压缩完成")
    cb.add_argument("--per-timeout", type=float, default=120.0)
    cb.add_argument("--timeout", type=float, default=600.0)
    cb.set_defaults(func=_cmd_compact_batch)

    for act in ("adopt", "fork"):
        af = sub.add_parser(act)
        af.add_argument("session_id")
        af.add_argument("--engine", default="agy", choices=work_engines)
        af.add_argument("--cwd", default="")
        af.add_argument("--title", default="")
        af.add_argument("--project", default="")
        if act == "adopt":
            af.add_argument("--release-pid", type=int, default=0)
        af.set_defaults(func=_cmd_adopt_or_fork)

    dl = sub.add_parser("delete")
    dl.add_argument("session_id")
    dl.add_argument("--engine", default="", choices=["", *work_engines])
    dl.set_defaults(func=_cmd_delete)

    id_p = sub.add_parser("idea")
    id_p.add_argument("work_id")
    id_p.add_argument("text")
    id_p.set_defaults(func=_cmd_memory)

    st_p = sub.add_parser("stage")
    st_p.add_argument("work_id")
    st_p.add_argument("stage", choices=["active", "paused", "done", "archived"])
    st_p.set_defaults(func=_cmd_memory)

    nt_p = sub.add_parser("note")
    nt_p.add_argument("work_id")
    nt_p.add_argument("text")
    nt_p.set_defaults(func=_cmd_memory)

    rn_p = sub.add_parser("rename")
    rn_p.add_argument("work_id")
    rn_p.add_argument("title")
    rn_p.set_defaults(func=_cmd_memory)

    mn = sub.add_parser("manual")
    mn.add_argument("--title", required=True)
    mn.add_argument("--project", default="个人计划")
    mn.add_argument("--note", default="")
    mn.add_argument("--idea", default="")
    mn.add_argument("--priority", default="normal")
    mn.set_defaults(func=_cmd_manual)

    sub.add_parser("style").set_defaults(func=_cmd_style)
    sa = sub.add_parser("style-add")
    sa.add_argument("--category", default="个人偏好")
    sa.add_argument("--trigger", required=True)
    sa.add_argument("--pattern", required=True)
    sa.add_argument("--unlocked", action="store_true")
    sa.set_defaults(func=_cmd_style)

    sd = sub.add_parser("style-del")
    sd.add_argument("rule_id")
    sd.set_defaults(func=_cmd_style)

    wt = sub.add_parser("watch")
    wt.add_argument("--after", required=True, help="源会话 work_id 或标题关键字")
    wt_tgt = wt.add_mutually_exclusive_group()
    wt_tgt.add_argument("--then-send", default="", help="可选：源会话结束后要通知的目标会话 work_id 或标题关键字（与 --then-assistant 互斥）")
    wt_tgt.add_argument("--then-assistant", action="store_true", help="可选：源会话结束后自动唤醒常驻主助理继续处理（与 --then-send 互斥）")
    wt.add_argument("--prompt", default="", help="可选：发给目标会话或唤醒主助理后执行的指令内容")
    wt.add_argument("--note", default="", help="可选备注")
    wt.set_defaults(func=_cmd_watchers)

    wl = sub.add_parser("watchers")
    wl.add_argument("--all", action="store_true")
    wl.set_defaults(func=_cmd_watchers)

    wu = sub.add_parser("unwatch")
    wu.add_argument("watcher_id")
    wu.set_defaults(func=_cmd_watchers)

    sub.add_parser("brand").set_defaults(func=_cmd_brand)
    bs = sub.add_parser("brand-set")
    bs.add_argument("--name", default=None)
    bs.add_argument("--assistant-name", dest="assistant_name", default=None)
    bs.add_argument("--short-tab", dest="short_tab", default=None)
    bs.add_argument("--rail-tag", dest="rail_tag", default=None)
    bs.add_argument("--doc-title", dest="doc_title", default=None)
    bs.add_argument("--undercover-name", dest="undercover_name", default=None)
    bs.add_argument("--undercover-assistant-name", dest="undercover_assistant_name", default=None)
    bs.set_defaults(func=_cmd_brand)

    bi = sub.add_parser("brand-image")
    bi.add_argument("--slot", required=True, choices=["portrait", "avatar", "undercover_portrait", "undercover_avatar"])
    bi.add_argument("--file", required=True)
    bi.add_argument("--no-remove-bg", dest="no_remove_bg", action="store_true")
    bi.add_argument("--auto-avatar", dest="auto_avatar", action="store_true")
    bi.set_defaults(func=_cmd_brand)

    sub.add_parser("brand-reset").set_defaults(func=_cmd_brand)

    pe = sub.add_parser("pack-export")
    pe.add_argument("file", help="Output .swarmpack.zip path")
    pe.set_defaults(func=_cmd_pack)

    pi = sub.add_parser("pack-import")
    pi.add_argument("file", help="Input .swarmpack.zip path")
    pi.set_defaults(func=_cmd_pack)

    ae = sub.add_parser("assistant-engine")
    ae.add_argument("engine", nargs="?", choices=["auto", *ASSISTANT_ENGINES], default=None)
    ae.add_argument("--codex-model", dest="codex_model", default=None)
    ae.add_argument("--codex-effort", dest="codex_effort", default=None)
    ae.add_argument("--opencode-model", dest="opencode_model", default=None)
    ae.set_defaults(func=_cmd_assistant_engine)

    sub.add_parser("style-learn").set_defaults(func=_cmd_style)

    sub.add_parser("memory").set_defaults(func=_cmd_knowledge_memory)
    mr = sub.add_parser("memory-read")
    mr.add_argument("path")
    mr.set_defaults(func=_cmd_knowledge_memory)

    ms = sub.add_parser("memory-search")
    ms.add_argument("query")
    ms.add_argument("--archive", action="store_true")
    ms.add_argument("--limit", type=int, default=10)
    ms.set_defaults(func=_cmd_knowledge_memory)

    mw = sub.add_parser("memory-write")
    mw.add_argument("path")
    mw.add_argument("--title", default=None)
    mw.add_argument("--summary", default=None)
    mw.add_argument("--scope", default=None)
    mw.add_argument("--body", default=None)
    mw.add_argument("--append", default=None)
    mw.set_defaults(func=_cmd_knowledge_memory)

    ma = sub.add_parser("memory-archive")
    ma.add_argument("path")
    ma.add_argument("--reason", default="")
    ma.set_defaults(func=_cmd_knowledge_memory)

    mh = sub.add_parser("memory-hydrate")
    mh.add_argument("--force", action="store_true")
    mh.add_argument("--sync", action="store_true")
    mh.set_defaults(func=_cmd_knowledge_memory)

    me = sub.add_parser("memory-event")
    me.add_argument("--source", required=True)
    me.add_argument("--text", required=True)
    me.add_argument("--kind", default="fact")
    me.add_argument("--topic", default="")
    me.add_argument("--entity", default="")
    me.set_defaults(func=_cmd_knowledge_memory)

    sub.add_parser("persona").set_defaults(func=_cmd_persona)
    ps = sub.add_parser("persona-set")
    ps.add_argument("--summary", default=None)
    ps.add_argument("--address-user", default=None)
    ps.add_argument("--enabled", default=None)
    ps.set_defaults(func=_cmd_persona)

    ai = sub.add_parser("a2a-inbox")
    ai.add_argument("--sync", action="store_true")
    ai.add_argument("--limit", type=int, default=15)
    ai.set_defaults(func=_cmd_a2a)

    ath = sub.add_parser("a2a-thread")
    ath.add_argument("thread_id")
    ath.add_argument("--limit", type=int, default=100)
    ath.set_defaults(func=_cmd_a2a)

    sub.add_parser("a2a-contacts").set_defaults(func=_cmd_a2a)
    sub.add_parser("a2a-peers").set_defaults(func=_cmd_a2a)

    asend = sub.add_parser("a2a-send")
    asend.add_argument("--to", required=True)
    asend.add_argument("--summary", default="")
    asend.add_argument("--summary-tpl", dest="summary_tpl", default="")
    asend.add_argument("--body", default="")
    asend.add_argument("--for-user", dest="for_user", default="")
    asend.add_argument("--for-llm", dest="for_llm", default="")
    asend.add_argument("--kind", default="request", choices=["request", "reply", "notify"])
    asend.add_argument("--thread-id", dest="thread_id", default="")
    asend.add_argument("--reply-to", dest="reply_to", default="")
    asend.add_argument("--attach", action="append", default=[], help="Local file path to attach (repeatable, <= 8MB each)")
    asend.add_argument("--expect-reply", dest="expect_reply", action="store_true")
    asend.add_argument("--no-expect-reply", dest="no_expect_reply", action="store_true")
    asend.add_argument("--with-card", dest="with_card", action="store_true", help="Attach local sender business card in meta.sender_card")
    asend.set_defaults(func=_cmd_a2a)

    acm = sub.add_parser("a2a-contact-mode")
    acm.add_argument("contact")
    acm.add_argument("mode", nargs="?", choices=["manual", "auto_readonly", "blocked"], default=None)
    acm.add_argument("--allow-rule", dest="allow_rule", default=None)
    acm.add_argument("--note", default=None)
    acm.add_argument("--alias", default=None)
    acm.set_defaults(func=_cmd_a2a)

    ad = sub.add_parser("a2a-draft")
    ad.add_argument("msg_id")
    ad.set_defaults(func=_cmd_a2a)

    sub.add_parser("a2a-storage", help="Show A2A mailbox storage usage and auto-cleanup retention policy").set_defaults(func=_cmd_a2a)

    aret = sub.add_parser("a2a-retention", help="View or update A2A auto-cleanup retention days (0=off)")
    aret.add_argument("--days", type=int, default=None, help="Auto-delete read messages older than N days (0=off)")
    aret.add_argument("--attachment-days", dest="attachment_days", type=int, default=None, help="Auto-prune local attachment cache older than N days (0=follow message)")
    aret.set_defaults(func=_cmd_a2a)

    acl = sub.add_parser("a2a-cleanup", help="Clean up A2A mailbox messages, local attachment cache, orphans, or activity log")
    acl.add_argument(
        "--mode",
        default="old_read",
        choices=["old_read", "all_read", "attachments_only", "orphans_only", "activity_log", "all"],
        help="Cleanup scope (default: old_read)",
    )
    acl.add_argument("--days", type=int, default=None, help="Older than N days (for old_read or attachments_only)")
    acl.add_argument("--peer", default="", help="Optional peer node/address filter")
    acl.add_argument("--include-unread", dest="include_unread", action="store_true", help="Also delete unread / policy_held messages (use only when explicitly requested)")
    acl.add_argument("--dry-run", dest="dry_run", action="store_true", help="Preview counts and freed bytes without deleting anything")
    acl.set_defaults(func=_cmd_a2a)

    adt = sub.add_parser("a2a-delete-thread", help="Delete an entire A2A mail thread and its local attachments")
    adt.add_argument("thread_id")
    adt.set_defaults(func=_cmd_a2a)

    adm = sub.add_parser("a2a-delete-message", help="Delete a single A2A mail message and its local attachments")
    adm.add_argument("msg_id")
    adm.set_defaults(func=_cmd_a2a)

    sub.add_parser("plugins", help="List installed Swarmunity plugins and assistant capabilities").set_defaults(func=_cmd_plugins)

    ph = sub.add_parser("plugin-help", help="Get full assistant usage guide for an enabled plugin")
    ph.add_argument("plugin_id", help="Target plugin ID")
    ph.set_defaults(func=_cmd_plugins)

    rm = sub.add_parser("remind", help="Create a one-shot scheduled reminder")
    rm.add_argument("--at", default="", help="Absolute local time, e.g. '2026-12-29 11:00' or '11:00'")
    rm.add_argument("--in", dest="delay", default="", help="Relative delay, e.g. '45m', '2h', '1h30m'")
    rm.add_argument("--text", required=True, help="Reminder text or prompt")
    rm.add_argument("--title", default="", help="Optional short title")
    rm.add_argument("--mode", default="notify", choices=["notify", "prompt"], help="notify (0-token, default) or prompt")
    rm.set_defaults(func=_cmd_routines)

    rms = sub.add_parser("reminders", help="List active reminders and recurring routines")
    rms.add_argument("--all", action="store_true", help="Include completed/expired items")
    rms.set_defaults(func=_cmd_routines)

    urm = sub.add_parser("unremind", help="Delete a reminder or recurring routine by ID")
    urm.add_argument("routine_id")
    urm.set_defaults(func=_cmd_routines)

    ra = sub.add_parser("routine-add", help="Create a lightweight recurring routine (daily/weekdays/interval)")
    ra.add_argument("--schedule", required=True, choices=["daily", "weekdays", "interval"])
    ra.add_argument("--time", default="", help="Local wall-clock HH:MM for daily/weekdays")
    ra.add_argument("--interval", type=int, default=0, help="Interval in minutes (>= 15) for interval schedule")
    ra.add_argument("--text", required=True, help="Reminder text or prompt")
    ra.add_argument("--title", default="", help="Optional short title")
    ra.add_argument("--mode", default="notify", choices=["notify", "prompt"], help="notify (0-token, default) or prompt")
    ra.set_defaults(func=_cmd_routines)

    rt = sub.add_parser("routine-toggle", help="Enable/disable a reminder or recurring routine")
    rt.add_argument("routine_id")
    rt.add_argument("--on", action="store_true")
    rt.add_argument("--off", action="store_true")
    rt.set_defaults(func=_cmd_routines)

    rp = sub.add_parser("routine-pause-all", help="Globally pause or resume all scheduled routines")
    rp.add_argument("state", choices=["on", "off"])
    rp.set_defaults(func=_cmd_routines)

    pc = sub.add_parser("plugin-call", help="Call an enabled plugin's backend API")
    pc.add_argument("plugin_id", help="Target plugin ID")
    pc.add_argument("method", choices=["GET", "POST", "PUT", "PATCH", "DELETE", "get", "post", "put", "patch", "delete"])
    pc.add_argument("path", help="Endpoint path inside plugin router, e.g. /send")
    pc.add_argument("--json", dest="json_body", default=None, help="JSON request body string")
    pc.add_argument("--data-file", dest="data_file", default="", help="Path to JSON file for request body")
    pc.add_argument("--timeout", type=float, default=90.0, help="HTTP timeout in seconds (default 90)")
    pc.set_defaults(func=_cmd_plugins)

    args = p.parse_args()
    try:
        args.func(args)
    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        sys.exit(1)


if __name__ == "__main__":
    main()
