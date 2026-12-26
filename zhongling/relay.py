"""Public Relay Server for Zhongling (钟灵) — Remote Web Access & Reverse WebSocket Tunnel.

Deploy this lightweight server on any cloud host / VPS with a public IP or domain.
It serves the EXACT same `web/` frontend verbatim, gates all access behind
(node_id + access_password) authentication with signed HttpOnly cookies, and
transparently forwards HTTP API requests + real-time SSE streams over a single
outbound WebSocket tunnel established by your home PC (`zhongling.bridge`).

Zero inbound ports or port-forwarding required on your home Windows machine!
"""

from __future__ import annotations

import argparse
import asyncio
import base64
from collections import OrderedDict
import gzip
import hashlib
import hmac
import json
import mimetypes
import os

mimetypes.add_type("font/woff2", ".woff2")
import re
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse
from pydantic import BaseModel, Field

from . import __version__
from .http_compress import SafeGZipMiddleware
from .tunnel_proto import (
    NodeMediaLRUCache,
    TUNNEL_CAPABILITIES,
    format_server_timing,
    unpack_binary_frame,
)
from .a2a_proto import (
    ATTACHMENT_TTL_SEC,
    MAX_ATTACHMENT_BYTES,
    MAX_ENVELOPE_BYTES,
    detect_bulk_payload_abuse,
    extract_mail_content,
    format_address,
    normalize_envelope,
    parse_address,
    sanitize_attachment_filename,
)
from .config import BASE_DIR, WEB_DIR
from .chatgroup import ChatgroupStore, TOKEN as GROUP_TOKEN
from .relay_mesh import PeerRecord, RelayMesh, sanitize_relay_id


class LoginReq(BaseModel):
    node_id: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)


class ChangePasswordReq(BaseModel):
    current_password: str = Field(min_length=1, max_length=256)
    new_password: str = Field(min_length=6, max_length=128)


class RegisterReq(BaseModel):
    invite_code: str = Field(min_length=4, max_length=64)
    node_id: str = Field(min_length=2, max_length=32)
    password: str = Field(min_length=6, max_length=128)
    note: str = Field(default="", max_length=120)


class CreateInviteReq(BaseModel):
    note: str = Field(default="", max_length=100)
    max_uses: int = Field(default=1, ge=1, le=100)
    expires_hours: int = Field(default=72, ge=0, le=8760)
    custom_code: str = Field(default="", max_length=40)


class RejectRegistrationReq(BaseModel):
    reason: str = Field(default="", max_length=200)
    refund_invite: bool = Field(default=True)


class RelayCollabRoomReq(BaseModel):
    token: str = Field(min_length=12, max_length=48)
    work_id: str = Field(min_length=1, max_length=128)
    title: str = Field(default="", max_length=160)
    allowed_nodes: list[str] = Field(default_factory=list)


class RelayRoomSendReq(BaseModel):
    prompt: str = Field(min_length=1, max_length=24000)
    sender: str = Field(default="", max_length=48)


_ROOM_TOKEN_RE = re.compile(r"^rm_[a-f0-9]{12,40}$")


_NODE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
_INVITE_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{3,39}$")
_RESERVED_NODE_IDS = frozenset(
    {"admin", "relay", "system", "root", "all", "login", "register", "static", "api", "health"}
)
_INVITE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


@dataclass
class NodeCredential:
    node_id: str
    access_password: str
    tunnel_secret: str
    password_updated_at: int = 0


@dataclass
class _NodeTunnel:
    node_id: str
    ws: WebSocket
    hostname: str = ""
    capabilities: set[str] = field(default_factory=set)
    connected_at: float = field(default_factory=time.time)
    last_seen: float = field(default_factory=time.time)
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    pending_http: dict[str, asyncio.Future[dict[str, Any]]] = field(default_factory=dict)
    pending_streams: dict[str, tuple[asyncio.Future[dict[str, Any]], asyncio.Queue[bytes | None]]] = field(
        default_factory=dict
    )
    sse_queues: dict[str, asyncio.Queue[str | None]] = field(default_factory=dict)

    async def send_json(self, payload: dict[str, Any]) -> None:
        async with self.send_lock:
            await self.ws.send_text(json.dumps(payload, ensure_ascii=False))

    def fail_all_pending(self, reason: str) -> None:
        for fut in list(self.pending_http.values()):
            if not fut.done():
                fut.set_exception(RuntimeError(reason))
        self.pending_http.clear()
        for start_fut, chunk_q in list(self.pending_streams.values()):
            if not start_fut.done():
                start_fut.set_exception(RuntimeError(reason))
            try:
                chunk_q.put_nowait(None)
            except Exception:
                pass
        self.pending_streams.clear()
        for q in list(self.sse_queues.values()):
            try:
                q.put_nowait(None)
            except Exception:
                pass
        self.sse_queues.clear()


