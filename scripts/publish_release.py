"""One-click OTA Release Publisher for Zhongling (钟灵).

Packs the current tested `zhongling/`, `web/`, `run.py`, and `requirements.txt`
into a verified `.tar.gz` release bundle (NEVER including `data/`, `relay.json`,
or secrets), writes local `release_info.json`, and atomically publishes
`latest.tar.gz` + `manifest.json` to the public VPS Relay (`/opt/zhongling/releases/`).

Usage:
    python scripts/publish_release.py --notes "本次更新说明"
    python scripts/publish_release.py --build --notes "重新构建前端并发布"
"""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import urllib.error
import urllib.request
import uuid

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from zhongling.ota_signing import PRODUCTION_KEY_ID, sign_ota_manifest


ROOT = Path(__file__).resolve().parent.parent

RELAY_SYNC_FILES = (
    "zhongling/__init__.py",
    "zhongling/config.py",
    "zhongling/a2a_proto.py",
    "zhongling/http_compress.py",
    "zhongling/tunnel_proto.py",
    "zhongling/relay_mesh.py",
    "zhongling/transfer_guard.py",
    "zhongling/ota_signing.py",
    "zhongling/pwa_assets.py",
    "zhongling/chatgroup_common.py",
    "zhongling/chatgroup_media.py",
    "zhongling/chatgroup_policy.py",
    "zhongling/chatgroup_patrol.py",
    "zhongling/chatgroup_projects.py",
    "zhongling/chatgroup.py",
    "zhongling/relay.py",
    "web/login.html",
    "web/collab_room.html",
    "web/relay_admin.html",
    "web/assets/swarmunity_avatar.svg",
    "web/assets/swarmunity_undercover.svg",
    "web/assets/orbit/Orbit-mark.svg",
    "web/assets/orbit/Orbit-lime.svg",
    "web/assets/orbit/Orbit-on-dark.svg",
    "web/assets/orbit/Orbit-on-light.svg",
    "web/pwa/app.css",
    "web/pwa/app.js",
    "web/pwa/register.js",
    "web/pwa/sw.js",
    "web/pwa/icons/icon-192.png",
    "web/pwa/icons/icon-512.png",
    "web/pwa/icons/apple-touch-icon.png",
    "web/pwa/icons/maskable-512.png",
)


def _load_publish_config() -> dict:
    p = ROOT / "publish.local.json"
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return {}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _default_version() -> str:
    return datetime.now().strftime("%Y.%m.%d-%H%M")


def _build_frontend() -> None:
    dist_dir = ROOT / "web" / "dist"
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    npm = "npm.cmd" if os.name == "nt" else "npm"
    print("  🔨 正在编译前端静态包 (npm run build)...")
    res = subprocess.run([npm, "run", "build"], cwd=str(ROOT / "frontend"))
    if res.returncode != 0:
        raise RuntimeError(f"npm run build 失败 (rc={res.returncode})")


def _compile_check() -> None:
    py_files = [str(p) for p in sorted((ROOT / "zhongling").rglob("*.py")) if "__pycache__" not in p.parts]
    py_files.append(str(ROOT / "run.py"))
    res = subprocess.run([sys.executable, "-m", "py_compile", *py_files], capture_output=True, text=True)
    if res.returncode != 0:
        raise RuntimeError(f"Python 语法预检失败:\n{res.stderr or res.stdout}")


