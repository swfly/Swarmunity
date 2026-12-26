"""Local Outbound Bridge Client for Zhongling (钟灵).

Runs on your home Windows PC and connects OUTBOUND via persistent WebSocket
to your cloud Relay Server (`zhongling.relay`), forwarding:
- HTTP API requests -> local Zhongling Web UI Server (`http://127.0.0.1:3721`)
- Live SSE streams (`/api/events`) -> multiplexed real-time events to remote browsers

No inbound firewall rules, no public IP, no router port-forwarding needed!
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import json
import os
import socket
import time
from pathlib import Path
from typing import Any

import httpx
import websockets

from . import __version__
from .config import BASE_DIR, DEFAULT_HOST, DEFAULT_PORT
from .http_compress import is_compressible_content_type
from .tunnel_proto import STREAM_CHUNK_BYTES, TUNNEL_CAPABILITIES, pack_binary_frame


def normalize_relay_ws_url(raw_url: str) -> str:
    u = raw_url.strip().rstrip("/")
    if not u:
        return ""
    if u.startswith("https://"):
        u = "wss://" + u[len("https://") :]
    elif u.startswith("http://"):
        u = "ws://" + u[len("http://") :]
    elif not u.startswith(("ws://", "wss://")):
        u = "wss://" + u
    if not u.endswith("/tunnel/ws"):
        u = u + "/tunnel/ws"
    return u


def load_bridge_config(config_path: Path | None = None) -> dict[str, Any]:
    cfg_file = config_path or Path(os.environ.get("ZHONGLING_RELAY_CONFIG", str(BASE_DIR / "relay.json")))
    data: dict[str, Any] = {}
    if cfg_file.is_file():
        try:
            data = json.loads(cfg_file.read_text(encoding="utf-8"))
        except Exception:
            data = {}

    relay_url = os.environ.get("ZHONGLING_RELAY_URL", "").strip() or str(data.get("relay_url") or "").strip()
    node_id = os.environ.get("ZHONGLING_NODE_ID", "").strip() or str(data.get("node_id") or "").strip()
    secret = (
        os.environ.get("ZHONGLING_TUNNEL_SECRET", "").strip()
        or os.environ.get("ZHONGLING_ACCESS_PASSWORD", "").strip()
        or os.environ.get("ZHONGLING_PASSWORD", "").strip()
        or str(data.get("tunnel_secret") or data.get("password") or data.get("access_password") or "").strip()
    )
    local_ui_url = (
        os.environ.get("ZHONGLING_LOCAL_UI_URL", "").strip()
        or str(data.get("local_ui_url") or "").strip()
        or f"http://{DEFAULT_HOST}:{DEFAULT_PORT}"
    ).rstrip("/")
    enabled = bool(data.get("enabled", False)) if data else bool(relay_url and node_id and secret)

    return {
        "enabled": enabled,
        "relay_url": relay_url,
        "node_id": node_id,
        "secret": secret,
        "local_ui_url": local_ui_url,
        "config_file": str(cfg_file),
    }


async def run_bridge_forever(
    relay_url: str,
    node_id: str,
    secret: str,
    local_ui_url: str = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}",
    stop_event: asyncio.Event | None = None,
    *,
    config_path: Path | None = None,
    reload_from_config: bool = False,
) -> None:
    ws_url = normalize_relay_ws_url(relay_url)
    if not ws_url or not node_id or not secret:
        raise ValueError("缺少 relay_url / node_id / secret，请先配置 relay.json 或传入参数")

    hostname = socket.gethostname()
    backoff = 1.0
    local_base = local_ui_url.rstrip("/")

    async with httpx.AsyncClient(timeout=httpx.Timeout(175.0, connect=5.0), trust_env=False) as http_client:
        while stop_event is None or not stop_event.is_set():
            if reload_from_config:
                try:
                    fresh = load_bridge_config(config_path)
                    fresh_ws = normalize_relay_ws_url(fresh.get("relay_url") or "")
                    if fresh_ws and fresh.get("node_id") and fresh.get("secret"):
                        ws_url = fresh_ws
                        node_id = str(fresh["node_id"])
                        secret = str(fresh["secret"])
                except Exception:
                    pass
            sse_tasks: dict[str, asyncio.Task[None]] = {}
            stream_tasks: dict[str, asyncio.Task[None]] = {}
            req_tasks: set[asyncio.Task[None]] = set()
            send_lock = asyncio.Lock()

            try:
                print(f"  🔗 [Bridge] 正在连接公网中转 -> {ws_url} (node_id={node_id}) ...", flush=True)
                async with websockets.connect(
                    ws_url,
                    max_size=40 * 1024 * 1024,
                    compression=None,
                    open_timeout=15,
                    ping_interval=20,
                    ping_timeout=20,
                    close_timeout=5,
                ) as ws:
                    async def _send_json(payload: dict[str, Any]) -> None:
                        async with send_lock:
                            await ws.send(json.dumps(payload, ensure_ascii=False))

                    async def _send_bytes(frame: bytes) -> None:
                        async with send_lock:
                            await ws.send(frame)

                    # Authenticate outbound tunnel
                    await _send_json(
                        {
                            "type": "auth",
                            "node_id": node_id,
                            "secret": secret,
                            "hostname": hostname,
                            "version": __version__,
                            "capabilities": list(TUNNEL_CAPABILITIES),
                        }
                    )
                    raw_ack = await asyncio.wait_for(ws.recv(), timeout=10.0)
                    ack = json.loads(raw_ack)
                    if ack.get("type") != "auth_ok":
                        detail = ack.get("detail") or "认证失败"
                        print(f"  ✗ [Bridge] 隧道认证被拒：{detail}（10 秒后重试）", flush=True)
                        await asyncio.sleep(10.0)
                        continue

                    relay_caps = ack.get("capabilities")
                    cap_set = set(relay_caps) if isinstance(relay_caps, list) else set()
                    relay_supports_gz = "http_resp_gz" in cap_set
                    relay_supports_sse_gz = "sse_chunk_gz" in cap_set
                    relay_supports_bin = "http_resp_bin" in cap_set
                    relay_supports_stream_bin = "http_stream_bin" in cap_set

                    backoff = 1.0
                    print(
                        f"  ✓ [Bridge] 已连上公网中转 (node_id={node_id}, host={hostname}, bin={relay_supports_bin}, stream={relay_supports_stream_bin}) -> 本地 {local_base}",
                        flush=True,
                    )

                    async def _handle_a2a_deliver(msg: dict[str, Any]) -> None:
                        env = msg.get("envelope")
                        if not isinstance(env, dict):
                            return
                        msg_id = str(env.get("id") or "").strip()
                        try:
                            resp = await http_client.post(
                                f"{local_base}/api/a2a/inbound",
                                json=env,
                                headers={"X-Swarmunity-Bridge-Push": secret},
                                timeout=20.0,
                            )
                            if resp.status_code == 200 and msg_id:
                                await _send_json({"type": "a2a_ack", "ids": [msg_id]})
                        except Exception:
                            # Leave unacked on Relay so it is redelivered once local 3721 is ready
                            pass

                    _FORWARD_RESP_HEADERS = (
                        "content-type",
                        "content-disposition",
                        "accept-ranges",
                        "content-range",
                        "cache-control",
                        "etag",
                        "last-modified",
                        "x-swarmunity-preview",
                        "x-swarmunity-media-cache",
                        "server-timing",
                    )

                    async def _handle_http_stream_req(msg: dict[str, Any]) -> None:
                        req_id = str(msg.get("id") or "")
                        method = str(msg.get("method") or "GET").upper()
                        path = str(msg.get("path") or "/")
                        query = str(msg.get("query") or "")
                        headers = dict(msg.get("headers") or {})
                        headers.setdefault("accept-encoding", "identity")
                        url = f"{local_base}{path}" + (f"?{query}" if query else "")
                        t0 = time.perf_counter()
                        started = False
                        total_sent = 0
                        try:
                            async with http_client.stream(method=method, url=url, headers=headers) as resp:
                                local_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                                resp_headers: dict[str, str] = {}
                                for hname in _FORWARD_RESP_HEADERS:
                                    hval = resp.headers.get(hname)
                                    if hval:
                                        resp_headers[hname] = hval
                                if resp.headers.get("content-length"):
                                    resp_headers["content-length"] = resp.headers["content-length"]
                                await _send_json(
                                    {
                                        "type": "http_stream_start",
                                        "id": req_id,
                                        "status": resp.status_code,
                                        "headers": resp_headers,
                                        "local_ms": local_ms,
                                    }
                                )
                                started = True
                                if method != "HEAD":
                                    seq = 0
                                    async for chunk in resp.aiter_bytes(chunk_size=STREAM_CHUNK_BYTES):
                                        if not chunk:
                                            continue
                                        total_sent += len(chunk)
                                        await _send_bytes(
                                            pack_binary_frame(
                                                {"type": "http_stream_chunk", "id": req_id, "seq": seq},
                                                chunk,
                                            )
                                        )
                                        seq += 1
                            await _send_json(
                                {
                                    "type": "http_stream_end",
                                    "id": req_id,
                                    "total_bytes": total_sent,
                                    "bridge_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                }
                            )
                        except asyncio.CancelledError:
                            raise
                        except Exception as exc:
                            err_text = f"本机 Swarmunity UI ({local_base}) 流式读取失败：{exc}"
                            try:
                                if not started:
                                    err_body = json.dumps({"detail": err_text}, ensure_ascii=False).encode("utf-8")
                                    await _send_json(
                                        {
                                            "type": "http_stream_start",
                                            "id": req_id,
                                            "status": 503,
                                            "headers": {
                                                "content-type": "application/json",
                                                "content-length": str(len(err_body)),
                                            },
                                            "local_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                        }
                                    )
                                    await _send_bytes(
                                        pack_binary_frame({"type": "http_stream_chunk", "id": req_id, "seq": 0}, err_body)
                                    )
                                await _send_json({"type": "http_stream_end", "id": req_id, "error": err_text})
                            except Exception:
                                pass
                        finally:
                            stream_tasks.pop(req_id, None)

                    async def _handle_http_req(msg: dict[str, Any]) -> None:
                        req_id = str(msg.get("id") or "")
                        method = str(msg.get("method") or "GET").upper()
                        path = str(msg.get("path") or "/")
                        query = str(msg.get("query") or "")
                        headers = dict(msg.get("headers") or {})
                        headers.setdefault("accept-encoding", "identity")
                        raw_b64 = msg.get("body_b64") or ""
                        body = base64.b64decode(raw_b64) if raw_b64 else b""

                        url = f"{local_base}{path}" + (f"?{query}" if query else "")
                        t0 = time.perf_counter()
                        try:
                            resp = await http_client.request(
                                method=method,
                                url=url,
                                headers=headers,
                                content=body if body else None,
                            )
                            local_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                            resp_headers = {}
                            for hname in _FORWARD_RESP_HEADERS:
                                hval = resp.headers.get(hname)
                                if hval:
                                    resp_headers[hname] = hval
                            if method == "HEAD" and resp.headers.get("content-length"):
                                resp_headers["content-length"] = resp.headers["content-length"]
                            payload_bytes = resp.content if (resp.content and method != "HEAD") else b""
                            body_gz = False
                            if (
                                relay_supports_gz
                                and 2048 <= len(payload_bytes) <= 8 * 1024 * 1024
                                and not resp.headers.get("content-encoding")
                                and is_compressible_content_type(resp.headers.get("content-type"))
                            ):
                                gz_bytes = gzip.compress(payload_bytes, compresslevel=5)
                                if len(gz_bytes) < len(payload_bytes):
                                    payload_bytes = gz_bytes
                                    body_gz = True
                            if relay_supports_bin:
                                hdr_meta: dict[str, Any] = {
                                    "type": "http_resp_bin",
                                    "id": req_id,
                                    "status": resp.status_code,
                                    "headers": resp_headers,
                                    "local_ms": local_ms,
                                }
                                if body_gz:
                                    hdr_meta["body_gz"] = True
                                await _send_bytes(pack_binary_frame(hdr_meta, payload_bytes))
                            else:
                                out_msg: dict[str, Any] = {
                                    "type": "http_resp",
                                    "id": req_id,
                                    "status": resp.status_code,
                                    "headers": resp_headers,
                                    "body_b64": base64.b64encode(payload_bytes).decode("ascii") if payload_bytes else "",
                                    "local_ms": local_ms,
                                }
                                if body_gz:
                                    out_msg["body_gz"] = True
                                await _send_json(out_msg)
                        except Exception as exc:
                            err_body = json.dumps(
                                {"detail": f"本机 Swarmunity UI ({local_base}) 不可达：{exc}"},
                                ensure_ascii=False,
                            ).encode("utf-8")
                            if relay_supports_bin:
                                await _send_bytes(
                                    pack_binary_frame(
                                        {
                                            "type": "http_resp_bin",
                                            "id": req_id,
                                            "status": 503,
                                            "headers": {"content-type": "application/json"},
                                            "local_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                                        },
                                        err_body,
                                    )
                                )
                            else:
                                await _send_json(
                                    {
                                        "type": "http_resp",
                                        "id": req_id,
                                        "status": 503,
                                        "headers": {"content-type": "application/json"},
                                        "body_b64": base64.b64encode(err_body).decode("ascii"),
                                    }
                                )

                    async def _pump_sse(stream_id: str, query: str = "") -> None:
                        try:
                            sse_url = f"{local_base}/api/events" + (f"?{query}" if query else "")
                            async with httpx.AsyncClient(timeout=None, trust_env=False) as sse_client:
                                async with sse_client.stream("GET", sse_url) as resp:
                                    buf: list[str] = []
                                    async for line in resp.aiter_lines():
                                        if line == "":
                                            if buf:
                                                chunk = "\n".join(buf) + "\n\n"
                                                buf.clear()
                                                if relay_supports_sse_gz and len(chunk) >= 1024:
                                                    raw_b = chunk.encode("utf-8")
                                                    gz_b = gzip.compress(raw_b, compresslevel=5)
                                                    if len(gz_b) + 64 < len(raw_b):
                                                        await _send_json(
                                                            {
                                                                "type": "sse_chunk",
                                                                "id": stream_id,
                                                                "data_gz_b64": base64.b64encode(gz_b).decode("ascii"),
                                                            }
                                                        )
                                                        continue
                                                await _send_json({"type": "sse_chunk", "id": stream_id, "data": chunk})
                                        else:
                                            buf.append(line)
                        except asyncio.CancelledError:
                            raise
                        except Exception:
                            try:
                                await _send_json({"type": "sse_end", "id": stream_id})
                            except Exception:
                                pass
                        finally:
                            sse_tasks.pop(stream_id, None)

                    while stop_event is None or not stop_event.is_set():
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=1.0)
                        except asyncio.TimeoutError:
                            continue
                        msg = json.loads(raw)
                        mtype = msg.get("type")

                        if mtype == "ping":
                            await _send_json({"type": "pong", "ts": msg.get("ts") or time.time()})
                        elif mtype == "pong":
                            continue
                        elif mtype == "http_req":
                            if bool(msg.get("stream")) and relay_supports_stream_bin:
                                rid = str(msg.get("id") or "")
                                t = asyncio.create_task(_handle_http_stream_req(msg))
                                if rid:
                                    stream_tasks[rid] = t
                                req_tasks.add(t)
                                t.add_done_callback(req_tasks.discard)
                            else:
                                t = asyncio.create_task(_handle_http_req(msg))
                                req_tasks.add(t)
                                t.add_done_callback(req_tasks.discard)
                        elif mtype == "http_stream_cancel":
                            rid = str(msg.get("id") or "")
                            st = stream_tasks.pop(rid, None)
                            if st:
                                st.cancel()
                        elif mtype == "a2a_deliver":
                            t = asyncio.create_task(_handle_a2a_deliver(msg))
                            req_tasks.add(t)
                            t.add_done_callback(req_tasks.discard)
                        elif mtype == "sse_open":
                            sid = str(msg.get("id") or "")
                            q = str(msg.get("query") or "")
                            if sid and sid not in sse_tasks:
                                sse_tasks[sid] = asyncio.create_task(_pump_sse(sid, q))
                        elif mtype == "sse_close":
                            sid = str(msg.get("id") or "")
                            t = sse_tasks.pop(sid, None)
                            if t:
                                t.cancel()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                print(f"  ⚠️ [Bridge] 与中转服务器连接中断：{exc}（{backoff:.0f}s 后自动重连）", flush=True)
            finally:
                for t in list(sse_tasks.values()):
                    t.cancel()
                sse_tasks.clear()
                for t in list(stream_tasks.values()):
                    t.cancel()
                stream_tasks.clear()
                for t in list(req_tasks):
                    t.cancel()
                req_tasks.clear()

            if stop_event is not None and stop_event.is_set():
                break
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2.0, 10.0)


def _acquire_single_instance_mutex(node_id: str) -> Any:
    """Prevent two local bridge processes from fighting over the same node_id (4002 loop)."""
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in (node_id or "default"))
    if os.name == "nt":
        try:
            import ctypes

            name = f"Local\\ZhonglingBridge_{safe}"
            handle = ctypes.windll.kernel32.CreateMutexW(None, False, name)  # type: ignore[attr-defined]
            if not handle:
                return None
            if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS  # type: ignore[attr-defined]
                ctypes.windll.kernel32.CloseHandle(handle)  # type: ignore[attr-defined]
                return False
            return handle
        except Exception:
            return None
    try:
        import fcntl
        import tempfile

        lock_path = Path(tempfile.gettempdir()) / f"swarmunity_bridge_{safe}.lock"
        fp = open(lock_path, "a+", encoding="utf-8")
        try:
            fcntl.flock(fp.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fp.seek(0)
            fp.truncate()
            fp.write(str(os.getpid()))
            fp.flush()
            return fp
        except BlockingIOError:
            fp.close()
            return False
    except Exception:
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Swarmunity 本机公网桥接客户端 (Swarmunity Bridge)")
    parser.add_argument("--relay-url", default="", help="公网中转地址，如 https://relay.example.com")
    parser.add_argument("--node-id", default="", help="约定的主机识别码 (Node ID)")
    parser.add_argument("--secret", default="", help="约定的访问密码或隧道密钥")
    parser.add_argument("--local-ui", default="", help=f"本机 Swarmunity UI 地址 (default: http://{DEFAULT_HOST}:{DEFAULT_PORT})")
    parser.add_argument("--config", default="", help="指定 relay.json 路径")
    args = parser.parse_args()

    cfg = load_bridge_config(Path(args.config) if args.config else None)
    relay_url = args.relay_url or cfg["relay_url"]
    node_id = args.node_id or cfg["node_id"]
    secret = args.secret or cfg["secret"]
    local_ui = args.local_ui or cfg["local_ui_url"]

    if not relay_url or not node_id or not secret:
        print("  ✗ 未配置公网中转参数！")
        print(f"    请复制 relay.example.json 为 {BASE_DIR / 'relay.json'} 并填写 relay_url / node_id / tunnel_secret，")
        print("    或直接传参：python -m zhongling.bridge --relay-url https://你的主机 --node-id my-pc --secret 你的密码")
        raise SystemExit(1)

    mutex_handle = _acquire_single_instance_mutex(node_id)
    if mutex_handle is False:
        print(f"  ✓ [Bridge] 中继已在后台运行中（node_id={node_id}），无需重复打开本窗口。")
        return

    cfg_path = Path(args.config) if args.config else None
    reload_cfg = not (args.relay_url or args.node_id or args.secret)
    try:
        asyncio.run(
            run_bridge_forever(
                relay_url,
                node_id,
                secret,
                local_ui,
                config_path=cfg_path,
                reload_from_config=reload_cfg,
            )
        )
    except KeyboardInterrupt:
        print("\n  ✓ [Bridge] 已断开公网桥接。")


if __name__ == "__main__":
    main()