class _RelayState:
    def __init__(self) -> None:
        self.nodes: dict[str, NodeCredential] = {}
        self.admin_nodes: set[str] = set()
        self.registration_enabled_cfg: bool | None = None
        self.registration_path: Path = BASE_DIR / "data" / "relay_registration.json"
        self.invite_codes: list[dict[str, Any]] = []
        self.registration_requests: list[dict[str, Any]] = []
        self.collab_rooms_path: Path = BASE_DIR / "data" / "relay_collab_rooms.json"
        self.collab_rooms: dict[str, dict[str, Any]] = {}
        self.joined_collab_rooms: dict[str, list[dict[str, Any]]] = {}
        self.tunnels: dict[str, _NodeTunnel] = {}
        self.config_path: Path | None = None
        self._config_lock = threading.Lock()
        self.cookie_secret: bytes = b""
        self.cookie_ttl_sec: int = 7 * 24 * 3600
        self.failed_logins: dict[str, list[float]] = {}
        self.failed_node_logins: dict[str, list[float]] = {}
        self.failed_tunnel_pairs: dict[tuple[str, str], list[float]] = {}
        self.failed_tunnel_ips: dict[str, list[float]] = {}
        self.pending_ws_handshakes: int = 0
        # Per-node bounded LRU cache for content-hashed Vite bundles (`dist/*`) fetched over tunnels
        self.dist_cache: OrderedDict[tuple[str, str], tuple[str, bytes]] = OrderedDict()
        self.dist_cache_max_entries: int = 64
        # Short-TTL SWR cache for each node's `index.html` to eliminate a full WSS RTT on page open
        self.index_cache: dict[str, tuple[str, bytes, float]] = {}
        self.index_refreshing: set[str] = set()
        # Per-node private short-term LRU cache for authenticated read-only media previews & Range slices
        _media_mb = int(os.environ.get("ZHONGLING_RELAY_MEDIA_CACHE_MB", "256") or "256")
        _media_ttl = float(os.environ.get("ZHONGLING_RELAY_MEDIA_CACHE_TTL_SEC", "600") or "600")
        self.media_cache: NodeMediaLRUCache = NodeMediaLRUCache(
            max_bytes=max(0, _media_mb) * 1024 * 1024,
            max_entry_bytes=8 * 1024 * 1024,
            ttl_sec=_media_ttl,
        )
        # SAP/1 A2A post-office state (routing policy + persistent offline mailbox)
        self.a2a_policy: str = "open"
        self.a2a_allowlist: set[tuple[str, str]] = set()
        self.a2a_allow_peer_discovery: bool = True
        self.a2a_max_queued_per_node: int = 100
        self.a2a_rate_limit_per_min: int = 12
        self.a2a_pair_rate_limit_per_min: int = 4
        self.a2a_relay_host: str = ""
        self.a2a_send_times: dict[str, list[float]] = {}
        self.a2a_pair_send_times: dict[tuple[str, str], list[float]] = {}
        self._a2a_lock = threading.Lock()
        self.a2a_mailbox: dict[str, list[dict[str, Any]]] = {}
        self.a2a_mailbox_path: Path = BASE_DIR / "data" / "relay_a2a_mailbox.json"
        self.a2a_attachments_dir: Path = BASE_DIR / "data" / "relay_a2a_attachments"
        self.a2a_attachments_index: dict[str, dict[str, Any]] = {}
        self.a2a_remote_attachments: dict[str, dict[str, str]] = {}
        self.a2a_attachments_max_total_bytes: int = 256 * 1024 * 1024
        self.a2a_upload_times: dict[str, list[float]] = {}
        self.mesh: RelayMesh = RelayMesh(local_snapshot_fn=self._build_mesh_local_snapshot)
        self._load_config()

    def get_cached_dist(self, node_id: str, subpath: str) -> tuple[str, bytes] | None:
        key = (node_id, subpath)
        item = self.dist_cache.get(key)
        if item is not None:
            self.dist_cache.move_to_end(key)
        return item

    def put_cached_dist(self, node_id: str, subpath: str, content_type: str, data: bytes) -> None:
        if not data or len(data) > 4 * 1024 * 1024:
            return
        key = (node_id, subpath)
        self.dist_cache[key] = (content_type, data)
        self.dist_cache.move_to_end(key)
        while len(self.dist_cache) > self.dist_cache_max_entries:
            self.dist_cache.popitem(last=False)

    def get_cached_index(self, node_id: str) -> tuple[str, bytes, float] | None:
        return self.index_cache.get(node_id)

    def put_cached_index(self, node_id: str, content_type: str, data: bytes) -> None:
        if not data or len(data) > 512 * 1024:
            return
        self.index_cache[node_id] = (content_type, data, time.monotonic())

    def clear_node_dist_cache(self, node_id: str) -> None:
        for k in [k for k in self.dist_cache if k[0] == node_id]:
            self.dist_cache.pop(k, None)
        self.index_cache.pop(node_id, None)
        self.index_refreshing.discard(node_id)

    def _load_config(self) -> None:
        self.nodes.clear()
        self.admin_nodes.clear()
        self.registration_enabled_cfg = None
        raw_secret = os.environ.get("ZHONGLING_COOKIE_SECRET", "").strip()
        cfg_path = os.environ.get("ZHONGLING_RELAY_SERVER_CONFIG", "").strip()

        cfg_data: dict[str, Any] = {}
        self.config_path = None
        if cfg_path and Path(cfg_path).is_file():
            self.config_path = Path(cfg_path)
            try:
                cfg_data = json.loads(self.config_path.read_text(encoding="utf-8"))
            except Exception:
                cfg_data = {}
        elif (BASE_DIR / "relay_server.json").is_file():
            self.config_path = BASE_DIR / "relay_server.json"
            try:
                cfg_data = json.loads(self.config_path.read_text(encoding="utf-8"))
            except Exception:
                cfg_data = {}

        if not raw_secret:
            raw_secret = str(cfg_data.get("cookie_secret") or "").strip()

        # Load multi-node map from env ZHONGLING_NODES (JSON list/dict) or relay_server.json
        nodes_env = os.environ.get("ZHONGLING_NODES", "").strip()
        raw_nodes: Any = None
        if nodes_env:
            try:
                raw_nodes = json.loads(nodes_env)
            except Exception:
                raw_nodes = None
        elif "nodes" in cfg_data:
            raw_nodes = cfg_data.get("nodes")

        if isinstance(raw_nodes, list):
            for entry in raw_nodes:
                if not isinstance(entry, dict):
                    continue
                nid = str(entry.get("node_id") or "").strip()
                pw = str(entry.get("access_password") or entry.get("password") or "").strip()
                sec = str(entry.get("tunnel_secret") or pw).strip()
                pw_ts = int(entry.get("password_updated_at") or 0)
                if nid and pw:
                    self.nodes[nid] = NodeCredential(nid, pw, sec, pw_ts)
        elif isinstance(raw_nodes, dict):
            for nid, entry in raw_nodes.items():
                if isinstance(entry, str):
                    self.nodes[str(nid).strip()] = NodeCredential(str(nid).strip(), entry, entry, 0)
                elif isinstance(entry, dict):
                    pw = str(entry.get("access_password") or entry.get("password") or "").strip()
                    sec = str(entry.get("tunnel_secret") or pw).strip()
                    pw_ts = int(entry.get("password_updated_at") or 0)
                    if nid and pw:
                        self.nodes[str(nid).strip()] = NodeCredential(str(nid).strip(), pw, sec, pw_ts)

        # Single-node simple env vars (easiest setup!)
        env_nid = os.environ.get("ZHONGLING_NODE_ID", "").strip() or str(cfg_data.get("node_id") or "").strip()
        env_pw = (
            os.environ.get("ZHONGLING_ACCESS_PASSWORD", "").strip()
            or os.environ.get("ZHONGLING_PASSWORD", "").strip()
            or str(cfg_data.get("access_password") or cfg_data.get("password") or "").strip()
        )
        env_sec = (
            os.environ.get("ZHONGLING_TUNNEL_SECRET", "").strip()
            or str(cfg_data.get("tunnel_secret") or "").strip()
            or env_pw
        )
        env_pw_ts = int(cfg_data.get("password_updated_at") or 0)
        if env_nid and env_pw:
            self.nodes[env_nid] = NodeCredential(env_nid, env_pw, env_sec, env_pw_ts)

        # Admin nodes (allowed to manage invite codes & approve node registrations)
        raw_admins = cfg_data.get("admin_nodes")
        if isinstance(raw_admins, list):
            for item in raw_admins:
                s = str(item or "").strip()
                if s:
                    self.admin_nodes.add(s)
        elif isinstance(raw_admins, str):
            for item in raw_admins.split(","):
                s = item.strip()
                if s:
                    self.admin_nodes.add(s)
        env_admins = os.environ.get("ZHONGLING_RELAY_ADMIN_NODES", "").strip()
        if env_admins:
            for item in env_admins.split(","):
                s = item.strip()
                if s:
                    self.admin_nodes.add(s)
        if "registration_enabled" in cfg_data and cfg_data.get("registration_enabled") is not None:
            self.registration_enabled_cfg = bool(cfg_data.get("registration_enabled"))

        if raw_secret:
            self.cookie_secret = hashlib.sha256(raw_secret.encode("utf-8")).digest()
        elif self.nodes:
            # Deterministic derivation from configured credentials so sessions survive relay restarts
            material = "|".join(f"{k}:{v.access_password}:{v.tunnel_secret}" for k, v in sorted(self.nodes.items()))
            self.cookie_secret = hashlib.sha256(f"zl-relay-cookie::{material}".encode("utf-8")).digest()
        else:
            self.cookie_secret = secrets.token_bytes(32)

        # Load A2A post-office policy & persistent mailbox
        a2a_cfg = cfg_data.get("a2a") if isinstance(cfg_data.get("a2a"), dict) else {}
        env_policy = os.environ.get("ZHONGLING_A2A_POLICY", "").strip().lower()
        pol = env_policy or str(a2a_cfg.get("policy") or "open").strip().lower()
        self.a2a_policy = pol if pol in ("open", "allowlist", "disabled") else "open"
        self.a2a_allow_peer_discovery = bool(a2a_cfg.get("allow_peer_discovery", True))
        self.a2a_max_queued_per_node = max(10, min(int(a2a_cfg.get("max_queued_per_node") or 100), 1000))
        self.a2a_rate_limit_per_min = max(4, min(int(a2a_cfg.get("rate_limit_per_min") or 12), 120))
        self.a2a_pair_rate_limit_per_min = max(2, min(int(a2a_cfg.get("pair_rate_limit_per_min") or 4), 30))
        self.a2a_relay_host = (
            os.environ.get("ZHONGLING_RELAY_HOST", "").strip().lower()
            or str(a2a_cfg.get("relay_host") or "").strip().lower()
        )
        self.a2a_allowlist.clear()
        raw_allow = a2a_cfg.get("allowlist")
        if isinstance(raw_allow, list):
            for entry in raw_allow:
                if isinstance(entry, list) and len(entry) == 2:
                    a, b = str(entry[0]).strip(), str(entry[1]).strip()
                    if a and b:
                        self.a2a_allowlist.add((a, b))
                        self.a2a_allowlist.add((b, a))
                elif isinstance(entry, dict):
                    a = str(entry.get("from") or "").strip()
                    b = str(entry.get("to") or "").strip()
                    if a and b:
                        self.a2a_allowlist.add((a, b))
                elif isinstance(entry, str):
                    if "<->" in entry:
                        a, b = [x.strip() for x in entry.split("<->", 1)]
                        if a and b:
                            self.a2a_allowlist.add((a, b))
                            self.a2a_allowlist.add((b, a))
                    elif "->" in entry:
                        a, b = [x.strip() for x in entry.split("->", 1)]
                        if a and b:
                            self.a2a_allowlist.add((a, b))
        if self.config_path is not None:
            self.a2a_mailbox_path = self.config_path.parent / "relay_a2a_mailbox.json"
            self.a2a_attachments_dir = self.config_path.parent / "relay_a2a_attachments"
            self.registration_path = self.config_path.parent / "relay_registration.json"
            self.collab_rooms_path = self.config_path.parent / "relay_collab_rooms.json"
        else:
            self.a2a_mailbox_path = BASE_DIR / "data" / "relay_a2a_mailbox.json"
            self.a2a_attachments_dir = BASE_DIR / "data" / "relay_a2a_attachments"
            self.registration_path = BASE_DIR / "data" / "relay_registration.json"
            self.collab_rooms_path = BASE_DIR / "data" / "relay_collab_rooms.json"
        self._load_a2a_mailbox()
        self._load_a2a_attachments()
        self._load_registration_store()
        self._load_collab_rooms()
        self.chatgroups = ChatgroupStore(self.collab_rooms_path.with_name("relay_chatgroups.sqlite3"))
        self.mesh.configure(cfg_data, fallback_relay_host=self.a2a_relay_host)

    def _build_mesh_local_snapshot(self) -> tuple[list[dict[str, Any]], list[str]]:
        if self.a2a_allow_peer_discovery and self.a2a_policy != "disabled":
            nodes_list = [
                {"node_id": nid, "online": nid in self.tunnels}
                for nid in sorted(self.nodes.keys())
            ]
        else:
            nodes_list = []
        with self._config_lock:
            room_tokens = list(self.collab_rooms.keys())
        return nodes_list, room_tokens

    def _load_a2a_mailbox(self) -> None:
        with self._a2a_lock:
            self.a2a_mailbox.clear()
            if not self.a2a_mailbox_path.is_file():
                return
            try:
                raw = json.loads(self.a2a_mailbox_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    now = time.time()
                    for nid, items in raw.items():
                        if not isinstance(items, list):
                            continue
                        valid = [
                            it
                            for it in items
                            if isinstance(it, dict)
                            and isinstance(it.get("envelope"), dict)
                            and float(it.get("expires_at") or 0) > now
                        ]
                        if valid:
                            self.a2a_mailbox[str(nid)] = valid[-self.a2a_max_queued_per_node :]
            except Exception:
                self.a2a_mailbox.clear()

    def _save_a2a_mailbox_locked(self) -> None:
        try:
            self.a2a_mailbox_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.a2a_mailbox_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.a2a_mailbox, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.a2a_mailbox_path)
        except Exception:
            pass

    def check_a2a_rate_limit(self, sender_node: str, recipient_node: str = "") -> bool:
        now = time.time()
        with self._a2a_lock:
            win = [t for t in self.a2a_send_times.get(sender_node, []) if now - t < 60.0]
            if len(win) >= self.a2a_rate_limit_per_min:
                self.a2a_send_times[sender_node] = win
                return False
            if recipient_node:
                pair = (sender_node, recipient_node)
                pwin = [t for t in self.a2a_pair_send_times.get(pair, []) if now - t < 60.0]
                if len(pwin) >= self.a2a_pair_rate_limit_per_min:
                    self.a2a_pair_send_times[pair] = pwin
                    return False
                pwin.append(now)
                self.a2a_pair_send_times[pair] = pwin
            win.append(now)
            self.a2a_send_times[sender_node] = win
            return True

    def check_a2a_allowed(self, sender_node: str, recipient_node: str) -> bool:
        if self.a2a_policy == "disabled":
            return False
        if self.a2a_policy == "open":
            return sender_node in self.nodes and recipient_node in self.nodes
        if self.a2a_policy == "allowlist":
            return (sender_node, recipient_node) in self.a2a_allowlist or (sender_node, "*") in self.a2a_allowlist or ("*", recipient_node) in self.a2a_allowlist
        return False

    def check_a2a_federated_allowed(
        self,
        sender_addr: str,
        recipient_addr: str,
        *,
        local_party: str,
    ) -> bool:
        if self.a2a_policy == "disabled":
            return False
        if local_party not in self.nodes:
            return False
        if self.a2a_policy == "open":
            return True
        if self.a2a_policy == "allowlist":
            s_node, _ = parse_address(sender_addr)
            r_node, _ = parse_address(recipient_addr)
            s_keys = {sender_addr, s_node} - {""}
            r_keys = {recipient_addr, r_node} - {""}
            for sk in s_keys:
                if (sk, "*") in self.a2a_allowlist:
                    return True
                for rk in r_keys:
                    if (sk, rk) in self.a2a_allowlist:
                        return True
            for rk in r_keys:
                if ("*", rk) in self.a2a_allowlist:
                    return True
        return False

    def enqueue_a2a_message(self, recipient_node: str, envelope: dict[str, Any]) -> None:
        now = time.time()
        ttl = int(envelope.get("ttl_sec") or 86400)
        msg_id = str(envelope.get("id") or "")
        with self._a2a_lock:
            q = [it for it in self.a2a_mailbox.get(recipient_node, []) if float(it.get("expires_at") or 0) > now]
            if any(str(it.get("id") or "") == msg_id for it in q):
                self.a2a_mailbox[recipient_node] = q
                return
            if len(q) >= self.a2a_max_queued_per_node:
                raise OverflowError(f"目标节点离线信箱已满（上限 {self.a2a_max_queued_per_node} 条）")
            q.append(
                {
                    "id": msg_id,
                    "queued_at": now,
                    "expires_at": now + ttl,
                    "envelope": envelope,
                }
            )
            self.a2a_mailbox[recipient_node] = q
            self._save_a2a_mailbox_locked()

    def get_a2a_inbox(self, node_id: str) -> list[dict[str, Any]]:
        now = time.time()
        with self._a2a_lock:
            raw_q = self.a2a_mailbox.get(node_id, [])
            valid = [it for it in raw_q if float(it.get("expires_at") or 0) > now]
            if len(valid) != len(raw_q):
                if valid:
                    self.a2a_mailbox[node_id] = valid
                else:
                    self.a2a_mailbox.pop(node_id, None)
                self._save_a2a_mailbox_locked()
            return [dict(it["envelope"]) for it in valid]

    def ack_a2a_messages(self, node_id: str, ids: list[str]) -> int:
        id_set = {str(x).strip() for x in (ids or []) if str(x).strip()}
        if not id_set:
            return 0
        with self._a2a_lock:
            raw_q = self.a2a_mailbox.get(node_id, [])
            if not raw_q:
                return 0
            remaining = [it for it in raw_q if str(it.get("id") or "") not in id_set]
            removed = len(raw_q) - len(remaining)
            if removed > 0:
                if remaining:
                    self.a2a_mailbox[node_id] = remaining
                else:
                    self.a2a_mailbox.pop(node_id, None)
                self._save_a2a_mailbox_locked()
            return removed

    def _attachments_index_path(self) -> Path:
        return self.a2a_attachments_dir / "index.json"

    def _load_a2a_attachments(self) -> None:
        with self._a2a_lock:
            self.a2a_attachments_index.clear()
            idx_path = self._attachments_index_path()
            if not idx_path.is_file():
                return
            try:
                raw = json.loads(idx_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for aid, entry in raw.items():
                        if isinstance(entry, dict) and entry.get("id"):
                            self.a2a_attachments_index[str(aid)] = entry
            except Exception:
                self.a2a_attachments_index.clear()
            self._prune_a2a_attachments_locked()

    def _save_a2a_attachments_locked(self) -> None:
        try:
            self.a2a_attachments_dir.mkdir(parents=True, exist_ok=True)
            idx_path = self._attachments_index_path()
            tmp = idx_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.a2a_attachments_index, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(idx_path)
        except Exception:
            pass

    def _prune_a2a_attachments_locked(self, reserve_bytes: int = 0) -> None:
        now = time.time()
        changed = False
        for aid in list(self.a2a_attachments_index.keys()):
            entry = self.a2a_attachments_index[aid]
            blob = self.a2a_attachments_dir / f"{aid}.bin"
            if float(entry.get("expires_at") or 0) <= now or not blob.is_file():
                self.a2a_attachments_index.pop(aid, None)
                try:
                    if blob.is_file():
                        blob.unlink()
                except Exception:
                    pass
                changed = True

        total = sum(int(e.get("size") or 0) for e in self.a2a_attachments_index.values())
        if total + reserve_bytes > self.a2a_attachments_max_total_bytes:
            oldest = sorted(
                self.a2a_attachments_index.items(),
                key=lambda kv: float(kv[1].get("created_at") or 0),
            )
            for aid, entry in oldest:
                if total + reserve_bytes <= self.a2a_attachments_max_total_bytes:
                    break
                self.a2a_attachments_index.pop(aid, None)
                total -= int(entry.get("size") or 0)
                blob = self.a2a_attachments_dir / f"{aid}.bin"
                try:
                    if blob.is_file():
                        blob.unlink()
                except Exception:
                    pass
                changed = True
        if changed:
            self._save_a2a_attachments_locked()

    def check_a2a_upload_rate_limit(self, sender_node: str) -> bool:
        now = time.time()
        with self._a2a_lock:
            win = [t for t in self.a2a_upload_times.get(sender_node, []) if now - t < 60.0]
            if len(win) >= 15:
                self.a2a_upload_times[sender_node] = win
                return False
            win.append(now)
            self.a2a_upload_times[sender_node] = win
            return True

    def store_a2a_attachment(
        self,
        *,
        sender_node: str,
        recipient_node: str,
        filename: str,
        mime: str,
        raw_bytes: bytes,
    ) -> dict[str, Any]:
        att_id = f"att_{uuid.uuid4().hex[:16]}"
        safe_name = sanitize_attachment_filename(filename, fallback=f"{att_id}.bin")
        clean_mime = (mime or "application/octet-stream").split(";", 1)[0].strip().lower()[:128]
        if "/" not in clean_mime:
            clean_mime = "application/octet-stream"
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        now = time.time()
        with self._a2a_lock:
            self._prune_a2a_attachments_locked(reserve_bytes=len(raw_bytes))
            self.a2a_attachments_dir.mkdir(parents=True, exist_ok=True)
            blob = self.a2a_attachments_dir / f"{att_id}.bin"
            tmp = blob.with_suffix(".tmp")
            tmp.write_bytes(raw_bytes)
            tmp.replace(blob)
            entry = {
                "id": att_id,
                "sender": sender_node,
                "recipient": recipient_node,
                "name": safe_name,
                "mime": clean_mime,
                "size": len(raw_bytes),
                "sha256": sha256,
                "created_at": now,
                "expires_at": now + ATTACHMENT_TTL_SEC,
            }
            self.a2a_attachments_index[att_id] = entry
            self._save_a2a_attachments_locked()
            return {
                "id": att_id,
                "name": safe_name,
                "mime": clean_mime,
                "size": len(raw_bytes),
                "sha256": sha256,
            }

    def get_a2a_attachment(self, att_id: str, requester_node: str) -> tuple[Path, dict[str, Any]]:
        clean_id = str(att_id or "").strip()
        with self._a2a_lock:
            self._prune_a2a_attachments_locked()
            entry = self.a2a_attachments_index.get(clean_id)
            if entry is None:
                raise FileNotFoundError("附件不存在或已过期")
            if requester_node not in (entry.get("sender"), entry.get("recipient")):
                raise PermissionError("无权访问该附件")
            blob = self.a2a_attachments_dir / f"{clean_id}.bin"
            if not blob.is_file():
                raise FileNotFoundError("附件文件已清理")
            return blob, dict(entry)

    def list_a2a_peers(self, node_id: str) -> list[dict[str, Any]]:
        if not self.a2a_allow_peer_discovery or self.a2a_policy == "disabled":
            return []
        peers: list[dict[str, Any]] = []
        for other in sorted(self.nodes.keys()):
            if other == node_id:
                continue
            if not self.check_a2a_allowed(node_id, other):
                continue
            peers.append(
                {
                    "node_id": other,
                    "address": format_address(other, self.mesh.display_host(self.a2a_relay_host)),
                    "online": other in self.tunnels,
                }
            )
        if self.mesh.enabled:
            for rp in self.mesh.list_remote_a2a_peers():
                if self.check_a2a_federated_allowed(node_id, rp["address"], local_party=node_id):
                    peers.append(rp)
        return peers

    def check_rate_limit(self, client_ip: str, node_id: str = "") -> bool:
        now = time.time()
        window = [t for t in self.failed_logins.get(client_ip, []) if now - t < 300.0]
        if window:
            self.failed_logins[client_ip] = window
        else:
            self.failed_logins.pop(client_ip, None)
        if len(window) >= 10:
            return False

        nid = (node_id or "").strip()
        if nid:
            nwin = [t for t in self.failed_node_logins.get(nid, []) if now - t < 300.0]
            if nwin:
                self.failed_node_logins[nid] = nwin
            else:
                self.failed_node_logins.pop(nid, None)
            if len(nwin) >= 15:
                return False
        return True

    def record_failed_login(self, client_ip: str, node_id: str = "") -> None:
        now = time.time()
        # Prevent unbounded memory growth under distributed random-IP scans
        if len(self.failed_logins) > 5000:
            cutoff = now - 300.0
            self.failed_logins = {
                k: [t for t in v if t >= cutoff]
                for k, v in self.failed_logins.items()
                if any(t >= cutoff for t in v)
            }
        window = [t for t in self.failed_logins.get(client_ip, []) if now - t < 300.0]
        window.append(now)
        self.failed_logins[client_ip] = window

        nid = (node_id or "").strip()
        if nid:
            nwin = [t for t in self.failed_node_logins.get(nid, []) if now - t < 300.0]
            nwin.append(now)
            self.failed_node_logins[nid] = nwin

    def clear_failed_logins(self, client_ip: str, node_id: str = "") -> None:
        self.failed_logins.pop(client_ip, None)
        nid = (node_id or "").strip()
        if nid:
            self.failed_node_logins.pop(nid, None)

    def check_tunnel_ip_flood(self, client_ip: str) -> bool:
        """High-threshold IP flood guard for /tunnel/ws so one stale node behind CGNAT/office NAT
        (retrying every 10s = 30/5min) never locks out healthy sibling nodes on the same public IP."""
        now = time.time()
        win = [t for t in self.failed_tunnel_ips.get(client_ip, []) if now - t < 300.0]
        if win:
            self.failed_tunnel_ips[client_ip] = win
        else:
            self.failed_tunnel_ips.pop(client_ip, None)
        return len(win) < 60

    def check_tunnel_rate_limit(self, client_ip: str, node_id: str) -> bool:
        now = time.time()
        key = (client_ip, (node_id or "").strip())
        win = [t for t in self.failed_tunnel_pairs.get(key, []) if now - t < 300.0]
        if win:
            self.failed_tunnel_pairs[key] = win
        else:
            self.failed_tunnel_pairs.pop(key, None)
        return len(win) < 10

    def record_failed_tunnel(self, client_ip: str, node_id: str = "") -> None:
        now = time.time()
        if len(self.failed_tunnel_pairs) > 5000:
            cutoff = now - 300.0
            self.failed_tunnel_pairs = {
                k: [t for t in v if t >= cutoff]
                for k, v in self.failed_tunnel_pairs.items()
                if any(t >= cutoff for t in v)
            }
        if len(self.failed_tunnel_ips) > 5000:
            cutoff = now - 300.0
            self.failed_tunnel_ips = {
                k: [t for t in v if t >= cutoff]
                for k, v in self.failed_tunnel_ips.items()
                if any(t >= cutoff for t in v)
            }
        key = (client_ip, (node_id or "").strip())
        pwin = [t for t in self.failed_tunnel_pairs.get(key, []) if now - t < 300.0]
        pwin.append(now)
        self.failed_tunnel_pairs[key] = pwin

        iwin = [t for t in self.failed_tunnel_ips.get(client_ip, []) if now - t < 300.0]
        iwin.append(now)
        self.failed_tunnel_ips[client_ip] = iwin

    def clear_failed_tunnel(self, client_ip: str, node_id: str = "") -> None:
        self.failed_tunnel_pairs.pop((client_ip, (node_id or "").strip()), None)

    def verify_login(self, node_id: str, password: str) -> bool:
        cred = self.nodes.get(node_id.strip())
        if cred is None:
            hmac.compare_digest(b"dummy-constant-time-pad-00000000", password.encode("utf-8"))
            return False
        return hmac.compare_digest(cred.access_password.encode("utf-8"), password.encode("utf-8"))

    def verify_tunnel(self, node_id: str, secret: str) -> bool:
        cred = self.nodes.get(node_id.strip())
        if cred is None:
            hmac.compare_digest(b"dummy-constant-time-pad-00000000", secret.encode("utf-8"))
            return False
        return hmac.compare_digest(cred.tunnel_secret.encode("utf-8"), secret.encode("utf-8"))

    def sign_session_token(self, node_id: str, issued_at: int | None = None) -> str:
        base_ts = int(issued_at) if issued_at is not None else int(time.time())
        cred = self.nodes.get(node_id)
        if cred is not None and cred.password_updated_at > 0 and base_ts <= cred.password_updated_at:
            base_ts = cred.password_updated_at + 1
        exp = base_ts + self.cookie_ttl_sec
        payload = f"{node_id}|{exp}"
        sig = hmac.new(self.cookie_secret, payload.encode("utf-8"), hashlib.sha256).hexdigest()
        raw = f"{payload}|{sig}".encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii")

    def verify_session_token(self, token: str | None) -> str | None:
        if not token:
            return None
        try:
            decoded = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
            node_id, exp_s, sig = decoded.rsplit("|", 2)
            exp = int(exp_s)
            if exp < int(time.time()):
                return None
            cred = self.nodes.get(node_id)
            if cred is None:
                return None
            expected = hmac.new(
                self.cookie_secret,
                f"{node_id}|{exp}".encode("utf-8"),
                hashlib.sha256,
            ).hexdigest()
            if not hmac.compare_digest(expected, sig):
                return None
            if cred.password_updated_at > 0:
                issued_at = exp - self.cookie_ttl_sec
                if issued_at < cred.password_updated_at:
                    return None
            return node_id
        except Exception:
            return None

    def change_access_password(self, node_id: str, new_password: str) -> int:
        """Persist a new web access password for `node_id` without altering `tunnel_secret`.

        Returns the new `password_updated_at` timestamp (invalidating all older cookies for this node).
        """
        with self._config_lock:
            cred = self.nodes.get(node_id)
            if cred is None:
                raise KeyError(f"未知节点：{node_id}")
            if self.config_path is None or not self.config_path.is_file():
                raise RuntimeError("当前中继未挂载可写的 relay_server.json 配置文件，无法持久化修改密码")

            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise RuntimeError("relay_server.json 格式异常")

            now_ts = max(int(time.time()), int(cred.password_updated_at) + 1)
            updated = False
            nodes_cfg = raw.get("nodes")
            if isinstance(nodes_cfg, list):
                for entry in nodes_cfg:
                    if isinstance(entry, dict) and str(entry.get("node_id") or "").strip() == node_id:
                        # Explicitly preserve existing tunnel_secret so live WSS bridge stays uninterrupted!
                        entry["tunnel_secret"] = str(entry.get("tunnel_secret") or cred.tunnel_secret)
                        entry["access_password"] = new_password
                        entry.pop("password", None)
                        entry["password_updated_at"] = now_ts
                        updated = True
                        break
            elif isinstance(nodes_cfg, dict) and node_id in nodes_cfg:
                old_entry = nodes_cfg[node_id]
                if isinstance(old_entry, dict):
                    old_entry["tunnel_secret"] = str(old_entry.get("tunnel_secret") or cred.tunnel_secret)
                    old_entry["access_password"] = new_password
                    old_entry.pop("password", None)
                    old_entry["password_updated_at"] = now_ts
                else:
                    nodes_cfg[node_id] = {
                        "access_password": new_password,
                        "tunnel_secret": cred.tunnel_secret,
                        "password_updated_at": now_ts,
                    }
                updated = True
            elif str(raw.get("node_id") or "").strip() == node_id:
                raw["tunnel_secret"] = str(raw.get("tunnel_secret") or cred.tunnel_secret)
                raw["access_password"] = new_password
                raw.pop("password", None)
                raw["password_updated_at"] = now_ts
                updated = True

            if not updated:
                raise RuntimeError(f"配置文件中未找到节点 {node_id}（可能是环境变量只读配置）")

            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.config_path)

            cred.access_password = new_password
            cred.password_updated_at = now_ts
            return now_ts

    # --- Invite-code Self-Registration & Admin Approval ---

    def is_admin(self, node_id: str | None) -> bool:
        return bool(node_id and node_id in self.admin_nodes and node_id in self.nodes)

    def is_registration_enabled(self) -> bool:
        if self.registration_enabled_cfg is False:
            return False
        if self.config_path is None or not self.config_path.is_file():
            return False
        return bool(self.admin_nodes)

    def _load_registration_store(self) -> None:
        with self._config_lock:
            self.invite_codes = []
            self.registration_requests = []
            if not self.registration_path.is_file():
                return
            try:
                raw = json.loads(self.registration_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    codes = raw.get("invite_codes")
                    reqs = raw.get("requests")
                    if isinstance(codes, list):
                        self.invite_codes = [c for c in codes if isinstance(c, dict) and c.get("code")]
                    if isinstance(reqs, list):
                        self.registration_requests = [r for r in reqs if isinstance(r, dict) and r.get("id")]
            except Exception:
                self.invite_codes = []
                self.registration_requests = []

    def _save_registration_store_locked(self) -> None:
        self.registration_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.registration_path.with_suffix(".json.tmp")
        payload = {
            "invite_codes": self.invite_codes,
            "requests": self.registration_requests[-500:],
        }
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.registration_path)

    def count_pending_registrations(self) -> int:
        with self._config_lock:
            return sum(1 for r in self.registration_requests if r.get("status") == "pending")

    @staticmethod
    def _generate_invite_code() -> str:
        p1 = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(4))
        p2 = "".join(secrets.choice(_INVITE_ALPHABET) for _ in range(4))
        return f"SWARM-{p1}-{p2}"

    def create_invite_code(
        self,
        admin_node: str,
        *,
        note: str = "",
        max_uses: int = 1,
        expires_hours: int = 72,
        custom_code: str = "",
    ) -> dict[str, Any]:
        with self._config_lock:
            code = custom_code.strip().upper()
            if code:
                if not _INVITE_CODE_RE.match(code):
                    raise ValueError("自定义邀请码需为 4~40 位大写字母、数字、- 或 _")
                if any(str(c.get("code") or "").upper() == code for c in self.invite_codes):
                    raise ValueError(f"邀请码 {code} 已存在")
            else:
                existing = {str(c.get("code") or "").upper() for c in self.invite_codes}
                code = self._generate_invite_code()
                while code in existing:
                    code = self._generate_invite_code()

            now_ts = int(time.time())
            exp_ts = now_ts + int(expires_hours) * 3600 if int(expires_hours) > 0 else 0
            entry = {
                "code": code,
                "note": note.strip()[:100],
                "max_uses": max(1, min(int(max_uses), 100)),
                "used_count": 0,
                "expires_at": exp_ts,
                "revoked": False,
                "created_at": now_ts,
                "created_by": admin_node,
            }
            self.invite_codes.insert(0, entry)
            self._save_registration_store_locked()
            return dict(entry)

    def revoke_invite_code(self, code: str) -> dict[str, Any]:
        target = code.strip().upper()
        with self._config_lock:
            for item in self.invite_codes:
                if str(item.get("code") or "").upper() == target:
                    item["revoked"] = True
                    self._save_registration_store_locked()
                    return dict(item)
            raise KeyError(f"未找到邀请码：{target}")

    def submit_registration(
        self,
        *,
        invite_code: str,
        node_id: str,
        password: str,
        note: str = "",
        client_ip: str = "",
    ) -> dict[str, Any]:
        clean_nid = node_id.strip().lower()
        clean_pw = password.strip()
        clean_code = invite_code.strip().upper()
        clean_note = note.strip()[:120]

        if not _NODE_ID_RE.match(clean_nid):
            raise ValueError("主机识别码仅允许 2~32 位小写字母、数字、- 或 _，且需以字母或数字开头")
        if clean_nid in _RESERVED_NODE_IDS:
            raise ValueError("该主机识别码为系统保留名称，请换一个")
        if len(clean_pw) < 6 or len(clean_pw) > 128:
            raise ValueError("访问密码长度需在 6~128 位之间（不能全为空格）")

        now_ts = int(time.time())
        with self._config_lock:
            if not self.is_registration_enabled():
                raise PermissionError("当前中继未开启邀请注册")

            # Constant-time scan over invite codes to avoid timing oracle
            matched_invite: dict[str, Any] | None = None
            code_bytes = clean_code.encode("utf-8")
            for inv in self.invite_codes:
                cand = str(inv.get("code") or "").upper().encode("utf-8")
                if hmac.compare_digest(cand, code_bytes):
                    matched_invite = inv
            if matched_invite is None:
                hmac.compare_digest(b"SWARM-0000-0000", code_bytes)
                raise LookupError("邀请码无效或不存在")
            if matched_invite.get("revoked"):
                raise LookupError("该邀请码已作废")
            exp_at = int(matched_invite.get("expires_at") or 0)
            if exp_at > 0 and now_ts > exp_at:
                raise LookupError("该邀请码已过期")
            if int(matched_invite.get("used_count") or 0) >= int(matched_invite.get("max_uses") or 1):
                raise LookupError("该邀请码已用完")

            if clean_nid in self.nodes:
                raise FileExistsError(f"主机识别码 {clean_nid} 已被注册，请换一个")
            if any(
                r.get("status") == "pending" and str(r.get("node_id") or "").lower() == clean_nid
                for r in self.registration_requests
            ):
                raise FileExistsError(f"主机识别码 {clean_nid} 已有待审批的注册申请")

            req_id = f"reg_{secrets.token_hex(8)}"
            tunnel_secret = secrets.token_urlsafe(24)
            req_entry = {
                "id": req_id,
                "node_id": clean_nid,
                "access_password": clean_pw,
                "tunnel_secret": tunnel_secret,
                "note": clean_note,
                "invite_code": str(matched_invite["code"]),
                "status": "pending",
                "client_ip": client_ip,
                "created_at": now_ts,
                "reviewed_at": 0,
                "reviewed_by": "",
                "reject_reason": "",
            }
            matched_invite["used_count"] = int(matched_invite.get("used_count") or 0) + 1
            self.registration_requests.insert(0, req_entry)
            self._save_registration_store_locked()
            return {
                "request_id": req_id,
                "node_id": clean_nid,
                "status": "pending",
                "tunnel_secret": tunnel_secret,
                "created_at": now_ts,
            }

    def get_registration_status(self, node_id: str, request_id: str) -> dict[str, Any] | None:
        clean_nid = node_id.strip().lower()
        clean_rid = request_id.strip()
        if not clean_nid or not clean_rid:
            return None
        with self._config_lock:
            for r in self.registration_requests:
                if (
                    hmac.compare_digest(str(r.get("id") or ""), clean_rid)
                    and str(r.get("node_id") or "").lower() == clean_nid
                ):
                    return {
                        "request_id": str(r["id"]),
                        "node_id": str(r["node_id"]),
                        "status": str(r.get("status") or "pending"),
                        "created_at": int(r.get("created_at") or 0),
                        "reviewed_at": int(r.get("reviewed_at") or 0),
                        "reject_reason": str(r.get("reject_reason") or ""),
                    }
        return None

    def approve_registration(self, req_id: str, admin_node: str) -> dict[str, Any]:
        with self._config_lock:
            if self.config_path is None or not self.config_path.is_file():
                raise RuntimeError("当前中继未挂载可写的 relay_server.json 配置文件")

            target: dict[str, Any] | None = None
            for r in self.registration_requests:
                if r.get("id") == req_id:
                    target = r
                    break
            if target is None:
                raise KeyError(f"未找到注册申请：{req_id}")
            if target.get("status") != "pending":
                raise ValueError(f"该申请当前状态为 {target.get('status')}，无法重复审批")

            nid = str(target.get("node_id") or "").strip().lower()
            pw = str(target.get("access_password") or "").strip()
            tsec = str(target.get("tunnel_secret") or "").strip()
            if not nid or not pw or not tsec:
                raise ValueError("注册申请缺少必要凭证字段")
            if nid in self.nodes:
                raise FileExistsError(f"节点 {nid} 已存在")

            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise RuntimeError("relay_server.json 格式异常")

            now_ts = int(time.time())
            nodes_cfg = raw.get("nodes")
            if isinstance(nodes_cfg, list):
                if any(isinstance(e, dict) and str(e.get("node_id") or "").strip() == nid for e in nodes_cfg):
                    raise FileExistsError(f"配置文件中已存在节点 {nid}")
                nodes_cfg.append(
                    {
                        "node_id": nid,
                        "access_password": pw,
                        "tunnel_secret": tsec,
                        "password_updated_at": now_ts,
                    }
                )
            elif isinstance(nodes_cfg, dict):
                if nid in nodes_cfg:
                    raise FileExistsError(f"配置文件中已存在节点 {nid}")
                nodes_cfg[nid] = {
                    "access_password": pw,
                    "tunnel_secret": tsec,
                    "password_updated_at": now_ts,
                }
            else:
                raw["nodes"] = [
                    {
                        "node_id": nid,
                        "access_password": pw,
                        "tunnel_secret": tsec,
                        "password_updated_at": now_ts,
                    }
                ]

            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.config_path)

            # Activate immediately in memory (zero relay restart!)
            self.nodes[nid] = NodeCredential(nid, pw, tsec, now_ts)

            target["status"] = "approved"
            target["reviewed_at"] = now_ts
            target["reviewed_by"] = admin_node
            target["access_password"] = ""  # Scrub plaintext password from registration log once persisted
            self._save_registration_store_locked()
            return {
                "id": str(target["id"]),
                "node_id": nid,
                "status": "approved",
                "reviewed_at": now_ts,
                "reviewed_by": admin_node,
                "tunnel_secret": tsec,
            }

    def reject_registration(
        self,
        req_id: str,
        admin_node: str,
        *,
        reason: str = "",
        refund_invite: bool = True,
    ) -> dict[str, Any]:
        with self._config_lock:
            target: dict[str, Any] | None = None
            for r in self.registration_requests:
                if r.get("id") == req_id:
                    target = r
                    break
            if target is None:
                raise KeyError(f"未找到注册申请：{req_id}")
            if target.get("status") != "pending":
                raise ValueError(f"该申请当前状态为 {target.get('status')}，无法重复审批")

            now_ts = int(time.time())
            target["status"] = "rejected"
            target["reviewed_at"] = now_ts
            target["reviewed_by"] = admin_node
            target["reject_reason"] = reason.strip()[:200]
            target["access_password"] = ""
            target["tunnel_secret"] = ""

            if refund_invite:
                inv_code = str(target.get("invite_code") or "").upper()
                for inv in self.invite_codes:
                    if str(inv.get("code") or "").upper() == inv_code:
                        inv["used_count"] = max(0, int(inv.get("used_count") or 0) - 1)
                        break

            self._save_registration_store_locked()
            return {
                "id": str(target["id"]),
                "node_id": str(target.get("node_id") or ""),
                "status": "rejected",
                "reviewed_at": now_ts,
                "reviewed_by": admin_node,
                "reject_reason": target["reject_reason"],
            }

    def delete_node(self, node_id: str, admin_node: str) -> None:
        clean_nid = node_id.strip()
        with self._config_lock:
            if clean_nid == admin_node or clean_nid in self.admin_nodes:
                raise PermissionError("不能移除管理员节点")
            if clean_nid not in self.nodes:
                raise KeyError(f"节点不存在：{clean_nid}")
            if self.config_path is None or not self.config_path.is_file():
                raise RuntimeError("当前中继未挂载可写的 relay_server.json 配置文件")

            raw = json.loads(self.config_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise RuntimeError("relay_server.json 格式异常")
            nodes_cfg = raw.get("nodes")
            removed = False
            if isinstance(nodes_cfg, list):
                new_list = [e for e in nodes_cfg if not (isinstance(e, dict) and str(e.get("node_id") or "").strip() == clean_nid)]
                if len(new_list) != len(nodes_cfg):
                    raw["nodes"] = new_list
                    removed = True
            elif isinstance(nodes_cfg, dict) and clean_nid in nodes_cfg:
                nodes_cfg.pop(clean_nid, None)
                removed = True
            if not removed:
                raise RuntimeError(f"配置文件中未找到节点 {clean_nid}")

            tmp = self.config_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.chmod(tmp, 0o600)
            except OSError:
                pass
            tmp.replace(self.config_path)

            self.nodes.pop(clean_nid, None)
            self.clear_node_dist_cache(clean_nid)

    def get_admin_overview(self, admin_node: str) -> dict[str, Any]:
        with self._config_lock:
            nodes_list = []
            for nid in sorted(self.nodes.keys()):
                cred = self.nodes[nid]
                tunnel = self.tunnels.get(nid)
                nodes_list.append(
                    {
                        "node_id": nid,
                        "online": tunnel is not None,
                        "hostname": tunnel.hostname if tunnel else "",
                        "connected_at": int(tunnel.connected_at) if tunnel else 0,
                        "is_admin": nid in self.admin_nodes,
                        "password_updated_at": cred.password_updated_at,
                    }
                )

            sanitized_reqs = []
            for r in self.registration_requests:
                sanitized_reqs.append(
                    {
                        "id": str(r.get("id") or ""),
                        "node_id": str(r.get("node_id") or ""),
                        "note": str(r.get("note") or ""),
                        "invite_code": str(r.get("invite_code") or ""),
                        "status": str(r.get("status") or "pending"),
                        "client_ip": str(r.get("client_ip") or ""),
                        "created_at": int(r.get("created_at") or 0),
                        "reviewed_at": int(r.get("reviewed_at") or 0),
                        "reviewed_by": str(r.get("reviewed_by") or ""),
                        "reject_reason": str(r.get("reject_reason") or ""),
                        # Include tunnel_secret only for admin to assist users who lost their relay.json
                        "tunnel_secret": str(r.get("tunnel_secret") or "") if r.get("status") in ("pending", "approved") else "",
                    }
                )

            return {
                "admin_node": admin_node,
                "registration_enabled": self.is_registration_enabled(),
                "pending_count": sum(1 for r in sanitized_reqs if r["status"] == "pending"),
                "nodes": nodes_list,
                "invite_codes": [dict(c) for c in self.invite_codes],
                "requests": sanitized_reqs,
                "mesh": self.mesh.get_status(),
            }

    # --- Collaborative Session Room Registry ---

    def _load_collab_rooms(self) -> None:
        with self._config_lock:
            self.collab_rooms = {}
            self.joined_collab_rooms = {}
            if not self.collab_rooms_path.is_file():
                return
            try:
                raw = json.loads(self.collab_rooms_path.read_text(encoding="utf-8"))
                rooms = raw.get("rooms") if isinstance(raw, dict) else None
                if isinstance(rooms, dict):
                    self.collab_rooms = {
                        str(k): dict(v)
                        for k, v in rooms.items()
                        if isinstance(v, dict) and _ROOM_TOKEN_RE.match(str(k))
                    }
                joined = raw.get("joined") if isinstance(raw, dict) else None
                if isinstance(joined, dict):
                    for nid, items in joined.items():
                        if isinstance(items, list):
                            self.joined_collab_rooms[str(nid)] = [
                                dict(it)
                                for it in items
                                if isinstance(it, dict) and _ROOM_TOKEN_RE.match(str(it.get("token") or ""))
                            ][:40]
            except Exception:
                self.collab_rooms = {}
                self.joined_collab_rooms = {}

    def _save_collab_rooms_locked(self) -> None:
        self.collab_rooms_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.collab_rooms_path.with_suffix(".json.tmp")
        tmp.write_text(
            json.dumps(
                {"rooms": self.collab_rooms, "joined": self.joined_collab_rooms},
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        tmp.replace(self.collab_rooms_path)

    def upsert_collab_room(
        self,
        host_node_id: str,
        *,
        token: str,
        work_id: str,
        title: str = "",
        allowed_nodes: list[str] | None = None,
    ) -> dict[str, Any]:
        clean_tok = token.strip().lower()
        if not _ROOM_TOKEN_RE.match(clean_tok):
            raise ValueError("房间令牌格式非法")
        clean_wid = work_id.strip()
        if not clean_wid:
            raise ValueError("缺少 work_id")
        clean_allowed = [str(x).strip() for x in (allowed_nodes or []) if str(x).strip()]
        with self._config_lock:
            existing = self.collab_rooms.get(clean_tok)
            if existing and existing.get("host_node_id") != host_node_id:
                raise PermissionError("无权覆盖其他节点的协作房间")
            # Remove any stale token for the same (host_node_id, work_id)
            for old_tok in [
                k
                for k, v in self.collab_rooms.items()
                if k != clean_tok and v.get("host_node_id") == host_node_id and v.get("work_id") == clean_wid
            ]:
                self.collab_rooms.pop(old_tok, None)
            entry = {
                "token": clean_tok,
                "host_node_id": host_node_id,
                "work_id": clean_wid,
                "title": title.strip()[:160],
                "allowed_nodes": clean_allowed,
                "created_at": int((existing or {}).get("created_at") or time.time()),
                "updated_at": int(time.time()),
            }
            self.collab_rooms[clean_tok] = entry
            self._save_collab_rooms_locked()
            out = dict(entry)
        self.mesh.notify_dirty()
        return out

    def delete_collab_room(self, host_node_id: str, token: str) -> bool:
        clean_tok = token.strip().lower()
        with self._config_lock:
            existing = self.collab_rooms.get(clean_tok)
            if not existing:
                return False
            if existing.get("host_node_id") != host_node_id and not self.is_admin(host_node_id):
                raise PermissionError("无权关闭其他节点的协作房间")
            self.collab_rooms.pop(clean_tok, None)
            self._save_collab_rooms_locked()
        self.mesh.notify_dirty()
        return True

    def get_collab_room(self, token: str) -> dict[str, Any] | None:
        clean_tok = token.strip().lower()
        with self._config_lock:
            r = self.collab_rooms.get(clean_tok)
            return dict(r) if r else None

    def record_joined_collab_room(self, visitor_node: str, room: dict[str, Any], *, live_title: str = "") -> None:
        """Remember an external collab room that `visitor_node` participated in so it appears in their workspace."""
        host_nid = str(room.get("host_node_id") or "")
        host_relay_id = str(room.get("host_relay_id") or "").strip().lower()
        tok = str(room.get("token") or "").strip().lower()
        if not visitor_node or not tok or (visitor_node == host_nid and not host_relay_id):
            return
        now_ts = int(time.time())
        title = live_title.strip()[:160] or str(room.get("title") or "").strip()[:160] or f"{host_nid} 的协作会话"
        with self._config_lock:
            cur_list = list(self.joined_collab_rooms.get(visitor_node) or [])
            existing = next((it for it in cur_list if it.get("token") == tok), None)
            if existing is not None:
                existing["title"] = title
                existing["host_node_id"] = host_nid
                if host_relay_id:
                    existing["host_relay_id"] = host_relay_id
                existing["last_visited_at"] = now_ts
                cur_list = [existing] + [it for it in cur_list if it.get("token") != tok]
            else:
                entry: dict[str, Any] = {
                    "token": tok,
                    "host_node_id": host_nid,
                    "work_id": str(room.get("work_id") or ""),
                    "title": title,
                    "joined_at": now_ts,
                    "last_visited_at": now_ts,
                }
                if host_relay_id:
                    entry["host_relay_id"] = host_relay_id
                cur_list.insert(0, entry)
            self.joined_collab_rooms[visitor_node] = cur_list[:40]
            if live_title.strip() and tok in self.collab_rooms:
                self.collab_rooms[tok]["title"] = title
            self._save_collab_rooms_locked()

    def get_joined_collab_relay_hint(self, visitor_node: str, token: str) -> str:
        clean_tok = token.strip().lower()
        with self._config_lock:
            for it in self.joined_collab_rooms.get(visitor_node) or []:
                if str(it.get("token") or "") == clean_tok:
                    return str(it.get("host_relay_id") or "").strip().lower()
        return ""

    def list_joined_collab_rooms(self, visitor_node: str) -> list[dict[str, Any]]:
        with self._config_lock:
            raw_list = list(self.joined_collab_rooms.get(visitor_node) or [])
            out: list[dict[str, Any]] = []
            for it in raw_list:
                tok = str(it.get("token") or "")
                live = self.collab_rooms.get(tok)
                host_relay_id = str(it.get("host_relay_id") or "").strip().lower()
                if live is not None:
                    host_nid = str(live.get("host_node_id") or "")
                    allowed = live.get("allowed_nodes") or []
                    accessible = not allowed or visitor_node in allowed or visitor_node == host_nid
                    host_online = host_nid in self.tunnels
                elif host_relay_id and self.mesh.enabled:
                    host_nid = str(it.get("host_node_id") or "")
                    peer = self.mesh.get_peer(host_relay_id)
                    accessible = bool(peer and tok in peer.collab_rooms)
                    host_online = bool(peer and peer.nodes.get(host_nid, False))
                else:
                    host_nid = str(it.get("host_node_id") or "")
                    accessible = False
                    host_online = False
                item_out: dict[str, Any] = {
                    "token": tok,
                    "host_node_id": host_nid,
                    "work_id": str((live or it).get("work_id") or ""),
                    "title": str((live or {}).get("title") or it.get("title") or tok),
                    "active": accessible,
                    "host_online": host_online,
                    "joined_at": int(it.get("joined_at") or 0),
                    "last_visited_at": int(it.get("last_visited_at") or 0),
                }
                if host_relay_id:
                    item_out["host_relay_id"] = host_relay_id
                out.append(item_out)
            return out

    def remove_joined_collab_room(self, visitor_node: str, token: str) -> bool:
        clean_tok = token.strip().lower()
        with self._config_lock:
            cur_list = list(self.joined_collab_rooms.get(visitor_node) or [])
            new_list = [it for it in cur_list if str(it.get("token") or "") != clean_tok]
            if len(new_list) == len(cur_list):
                return False
            self.joined_collab_rooms[visitor_node] = new_list
            self._save_collab_rooms_locked()
            return True


relay_state = _RelayState()
COOKIE_NAME = "zl_relay_session"


@asynccontextmanager
async def lifespan(_app: FastAPI):
    relay_state._load_config()
    await relay_state.mesh.start()
    try:
        yield
    finally:
        await relay_state.mesh.stop()
        for t in list(relay_state.tunnels.values()):
            t.fail_all_pending("中转服务正在关闭")
        relay_state.tunnels.clear()


app = FastAPI(title="Swarmunity 公网中转服务 (Swarmunity Relay)", version=__version__, lifespan=lifespan)
app.add_middleware(SafeGZipMiddleware, min_size=1024, compresslevel=5)


def _get_client_ip(headers: Any, client: Any) -> str:
    """Extract unspoofable real client IP behind Nginx (prefer X-Real-IP, then rightmost XFF, never leftmost XFF)."""
    real_ip = str(headers.get("x-real-ip") or "").strip()
    if real_ip:
        return real_ip
    xff = str(headers.get("x-forwarded-for") or "").strip()
    if xff:
        parts = [p.strip() for p in xff.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return str(getattr(client, "host", "") or "unknown")


def _check_same_origin_csrf(request: Request) -> str | None:
    """Reject cross-site state-changing browser requests (defense-in-depth alongside SameSite=Lax)."""
    if request.method not in ("POST", "PUT", "PATCH", "DELETE"):
        return None
    sfs = str(request.headers.get("sec-fetch-site") or "").strip().lower()
    if sfs and sfs not in ("same-origin", "none"):
        return f"跨站请求已被拦截 (Sec-Fetch-Site={sfs})"
    origin = str(request.headers.get("origin") or "").strip()
    if origin:
        if origin.lower() == "null":
            return "跨站空来源请求已被拦截"
        orig_host = (urlparse(origin).netloc or "").strip().lower()
        req_host = (
            str(request.headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
            or str(request.headers.get("host") or "").strip().lower()
        )
        if orig_host and req_host and orig_host != req_host:
            return "跨站来源请求已被拦截"
    return None


@app.middleware("http")
async def _security_and_cache_middleware(request: Request, call_next):
    csrf_err = _check_same_origin_csrf(request)
    if csrf_err:
        return JSONResponse({"detail": csrf_err}, status_code=403)

    resp = await call_next(request)
    # Standard security response headers (SAMEORIGIN preserves same-origin PDF/HTML iframe previews)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "SAMEORIGIN")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "camera=(), geolocation=()")

    p = request.url.path
    # Content-hashed Vite bundles under /static/dist/ are immutable; keep HTML & non-hashed assets no-store
    if p.startswith("/static/dist/"):
        if resp.status_code == 200 and "cache-control" not in resp.headers:
            resp.headers["Cache-Control"] = "public, max-age=31536000, immutable"
        return resp
    if p in ("/", "/login", "/register", "/admin") or p.startswith("/room/") or p.endswith((".js", ".css", ".html")):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
        resp.headers["Pragma"] = "no-cache"
    return resp


def _get_authed_node(request: Request) -> str | None:
    token = request.cookies.get(COOKIE_NAME)
    return relay_state.verify_session_token(token)


def _require_authed_node(request: Request) -> str:
    nid = _get_authed_node(request)
    if not nid:
        raise HTTPException(status_code=401, detail="未登录或登录已过期，请重新输入主机识别码与密码")
    return nid


def _require_admin_node(request: Request) -> str:
    nid = _require_authed_node(request)
    if not relay_state.is_admin(nid):
        raise HTTPException(status_code=403, detail="仅中继管理员节点有权执行此操作")
    return nid


def _is_https_request(request: Request) -> bool:
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _url_prefix(request: Request) -> str:
    raw = request.headers.get("x-forwarded-prefix", "").split(",")[0].strip()
    if not raw or raw == "/":
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    return raw.rstrip("/")


# --- Public Static Assets & Auth Gate ---


RELEASES_DIR = Path(os.environ.get("ZHONGLING_RELEASES_DIR", str(BASE_DIR / "releases")))


def _require_release_auth(request: Request) -> str:
    """Authenticate release API via either signed web cookie or node tunnel credentials (with rate limit)."""
    nid = _get_authed_node(request)
    if nid:
        return nid
    client_ip = _get_client_ip(request.headers, request.client)
    if not relay_state.check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="鉴权失败次数过多，请 5 分钟后再试")
    hdr_nid = (request.headers.get("x-zhongling-node-id") or "").strip()
    hdr_sec = request.headers.get("x-zhongling-tunnel-secret") or ""
    if hdr_nid and hdr_sec and relay_state.verify_tunnel(hdr_nid, hdr_sec):
        relay_state.clear_failed_logins(client_ip)
        return hdr_nid
    if hdr_nid or hdr_sec:
        relay_state.record_failed_login(client_ip)
    raise HTTPException(status_code=401, detail="缺少有效节点凭证或登录会话")


def _require_a2a_node(request: Request) -> str:
    """Authenticate A2A post-office endpoints strictly by verified node tunnel credentials."""
    client_ip = _get_client_ip(request.headers, request.client)
    hdr_nid = (
        request.headers.get("x-swarmunity-node")
        or request.headers.get("x-zhongling-node-id")
        or ""
    ).strip()
    hdr_sec = (
        request.headers.get("x-swarmunity-secret")
        or request.headers.get("x-zhongling-tunnel-secret")
        or ""
    )
    if not relay_state.check_rate_limit(client_ip, hdr_nid):
        raise HTTPException(status_code=429, detail="鉴权失败次数过多，请 5 分钟后再试")
    if hdr_nid and hdr_sec and relay_state.verify_tunnel(hdr_nid, hdr_sec):
        relay_state.clear_failed_logins(client_ip, hdr_nid)
        return hdr_nid
    relay_state.record_failed_login(client_ip, hdr_nid)
    raise HTTPException(status_code=401, detail="节点身份认证失败（需提供有效 X-Swarmunity-Node 与 X-Swarmunity-Secret）")


@app.post("/relay/a2a/send")
async def relay_a2a_send(request: Request):
    sender_node = _require_a2a_node(request)
    raw_bytes = await request.body()
    if len(raw_bytes) > MAX_ENVELOPE_BYTES:
        return JSONResponse(
            {"ok": False, "code": "invalid_envelope", "detail": f"单条消息超过 {MAX_ENVELOPE_BYTES // 1024}KB 上限"},
            status_code=413,
        )
    try:
        raw_obj = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(raw_obj, dict):
            raise ValueError("消息体必须是 JSON 对象")
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "code": "invalid_envelope", "detail": f"JSON 解析失败：{exc}"},
            status_code=400,
        )

    # Anti-spoofing: strictly verify `from` matches the authenticated node credential!
    claimed_from = str(raw_obj.get("from") or "").strip()
    if claimed_from:
        claimed_node, claimed_host = parse_address(claimed_from)
        if claimed_node != sender_node:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "sender_spoofing",
                    "detail": f"发件人身份「{claimed_from}」与已认证节点「{sender_node}」不匹配，已拦截伪造请求",
                },
                status_code=403,
            )
        if claimed_host:
            valid_host = (
                relay_state.mesh.is_local_host(claimed_host, extra_local_host=relay_state.a2a_relay_host)
                if (relay_state.mesh.enabled or relay_state.mesh.public_host)
                else (not relay_state.a2a_relay_host or claimed_host == relay_state.a2a_relay_host)
            )
            if not valid_host:
                return JSONResponse(
                    {
                        "ok": False,
                        "code": "sender_spoofing",
                        "detail": f"发件人中继域名「{claimed_host}」与当前中继不匹配",
                    },
                    status_code=403,
                )

    raw_to = str(raw_obj.get("to") or "").strip()
    to_node, to_host = parse_address(raw_to)
    if not to_node:
        return JSONResponse(
            {"ok": False, "code": "invalid_envelope", "detail": "缺少收件人地址 to"},
            status_code=400,
        )

    route_kind, target_peer, ambiguous_candidates = relay_state.mesh.resolve_a2a_target(
        to_node,
        to_host,
        local_nodes=set(relay_state.nodes.keys()),
        extra_local_host=relay_state.a2a_relay_host,
    )
    if route_kind == "cross_relay_disabled":
        return JSONResponse(
            {"ok": False, "code": "cross_relay_unsupported", "detail": f"当前中继不支持跨站投递到「{to_host}」"},
            status_code=400,
        )
    if route_kind == "unknown_relay":
        return JSONResponse(
            {"ok": False, "code": "relay_not_found", "detail": f"当前 P2P 中继网中未找到目标中继「{to_host}」"},
            status_code=404,
        )
    if route_kind == "ambiguous":
        return JSONResponse(
            {
                "ok": False,
                "code": "ambiguous_recipient",
                "detail": f"多个中继均存在节点「{to_node}」，请改用完整地址：{', '.join(ambiguous_candidates)}",
                "candidates": ambiguous_candidates,
            },
            status_code=409,
        )
    if route_kind == "not_found":
        return JSONResponse(
            {"ok": False, "code": "recipient_not_found", "detail": f"未找到目标节点「{to_node}」"},
            status_code=404,
        )

    if route_kind == "local":
        if to_node == sender_node:
            return JSONResponse(
                {"ok": False, "code": "invalid_envelope", "detail": "不能给自己发送外联邮件"},
                status_code=400,
            )
        if not relay_state.check_a2a_allowed(sender_node, to_node):
            return JSONResponse(
                {"ok": False, "code": "policy_denied", "detail": f"中继策略不允许「{sender_node}」向「{to_node}」发送消息"},
                status_code=403,
            )
        if not relay_state.check_a2a_rate_limit(sender_node, to_node):
            return JSONResponse(
                {
                    "ok": False,
                    "code": "rate_limited",
                    "detail": f"发信过于频繁（每分钟向同一节点最多 {relay_state.a2a_pair_rate_limit_per_min} 封）。严禁分片连发大段代码/patch/文件，请改用 Git / PR / 链接。",
                },
                status_code=429,
            )

        # Stamp canonical verified sender & recipient addresses
        req_host = (
            relay_state.mesh.public_host
            or (relay_state.mesh.relay_id if relay_state.mesh.enabled else "")
            or relay_state.a2a_relay_host
            or str(request.headers.get("x-forwarded-host") or "").split(",")[0].strip().lower()
            or str(request.headers.get("host") or "").split(":")[0].strip().lower()
        )
        stamped = dict(raw_obj)
        stamped["from"] = format_address(sender_node, req_host)
        stamped["to"] = format_address(to_node, req_host)

        try:
            envelope = normalize_envelope(stamped, require_content=True, allow_unknown_proto=True)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "code": "invalid_envelope", "detail": str(exc)},
                status_code=400,
            )

        if envelope.get("kind") not in ("ack", "error"):
            msum, mbody = extract_mail_content(envelope)
            abuse_reason = detect_bulk_payload_abuse(msum, mbody)
            if abuse_reason:
                return JSONResponse(
                    {
                        "ok": False,
                        "code": "payload_abuse",
                        "detail": f"中继拒收（{abuse_reason}）：站内信禁止传输大段 git diff/patch、分片文本或 base64 文件，请改用 Git 分支 / PR / 共享链接并在邮件里只发摘要。",
                    },
                    status_code=400,
                )

        try:
            relay_state.enqueue_a2a_message(to_node, envelope)
        except OverflowError as exc:
            return JSONResponse(
                {"ok": False, "code": "mailbox_full", "detail": str(exc)},
                status_code=429,
            )

        # Push in real time if recipient bridge is online (mailbox retains copy until acked!)
        tunnel = relay_state.tunnels.get(to_node)
        pushed = False
        if tunnel is not None:
            try:
                await tunnel.send_json({"type": "a2a_deliver", "envelope": envelope})
                pushed = True
            except Exception:
                pushed = False

        return {
            "ok": True,
            "id": envelope["id"],
            "thread_id": envelope["thread_id"],
            "from": envelope["from"],
            "to": envelope["to"],
            "recipient_online": tunnel is not None,
            "pushed": pushed,
            "queued": True,
        }

    # Cross-relay P2P S2S delivery (1-hop direct to target peer relay)
    assert target_peer is not None
    my_s2s_host = relay_state.mesh.effective_host_for_scope(target_peer.trust_scope)
    target_to_host = (
        relay_state.mesh.public_host
        if (target_peer.trust_scope == "cluster" and relay_state.mesh.public_host)
        else target_peer.relay_id
    )
    canonical_to = format_address(to_node, target_to_host)
    canonical_from = format_address(sender_node, my_s2s_host)
    if not relay_state.check_a2a_federated_allowed(canonical_from, canonical_to, local_party=sender_node):
        return JSONResponse(
            {"ok": False, "code": "policy_denied", "detail": f"中继策略不允许「{sender_node}」跨中继向「{canonical_to}」发送消息"},
            status_code=403,
        )
    if not relay_state.check_a2a_rate_limit(sender_node, canonical_to):
        return JSONResponse(
            {
                "ok": False,
                "code": "rate_limited",
                "detail": f"发信过于频繁（每分钟向同一节点最多 {relay_state.a2a_pair_rate_limit_per_min} 封）。严禁分片连发大段代码/patch/文件，请改用 Git / PR / 链接。",
            },
            status_code=429,
        )

    stamped = dict(raw_obj)
    stamped["from"] = canonical_from
    stamped["to"] = canonical_to
    meta_in = dict(stamped.get("meta") or {}) if isinstance(stamped.get("meta"), dict) else {}
    via = [str(v).strip().lower() for v in (meta_in.get("via") or []) if str(v).strip()]
    if my_s2s_host not in via:
        via.append(my_s2s_host)
    meta_in["via"] = via
    stamped["meta"] = meta_in

    try:
        envelope = normalize_envelope(stamped, require_content=True, allow_unknown_proto=True)
    except ValueError as exc:
        return JSONResponse(
            {"ok": False, "code": "invalid_envelope", "detail": str(exc)},
            status_code=400,
        )

    if envelope.get("kind") not in ("ack", "error"):
        msum, mbody = extract_mail_content(envelope)
        abuse_reason = detect_bulk_payload_abuse(msum, mbody)
        if abuse_reason:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "payload_abuse",
                    "detail": f"中继拒收（{abuse_reason}）：站内信禁止传输大段 git diff/patch、分片文本或 base64 文件，请改用 Git 分支 / PR / 共享链接并在邮件里只发摘要。",
                },
                status_code=400,
            )

    try:
        resp = await relay_state.mesh.send_s2s_request(
            target_peer,
            "POST",
            "/s2s/a2a/deliver",
            body=json.dumps(envelope, ensure_ascii=False).encode("utf-8"),
            content_type="application/json",
            timeout=15.0,
        )
    except Exception as exc:
        return JSONResponse(
            {
                "ok": False,
                "code": "peer_relay_unreachable",
                "detail": f"无法连接目标中继「{target_peer.relay_id}」：{str(exc)[:160]}",
            },
            status_code=502,
        )
    try:
        data = resp.json()
    except Exception:
        data = {"ok": False, "code": "peer_relay_error", "detail": resp.text[:200]}
    if resp.status_code != 200:
        return JSONResponse(data, status_code=resp.status_code)
    if isinstance(data, dict):
        data.setdefault("relayed_to", target_peer.relay_id)
    return data