def _pack_bundle(version: str, notes: str) -> tuple[bytes, dict]:
    if not (ROOT / "web" / "index.html").is_file() or not (ROOT / "web" / "dist").is_dir():
        raise RuntimeError("缺少 web/index.html 或 web/dist/，请加 --build 先编译前端")

    published_at = _utc_now_iso()
    buf = io.BytesIO()
    file_count = 0

    with tarfile.open(fileobj=buf, mode="w:gz", compresslevel=6) as tf:
        def _add_file(src: Path, arcname: str) -> None:
            nonlocal file_count
            info = tarfile.TarInfo(name=arcname)
            raw = src.read_bytes()
            info.size = len(raw)
            info.mtime = int(src.stat().st_mtime)
            info.mode = 0o644
            tf.addfile(info, io.BytesIO(raw))
            file_count += 1

        # 1. zhongling/*.py
        for p in sorted((ROOT / "zhongling").rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            _add_file(p, p.relative_to(ROOT).as_posix())

        # 2. web/* (index.html, dist/*, login.html, styles.css, assets/*)
        for p in sorted((ROOT / "web").rglob("*")):
            if not p.is_file():
                continue
            _add_file(p, p.relative_to(ROOT).as_posix())

        # 3. run.py + requirements.txt
        for fname in ("run.py", "requirements.txt"):
            p = ROOT / fname
            if p.is_file():
                _add_file(p, fname)

    tar_bytes = buf.getvalue()
    sha256 = hashlib.sha256(tar_bytes).hexdigest()
    manifest = {
        "version": version,
        "sha256": sha256,
        "size": len(tar_bytes),
        "file_count": file_count,
        "published_at": published_at,
        "notes": notes,
    }
    return tar_bytes, manifest


def _sign_release_manifest(manifest: dict, key_file: str, key_id: str) -> dict:
    """Sign release metadata using an operator-provided offline Ed25519 PEM key."""
    if not key_file:
        return manifest
    if not key_id:
        raise RuntimeError("使用 OTA 离线签名密钥时必须同时设置 SWARMUNITY_OTA_SIGNING_KEY_ID")
    key_path = Path(os.path.expandvars(os.path.expanduser(key_file)))
    if not key_path.is_file():
        raise RuntimeError("OTA 离线签名密钥文件不可读")
    try:
        private_key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (ValueError, TypeError) as exc:
        raise RuntimeError("OTA 离线签名密钥必须是未加密的 Ed25519 PEM 私钥") from exc
    if not isinstance(private_key, Ed25519PrivateKey):
        raise RuntimeError("OTA 离线签名密钥必须是 Ed25519 私钥")
    signed = dict(manifest)
    signed["signature"] = sign_ota_manifest(signed, key_id, private_key)
    return signed


def _encode_multipart_form(
    fields: dict[str, str],
    files: dict[str, tuple[str, bytes, str]],
) -> tuple[str, bytes]:
    """Encode multipart/form-data payload using stdlib only (no extra dependencies)."""
    boundary = f"----SwarmunityOTA{uuid.uuid4().hex}"
    chunks: list[bytes] = []
    for k, v in fields.items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(f'Content-Disposition: form-data; name="{k}"\r\n\r\n'.encode("utf-8"))
        chunks.append(str(v).encode("utf-8"))
        chunks.append(b"\r\n")
    for k, (fname, data, mime) in files.items():
        chunks.append(f"--{boundary}\r\n".encode("ascii"))
        chunks.append(
            f'Content-Disposition: form-data; name="{k}"; filename="{fname}"\r\n'
            f"Content-Type: {mime}\r\n\r\n".encode("utf-8")
        )
        chunks.append(data)
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode("ascii"))
    return f"multipart/form-data; boundary={boundary}", b"".join(chunks)


