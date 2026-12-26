"""Shared Tunnel Binary Frame Codec, Server-Timing helpers, and Per-Node Media LRU Cache.

Wire format for WebSocket Binary Frames (used when both bridge and relay advertise
`http_resp_bin` / `http_stream_bin` capabilities):

    +--------------------+----------------------------+--------------------+
    | 4-byte uint32 (BE) | N-byte UTF-8 JSON header   | Raw payload bytes  |
    +--------------------+----------------------------+--------------------+

Zero base64 overhead (saves 33.3% home uplink bandwidth) and avoids allocating huge
base64/JSON strings on the asyncio event loop.
"""

from __future__ import annotations

import json
import struct
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any

BINARY_HEADER_STRUCT = struct.Struct(">I")
MAX_BINARY_HEADER_BYTES = 256 * 1024

TUNNEL_CAPABILITIES = [
    "http_resp_gz",
    "sse_chunk_gz",
    "http_resp_bin",
    "http_stream_bin",
]

STREAM_CHUNK_BYTES = 96 * 1024  # 96 KB chunks for low-TTFB media streaming
AUTO_STREAM_MIN_BYTES = 192 * 1024  # Responses >= 192 KB stream incrementally


def pack_binary_frame(header: dict[str, Any], payload: bytes = b"") -> bytes:
    hdr_bytes = json.dumps(header, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(hdr_bytes) > MAX_BINARY_HEADER_BYTES:
        raise ValueError(f"Binary frame header too large ({len(hdr_bytes)} bytes)")
    return BINARY_HEADER_STRUCT.pack(len(hdr_bytes)) + hdr_bytes + (payload or b"")


def unpack_binary_frame(frame: bytes | bytearray | memoryview) -> tuple[dict[str, Any], bytes]:
    raw = bytes(frame)
    if len(raw) < 4:
        raise ValueError("Truncated binary frame (<4 bytes)")
    (hdr_len,) = BINARY_HEADER_STRUCT.unpack_from(raw, 0)
    if hdr_len <= 0 or hdr_len > MAX_BINARY_HEADER_BYTES or 4 + hdr_len > len(raw):
        raise ValueError(f"Invalid binary frame header length: {hdr_len}")
    hdr = json.loads(raw[4 : 4 + hdr_len].decode("utf-8"))
    if not isinstance(hdr, dict):
        raise ValueError("Binary frame header must be a JSON object")
    payload = raw[4 + hdr_len :]
    return hdr, payload


def format_server_timing(metrics: list[tuple[str, float | None, str]]) -> str:
    """Format an RFC 6797 / W3C Server-Timing header value."""
    parts: list[str] = []
    for name, dur_ms, desc in metrics:
        clean_name = "".join(ch for ch in str(name) if ch.isalnum() or ch in "_-")
        if not clean_name:
            continue
        seg = clean_name
        if dur_ms is not None:
            seg += f";dur={max(0.0, float(dur_ms)):.1f}"
        if desc:
            safe_desc = str(desc).replace('"', "").replace(";", "").replace(",", "").strip()
            if safe_desc:
                seg += f';desc="{safe_desc}"'
        parts.append(seg)
    return ", ".join(parts)


@dataclass
class _MediaCacheEntry:
    node_id: str
    status: int
    headers: dict[str, str]
    body: bytes
    etag: str
    expires_at: float


class NodeMediaLRUCache:
    """Strictly per-node isolated in-memory LRU cache for authenticated read-only media.

    Cache keys ALWAYS include `node_id` as the leading tuple element so two nodes/users
    can never read each other's cached images or video ranges.
    """

    def __init__(
        self,
        max_bytes: int = 256 * 1024 * 1024,
        max_entry_bytes: int = 8 * 1024 * 1024,
        ttl_sec: float = 600.0,
    ) -> None:
        self._max_bytes = max(0, int(max_bytes))
        self._max_entry_bytes = max(0, int(max_entry_bytes))
        self._ttl_sec = max(0.001, float(ttl_sec))
        self._lock = threading.Lock()
        self._entries: OrderedDict[tuple[str, str, str, str], _MediaCacheEntry] = OrderedDict()
        self._total_bytes = 0
        self.hits = 0
        self.misses = 0

    @property
    def max_bytes(self) -> int:
        return self._max_bytes

    @property
    def max_entry_bytes(self) -> int:
        return self._max_entry_bytes

    @property
    def total_bytes(self) -> int:
        with self._lock:
            return self._total_bytes

    def _evict_expired_locked(self, now: float) -> None:
        expired = [k for k, e in self._entries.items() if e.expires_at <= now]
        for k in expired:
            old = self._entries.pop(k, None)
            if old is not None:
                self._total_bytes = max(0, self._total_bytes - len(old.body))

    def get(
        self,
        node_id: str,
        path: str,
        query: str,
        range_hdr: str = "",
    ) -> tuple[int, dict[str, str], bytes, str] | None:
        if self._max_bytes <= 0 or not node_id:
            return None
        key = (str(node_id), str(path), str(query), str(range_hdr or "").strip())
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            if entry.expires_at <= now or entry.node_id != node_id:
                self._entries.pop(key, None)
                self._total_bytes = max(0, self._total_bytes - len(entry.body))
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return entry.status, dict(entry.headers), entry.body, entry.etag

    def put(
        self,
        node_id: str,
        path: str,
        query: str,
        range_hdr: str,
        status: int,
        headers: dict[str, str],
        body: bytes,
    ) -> bool:
        if self._max_bytes <= 0 or not node_id:
            return False
        if status not in (200, 206):
            return False
        size = len(body)
        if size == 0 or size > self._max_entry_bytes or size > self._max_bytes:
            return False
        key = (str(node_id), str(path), str(query), str(range_hdr or "").strip())
        now = time.monotonic()
        etag = ""
        clean_headers: dict[str, str] = {}
        for k, v in (headers or {}).items():
            lk = str(k).lower()
            clean_headers[lk] = str(v)
            if lk == "etag":
                etag = str(v)
        entry = _MediaCacheEntry(
            node_id=str(node_id),
            status=int(status),
            headers=clean_headers,
            body=body,
            etag=etag,
            expires_at=now + self._ttl_sec,
        )
        with self._lock:
            self._evict_expired_locked(now)
            prev = self._entries.pop(key, None)
            if prev is not None:
                self._total_bytes = max(0, self._total_bytes - len(prev.body))
            while self._entries and (self._total_bytes + size) > self._max_bytes:
                _, evicted = self._entries.popitem(last=False)
                self._total_bytes = max(0, self._total_bytes - len(evicted.body))
            self._entries[key] = entry
            self._total_bytes += size
        return True

    def clear_node(self, node_id: str) -> int:
        if not node_id:
            return 0
        removed = 0
        with self._lock:
            keys = [k for k in self._entries if k[0] == node_id]
            for k in keys:
                old = self._entries.pop(k, None)
                if old is not None:
                    self._total_bytes = max(0, self._total_bytes - len(old.body))
                    removed += 1
        return removed

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "entries": len(self._entries),
                "total_bytes": self._total_bytes,
                "max_bytes": self._max_bytes,
                "hits": self.hits,
                "misses": self.misses,
            }