@app.get("/relay/a2a/inbox")
async def relay_a2a_inbox(request: Request):
    nid = _require_a2a_node(request)
    msgs = relay_state.get_a2a_inbox(nid)
    return {
        "ok": True,
        "node_id": nid,
        "relay_host": relay_state.mesh.display_host(relay_state.a2a_relay_host),
        "messages": msgs,
    }


@app.post("/relay/a2a/ack")
async def relay_a2a_ack(request: Request):
    nid = _require_a2a_node(request)
    try:
        body = await request.json()
        ids = body.get("ids") if isinstance(body, dict) else []
    except Exception:
        ids = []
    if not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="ids 必须是字符串数组")
    acked = relay_state.ack_a2a_messages(nid, [str(x) for x in ids])
    return {"ok": True, "node_id": nid, "acked": acked}


@app.get("/relay/a2a/peers")
async def relay_a2a_peers(request: Request):
    nid = _require_a2a_node(request)
    return {
        "ok": True,
        "node_id": nid,
        "relay_host": relay_state.mesh.display_host(relay_state.a2a_relay_host),
        "policy": relay_state.a2a_policy,
        "peers": relay_state.list_a2a_peers(nid),
    }


@app.post("/relay/a2a/attachments/upload")
async def relay_a2a_attachment_upload(request: Request):
    sender_node = _require_a2a_node(request)
    raw_to = str(request.query_params.get("to") or "").strip()
    to_node, to_host = parse_address(raw_to)
    route_kind, target_peer, ambiguous_candidates = relay_state.mesh.resolve_a2a_target(
        to_node,
        to_host,
        local_nodes=set(relay_state.nodes.keys()),
        extra_local_host=relay_state.a2a_relay_host,
    )
    if route_kind == "cross_relay_disabled":
        raise HTTPException(status_code=400, detail=f"当前中继不支持跨站上传附件到「{to_host}」")
    if route_kind == "unknown_relay":
        raise HTTPException(status_code=404, detail=f"当前 P2P 中继网中未找到目标中继「{to_host}」")
    if route_kind == "ambiguous":
        raise HTTPException(
            status_code=409,
            detail=f"多个中继均存在节点「{to_node}」，请改用完整地址：{', '.join(ambiguous_candidates)}",
        )
    if route_kind == "not_found":
        raise HTTPException(status_code=404, detail=f"未找到目标节点「{to_node or raw_to}」")

    if route_kind == "local":
        if to_node == sender_node:
            raise HTTPException(status_code=400, detail="不能给自己上传外联附件")
        if not relay_state.check_a2a_allowed(sender_node, to_node):
            raise HTTPException(status_code=403, detail=f"中继策略不允许「{sender_node}」向「{to_node}」发送附件")
    else:
        assert target_peer is not None
        my_s2s_host = relay_state.mesh.effective_host_for_scope(target_peer.trust_scope)
        target_to_host = (
            relay_state.mesh.public_host
            if (target_peer.trust_scope == "cluster" and relay_state.mesh.public_host)
            else target_peer.relay_id
        )
        canonical_from = format_address(sender_node, my_s2s_host)
        canonical_to = format_address(to_node, target_to_host)
        if not relay_state.check_a2a_federated_allowed(canonical_from, canonical_to, local_party=sender_node):
            raise HTTPException(status_code=403, detail=f"中继策略不允许「{sender_node}」跨中继向「{canonical_to}」发送附件")

    if not relay_state.check_a2a_upload_rate_limit(sender_node):
        raise HTTPException(status_code=429, detail="附件上传过于频繁，请稍后再试")

    raw_bytes = await request.body()
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="附件内容为空")
    if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"单个附件不能超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB",
        )
    filename = str(request.query_params.get("name") or "attachment.bin")
    mime = str(request.query_params.get("mime") or request.headers.get("content-type") or "application/octet-stream")

    if route_kind == "local":
        desc = relay_state.store_a2a_attachment(
            sender_node=sender_node,
            recipient_node=to_node,
            filename=filename,
            mime=mime,
            raw_bytes=raw_bytes,
        )
        return {"ok": True, "attachment": desc}

    # Cross-relay attachment upload: store directly on recipient's Home Relay so download is local for recipient!
    assert target_peer is not None
    qs = (
        f"from={quote(sender_node, safe='')}&to={quote(to_node, safe='')}"
        f"&name={quote(filename, safe='')}&mime={quote(mime, safe='')}"
    )
    try:
        resp = await relay_state.mesh.send_s2s_request(
            target_peer,
            "POST",
            "/s2s/a2a/attachments/upload",
            query=qs,
            body=raw_bytes,
            content_type=mime,
            timeout=60.0,
        )
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"跨中继上传附件到「{target_peer.relay_id}」失败：{str(exc)[:160]}") from exc
    if resp.status_code != 200:
        try:
            detail = str(resp.json().get("detail") or resp.text[:200])
        except Exception:
            detail = resp.text[:200]
        raise HTTPException(status_code=resp.status_code, detail=detail)
    data = resp.json()
    att = data.get("attachment") if isinstance(data, dict) else None
    if isinstance(att, dict) and att.get("id"):
        with relay_state._a2a_lock:
            relay_state.a2a_remote_attachments[str(att["id"])] = {
                "relay_id": target_peer.relay_id,
                "sender": sender_node,
            }
            if len(relay_state.a2a_remote_attachments) > 2000:
                oldest_key = next(iter(relay_state.a2a_remote_attachments))
                relay_state.a2a_remote_attachments.pop(oldest_key, None)
    return data