def _publish_to_portal(
    tar_bytes: bytes,
    manifest: dict,
    *,
    portal_url: str,
    portal_token: str,
    sync_relays: bool = True,
    notify: bool = False,
    notify_title: str = "",
    notify_ttl_hours: float = 168.0,
    timeout: float = 120.0,
) -> dict:
    """Publish OTA bundle to Control Portal SSOT (`POST /api/admin/ota/publish`)."""
    base = str(portal_url or "").strip().rstrip("/")
    token = str(portal_token or "").strip()
    if not base:
        raise RuntimeError("缺少 portal_url")
    if not token:
        raise RuntimeError("使用门户发布模式必须提供 portal_token（publish.local.json / SWARMUNITY_OTA_TOKEN / --portal-token）")

    endpoint = f"{base}/api/admin/ota/publish"
    form_fields = {
        "manifest": json.dumps(manifest, ensure_ascii=False),
        "sync_relays": "1" if sync_relays else "0",
    }
    if notify:
        form_fields["notify"] = "1"
        if notify_title:
            form_fields["notify_title"] = notify_title
        form_fields["notify_ttl_hours"] = str(notify_ttl_hours)
    ctype, body = _encode_multipart_form(
        fields=form_fields,
        files={
            "file": ("latest.tar.gz", tar_bytes, "application/gzip"),
        },
    )
    print(f"  🚀 正在推送 OTA 代码包 ({len(tar_bytes) / 1024:.1f} KB, sha256={manifest['sha256'][:12]}) 到门户 {endpoint}...")

    # Bypass system proxy via empty ProxyHandler when httpx is not used, or use httpx(trust_env=False) if available
    try:
        import httpx  # type: ignore

        with httpx.Client(trust_env=False, timeout=timeout) as client:
            resp = client.post(
                endpoint,
                headers={
                    "Authorization": f"Bearer {token}",
                    "Content-Type": ctype,
                },
                content=body,
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"门户发布失败 (HTTP {resp.status_code}): {resp.text[:300]}")
        data = resp.json()
    except ImportError:
        req = urllib.request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": ctype,
            },
        )
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            err_txt = exc.read().decode("utf-8", errors="replace")[:300]
            raise RuntimeError(f"门户发布失败 (HTTP {exc.code}): {err_txt}") from exc

    if not isinstance(data, dict):
        raise RuntimeError(f"门户返回非 JSON 对象：{data!r}")

    rel = data.get("release") or {}
    print(
        f"  📦 门户 SSOT 已落盘：version={rel.get('version') or manifest['version']} "
        f"sha256={str(rel.get('sha256') or manifest['sha256'])[:12]} "
        f"size={int(rel.get('size') or len(tar_bytes)) / 1024:.1f} KB"
    )
    relay_rows = data.get("relays") or data.get("results") or data.get("sync_results") or []
    if isinstance(relay_rows, list) and relay_rows:
        print("  📡 中继分发结果：")
        print(f"     {'relay_id':<22} {'ok':<6} {'version':<20} {'elapsed_ms':<10} error")
        for row in relay_rows:
            if not isinstance(row, dict):
                continue
            rid = str(row.get("relay_id") or row.get("name") or row.get("id") or "-")
            ok_str = "OK" if row.get("ok") else "FAIL"
            rver = str(row.get("version") or "-")
            ms = str(row.get("elapsed_ms") if row.get("elapsed_ms") is not None else "-")
            err = str(row.get("error") or "")
            print(f"     {rid:<22} {ok_str:<6} {rver:<20} {ms:<10} {err}")
    elif not sync_relays:
        print("  ℹ️ 已按 --no-sync-relays 跳过立即分发（中继将在门户后台对账时自动同步）。")
    return data