@app.get("/relay/a2a/attachments/{att_id}")
async def relay_a2a_attachment_download(att_id: str, request: Request):
    nid = _require_a2a_node(request)
    try:
        blob, entry = relay_state.get_a2a_attachment(att_id, nid)
        return FileResponse(
            str(blob),
            media_type=str(entry.get("mime") or "application/octet-stream"),
            filename=str(entry.get("name") or f"{att_id}.bin"),
            headers={
                "Cache-Control": "private, max-age=3600",
                "X-Attachment-Sha256": str(entry.get("sha256") or ""),
            },
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError:
        # Check if this is an outbound cross-relay attachment the sender is fetching back
        with relay_state._a2a_lock:
            ptr = relay_state.a2a_remote_attachments.get(att_id.strip())
        if ptr and ptr.get("sender") == nid and relay_state.mesh.enabled:
            peer = relay_state.mesh.get_peer(ptr["relay_id"])
            if peer is not None:
                try:
                    resp = await relay_state.mesh.send_s2s_request(
                        peer,
                        "GET",
                        f"/s2s/a2a/attachments/{quote(att_id.strip(), safe='')}",
                        query=f"requester={quote(nid, safe='')}",
                        timeout=60.0,
                    )
                    if resp.status_code == 200:
                        out_headers = {"Cache-Control": "private, max-age=3600"}
                        for h in ("content-disposition", "x-attachment-sha256"):
                            if h in resp.headers:
                                out_headers[h] = resp.headers[h]
                        return Response(
                            content=resp.content,
                            media_type=resp.headers.get("content-type", "application/octet-stream"),
                            headers=out_headers,
                        )
                except Exception:
                    pass
        raise HTTPException(status_code=404, detail="附件不存在或已过期")


@app.get("/relay/mesh/status")
async def relay_mesh_status(request: Request):
    # Accessible by either authenticated web user/admin or authenticated node bridge
    authed = bool(_get_authed_node(request))
    if not authed:
        try:
            _require_a2a_node(request)
            authed = True
        except HTTPException:
            authed = False
    if not authed:
        raise HTTPException(status_code=401, detail="缺少有效节点凭证或登录会话")
    return {"ok": True, "mesh": relay_state.mesh.get_status()}


# --- P2P Relay-to-Relay Federation Endpoints (/s2s/*, HMAC-SHA256 Authenticated) ---


async def _require_s2s_peer(request: Request, body: bytes) -> tuple[str, str]:
    path_and_query = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    try:
        return relay_state.mesh.verify_s2s_request(
            headers=request.headers,
            method=request.method,
            path_and_query=path_and_query,
            body=body,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc


@app.post("/s2s/gossip")
async def s2s_gossip(request: Request):
    raw_body = await request.body()
    sender_relay_id, trust_scope = await _require_s2s_peer(request, raw_body)
    try:
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"无效的 Gossip JSON：{exc}") from exc
    relay_state.mesh.ingest_gossip(
        payload,
        sender_id=sender_relay_id,
        trust_scope=trust_scope,
        fallback_url=str(request.headers.get("x-swarmunity-relay-url") or ""),
    )
    reply_gossip = relay_state.mesh.build_gossip_payload(include_cluster_peers=(trust_scope == "cluster"))
    return {"ok": True, "gossip": reply_gossip}


@app.post("/s2s/a2a/deliver")
async def s2s_a2a_deliver(request: Request):
    raw_body = await request.body()
    sender_relay_id, _trust_scope = await _require_s2s_peer(request, raw_body)
    if len(raw_body) > MAX_ENVELOPE_BYTES:
        return JSONResponse(
            {"ok": False, "code": "invalid_envelope", "detail": f"单条消息超过 {MAX_ENVELOPE_BYTES // 1024}KB 上限"},
            status_code=413,
        )
    try:
        raw_obj = json.loads(raw_body.decode("utf-8"))
        if not isinstance(raw_obj, dict):
            raise ValueError("消息体必须是 JSON 对象")
    except Exception as exc:
        return JSONResponse(
            {"ok": False, "code": "invalid_envelope", "detail": f"JSON 解析失败：{exc}"},
            status_code=400,
        )

    from_node, from_host = parse_address(str(raw_obj.get("from") or ""))
    if not from_node:
        return JSONResponse({"ok": False, "code": "invalid_envelope", "detail": "缺少发件人 from"}, status_code=400)
    if from_host and from_host != sender_relay_id:
        return JSONResponse(
            {
                "ok": False,
                "code": "sender_spoofing",
                "detail": f"发件人中继「{from_host}」与已签名来源中继「{sender_relay_id}」不匹配",
            },
            status_code=403,
        )

    to_node, to_host = parse_address(str(raw_obj.get("to") or ""))
    if not to_node or to_node not in relay_state.nodes:
        return JSONResponse(
            {"ok": False, "code": "recipient_not_found", "detail": f"目标中继未找到本地节点「{to_node}」"},
            status_code=404,
        )
    if to_host and not relay_state.mesh.is_local_host(to_host, extra_local_host=relay_state.a2a_relay_host):
        return JSONResponse(
            {"ok": False, "code": "relay_mismatch", "detail": f"消息目标中继「{to_host}」不是本中继"},
            status_code=400,
        )

    # Anti-loop guard via `meta.via`
    meta_in = dict(raw_obj.get("meta") or {}) if isinstance(raw_obj.get("meta"), dict) else {}
    via = [str(v).strip().lower() for v in (meta_in.get("via") or []) if str(v).strip()]
    if relay_state.mesh.relay_id in via or (relay_state.mesh.public_host and relay_state.mesh.public_host in via):
        return JSONResponse(
            {"ok": False, "code": "routing_loop", "detail": "检测到跨中继投递环路，已拦截"},
            status_code=400,
        )
    if len(via) > relay_state.mesh.max_via_hops:
        return JSONResponse(
            {"ok": False, "code": "max_via_exceeded", "detail": "跨中继转发跳数超过上限"},
            status_code=400,
        )
    if sender_relay_id not in via:
        via.append(sender_relay_id)
    meta_in["via"] = via

    effective_from_host = (
        relay_state.mesh.public_host
        if (_trust_scope == "cluster" and relay_state.mesh.public_host)
        else sender_relay_id
    )
    canonical_from = format_address(from_node, effective_from_host)
    canonical_to = format_address(to_node, relay_state.mesh.display_host(relay_state.a2a_relay_host))

    if not relay_state.check_a2a_federated_allowed(canonical_from, canonical_to, local_party=to_node):
        return JSONResponse(
            {"ok": False, "code": "policy_denied", "detail": f"目标中继策略不允许「{canonical_from}」向「{to_node}」发信"},
            status_code=403,
        )

    stamped = dict(raw_obj)
    stamped["from"] = canonical_from
    stamped["to"] = canonical_to
    stamped["meta"] = meta_in

    try:
        envelope = normalize_envelope(stamped, require_content=True, allow_unknown_proto=True)
    except ValueError as exc:
        return JSONResponse({"ok": False, "code": "invalid_envelope", "detail": str(exc)}, status_code=400)

    if envelope.get("kind") not in ("ack", "error"):
        msum, mbody = extract_mail_content(envelope)
        abuse_reason = detect_bulk_payload_abuse(msum, mbody)
        if abuse_reason:
            return JSONResponse(
                {"ok": False, "code": "payload_abuse", "detail": f"中继拒收（{abuse_reason}）"},
                status_code=400,
            )

    try:
        relay_state.enqueue_a2a_message(to_node, envelope)
    except OverflowError as exc:
        return JSONResponse({"ok": False, "code": "mailbox_full", "detail": str(exc)}, status_code=429)

    tunnel = relay_state.tunnels.get(to_node)
    pushed = False
    if tunnel is not None:
        try:
            await tunnel.send_json({"type": "a2a_deliver", "envelope": envelope})
            pushed = True
        except Exception:
            pushed = False

    return {
        "ok": True,
        "id": envelope["id"],
        "thread_id": envelope["thread_id"],
        "from": envelope["from"],
        "to": envelope["to"],
        "recipient_online": tunnel is not None,
        "pushed": pushed,
        "queued": True,
    }


@app.post("/s2s/a2a/attachments/upload")
async def s2s_a2a_attachment_upload(request: Request):
    raw_bytes = await request.body()
    sender_relay_id, trust_scope = await _require_s2s_peer(request, raw_bytes)
    from_node = str(request.query_params.get("from") or "").strip()
    to_node = str(request.query_params.get("to") or "").strip()
    if not from_node or not to_node or to_node not in relay_state.nodes:
        raise HTTPException(status_code=404, detail=f"目标中继未找到节点「{to_node}」")
    effective_from_host = (
        relay_state.mesh.public_host
        if (trust_scope == "cluster" and relay_state.mesh.public_host)
        else sender_relay_id
    )
    canonical_from = format_address(from_node, effective_from_host)
    canonical_to = format_address(to_node, relay_state.mesh.display_host(relay_state.a2a_relay_host))
    if not relay_state.check_a2a_federated_allowed(canonical_from, canonical_to, local_party=to_node):
        raise HTTPException(status_code=403, detail=f"目标中继策略不允许「{canonical_from}」向「{to_node}」上传附件")
    if not raw_bytes:
        raise HTTPException(status_code=400, detail="附件内容为空")
    if len(raw_bytes) > MAX_ATTACHMENT_BYTES:
        raise HTTPException(status_code=413, detail=f"单个附件不能超过 {MAX_ATTACHMENT_BYTES // (1024 * 1024)} MB")
    filename = str(request.query_params.get("name") or "attachment.bin")
    mime = str(request.query_params.get("mime") or request.headers.get("content-type") or "application/octet-stream")
    desc = relay_state.store_a2a_attachment(
        sender_node=canonical_from,
        recipient_node=to_node,
        filename=filename,
        mime=mime,
        raw_bytes=raw_bytes,
    )
    return {"ok": True, "attachment": desc}


@app.get("/s2s/a2a/attachments/{att_id}")
async def s2s_a2a_attachment_download(att_id: str, request: Request):
    sender_relay_id, trust_scope = await _require_s2s_peer(request, b"")
    requester = str(request.query_params.get("requester") or "").strip()
    if not requester:
        raise HTTPException(status_code=400, detail="缺少 requester 参数")
    effective_req_host = (
        relay_state.mesh.public_host
        if (trust_scope == "cluster" and relay_state.mesh.public_host)
        else sender_relay_id
    )
    canonical_req = format_address(requester, effective_req_host)
    try:
        blob, entry = relay_state.get_a2a_attachment(att_id, canonical_req)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        str(blob),
        media_type=str(entry.get("mime") or "application/octet-stream"),
        filename=str(entry.get("name") or f"{att_id}.bin"),
        headers={
            "Cache-Control": "private, max-age=3600",
            "X-Attachment-Sha256": str(entry.get("sha256") or ""),
        },
    )


def _check_s2s_room_allowed(room: dict[str, Any], visitor_node: str, sender_relay_id: str) -> None:
    allowed = room.get("allowed_nodes") or []
    if not allowed:
        return
    visitor_full = format_address(visitor_node, sender_relay_id)
    if visitor_full not in allowed and visitor_node not in allowed:
        raise HTTPException(status_code=403, detail="当前节点不在该协作房间的允许名单内")


@app.get("/s2s/collab/room/{token}/meta")
async def s2s_collab_room_meta(token: str, request: Request):
    sender_relay_id, _ = await _require_s2s_peer(request, b"")
    visitor_node = str(request.query_params.get("visitor") or "").strip()
    room = relay_state.get_collab_room(token)
    if room is None:
        raise HTTPException(status_code=410, detail="该协作房间不存在或已切换回普通 Session")
    _check_s2s_room_allowed(room, visitor_node, sender_relay_id)
    host_nid = str(room.get("host_node_id") or "")
    return {
        "ok": True,
        "room": {
            "token": room["token"],
            "host_node_id": host_nid,
            "host_relay_id": relay_state.mesh.relay_id,
            "work_id": room.get("work_id") or "",
            "title": room.get("title") or "",
            "host_online": host_nid in relay_state.tunnels,
        },
    }


@app.get("/s2s/collab/room/{token}/state")
async def s2s_collab_room_state(token: str, request: Request, limit: int = 80):
    sender_relay_id, _ = await _require_s2s_peer(request, b"")
    visitor_node = str(request.query_params.get("visitor") or "").strip()
    room = relay_state.get_collab_room(token)
    if room is None:
        raise HTTPException(status_code=410, detail="该协作房间不存在或已切换回普通 Session")
    _check_s2s_room_allowed(room, visitor_node, sender_relay_id)
    host_nid = str(room["host_node_id"])
    wid = str(room["work_id"])
    if host_nid not in relay_state.tunnels:
        raise HTTPException(status_code=503, detail=f"房主主机「{host_nid}@{relay_state.mesh.relay_id}」当前离线")
    status, _rheaders, body = await _forward_http_via_tunnel(
        host_nid,
        "GET",
        f"/api/collab/room/{wid}/state",
        query=f"limit={max(10, min(int(limit or 80), 200))}",
        timeout=20.0,
    )
    if status >= 400:
        try:
            detail = json.loads(body.decode("utf-8", errors="replace")).get("detail") or body.decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = body.decode("utf-8", errors="replace")[:200]
        if status == 410:
            try:
                relay_state.delete_collab_room(host_nid, token)
            except Exception:
                pass
        raise HTTPException(status_code=status, detail=detail)
    data = json.loads(body.decode("utf-8", errors="replace"))
    data["visitor_node"] = format_address(visitor_node, sender_relay_id) if visitor_node else ""
    data["host_node"] = format_address(host_nid, relay_state.mesh.relay_id)
    data["host_relay_id"] = relay_state.mesh.relay_id
    data["is_host"] = False
    return data