def _sync_relay_files_only(
    *,
    host: str,
    user: str,
    port: int,
    releases_dir: str,
    ssh_key: str,
    known_hosts: str,
    name: str = "",
    proxy_jump: str = "",
    proxy_key: str = "",
    strict_host_key: str = "accept-new",
) -> None:
    """SSH-sync relay server code files and ensure releases_dir is writable by the zhongling service user."""
    if not host or not user:
        raise RuntimeError("同步中继代码需要配置 host/user")
    label = f"{name} ({host})" if name else host
    ssh_opts = _build_ssh_opts(
        ssh_key=ssh_key,
        known_hosts=known_hosts,
        proxy_jump=proxy_jump,
        proxy_key=proxy_key,
        strict_host_key=strict_host_key,
    )
    relay_files = RELAY_SYNC_FILES
    print(f"  🔧 正在同步中继服务文件 ({len(relay_files)} 个) 到 {label}...")
    r2 = subprocess.run(
        ["scp", *ssh_opts, "-P", str(port), *(str(ROOT / p) for p in relay_files), f"{user}@{host}:/tmp/"],
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r2.returncode != 0:
        raise RuntimeError(f"[{label}] scp 中继文件失败：{r2.stderr or r2.stdout}")
    cmd_lines = ["set -e", f"sudo mkdir -p {releases_dir}", f"sudo chmod 755 {releases_dir}"]
    for rel in relay_files:
        fname = Path(rel).name
        cmd_lines.append(f"sudo install -D -m 644 /tmp/{fname} /opt/zhongling/{rel}")
        cmd_lines.append(f"if id zhongling >/dev/null 2>&1; then sudo chown zhongling:zhongling /opt/zhongling/{rel}; fi")
        cmd_lines.append(f"rm -f /tmp/{fname}")
    cmd_lines.append("if id zhongling >/dev/null 2>&1; then sudo chown -R zhongling:zhongling /opt/zhongling/web/pwa; fi")
    cmd_lines.append("if [ -d /var/www/smucloud-pwa ]; then sudo cp -a /opt/zhongling/web/pwa/. /var/www/smucloud-pwa/; fi")
    cmd_lines.append(f"if id zhongling >/dev/null 2>&1; then sudo chown -R zhongling:zhongling {releases_dir}; fi")
    cmd_lines.append("python3 -m py_compile /opt/zhongling/zhongling/relay.py /opt/zhongling/zhongling/pwa_assets.py /opt/zhongling/zhongling/a2a_proto.py /opt/zhongling/zhongling/transfer_guard.py /opt/zhongling/zhongling/chatgroup.py")
    cmd_lines.append("sudo systemctl restart zhongling-relay")
    cmd_lines.append("sleep 1 && sudo systemctl is-active zhongling-relay")
    r3 = subprocess.run(
        ["ssh", *ssh_opts, "-p", str(port), f"{user}@{host}", "tr -d '\\r' | bash -s"],
        input="\n".join(cmd_lines) + "\n",
        text=True,
        capture_output=True,
    )
    if r3.returncode != 0:
        raise RuntimeError(f"[{label}] 远端同步中继失败：{r3.stderr or r3.stdout}")
    print(f"  ✅ [{label}] 中继代码已同步并重启 ({r3.stdout.strip() or 'active'})")


def _build_ssh_opts(
    *,
    ssh_key: str = "",
    known_hosts: str = "",
    proxy_jump: str = "",
    proxy_key: str = "",
    strict_host_key: str = "accept-new",
) -> list[str]:
    ssh_opts = ["-o", f"StrictHostKeyChecking={strict_host_key or 'accept-new'}", "-o", "ConnectTimeout=12"]
    if known_hosts:
        kh = Path(os.path.expandvars(os.path.expanduser(known_hosts)))
        if kh.is_file():
            ssh_opts = ["-o", f"UserKnownHostsFile={kh}", *ssh_opts]
    resolved_key = ""
    if ssh_key:
        key = Path(os.path.expandvars(os.path.expanduser(ssh_key)))
        if key.is_file():
            resolved_key = str(key)
            ssh_opts = ["-i", resolved_key, "-o", "IdentitiesOnly=yes", *ssh_opts]
    if proxy_jump:
        pk = proxy_key or ssh_key
        pk_flag = ""
        if pk:
            pk_path = Path(os.path.expandvars(os.path.expanduser(pk)))
            if pk_path.is_file():
                pk_flag = f'-i "{pk_path}" -o IdentitiesOnly=yes '
        proxy_cmd = f'ssh {pk_flag}-o StrictHostKeyChecking=accept-new -o ConnectTimeout=10 -W %h:%p {proxy_jump}'
        ssh_opts = [*ssh_opts, "-o", f"ProxyCommand={proxy_cmd}"]
    return ssh_opts


def _upload_to_vps(
    tar_bytes: bytes,
    manifest: dict,
    host: str,
    user: str,
    port: int,
    releases_dir: str,
    ssh_key: str,
    known_hosts: str,
    also_sync_relay: bool,
    *,
    name: str = "",
    proxy_jump: str = "",
    proxy_key: str = "",
    strict_host_key: str = "accept-new",
) -> None:
    if not host or not user:
        raise RuntimeError("请先配置 publish.local.json（参考 publish.example.json）或传入 --host / --user")
    label = f"{name} ({host})" if name else host
    ssh_opts = _build_ssh_opts(
        ssh_key=ssh_key,
        known_hosts=known_hosts,
        proxy_jump=proxy_jump,
        proxy_key=proxy_key,
        strict_host_key=strict_host_key,
    )

    with tempfile.TemporaryDirectory(prefix="zl-publish-") as td:
        td_path = Path(td)
        tar_path = td_path / "latest.tar.gz"
        man_path = td_path / "manifest.json"
        tar_path.write_bytes(tar_bytes)
        man_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        print(f"  📤 正在上传代码包 ({len(tar_bytes) / 1024:.1f} KB, sha256={manifest['sha256'][:12]}) 到 {label}...")
        r1 = subprocess.run(
            ["scp", *ssh_opts, "-P", str(port), str(tar_path), str(man_path), f"{user}@{host}:/tmp/"],
            capture_output=True,
            text=True,
        )
        if r1.returncode != 0:
            raise RuntimeError(f"[{label}] scp 上传失败：{r1.stderr or r1.stdout}")

        extra_relay_cmd = ""
        if also_sync_relay:
            # Keep the relay, its room ledger, protocol helpers, and login/admin/collab pages in sync.
            relay_files = RELAY_SYNC_FILES
            r2 = subprocess.run(
                ["scp", *ssh_opts, "-P", str(port), *(str(ROOT / p) for p in relay_files), f"{user}@{host}:/tmp/"],
                capture_output=True,
                text=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            if r2.returncode != 0:
                raise RuntimeError(f"[{label}] scp 中继文件失败：{r2.stderr or r2.stdout}")
            for rel in relay_files:
                fname = Path(rel).name
                extra_relay_cmd += (
                    f"sudo install -D -m 644 /tmp/{fname} /opt/zhongling/{rel}\n"
                    f"if id zhongling >/dev/null 2>&1; then sudo chown zhongling:zhongling /opt/zhongling/{rel}; fi\n"
                    f"rm -f /tmp/{fname}\n"
                )
            extra_relay_cmd += "if id zhongling >/dev/null 2>&1; then sudo chown -R zhongling:zhongling /opt/zhongling/web/pwa; fi\n"
            extra_relay_cmd += "sudo systemctl restart zhongling-relay\n"

        remote_bash = f"""set -e
sudo mkdir -p {releases_dir}
sudo chmod 755 {releases_dir}
sudo mv /tmp/latest.tar.gz {releases_dir}/latest.tar.gz.new
sudo mv /tmp/manifest.json {releases_dir}/manifest.json.new
if id zhongling >/dev/null 2>&1; then sudo chown -R zhongling:zhongling {releases_dir}; else sudo chown root:root {releases_dir}/latest.tar.gz.new {releases_dir}/manifest.json.new; fi
sudo chmod 644 {releases_dir}/latest.tar.gz.new {releases_dir}/manifest.json.new
sudo mv {releases_dir}/latest.tar.gz.new {releases_dir}/latest.tar.gz
sudo mv {releases_dir}/manifest.json.new {releases_dir}/manifest.json
{extra_relay_cmd}
ls -lh {releases_dir}/
"""
        r3 = subprocess.run(
            ["ssh", *ssh_opts, "-p", str(port), f"{user}@{host}", "tr -d '\\r' | bash -s"],
            input=remote_bash,
            text=True,
            capture_output=True,
        )
        if r3.returncode != 0:
            raise RuntimeError(f"[{label}] 远端发布落盘失败：{r3.stderr or r3.stdout}")
        print(r3.stdout.strip())


def _push_relay_notice_via_ssh(
    notice: dict | None,
    *,
    host: str,
    user: str,
    port: int,
    ssh_key: str,
    known_hosts: str,
    name: str = "",
    proxy_jump: str = "",
    proxy_key: str = "",
    strict_host_key: str = "accept-new",
) -> None:
    """Push (or clear when notice is None) the 1-slot active notice on a relay via localhost /internal/mgmt/notice."""
    if not host or not user:
        return
    label = f"{name} ({host})" if name else host
    ssh_opts = _build_ssh_opts(
        ssh_key=ssh_key,
        known_hosts=known_hosts,
        proxy_jump=proxy_jump,
        proxy_key=proxy_key,
        strict_host_key=strict_host_key,
    )
    payload_json = json.dumps(notice, ensure_ascii=False) if notice is not None else ""
    method = "DELETE" if notice is None else "POST"
    remote_py = f"""
import json, os, re, urllib.request, urllib.error

cfg_path = "/opt/zhongling/relay_server.json"
cfg = json.load(open(cfg_path, encoding="utf-8")) if os.path.isfile(cfg_path) else {{}}
tok = str(cfg.get("mgmt_token") or "").strip()
port = int(cfg.get("port") or 8721)
if not tok:
    for svc in ("/etc/systemd/system/zhongling-relay.service", "/etc/default/zhongling-relay"):
        if os.path.isfile(svc):
            txt = open(svc, encoding="utf-8", errors="ignore").read()
            m = re.search(r"ZHONGLING_RELAY_MGMT_TOKEN=([^\\s\"']+)", txt)
            if m:
                tok = m.group(1).strip()
                break
if not tok:
    raise SystemExit("NO_MGMT_TOKEN")

url = f"http://127.0.0.1:{{port}}/internal/mgmt/notice"
data = {payload_json.encode('utf-8')!r} if {method!r} == "POST" else None
headers = {{"Authorization": f"Bearer {{tok}}"}}
if data is not None:
    headers["Content-Type"] = "application/json"
req = urllib.request.Request(url, data=data, method={method!r}, headers=headers)
with urllib.request.urlopen(req, timeout=8) as r:
    print(r.read().decode("utf-8", errors="replace"))
"""
    r = subprocess.run(
        ["ssh", *ssh_opts, "-p", str(port), f"{user}@{host}", "tr -d '\\r' | python3 -"],
        input=remote_py,
        capture_output=True,
        text=True,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if r.returncode != 0:
        err = (r.stderr or r.stdout or "").strip()
        print(f"  ⚠️ [{label}] 推送通知失败：{err[:220]}")
        return
    try:
        res = json.loads((r.stdout or "").strip() or "{}")
        pushed = int(res.get("notified_nodes") or 0)
        online = int(res.get("online_nodes") or 0)
        verb = "已清除公告" if notice is None else "已推送推荐通知"
        print(f"  📣 [{label}] {verb}（已实时触达 {pushed}/{online} 个在线节点，新上线节点将自动补推）")
    except Exception:
        print(f"  📣 [{label}] {(r.stdout or '').strip()[:180]}")


def _resolve_targets(cfg: dict, args: argparse.Namespace) -> list[dict]:
    """Resolve one or more relay upload targets from CLI flags or publish.local.json `targets`."""
    if args.host:
        return [
            {
                "name": "cli",
                "host": args.host,
                "user": args.user,
                "port": args.port,
                "ssh_key": args.ssh_key,
                "known_hosts": args.known_hosts,
                "releases_dir": args.releases_dir,
                "proxy_jump": args.proxy_jump,
                "proxy_key": args.proxy_key,
                "strict_host_key": "accept-new",
            }
        ]
    raw_targets = cfg.get("targets")
    if isinstance(raw_targets, list) and raw_targets:
        out: list[dict] = []
        only = {x.strip().lower() for x in (args.target or []) if x.strip()}
        for idx, t in enumerate(raw_targets):
            if not isinstance(t, dict) or not t.get("host"):
                continue
            tname = str(t.get("name") or f"target-{idx + 1}").strip()
            if only and tname.lower() not in only:
                continue
            out.append(
                {
                    "name": tname,
                    "host": str(t.get("host") or "").strip(),
                    "user": str(t.get("user") or cfg.get("vps_user") or "root").strip(),
                    "port": int(t.get("port") or cfg.get("vps_port") or 22),
                    "ssh_key": str(t.get("ssh_key") or cfg.get("ssh_key") or "").strip(),
                    "known_hosts": str(t.get("known_hosts") or "").strip(),
                    "releases_dir": str(t.get("releases_dir") or cfg.get("releases_dir") or "/opt/zhongling/releases").strip(),
                    "proxy_jump": str(t.get("proxy_jump") or "").strip(),
                    "proxy_key": str(t.get("proxy_key") or "").strip(),
                    "strict_host_key": str(t.get("strict_host_key") or "accept-new").strip(),
                }
            )
        if not out:
            raise RuntimeError("publish.local.json 的 targets 未匹配到任何发布目标")
        return out
    return [
        {
            "name": "default",
            "host": os.environ.get("SWARMUNITY_VPS_HOST") or str(cfg.get("vps_host") or ""),
            "user": args.user,
            "port": args.port,
            "ssh_key": args.ssh_key,
            "known_hosts": args.known_hosts,
            "releases_dir": args.releases_dir,
            "proxy_jump": args.proxy_jump,
            "proxy_key": args.proxy_key,
            "strict_host_key": "yes" if args.known_hosts else "accept-new",
        }
    ]


def main() -> None:
    cfg = _load_publish_config()
    parser = argparse.ArgumentParser(description="打包并发布 Swarmunity 公网 OTA 代码包（支持门户统一分发或 SSH 直传）")
    parser.add_argument("--version", default="", help="版本号（默认 YYYY.MM.DD-HHMM）")
    parser.add_argument("--notes", default="", help="本次更新简述")
    parser.add_argument(
        "--signing-key-file",
        default=os.environ.get("SWARMUNITY_OTA_SIGNING_KEY_FILE", ""),
        help="离线 Ed25519 PEM 私钥路径（仅本地读取，不上传）",
    )
    parser.add_argument(
        "--signing-key-id",
        default=os.environ.get("SWARMUNITY_OTA_SIGNING_KEY_ID") or PRODUCTION_KEY_ID,
        help="与中继/客户端信任配置匹配的 OTA 公钥 ID",
    )
    parser.add_argument("--build", action="store_true", help="发布前先执行 npm run build")
    parser.add_argument("--sync-relay", action="store_true", help="顺带通过 SSH 同步中继服务文件并重启中继")
    parser.add_argument("--notify", action="store_true", help="显式向旧版本节点推送本版推荐更新浮卡（默认静默仅亮设置红点）")
    parser.add_argument("--notify-title", default="", help="搭配 --notify 使用的自定义通知标题")
    parser.add_argument("--notify-ttl-hours", type=float, default=168.0, help="推荐通知/公告有效期（小时，默认 168=7天）")
    parser.add_argument("--announce", default="", help="仅向中继发送一条全网公告正文（不发布 OTA 代码包）")
    parser.add_argument("--announce-title", default="", help="搭配 --announce 使用的公告标题")
    parser.add_argument("--announce-url", default="", help="搭配 --announce 使用的可选 https:// 跳转链接")
    parser.add_argument("--clear-notice", action="store_true", help="立即清除中继上当前生效的 1 条推荐通知/公告（不发布 OTA）")
    parser.add_argument("--portal-url", default=os.environ.get("SWARMUNITY_PORTAL_URL") or str(cfg.get("portal_url") or ""), help="门户统一发布地址（如 https://portal.example.com）")
    parser.add_argument("--portal-token", default=os.environ.get("SWARMUNITY_OTA_TOKEN") or str(cfg.get("portal_token") or ""), help="门户 OTA 发布令牌（支持 SWARMUNITY_OTA_TOKEN 环境变量）")
    parser.add_argument("--direct-ssh", action="store_true", help="跳过门户，强制使用 SSH 直传到中继")
    parser.add_argument("--no-sync-relays", action="store_true", help="推送到门户时仅落盘 SSOT，不等待立即同步各中继")
    parser.add_argument("--target", action="append", default=[], help="仅发布到 publish.local.json 中指定名称的目标（可重复）")
    parser.add_argument("--host", default="", help="显式指定单台目标主机（覆盖 targets）")
    parser.add_argument("--user", default=os.environ.get("SWARMUNITY_VPS_USER") or cfg.get("vps_user", "root"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("SWARMUNITY_VPS_PORT") or cfg.get("vps_port") or 22))
    parser.add_argument("--ssh-key", default=os.environ.get("SWARMUNITY_SSH_KEY") or cfg.get("ssh_key", ""))
    parser.add_argument("--known-hosts", default=os.environ.get("SWARMUNITY_KNOWN_HOSTS") or cfg.get("known_hosts", ""))
    parser.add_argument("--proxy-jump", default=os.environ.get("SWARMUNITY_PROXY_JUMP") or "")
    parser.add_argument("--proxy-key", default=os.environ.get("SWARMUNITY_PROXY_KEY") or "")
    parser.add_argument("--releases-dir", default=os.environ.get("SWARMUNITY_RELEASES_DIR") or cfg.get("releases_dir", "/opt/zhongling/releases"))
    args = parser.parse_args()

    # Standalone notice broadcast / clear mode (no OTA bundle build/publish)
    if args.clear_notice or args.announce.strip():
        targets = _resolve_targets(cfg, args)
        notice_obj = None
        if not args.clear_notice:
            ann_body = args.announce.strip()
            ann_title = args.announce_title.strip() or "Swarmunity 通知"
            ann_url = args.announce_url.strip()
            notice_obj = {
                "kind": "announcement",
                "title": ann_title,
                "body": ann_body,
                "action_type": "link" if ann_url else "none",
                "action_url": ann_url,
                "ttl_hours": args.notify_ttl_hours,
            }
        for t in targets:
            _push_relay_notice_via_ssh(
                notice_obj,
                host=t["host"],
                user=t["user"],
                port=t["port"],
                ssh_key=t["ssh_key"],
                known_hosts=t["known_hosts"],
                name=t["name"],
                proxy_jump=t["proxy_jump"],
                proxy_key=t["proxy_key"],
                strict_host_key=t["strict_host_key"],
            )
        return

    use_portal = bool(args.portal_url.strip()) and not args.direct_ssh and not args.host
    targets = _resolve_targets(cfg, args) if (not use_portal or args.sync_relay or args.notify) else []

    if args.build:
        _build_frontend()

    print("  🔍 正在执行 Python 语法预检...")
    _compile_check()

    ver = args.version.strip() or _default_version()
    tar_bytes, manifest = _pack_bundle(ver, args.notes.strip())
    manifest = _sign_release_manifest(manifest, args.signing_key_file.strip(), args.signing_key_id.strip())

    if use_portal:
        if args.sync_relay:
            for t in targets:
                _sync_relay_files_only(
                    host=t["host"],
                    user=t["user"],
                    port=t["port"],
                    releases_dir=t["releases_dir"],
                    ssh_key=t["ssh_key"],
                    known_hosts=t["known_hosts"],
                    name=t["name"],
                    proxy_jump=t["proxy_jump"],
                    proxy_key=t["proxy_key"],
                    strict_host_key=t["strict_host_key"],
                )
        portal_res = _publish_to_portal(
            tar_bytes,
            manifest,
            portal_url=args.portal_url.strip(),
            portal_token=args.portal_token.strip(),
            sync_relays=not args.no_sync_relays,
            notify=bool(args.notify),
            notify_title=args.notify_title.strip(),
            notify_ttl_hours=args.notify_ttl_hours,
        )
        dest_desc = f"portal:{args.portal_url.strip().rstrip('/')}"
        if args.notify and not portal_res.get("notice_notified_nodes") and not portal_res.get("notice"):
            rec_notice = {
                "kind": "ota_recommend",
                "title": args.notify_title.strip() or f"推荐更新至 {manifest['version']}",
                "body": manifest["notes"] or "包含重要改进与问题修复，建议交由助理安全升级。",
                "target_version": manifest["version"],
                "bundle_sha256": manifest["sha256"],
                "action_type": "delegate_ota",
                "ttl_hours": args.notify_ttl_hours,
            }
            for t in targets:
                _push_relay_notice_via_ssh(
                    rec_notice,
                    host=t["host"],
                    user=t["user"],
                    port=t["port"],
                    ssh_key=t["ssh_key"],
                    known_hosts=t["known_hosts"],
                    name=t["name"],
                    proxy_jump=t["proxy_jump"],
                    proxy_key=t["proxy_key"],
                    strict_host_key=t["strict_host_key"],
                )
    else:
        for t in targets:
            _upload_to_vps(
                tar_bytes,
                manifest,
                host=t["host"],
                user=t["user"],
                port=t["port"],
                releases_dir=t["releases_dir"],
                ssh_key=t["ssh_key"],
                known_hosts=t["known_hosts"],
                also_sync_relay=args.sync_relay,
                name=t["name"],
                proxy_jump=t["proxy_jump"],
                proxy_key=t["proxy_key"],
                strict_host_key=t["strict_host_key"],
            )
            if args.notify:
                rec_notice = {
                    "kind": "ota_recommend",
                    "title": args.notify_title.strip() or f"推荐更新至 {manifest['version']}",
                    "body": manifest["notes"] or "包含重要改进与问题修复，建议交由助理安全升级。",
                    "target_version": manifest["version"],
                    "bundle_sha256": manifest["sha256"],
                    "action_type": "delegate_ota",
                    "ttl_hours": args.notify_ttl_hours,
                }
                _push_relay_notice_via_ssh(
                    rec_notice,
                    host=t["host"],
                    user=t["user"],
                    port=t["port"],
                    ssh_key=t["ssh_key"],
                    known_hosts=t["known_hosts"],
                    name=t["name"],
                    proxy_jump=t["proxy_jump"],
                    proxy_key=t["proxy_key"],
                    strict_host_key=t["strict_host_key"],
                )
        dest_desc = ", ".join(t["name"] for t in targets)

    # Record local release_info.json so this node knows it matches the published build
    local_info = {
        "version": manifest["version"],
        "bundle_sha256": manifest["sha256"],
        "published_at": manifest["published_at"],
        "notes": manifest["notes"],
        "installed_at": _utc_now_iso(),
    }
    (ROOT / "release_info.json").write_text(
        json.dumps(local_info, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(f"  ✅ 发布完成（{dest_desc}）！版本 {manifest['version']} ({manifest['file_count']} 个文件, {manifest['size'] / 1024:.1f} KB)")
    print("  📡 开启 auto_update 的远端节点将在空闲时自动拉取更新，也可在设置里一键更新。")


if __name__ == "__main__":
    main()