@app.post("/s2s/collab/room/{token}/send")
async def s2s_collab_room_send(token: str, request: Request):
    raw_body = await request.body()
    sender_relay_id, _ = await _require_s2s_peer(request, raw_body)
    try:
        payload = json.loads(raw_body.decode("utf-8"))
        if not isinstance(payload, dict):
            raise ValueError("invalid json")
    except Exception as exc:
        raise HTTPException(status_code=400, detail="无效的发送请求体") from exc
    visitor_node = str(payload.get("visitor_node") or "").strip()
    prompt_txt = str(payload.get("prompt") or "").strip()
    if not prompt_txt:
        raise HTTPException(status_code=400, detail="消息内容不能为空")
    room = relay_state.get_collab_room(token)
    if room is None:
        raise HTTPException(status_code=410, detail="该协作房间不存在或已切换回普通 Session")
    _check_s2s_room_allowed(room, visitor_node, sender_relay_id)
    host_nid = str(room["host_node_id"])
    wid = str(room["work_id"])
    if host_nid not in relay_state.tunnels:
        raise HTTPException(status_code=503, detail=f"房主主机「{host_nid}@{relay_state.mesh.relay_id}」当前离线")
    sender_label = str(payload.get("sender") or "").strip() or format_address(visitor_node, sender_relay_id)
    fwd_payload = json.dumps(
        {
            "prompt": prompt_txt[:24000],
            "sender": sender_label[:48],
            "sender_node": format_address(visitor_node, sender_relay_id) if visitor_node else sender_relay_id,
            "images": [],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    status, _rheaders, body = await _forward_http_via_tunnel(
        host_nid,
        "POST",
        f"/api/collab/room/{wid}/send",
        headers={"content-type": "application/json"},
        body=fwd_payload,
        timeout=30.0,
    )
    if status >= 400:
        try:
            detail = json.loads(body.decode("utf-8", errors="replace")).get("detail") or body.decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = body.decode("utf-8", errors="replace")[:200]
        raise HTTPException(status_code=status, detail=detail)
    return json.loads(body.decode("utf-8", errors="replace"))


@app.get("/relay/health")
async def relay_health(request: Request):
    # Hide internal node counts & version from anonymous internet scanners; show full details when authenticated
    authed = bool(_get_authed_node(request))
    if not authed:
        hdr_nid = (request.headers.get("x-zhongling-node-id") or "").strip()
        hdr_sec = request.headers.get("x-zhongling-tunnel-secret") or ""
        if hdr_nid and hdr_sec and relay_state.verify_tunnel(hdr_nid, hdr_sec):
            authed = True
    if not authed:
        return {"status": "ok", "role": "relay_server"}
    mesh_st = relay_state.mesh.get_status()
    return {
        "status": "ok",
        "role": "relay_server",
        "version": __version__,
        "configured_nodes": len(relay_state.nodes),
        "online_nodes": len(relay_state.tunnels),
        "mesh": {
            "enabled": mesh_st["enabled"],
            "relay_id": mesh_st["relay_id"],
            "peers_online": mesh_st["peers_online"],
            "peers_total": mesh_st["peers_total"],
        },
    }


@app.get("/relay/release/latest")
async def relay_release_latest(request: Request):
    _require_release_auth(request)
    manifest_file = RELEASES_DIR / "manifest.json"
    bundle_file = RELEASES_DIR / "latest.tar.gz"
    if not manifest_file.is_file() or not bundle_file.is_file():
        return {"available": False, "version": "", "sha256": "", "size": 0, "published_at": "", "notes": ""}
    try:
        data = json.loads(manifest_file.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("invalid manifest")
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"读取发布清单失败：{exc}") from exc
    return {
        "available": True,
        "version": str(data.get("version") or ""),
        "sha256": str(data.get("sha256") or ""),
        "size": int(data.get("size") or bundle_file.stat().st_size),
        "published_at": str(data.get("published_at") or ""),
        "notes": str(data.get("notes") or ""),
    }


@app.get("/relay/release/download")
async def relay_release_download(request: Request):
    _require_release_auth(request)
    bundle_file = RELEASES_DIR / "latest.tar.gz"
    manifest_file = RELEASES_DIR / "manifest.json"
    if not bundle_file.is_file():
        raise HTTPException(status_code=404, detail="尚未发布公网代码包")
    headers: dict[str, str] = {"Cache-Control": "no-store"}
    if manifest_file.is_file():
        try:
            meta = json.loads(manifest_file.read_text(encoding="utf-8"))
            if isinstance(meta, dict):
                if meta.get("sha256"):
                    headers["X-Release-Sha256"] = str(meta["sha256"])
                if meta.get("version"):
                    headers["X-Release-Version"] = str(meta["version"])
        except Exception:
            pass
    return FileResponse(
        str(bundle_file),
        media_type="application/gzip",
        filename="zhongling-latest.tar.gz",
        headers=headers,
    )


@app.get("/login")
async def login_page(request: Request):
    if _get_authed_node(request):
        nxt = (request.query_params.get("next") or "").strip()
        if nxt == "admin":
            return RedirectResponse(url=f"{_url_prefix(request)}/admin", status_code=302)
        if nxt.startswith("room/") and (_ROOM_TOKEN_RE.fullmatch(nxt[5:]) or GROUP_TOKEN.fullmatch(nxt[5:])):
            return RedirectResponse(url=f"{_url_prefix(request)}/{nxt}", status_code=302)
        return RedirectResponse(url=f"{_url_prefix(request)}/", status_code=302)
    login_file = WEB_DIR / "login.html"
    if login_file.exists():
        return FileResponse(str(login_file))
    return HTMLResponse("<h1>Swarmunity Relay Login</h1><p>Missing web/login.html</p>", status_code=500)


@app.get("/register")
async def register_redirect(request: Request):
    code = (request.query_params.get("code") or "").strip()
    prefix = _url_prefix(request)
    if code:
        from urllib.parse import urlencode
        return RedirectResponse(url=f"{prefix}/login?{urlencode({'tab': 'register', 'code': code})}", status_code=302)
    return RedirectResponse(url=f"{prefix}/login?tab=register", status_code=302)


@app.get("/api/auth/register-info")
async def api_register_info():
    return {"enabled": relay_state.is_registration_enabled()}


@app.post("/api/auth/register")
async def api_register(body: RegisterReq, request: Request):
    client_ip = _get_client_ip(request.headers, request.client)
    if not relay_state.check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="尝试次数过多，请 5 分钟后再试")

    try:
        res = relay_state.submit_registration(
            invite_code=body.invite_code,
            node_id=body.node_id,
            password=body.password,
            note=body.note,
            client_ip=client_ip,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except LookupError as exc:
        relay_state.record_failed_login(client_ip)
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"提交注册失败：{exc}") from exc

    return {
        "ok": True,
        **res,
        "detail": "注册申请已提交！请先保存下方 relay.json 配置，待管理员审批通过后即可连接并登录。",
    }


@app.get("/api/auth/register-status")
async def api_register_status(request: Request, node_id: str = "", request_id: str = ""):
    client_ip = _get_client_ip(request.headers, request.client)
    if not relay_state.check_rate_limit(client_ip):
        raise HTTPException(status_code=429, detail="请求过于频繁，请稍后再试")
    info = relay_state.get_registration_status(node_id, request_id)
    if info is None:
        raise HTTPException(status_code=404, detail="未找到对应的注册申请记录")
    return {"ok": True, **info}


@app.post("/api/auth/login")
async def api_login(body: LoginReq, request: Request):
    client_ip = _get_client_ip(request.headers, request.client)
    node_id = body.node_id.strip()
    if not relay_state.check_rate_limit(client_ip, node_id):
        raise HTTPException(status_code=429, detail="失败次数过多，请 5 分钟后再试")

    if not relay_state.nodes:
        raise HTTPException(
            status_code=503,
            detail="中转服务器尚未配置 ZHONGLING_NODE_ID 和 ZHONGLING_ACCESS_PASSWORD",
        )

    if not relay_state.verify_login(node_id, body.password):
        relay_state.record_failed_login(client_ip, node_id)
        raise HTTPException(status_code=401, detail="主机识别码或访问密码错误")

    relay_state.clear_failed_logins(client_ip, node_id)
    token = relay_state.sign_session_token(node_id)
    tunnel = relay_state.tunnels.get(node_id)
    resp = JSONResponse(
        {
            "ok": True,
            "node_id": node_id,
            "node_online": tunnel is not None,
            "hostname": tunnel.hostname if tunnel else "",
        }
    )
    prefix = _url_prefix(request)
    cookie_path = f"{prefix}/" if prefix else "/"
    resp.set_cookie(
        key=COOKIE_NAME,
        value=token,
        max_age=relay_state.cookie_ttl_sec,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path=cookie_path,
    )
    return resp


@app.post("/api/auth/change-password")
async def api_change_password(body: ChangePasswordReq, request: Request):
    nid = _require_authed_node(request)
    client_ip = _get_client_ip(request.headers, request.client)
    if not relay_state.check_rate_limit(client_ip, nid):
        raise HTTPException(status_code=429, detail="失败次数过多，请 5 分钟后再试")

    if not relay_state.verify_login(nid, body.current_password):
        relay_state.record_failed_login(client_ip, nid)
        raise HTTPException(status_code=401, detail="当前访问密码错误")

    new_pw = body.new_password.strip()
    if len(new_pw) < 6 or len(new_pw) > 128:
        raise HTTPException(status_code=400, detail="新密码长度需在 6~128 位之间（不能全为空格）")

    relay_state.clear_failed_logins(client_ip, nid)
    try:
        pw_ts = relay_state.change_access_password(nid, new_pw)
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"修改密码失败：{exc}") from exc

    # Re-issue a fresh session cookie for THIS browser (while invalidating all older cookies on other devices!)
    fresh_token = relay_state.sign_session_token(nid, issued_at=pw_ts + 1)
    prefix = _url_prefix(request)
    cookie_path = f"{prefix}/" if prefix else "/"
    resp = JSONResponse({"ok": True, "node_id": nid, "detail": "连接密码已更新（其他旧设备需用新密码重新登录）"})
    resp.set_cookie(
        key=COOKIE_NAME,
        value=fresh_token,
        max_age=relay_state.cookie_ttl_sec,
        httponly=True,
        samesite="lax",
        secure=_is_https_request(request),
        path=cookie_path,
    )
    return resp


@app.post("/api/auth/logout")
async def api_logout(request: Request):
    prefix = _url_prefix(request)
    cookie_path = f"{prefix}/" if prefix else "/"
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(key=COOKIE_NAME, path=cookie_path)
    return resp


@app.get("/api/auth/me")
async def api_auth_me(request: Request):
    nid = _get_authed_node(request)
    if not nid:
        return {"authenticated": False, "remote_mode": True}
    tunnel = relay_state.tunnels.get(nid)
    is_admin = relay_state.is_admin(nid)
    payload: dict[str, Any] = {
        "authenticated": True,
        "remote_mode": True,
        "node_id": nid,
        "node_online": tunnel is not None,
        "hostname": tunnel.hostname if tunnel else "",
        "is_admin": is_admin,
    }
    if is_admin:
        payload["pending_registrations"] = relay_state.count_pending_registrations()
    return payload


@app.get("/admin")
async def relay_admin_page(request: Request):
    nid = _get_authed_node(request)
    if not nid:
        return RedirectResponse(url=f"{_url_prefix(request)}/login?next=admin", status_code=302)
    if not relay_state.is_admin(nid):
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><title>无权访问</title>"
            "<body style='font-family:sans-serif;background:#0f1117;color:#e5e7eb;display:grid;place-items:center;min-height:100vh;margin:0'>"
            "<div style='text-align:center;max-width:420px;padding:28px;border:1px solid #2b3040;border-radius:14px;background:#171a23'>"
            "<h2 style='margin:0 0 10px'>403 · 仅管理员可访问</h2>"
            "<p style='color:#9ca3af;font-size:14px;line-height:1.6'>当前登录节点不是中继管理员节点。</p>"
            "<a href='./' style='color:#f2a93b;text-decoration:none'>← 返回指挥台</a></div></body></html>",
            status_code=403,
        )
    admin_file = WEB_DIR / "relay_admin.html"
    if admin_file.exists():
        return FileResponse(str(admin_file))
    return HTMLResponse("<h1>Swarmunity Relay Admin</h1><p>Missing web/relay_admin.html</p>", status_code=500)


@app.get("/api/relay-admin/overview")
async def api_relay_admin_overview(request: Request):
    admin_nid = _require_admin_node(request)
    return relay_state.get_admin_overview(admin_nid)


@app.post("/api/relay-admin/invites")
async def api_relay_admin_create_invite(body: CreateInviteReq, request: Request):
    admin_nid = _require_admin_node(request)
    try:
        item = relay_state.create_invite_code(
            admin_nid,
            note=body.note,
            max_uses=body.max_uses,
            expires_hours=body.expires_hours,
            custom_code=body.custom_code,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "invite": item}


@app.post("/api/relay-admin/invites/{code}/revoke")
async def api_relay_admin_revoke_invite(code: str, request: Request):
    _require_admin_node(request)
    try:
        item = relay_state.revoke_invite_code(code)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"ok": True, "invite": item}


@app.post("/api/relay-admin/requests/{req_id}/approve")
async def api_relay_admin_approve_request(req_id: str, request: Request):
    admin_nid = _require_admin_node(request)
    try:
        res = relay_state.approve_registration(req_id, admin_nid)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except FileExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"审批失败：{exc}") from exc
    return {"ok": True, "request": res}


@app.post("/api/relay-admin/requests/{req_id}/reject")
async def api_relay_admin_reject_request(req_id: str, body: RejectRegistrationReq, request: Request):
    admin_nid = _require_admin_node(request)
    try:
        res = relay_state.reject_registration(
            req_id,
            admin_nid,
            reason=body.reason,
            refund_invite=body.refund_invite,
        )
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "request": res}


@app.delete("/api/relay-admin/nodes/{node_id}")
async def api_relay_admin_delete_node(node_id: str, request: Request):
    admin_nid = _require_admin_node(request)
    try:
        relay_state.delete_node(node_id, admin_nid)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"移除节点失败：{exc}") from exc

    # Disconnect active tunnel if the removed node is currently connected
    tunnel = relay_state.tunnels.pop(node_id.strip(), None)
    if tunnel is not None:
        tunnel.fail_all_pending("节点已被管理员移除")
        try:
            await tunnel.ws.close(code=4003, reason="Node removed by admin")
        except Exception:
            pass
    return {"ok": True, "node_id": node_id.strip()}


# --- Collaborative Session Room Gateway (Strictly Scoped to Single Host work_id) ---


def _require_room_access(token: str, request: Request) -> tuple[str, dict[str, Any]]:
    nid = _require_release_auth(request)
    room = relay_state.get_collab_room(token)
    if room is None:
        raise HTTPException(status_code=410, detail="该协作房间不存在或已切换回普通 Session")
    allowed = room.get("allowed_nodes") or []
    host_nid = str(room.get("host_node_id") or "")
    if allowed and nid != host_nid and nid not in allowed:
        raise HTTPException(status_code=403, detail="当前节点不在该协作房间的允许名单内")
    return nid, room


@app.post("/api/relay-collab/rooms")
async def api_relay_collab_upsert_room(body: RelayCollabRoomReq, request: Request):
    host_nid = _require_release_auth(request)
    try:
        room = relay_state.upsert_collab_room(
            host_nid,
            token=body.token,
            work_id=body.work_id,
            title=body.title,
            allowed_nodes=body.allowed_nodes,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"ok": True, "room": room}


@app.delete("/api/relay-collab/rooms/{token}")
async def api_relay_collab_delete_room(token: str, request: Request):
    host_nid = _require_release_auth(request)
    try:
        deleted = relay_state.delete_collab_room(host_nid, token)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    return {"ok": True, "deleted": deleted}


@app.get("/api/relay-collab/joined")
async def api_relay_collab_joined(request: Request):
    nid = _require_release_auth(request)
    return {"ok": True, "rooms": relay_state.list_joined_collab_rooms(nid)}


@app.delete("/api/relay-collab/joined/{token}")
async def api_relay_collab_remove_joined(token: str, request: Request):
    nid = _require_release_auth(request)
    removed = relay_state.remove_joined_collab_room(nid, token)
    return {"ok": True, "removed": removed}


@app.post("/relay/chatgroup")
def relay_chatgroup(body: dict, request: Request):
    # No browser-supplied author or work_id. Node BFFs authenticate like A2A.
    return relay_state.chatgroups.execute(_require_a2a_node(request), body)


@app.get("/room/{token}")
async def collab_room_page(token: str, request: Request):
    clean_tok = token.strip().lower()
    group = GROUP_TOKEN.fullmatch(clean_tok)
    if not group and not _ROOM_TOKEN_RE.match(clean_tok):
        raise HTTPException(status_code=404, detail="无效的协作房间链接")
    nid = _get_authed_node(request)
    if not nid:
        return RedirectResponse(url=f"{_url_prefix(request)}/login?next=room/{clean_tok}", status_code=302)
    if group:
        # Use the visitor's own node shell and picker. Never proxy to the host's session.
        await asyncio.to_thread(relay_state.chatgroups.execute, nid, {"op": "state", "room": clean_tok})
        return RedirectResponse(url=f"{_url_prefix(request)}/?chatgroup={clean_tok}", status_code=302)
    room = relay_state.get_collab_room(clean_tok)
    if room is None and relay_state.mesh.enabled:
        hint_relay = str(request.query_params.get("relay") or "").strip().lower() or relay_state.get_joined_collab_relay_hint(nid, clean_tok)
        peer = relay_state.mesh.resolve_collab_room_peer(clean_tok, hint_relay=hint_relay)
        if peer is not None:
            try:
                r = await relay_state.mesh.send_s2s_request(
                    peer,
                    "GET",
                    f"/s2s/collab/room/{quote(clean_tok, safe='')}/meta",
                    query=f"visitor={quote(nid, safe='')}",
                    timeout=10.0,
                )
                if r.status_code == 200:
                    meta_room = (r.json() or {}).get("room")
                    if isinstance(meta_room, dict):
                        room = meta_room
                elif r.status_code == 403:
                    return HTMLResponse(
                        "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><title>无权进入</title>"
                        "<body style='font-family:sans-serif;background:#0f1117;color:#e5e7eb;display:grid;place-items:center;min-height:100vh;margin:0'>"
                        "<div style='text-align:center;max-width:420px;padding:28px;border:1px solid #2b3040;border-radius:14px;background:#171a23'>"
                        "<h2 style='margin:0 0 10px'>403 · 无权进入该协作房间</h2>"
                        "<p style='color:#9ca3af;font-size:14px;line-height:1.6'>当前节点未在房主设置的允许名单中。</p>"
                        "<a href='../' style='color:#f2a93b;text-decoration:none'>← 返回我的指挥台</a></div></body></html>",
                        status_code=403,
                    )
            except Exception:
                pass
    if room is None:
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><title>协作已结束</title>"
            "<body style='font-family:sans-serif;background:#0f1117;color:#e5e7eb;display:grid;place-items:center;min-height:100vh;margin:0'>"
            "<div style='text-align:center;max-width:420px;padding:28px;border:1px solid #2b3040;border-radius:14px;background:#171a23'>"
            "<h2 style='margin:0 0 10px'>👤 协作已结束</h2>"
            "<p style='color:#9ca3af;font-size:14px;line-height:1.6'>房主已将该会话切换回普通 Session，或房间链接已失效。</p>"
            "<a href='../' style='color:#f2a93b;text-decoration:none'>← 返回我的指挥台</a></div></body></html>",
            status_code=410,
        )
    allowed = room.get("allowed_nodes") or []
    host_nid = str(room.get("host_node_id") or "")
    if allowed and nid != host_nid and nid not in allowed:
        return HTMLResponse(
            "<!DOCTYPE html><html lang='zh-CN'><meta charset='utf-8'><title>无权进入</title>"
            "<body style='font-family:sans-serif;background:#0f1117;color:#e5e7eb;display:grid;place-items:center;min-height:100vh;margin:0'>"
            "<div style='text-align:center;max-width:420px;padding:28px;border:1px solid #2b3040;border-radius:14px;background:#171a23'>"
            "<h2 style='margin:0 0 10px'>403 · 无权进入该协作房间</h2>"
            "<p style='color:#9ca3af;font-size:14px;line-height:1.6'>当前节点未在房主设置的允许名单中。</p>"
            "<a href='../' style='color:#f2a93b;text-decoration:none'>← 返回我的指挥台</a></div></body></html>",
            status_code=403,
        )
    relay_state.record_joined_collab_room(nid, room)
    if nid in relay_state.tunnels:
        # Visitor's own node is online: open inside native Swarmunity UI (reusing standard mobile/desktop session view)
        return RedirectResponse(url=f"{_url_prefix(request)}/?collab_room={clean_tok}", status_code=302)
    room_file = WEB_DIR / "collab_room.html"
    if room_file.exists():
        return FileResponse(str(room_file))
    return HTMLResponse("<h1>Swarmunity Collab Room</h1><p>Missing web/collab_room.html</p>", status_code=500)


@app.get("/api/room/{token}/state")
async def api_room_state(token: str, request: Request, limit: int = 80):
    nid = _require_release_auth(request)
    room = relay_state.get_collab_room(token)
    if room is None:
        if relay_state.mesh.enabled:
            hint_relay = str(request.query_params.get("relay") or "").strip().lower() or relay_state.get_joined_collab_relay_hint(nid, token)
            peer = relay_state.mesh.resolve_collab_room_peer(token, hint_relay=hint_relay)
            if peer is not None:
                lim = max(10, min(int(limit or 80), 200))
                try:
                    resp = await relay_state.mesh.send_s2s_request(
                        peer,
                        "GET",
                        f"/s2s/collab/room/{quote(token.strip().lower(), safe='')}/state",
                        query=f"visitor={quote(nid, safe='')}&limit={lim}",
                        timeout=25.0,
                    )
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"连接房主中继「{peer.relay_id}」失败：{str(exc)[:160]}") from exc
                if resp.status_code >= 400:
                    try:
                        detail = str(resp.json().get("detail") or resp.text[:200])
                    except Exception:
                        detail = resp.text[:200]
                    raise HTTPException(status_code=resp.status_code, detail=detail)
                data = resp.json()
                host_nid, _ = parse_address(str(data.get("host_node") or ""))
                relay_state.record_joined_collab_room(
                    nid,
                    {
                        "token": token.strip().lower(),
                        "host_node_id": host_nid or str(data.get("host_node") or ""),
                        "host_relay_id": peer.relay_id,
                        "work_id": str(data.get("work_id") or ""),
                        "title": str(data.get("title") or ""),
                    },
                    live_title=str(data.get("title") or ""),
                )
                return data
        raise HTTPException(status_code=410, detail="该协作房间不存在或已切换回普通 Session")
    allowed = room.get("allowed_nodes") or []
    host_nid = str(room["host_node_id"])
    if allowed and nid != host_nid and nid not in allowed:
        raise HTTPException(status_code=403, detail="当前节点不在该协作房间的允许名单内")
    wid = str(room["work_id"])
    if host_nid not in relay_state.tunnels:
        raise HTTPException(status_code=503, detail=f"房主主机「{host_nid}」当前离线，请稍后再试")
    status, _rheaders, body = await _forward_http_via_tunnel(
        host_nid,
        "GET",
        f"/api/collab/room/{wid}/state",
        query=f"limit={max(10, min(int(limit or 80), 200))}",
        timeout=20.0,
    )
    if status >= 400:
        try:
            detail = json.loads(body.decode("utf-8", errors="replace")).get("detail") or body.decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = body.decode("utf-8", errors="replace")[:200]
        if status == 410:
            # Room was switched back to solo on host -> prune stale relay entry cleanly
            try:
                relay_state.delete_collab_room(host_nid, token)
            except Exception:
                pass
        raise HTTPException(status_code=status, detail=detail)
    data = json.loads(body.decode("utf-8", errors="replace"))
    relay_state.record_joined_collab_room(nid, room, live_title=str(data.get("title") or ""))
    data["visitor_node"] = nid
    data["host_node"] = host_nid
    data["is_host"] = nid == host_nid
    return data


@app.post("/api/room/{token}/send")
async def api_room_send(token: str, body_req: RelayRoomSendReq, request: Request):
    nid = _require_release_auth(request)
    room = relay_state.get_collab_room(token)
    if room is None:
        if relay_state.mesh.enabled:
            hint_relay = str(request.query_params.get("relay") or "").strip().lower() or relay_state.get_joined_collab_relay_hint(nid, token)
            peer = relay_state.mesh.resolve_collab_room_peer(token, hint_relay=hint_relay)
            if peer is not None:
                s2s_body = json.dumps(
                    {
                        "prompt": body_req.prompt.strip(),
                        "sender": (body_req.sender.strip() or nid)[:48],
                        "visitor_node": nid,
                    },
                    ensure_ascii=False,
                ).encode("utf-8")
                try:
                    resp = await relay_state.mesh.send_s2s_request(
                        peer,
                        "POST",
                        f"/s2s/collab/room/{quote(token.strip().lower(), safe='')}/send",
                        body=s2s_body,
                        content_type="application/json",
                        timeout=30.0,
                    )
                except Exception as exc:
                    raise HTTPException(status_code=502, detail=f"连接房主中继「{peer.relay_id}」失败：{str(exc)[:160]}") from exc
                if resp.status_code >= 400:
                    try:
                        detail = str(resp.json().get("detail") or resp.text[:200])
                    except Exception:
                        detail = resp.text[:200]
                    raise HTTPException(status_code=resp.status_code, detail=detail)
                return resp.json()
        raise HTTPException(status_code=410, detail="该协作房间不存在或已切换回普通 Session")
    allowed = room.get("allowed_nodes") or []
    host_nid = str(room["host_node_id"])
    if allowed and nid != host_nid and nid not in allowed:
        raise HTTPException(status_code=403, detail="当前节点不在该协作房间的允许名单内")
    wid = str(room["work_id"])
    if host_nid not in relay_state.tunnels:
        raise HTTPException(status_code=503, detail=f"房主主机「{host_nid}」当前离线")
    fwd_payload = json.dumps(
        {
            "prompt": body_req.prompt.strip(),
            "sender": (body_req.sender.strip() or nid)[:48],
            "sender_node": nid,
            "images": [],
        },
        ensure_ascii=False,
    ).encode("utf-8")
    status, _rheaders, body = await _forward_http_via_tunnel(
        host_nid,
        "POST",
        f"/api/collab/room/{wid}/send",
        headers={"content-type": "application/json"},
        body=fwd_payload,
        timeout=30.0,
    )
    if status >= 400:
        try:
            detail = json.loads(body.decode("utf-8", errors="replace")).get("detail") or body.decode("utf-8", errors="replace")[:200]
        except Exception:
            detail = body.decode("utf-8", errors="replace")[:200]
        raise HTTPException(status_code=status, detail=detail)
    return json.loads(body.decode("utf-8", errors="replace"))


def _resolve_local_web_file(subpath: str) -> Path | None:
    if not WEB_DIR.exists():
        return None
    clean = subpath.lstrip("/")
    if not clean:
        return None
    try:
        base = WEB_DIR.resolve()
        target = (base / clean).resolve()
        if not target.is_relative_to(base) or not target.is_file():
            return None
        return target
    except Exception:
        return None


async def _refresh_node_index_bg(node_id: str) -> None:
    if node_id in relay_state.index_refreshing:
        return
    relay_state.index_refreshing.add(node_id)
    try:
        if node_id in relay_state.tunnels:
            status, rheaders, body = await _forward_http_via_tunnel(node_id, "GET", "/", timeout=15.0)
            if status == 200 and body:
                ctype = rheaders.get("content-type") or "text/html; charset=utf-8"
                relay_state.put_cached_index(node_id, ctype, body)
    except Exception:
        pass
    finally:
        relay_state.index_refreshing.discard(node_id)


@app.get("/")
async def index(request: Request):
    nid = _get_authed_node(request)
    if not nid:
        return RedirectResponse(url=f"{_url_prefix(request)}/login", status_code=302)
    # Serve the logged-in node's own web/index.html over the tunnel so each node's
    # frontend and backend are ALWAYS 100% version-matched (no cross-node drift!).
    # Use a short-TTL SWR cache (fresh 10s, SWR up to 120s, cleared on bridge reconnect)
    # to eliminate a full blocking WSS round-trip on every remote page open.
    if nid in relay_state.tunnels:
        bypass_cache = request.query_params.get("safe") == "1" or request.query_params.get("fresh") == "1"
        if not bypass_cache:
            cached_idx = relay_state.get_cached_index(nid)
            if cached_idx is not None:
                c_ctype, c_body, fetched_at = cached_idx
                age = time.monotonic() - fetched_at
                if age < 120.0:
                    if age >= 10.0:
                        asyncio.create_task(_refresh_node_index_bg(nid))
                    return Response(
                        content=c_body,
                        status_code=200,
                        media_type=c_ctype,
                        headers={
                            "Cache-Control": "no-store, no-cache, must-revalidate",
                            "Pragma": "no-cache",
                            "X-Zhongling-Frontend-Source": f"node-cache:{nid}",
                        },
                    )
        try:
            q = request.url.query or ""
            status, rheaders, body = await _forward_http_via_tunnel(nid, "GET", "/", query=q, timeout=15.0)
            if status == 200 and body:
                ctype = rheaders.get("content-type") or "text/html; charset=utf-8"
                if not bypass_cache:
                    relay_state.put_cached_index(nid, ctype, body)
                return Response(
                    content=body,
                    status_code=200,
                    media_type=ctype,
                    headers={
                        "Cache-Control": "no-store, no-cache, must-revalidate",
                        "Pragma": "no-cache",
                        "X-Zhongling-Frontend-Source": f"node:{nid}",
                    },
                )
        except Exception:
            pass
    # Graceful fallback when the node is currently offline
    index_file = WEB_DIR / "index.html"
    if not index_file.exists():
        raise HTTPException(status_code=404, detail="Web UI not found")
    return FileResponse(str(index_file), headers={"X-Zhongling-Frontend-Source": "relay-fallback"})


@app.api_route("/static/{subpath:path}", methods=["GET", "HEAD"])
async def serve_static(subpath: str, request: Request):
    clean = subpath.lstrip("/")
    nid = _get_authed_node(request)
    is_hashed_dist = clean.startswith("dist/")

    # Authenticated requests pull static assets from the logged-in node itself so
    # each node serves its own Vite bundle & assets without version mismatch.
    if nid and nid in relay_state.tunnels and clean:
        if is_hashed_dist:
            cached = relay_state.get_cached_dist(nid, clean)
            if cached is not None:
                ctype, data = cached
                headers = {
                    "Cache-Control": "public, max-age=31536000, immutable",
                    "X-Zhongling-Frontend-Source": f"node-cache:{nid}",
                }
                if request.method == "HEAD":
                    headers["Content-Length"] = str(len(data))
                    return Response(status_code=200, media_type=ctype, headers=headers)
                return Response(content=data, status_code=200, media_type=ctype, headers=headers)
        try:
            fwd_method = "GET" if is_hashed_dist else request.method
            status, rheaders, body = await _forward_http_via_tunnel(
                nid,
                fwd_method,
                f"/static/{clean}",
                query=request.url.query or "",
                timeout=20.0,
            )
            if status == 200:
                ctype = (
                    rheaders.get("content-type")
                    or mimetypes.guess_type(clean)[0]
                    or "application/octet-stream"
                )
                out_headers: dict[str, str] = {"X-Zhongling-Frontend-Source": f"node:{nid}"}
                if is_hashed_dist:
                    relay_state.put_cached_dist(nid, clean, ctype, body)
                    out_headers["Cache-Control"] = "public, max-age=31536000, immutable"
                elif rheaders.get("cache-control"):
                    out_headers["Cache-Control"] = rheaders["cache-control"]
                if request.method == "HEAD":
                    out_headers["Content-Length"] = str(len(body) if body else rheaders.get("content-length", "0"))
                    return Response(status_code=200, media_type=ctype, headers=out_headers)
                return Response(content=body, status_code=200, media_type=ctype, headers=out_headers)
        except Exception:
            pass

    # Unauthenticated (login page) or offline fallback: serve from relay's local WEB_DIR
    local_file = _resolve_local_web_file(clean)
    if local_file is None:
        raise HTTPException(status_code=404, detail="Static file not found")
    return FileResponse(str(local_file), headers={"X-Zhongling-Frontend-Source": "relay-local"})


# --- Outbound Reverse WebSocket Tunnel from Home PC (`zhongling.bridge`) ---


@app.websocket("/tunnel/ws")
async def tunnel_websocket(ws: WebSocket):
    client_ip = _get_client_ip(ws.headers, ws.client)
    if not relay_state.check_tunnel_ip_flood(client_ip) or relay_state.pending_ws_handshakes >= 16:
        await ws.close(code=4029, reason="Too many failed attempts or handshakes")
        return

    await ws.accept()
    relay_state.pending_ws_handshakes += 1
    handshake_released = False
    node_id = ""
    tunnel: _NodeTunnel | None = None
    ping_task: asyncio.Task[None] | None = None

    try:
        # Step 1: Expect auth frame within 10s
        raw_first = await asyncio.wait_for(ws.receive_text(), timeout=10.0)
        first = json.loads(raw_first)
        if first.get("type") != "auth":
            relay_state.record_failed_tunnel(client_ip, "")
            await ws.close(code=4000, reason="Expected auth frame")
            return
        node_id = str(first.get("node_id") or "").strip()
        secret = str(first.get("secret") or "")
        hostname = str(first.get("hostname") or "")

        if not relay_state.check_tunnel_rate_limit(client_ip, node_id):
            await ws.send_text(json.dumps({"type": "auth_error", "detail": "隧道鉴权失败次数过多，请 5 分钟后再试"}))
            await ws.close(code=4029, reason="Too many failed attempts")
            return

        if not node_id or not relay_state.verify_tunnel(node_id, secret):
            relay_state.record_failed_tunnel(client_ip, node_id)
            await ws.send_text(json.dumps({"type": "auth_error", "detail": "识别码或隧道密钥错误"}))
            await ws.close(code=4001, reason="Unauthorized")
            return

        relay_state.clear_failed_tunnel(client_ip, node_id)
        relay_state.pending_ws_handshakes = max(0, relay_state.pending_ws_handshakes - 1)
        handshake_released = True

        # Replace any stale tunnel for the same node_id
        prev = relay_state.tunnels.get(node_id)
        if prev is not None:
            prev.fail_all_pending("新桥接连接已接管")
            try:
                await prev.ws.close(code=4002, reason="Superseded by new connection")
            except Exception:
                pass

        raw_caps = first.get("capabilities")
        bridge_caps = {str(x) for x in raw_caps if isinstance(x, str)} if isinstance(raw_caps, list) else set()
        tunnel = _NodeTunnel(node_id=node_id, ws=ws, hostname=hostname, capabilities=bridge_caps)
        relay_state.tunnels[node_id] = tunnel
        relay_state.clear_node_dist_cache(node_id)
        relay_state.mesh.notify_dirty()
        await tunnel.send_json(
            {
                "type": "auth_ok",
                "node_id": node_id,
                "server_version": __version__,
                "capabilities": list(TUNNEL_CAPABILITIES),
            }
        )

        # Flush any queued offline A2A messages immediately upon bridge reconnect
        for pending_env in relay_state.get_a2a_inbox(node_id):
            try:
                await tunnel.send_json({"type": "a2a_deliver", "envelope": pending_env})
            except Exception:
                break

        async def _heartbeat() -> None:
            while True:
                await asyncio.sleep(20.0)
                await tunnel.send_json({"type": "ping", "ts": time.time()})

        ping_task = asyncio.create_task(_heartbeat())

        # Step 2: Receive responses (JSON text OR zero-base64 Binary Frames) & SSE chunks from home PC bridge
        while True:
            event = await ws.receive()
            etype = event.get("type")
            if etype == "websocket.disconnect":
                break
            tunnel.last_seen = time.time()

            raw_bytes = event.get("bytes")
            if raw_bytes is not None:
                try:
                    hdr, payload = unpack_binary_frame(raw_bytes)
                except Exception:
                    continue
                btype = hdr.get("type")
                req_id = str(hdr.get("id") or "")
                if btype == "http_resp_bin":
                    fut = tunnel.pending_http.pop(req_id, None)
                    if fut and not fut.done():
                        fut.set_result({**hdr, "body_bytes": payload, "_proto": "bin"})
                elif btype == "http_stream_chunk":
                    st_pair = tunnel.pending_streams.get(req_id)
                    if st_pair is not None and payload:
                        _, chunk_q = st_pair
                        await chunk_q.put(payload)
                continue

            raw = event.get("text")
            if raw is None:
                continue
            msg = json.loads(raw)
            mtype = msg.get("type")

            if mtype == "pong":
                continue
            if mtype == "ping":
                await tunnel.send_json({"type": "pong", "ts": msg.get("ts")})
                continue
            if mtype == "a2a_ack":
                raw_ids = msg.get("ids")
                if isinstance(raw_ids, list):
                    relay_state.ack_a2a_messages(node_id, [str(x) for x in raw_ids])
                continue
            if mtype == "http_resp":
                req_id = str(msg.get("id") or "")
                fut = tunnel.pending_http.pop(req_id, None)
                if fut and not fut.done():
                    fut.set_result(msg)
                continue
            if mtype == "http_stream_start":
                req_id = str(msg.get("id") or "")
                st_pair = tunnel.pending_streams.get(req_id)
                if st_pair is not None:
                    start_fut, _ = st_pair
                    if not start_fut.done():
                        start_fut.set_result(msg)
                continue
            if mtype == "http_stream_end":
                req_id = str(msg.get("id") or "")
                st_pair = tunnel.pending_streams.get(req_id)
                if st_pair is not None:
                    start_fut, chunk_q = st_pair
                    if not start_fut.done():
                        start_fut.set_exception(RuntimeError(str(msg.get("error") or "流式响应异常结束")))
                    await chunk_q.put(None)
                continue
            if mtype == "sse_chunk":
                sid = str(msg.get("id") or "")
                q = tunnel.sse_queues.get(sid)
                if q is not None:
                    gz_b64 = msg.get("data_gz_b64")
                    if gz_b64:
                        try:
                            chunk = gzip.decompress(base64.b64decode(str(gz_b64))).decode("utf-8", errors="replace")
                        except Exception:
                            chunk = str(msg.get("data") or "")
                    else:
                        chunk = str(msg.get("data") or "")
                    if q.full():
                        try:
                            q.get_nowait()
                        except asyncio.QueueEmpty:
                            pass
                    await q.put(chunk)
                continue
            if mtype == "sse_end":
                sid = str(msg.get("id") or "")
                q = tunnel.sse_queues.get(sid)
                if q is not None:
                    try:
                        q.put_nowait(None)
                    except Exception:
                        pass
                continue
    except (WebSocketDisconnect, asyncio.TimeoutError, Exception):
        pass
    finally:
        if not handshake_released:
            relay_state.pending_ws_handshakes = max(0, relay_state.pending_ws_handshakes - 1)
        if ping_task:
            ping_task.cancel()
        if tunnel is not None and relay_state.tunnels.get(node_id) is tunnel:
            relay_state.tunnels.pop(node_id, None)
            tunnel.fail_all_pending("本机 Swarmunity 桥接已断开")
            relay_state.mesh.notify_dirty()


# --- Tunnel-Proxied Health, Safe Remote Overrides, SSE, and Generic /api/* ---


async def _forward_http_via_tunnel(
    node_id: str,
    method: str,
    path: str,
    query: str = "",
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    timeout: float = 180.0,
) -> tuple[int, dict[str, str], bytes]:
    tunnel = relay_state.tunnels.get(node_id)
    if tunnel is None:
        raise HTTPException(
            status_code=503,
            detail=f"主机「{node_id}」当前未在线，请确认对应电脑的 Swarmunity 桥接（start-bridge.bat 或 run.py）已启动",
        )

    req_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    tunnel.pending_http[req_id] = fut

    t0 = time.perf_counter()
    try:
        await tunnel.send_json(
            {
                "type": "http_req",
                "id": req_id,
                "method": method,
                "path": path,
                "query": query,
                "headers": headers or {},
                "body_b64": base64.b64encode(body).decode("ascii") if body else "",
            }
        )
        resp_msg = await asyncio.wait_for(fut, timeout=timeout)
    except asyncio.TimeoutError:
        tunnel.pending_http.pop(req_id, None)
        raise HTTPException(status_code=504, detail="等待家里主机响应超时")
    except HTTPException:
        raise
    except Exception as exc:
        tunnel.pending_http.pop(req_id, None)
        raise HTTPException(status_code=502, detail=f"中转请求失败：{exc}") from exc

    tunnel_ms = (time.perf_counter() - t0) * 1000.0
    status = int(resp_msg.get("status") or 502)
    resp_headers = dict(resp_msg.get("headers") or {})
    if "body_bytes" in resp_msg and isinstance(resp_msg.get("body_bytes"), (bytes, bytearray)):
        resp_body = bytes(resp_msg["body_bytes"])
        proto_tag = "bin"
    else:
        raw_b64 = resp_msg.get("body_b64") or ""
        resp_body = base64.b64decode(raw_b64) if raw_b64 else b""
        proto_tag = "json"
    if resp_body and resp_msg.get("body_gz"):
        try:
            resp_body = gzip.decompress(resp_body)
            proto_tag = f"{proto_tag}-gz"
        except Exception:
            pass
    timing_metrics: list[tuple[str, float | None, str]] = []
    if resp_msg.get("local_ms") is not None:
        try:
            timing_metrics.append(("local", float(resp_msg["local_ms"]), "3721"))
        except (TypeError, ValueError):
            pass
    timing_metrics.append(("tunnel", tunnel_ms, proto_tag))
    existing_st = resp_headers.get("server-timing")
    st_str = format_server_timing(timing_metrics)
    resp_headers["server-timing"] = f"{existing_st}, {st_str}" if existing_st else st_str
    return status, resp_headers, resp_body


async def _forward_http_stream_via_tunnel(
    node_id: str,
    method: str,
    path: str,
    query: str = "",
    headers: dict[str, str] | None = None,
    *,
    request: Request | None = None,
    cache_key: tuple[str, str, str, str] | None = None,
    start_timeout: float = 45.0,
    chunk_timeout: float = 60.0,
) -> tuple[int, dict[str, str], Any]:
    """Stream a response chunk-by-chunk over WebSocket Binary Frames (zero base64, instant TTFB)."""
    tunnel = relay_state.tunnels.get(node_id)
    if tunnel is None:
        raise HTTPException(
            status_code=503,
            detail=f"主机「{node_id}」当前未在线，请确认对应电脑的 Swarmunity 桥接（start-bridge.bat 或 run.py）已启动",
        )

    req_id = uuid.uuid4().hex[:12]
    loop = asyncio.get_running_loop()
    start_fut: asyncio.Future[dict[str, Any]] = loop.create_future()
    chunk_q: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=64)
    tunnel.pending_streams[req_id] = (start_fut, chunk_q)
    t0 = time.perf_counter()

    try:
        await tunnel.send_json(
            {
                "type": "http_req",
                "id": req_id,
                "method": method,
                "path": path,
                "query": query,
                "headers": headers or {},
                "body_b64": "",
                "stream": True,
            }
        )
        start_msg = await asyncio.wait_for(start_fut, timeout=start_timeout)
    except asyncio.TimeoutError:
        tunnel.pending_streams.pop(req_id, None)
        try:
            await tunnel.send_json({"type": "http_stream_cancel", "id": req_id})
        except Exception:
            pass
        raise HTTPException(status_code=504, detail="等待家里主机流式响应超时")
    except HTTPException:
        tunnel.pending_streams.pop(req_id, None)
        raise
    except Exception as exc:
        tunnel.pending_streams.pop(req_id, None)
        raise HTTPException(status_code=502, detail=f"中转流式请求失败：{exc}") from exc

    ttfb_ms = (time.perf_counter() - t0) * 1000.0
    status = int(start_msg.get("status") or 502)
    resp_headers = dict(start_msg.get("headers") or {})
    timing_metrics: list[tuple[str, float | None, str]] = []
    if start_msg.get("local_ms") is not None:
        try:
            timing_metrics.append(("local", float(start_msg["local_ms"]), "3721"))
        except (TypeError, ValueError):
            pass
    timing_metrics.append(("tunnel_ttfb", ttfb_ms, "bin-stream"))
    existing_st = resp_headers.get("server-timing")
    st_str = format_server_timing(timing_metrics)
    resp_headers["server-timing"] = f"{existing_st}, {st_str}" if existing_st else st_str

    max_cache_entry = relay_state.media_cache.max_entry_bytes
    try:
        declared_len = int(resp_headers.get("content-length") or 0)
    except (TypeError, ValueError):
        declared_len = 0
    should_capture = (
        cache_key is not None
        and status in (200, 206)
        and relay_state.media_cache.max_bytes > 0
        and (declared_len == 0 or declared_len <= max_cache_entry)
    )

    async def _stream_iter():
        captured = bytearray() if should_capture else None
        completed = False
        cancelled = False
        try:
            while True:
                if request is not None and await request.is_disconnected():
                    cancelled = True
                    break
                try:
                    chunk = await asyncio.wait_for(chunk_q.get(), timeout=chunk_timeout)
                except asyncio.TimeoutError:
                    cancelled = True
                    break
                if chunk is None:
                    completed = True
                    break
                if captured is not None:
                    if len(captured) + len(chunk) <= max_cache_entry:
                        captured.extend(chunk)
                    else:
                        captured = None
                yield chunk
        finally:
            tunnel.pending_streams.pop(req_id, None)
            if cancelled or not completed:
                try:
                    await tunnel.send_json({"type": "http_stream_cancel", "id": req_id})
                except Exception:
                    pass
            elif completed and captured is not None and len(captured) > 0 and cache_key is not None:
                c_nid, c_path, c_query, c_range = cache_key
                relay_state.media_cache.put(
                    c_nid, c_path, c_query, c_range, status, resp_headers, bytes(captured)
                )

    return status, resp_headers, _stream_iter()


@app.get("/api/health")
async def relayed_health(request: Request):
    nid = _require_authed_node(request)
    tunnel = relay_state.tunnels.get(nid)
    if tunnel is None:
        return {
            "status": "degraded",
            "role": "relay_server",
            "remote_mode": True,
            "node_id": nid,
            "node_online": False,
            "daemon_ok": False,
            "version": __version__,
        }
    try:
        status, _, raw = await _forward_http_via_tunnel(nid, "GET", "/api/health", timeout=8.0)
        data = json.loads(raw.decode("utf-8")) if (status == 200 and raw) else {}
    except Exception:
        data = {}
    return {
        **data,
        "status": "ok",
        "role": "relay_server",
        "remote_mode": True,
        "node_id": nid,
        "node_online": True,
        "hostname": tunnel.hostname,
    }


@app.post("/api/ui/reload")
async def remote_ui_reload(request: Request):
    """In remote mode, never kill the home PC's UI server—just tell the browser to refresh."""
    _require_authed_node(request)
    return {"ok": True, "reloading": False, "remote_mode": True}


@app.post("/api/local/open")
async def remote_local_open(request: Request):
    """In remote mode, don't pop GUI windows on the unattended home PC—return path for clipboard copy."""
    _require_authed_node(request)
    try:
        body = await request.json()
    except Exception:
        body = {}
    url = str(body.get("url") or "").strip()
    name = url.split("/")[-1].split("\\")[-1].split("#")[0] or url
    return {"ok": True, "action": "remote_copy", "path": url, "name": name}


@app.get("/api/events")
async def relayed_sse(request: Request):
    nid = _require_authed_node(request)

    async def gen():
        stream_id = uuid.uuid4().hex[:10]
        last_keepalive = time.monotonic()
        active_tunnel: _NodeTunnel | None = None
        queue: asyncio.Queue[str | None] | None = None

        try:
            while True:
                if await request.is_disconnected():
                    break

                tunnel = relay_state.tunnels.get(nid)
                if tunnel is None:
                    if active_tunnel is not None:
                        active_tunnel = None
                        queue = None
                    yield f"event: daemon_status\ndata: {json.dumps({'alive': False, 'remote_offline': True, 'node_id': nid}, ensure_ascii=False)}\n\n"
                    await asyncio.sleep(2.5)
                    continue

                if tunnel is not active_tunnel or queue is None:
                    active_tunnel = tunnel
                    queue = asyncio.Queue(maxsize=32)
                    stream_id = uuid.uuid4().hex[:10]
                    tunnel.sse_queues[stream_id] = queue
                    try:
                        sse_open_msg: dict[str, Any] = {"type": "sse_open", "id": stream_id}
                        if request.url.query:
                            sse_open_msg["query"] = request.url.query
                        await tunnel.send_json(sse_open_msg)
                    except Exception:
                        active_tunnel = None
                        queue = None
                        await asyncio.sleep(1.5)
                        continue

                try:
                    chunk = await asyncio.wait_for(queue.get(), timeout=1.0)
                    if chunk is None:
                        # Tunnel dropped or local SSE closed; loop to reconnect
                        active_tunnel = None
                        queue = None
                        continue
                    last_keepalive = time.monotonic()
                    yield chunk
                except asyncio.TimeoutError:
                    now = time.monotonic()
                    if now - last_keepalive >= 15.0:
                        last_keepalive = now
                        yield ": keepalive\n\n"
        except asyncio.CancelledError:
            pass
        finally:
            if active_tunnel is not None:
                active_tunnel.sse_queues.pop(stream_id, None)
                try:
                    await active_tunnel.send_json({"type": "sse_close", "id": stream_id})
                except Exception:
                    pass

    return StreamingResponse(
        gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "Connection": "keep-alive", "X-Accel-Buffering": "no"},
    )


RELAY_STREAM_THRESHOLD_BYTES = 16 * 1024 * 1024  # Legacy bridge fallback (>16MB Range chunks)
RELAY_STREAM_CHUNK_BYTES = 2 * 1024 * 1024

_RELAY_PASSTHROUGH_HEADERS = (
    "content-type",
    "content-disposition",
    "accept-ranges",
    "content-range",
    "cache-control",
    "etag",
    "last-modified",
    "server-timing",
    "x-swarmunity-preview",
    "x-swarmunity-media-cache",
)


def _is_cacheable_media_request(method: str, path: str, query: str) -> bool:
    if method not in ("GET", "HEAD"):
        return False
    if not path.startswith(("media/render", "media/diff", "media/raw")):
        return False
    q_low = (query or "").lower()
    if "download=1" in q_low or "download=true" in q_low:
        return False
    return True


@app.api_route("/api/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE"])
async def relay_api_proxy(request: Request, path: str):
    nid = _require_authed_node(request)
    t_req0 = time.perf_counter()
    body = await request.body() if request.method not in ("GET", "HEAD") else b""
    fwd_headers: dict[str, str] = {}
    for hname in ("content-type", "range", "if-range", "if-none-match", "if-modified-since"):
        if hname in request.headers:
            fwd_headers[hname] = request.headers[hname]

    req_path = request.url.path
    req_query = request.url.query
    range_hdr = fwd_headers.get("range", "")
    cacheable = _is_cacheable_media_request(request.method, path, req_query)

    # 1) Strictly per-node private short-term LRU cache for read-only media previews & Range slices
    if cacheable:
        hit = relay_state.media_cache.get(nid, req_path, req_query, range_hdr)
        if hit is not None:
            c_status, c_headers, c_body, c_etag = hit
            relay_ms = (time.perf_counter() - t_req0) * 1000.0
            inm = (fwd_headers.get("if-none-match") or "").strip()
            if inm and c_etag and inm == c_etag:
                return Response(
                    status_code=304,
                    headers={
                        "ETag": c_etag,
                        "Cache-Control": c_headers.get("cache-control") or "private, max-age=300",
                        "Server-Timing": format_server_timing([("cache", relay_ms, "hit-304")]),
                        "X-Swarmunity-Media-Cache": "hit",
                    },
                )
            out_h: dict[str, str] = {}
            for hname in _RELAY_PASSTHROUGH_HEADERS:
                if hname in c_headers:
                    out_h[hname] = c_headers[hname]
            out_h["content-length"] = str(len(c_body))
            out_h["server-timing"] = format_server_timing([("cache", relay_ms, "hit")])
            out_h["x-swarmunity-media-cache"] = "hit"
            return Response(
                content=b"" if request.method == "HEAD" else c_body,
                status_code=c_status,
                headers=out_h,
            )

    tunnel = relay_state.tunnels.get(nid)
    bridge_supports_stream = bool(tunnel and "http_stream_bin" in tunnel.capabilities)

    # 2) Preferred fast path: WebSocket Binary Frame incremental streaming (zero base64, low TTFB)
    if (
        bridge_supports_stream
        and request.method == "GET"
        and path.startswith(("media/raw", "media/render", "media/diff", "media/site/", "uploads/"))
    ):
        ckey = (nid, req_path, req_query, range_hdr) if cacheable else None
        s_status, s_headers, s_iter = await _forward_http_stream_via_tunnel(
            node_id=nid,
            method="GET",
            path=req_path,
            query=req_query,
            headers=fwd_headers,
            request=request,
            cache_key=ckey,
        )
        out_headers: dict[str, str] = {"X-Accel-Buffering": "no"}
        for hname in _RELAY_PASSTHROUGH_HEADERS:
            if hname in s_headers:
                out_headers[hname] = s_headers[hname]
        if "content-length" in s_headers:
            out_headers["content-length"] = s_headers["content-length"]
        if cacheable and "x-swarmunity-media-cache" not in out_headers:
            out_headers["x-swarmunity-media-cache"] = "miss"
        media_type = out_headers.pop("content-type", None) or "application/octet-stream"
        return StreamingResponse(
            s_iter,
            status_code=s_status,
            media_type=media_type,
            headers=out_headers,
        )

    # 3) Legacy bridge fallback: Range-chunked streaming for >16MB files without Range header
    if (
        request.method == "GET"
        and "range" not in fwd_headers
        and path.startswith(("media/raw", "media/site/", "uploads/"))
    ):
        try:
            h_status, h_headers, _ = await _forward_http_via_tunnel(
                node_id=nid,
                method="HEAD",
                path=req_path,
                query=req_query,
                headers={},
                body=b"",
                timeout=20.0,
            )
            total_size = int(h_headers.get("content-length") or 0)
            accept_ranges = str(h_headers.get("accept-ranges") or "").lower()
        except Exception:
            h_status, h_headers, total_size, accept_ranges = 0, {}, 0, ""

        if h_status == 200 and accept_ranges == "bytes" and total_size > RELAY_STREAM_THRESHOLD_BYTES:
            media_type = h_headers.get("content-type") or "application/octet-stream"
            stream_headers: dict[str, str] = {
                "Content-Length": str(total_size),
                "Accept-Ranges": "bytes",
                "Cache-Control": h_headers.get("cache-control") or "private, max-age=60",
                "X-Accel-Buffering": "no",
            }
            if h_headers.get("content-disposition"):
                stream_headers["Content-Disposition"] = h_headers["content-disposition"]

            async def _range_chunk_stream():
                offset = 0
                while offset < total_size:
                    if await request.is_disconnected():
                        break
                    end = min(offset + RELAY_STREAM_CHUNK_BYTES - 1, total_size - 1)
                    c_status, _, c_body = await _forward_http_via_tunnel(
                        node_id=nid,
                        method="GET",
                        path=req_path,
                        query=req_query,
                        headers={"range": f"bytes={offset}-{end}"},
                        body=b"",
                        timeout=60.0,
                    )
                    if c_status not in (200, 206) or not c_body:
                        break
                    yield c_body
                    offset += len(c_body)

            return StreamingResponse(
                _range_chunk_stream(),
                status_code=200,
                media_type=media_type,
                headers=stream_headers,
            )

    status, resp_headers, resp_body = await _forward_http_via_tunnel(
        node_id=nid,
        method=request.method,
        path=req_path,
        query=req_query,
        headers=fwd_headers,
        body=body,
        timeout=180.0,
    )
    if cacheable and request.method == "GET" and status in (200, 206) and resp_body:
        relay_state.media_cache.put(nid, req_path, req_query, range_hdr, status, resp_headers, resp_body)

    out_headers = {}
    for hname in _RELAY_PASSTHROUGH_HEADERS:
        if hname in resp_headers:
            out_headers[hname] = resp_headers[hname]
    if cacheable and "x-swarmunity-media-cache" not in out_headers:
        out_headers["x-swarmunity-media-cache"] = "miss"
    if request.method == "HEAD" and "content-length" in resp_headers:
        out_headers["content-length"] = resp_headers["content-length"]
    return Response(content=b"" if request.method == "HEAD" else resp_body, status_code=status, headers=out_headers)


def main() -> None:
    parser = argparse.ArgumentParser(description="Swarmunity 公网中转服务 (Swarmunity Relay)")
    parser.add_argument("--host", default="0.0.0.0", help="Bind host (default: 0.0.0.0)")
    parser.add_argument("--port", type=int, default=8721, help="Bind port (default: 8721)")
    parser.add_argument("--node-id", default="", help="Override ZHONGLING_NODE_ID")
    parser.add_argument("--password", default="", help="Override ZHONGLING_ACCESS_PASSWORD")
    parser.add_argument("--tunnel-secret", default="", help="Override ZHONGLING_TUNNEL_SECRET (defaults to password)")
    parser.add_argument("--config", default="", help="Path to relay_server.json")
    parser.add_argument("--mesh-id", default="", help="P2P Relay Mesh ID (override ZHONGLING_MESH_ID)")
    parser.add_argument("--mesh-url", default="", help="Reachable URL of this relay for peers (override ZHONGLING_MESH_URL)")
    parser.add_argument("--mesh-secret", default="", help="Shared cluster secret for P2P LAN/cluster mesh")
    parser.add_argument("--mesh-seed", action="append", default=[], help="Seed peer relay URL (repeatable)")
    parser.add_argument("--mesh-lan", action="store_true", help="Enable authenticated LAN UDP auto-discovery")
    parser.add_argument("--mesh-lan-port", type=int, default=0, help="UDP port for LAN auto-discovery (default: 8722)")
    args = parser.parse_args()

    if args.node_id:
        os.environ["ZHONGLING_NODE_ID"] = args.node_id
    if args.password:
        os.environ["ZHONGLING_ACCESS_PASSWORD"] = args.password
    if args.tunnel_secret:
        os.environ["ZHONGLING_TUNNEL_SECRET"] = args.tunnel_secret
    if args.config:
        os.environ["ZHONGLING_RELAY_SERVER_CONFIG"] = args.config
    if args.mesh_id:
        os.environ["ZHONGLING_MESH_ID"] = args.mesh_id
    if args.mesh_url:
        os.environ["ZHONGLING_MESH_URL"] = args.mesh_url
    if args.mesh_secret:
        os.environ["ZHONGLING_MESH_SECRET"] = args.mesh_secret
    if args.mesh_seed:
        os.environ["ZHONGLING_MESH_SEEDS"] = ",".join(args.mesh_seed)
    if args.mesh_lan:
        os.environ["ZHONGLING_MESH_LAN"] = "1"
    if args.mesh_lan_port:
        os.environ["ZHONGLING_MESH_LAN_PORT"] = str(args.mesh_lan_port)

    relay_state._load_config()
    print(f"\n  🌐 Swarmunity 公网中转服务已启动 -> http://{args.host}:{args.port}")
    print(f"  🔐 已加载主机识别码数量: {len(relay_state.nodes)} ({', '.join(sorted(relay_state.nodes)) or '未配置!'})")
    if relay_state.mesh.enabled:
        m_st = relay_state.mesh.get_status()
        print(
            f"  🕸️  P2P 联邦中继网已启用: id={m_st['relay_id']} | url={m_st['advertise_url'] or '(未设)'} "
            f"| lan_discovery={m_st['lan_discovery']} | static_peers={m_st['peers_total']}"
        )
    print()

    import inspect as _inspect

    uv_kwargs: dict[str, Any] = {
        "host": args.host,
        "port": args.port,
        "ws_max_size": 40 * 1024 * 1024,
        "timeout_graceful_shutdown": 1,
        "log_level": "info",
    }
    if "ws_per_message_deflate" in _inspect.signature(uvicorn.Config.__init__).parameters:
        # Disable per-message zlib deflate: binary frames (MP4/WebP/PNG) are already compressed
        # and JSON payloads already use explicit `http_resp_gz`, avoiding double-compression CPU waste.
        uv_kwargs["ws_per_message_deflate"] = False
    uvicorn.run(app, **uv_kwargs)


if __name__ == "__main__":
    main()
