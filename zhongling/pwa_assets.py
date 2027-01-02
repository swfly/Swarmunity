"""Public PWA install-shell asset server shared by Relay and Local Web UI.

Serves ONLY the audited static PWA assets under `/pwa/` with:
- Exact MIME types (`application/manifest+json`, `text/javascript`, `text/css`, `image/png`, `text/html`)
- `Cache-Control: no-cache` on `/pwa/` shell, manifest, and service worker responses
- Strict `/pwa/`-only CSP (`default-src 'self'; base-uri 'none'; object-src 'none'; frame-ancestors 'none'; form-action 'none'; img-src 'self' data:`)
- `Referrer-Policy: no-referrer`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`
- NEVER sets `Service-Worker-Allowed` (SW scope stays strictly confined to `/pwa/`)
- Strict filename allowlist (zero arbitrary disk reads or path traversal)
"""

from __future__ import annotations

import html
import json
import re
from pathlib import Path

from fastapi.responses import RedirectResponse, Response

from .config import WEB_DIR

PWA_STATIC_DIR = WEB_DIR / "pwa"

PWA_STRICT_CSP = (
    "default-src 'self'; "
    "base-uri 'none'; "
    "object-src 'none'; "
    "frame-ancestors 'none'; "
    "form-action 'none'; "
    "img-src 'self' data:"
)

# Strict allowlist of static files served from `web/pwa/` (never resolve arbitrary paths)
PWA_DISK_FILES: dict[str, str] = {
    "app.css": "text/css; charset=utf-8",
    "app.js": "text/javascript; charset=utf-8",
    "register.js": "text/javascript; charset=utf-8",
    "sw.js": "text/javascript; charset=utf-8",
    "icons/icon-192.png": "image/png",
    "icons/icon-512.png": "image/png",
    "icons/apple-touch-icon.png": "image/png",
    "icons/maskable-512.png": "image/png",
}

_SAFE_PREFIX_RE = re.compile(r"^/[A-Za-z0-9._/-]*$")
_SAFE_HOST_RE = re.compile(r"^[A-Za-z0-9.\[\]:_-]{1,128}$")


def normalize_url_prefix(raw_prefix: str) -> str:
    """Normalize an optional reverse-proxy prefix (e.g. '/zl') safely."""
    raw = str(raw_prefix or "").split(",")[0].strip()
    if not raw or raw == "/":
        return ""
    if not raw.startswith("/"):
        raw = "/" + raw
    raw = raw.rstrip("/")
    if not raw or ".." in raw or "\\" in raw or "//" in raw or not _SAFE_PREFIX_RE.fullmatch(raw):
        return ""
    return raw


def _base_pwa_headers() -> dict[str, str]:
    return {
        "Cache-Control": "no-cache",
        "Content-Security-Policy": PWA_STRICT_CSP,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
    }


def _sanitize_rel_path(rel_path: str) -> str | None:
    raw = str(rel_path or "")
    if "\x00" in raw or "\\" in raw:
        return None
    clean = raw.lstrip("/")
    if not clean:
        return ""
    if ".." in clean.split("/") or "//" in clean:
        return None
    return clean


def _sanitize_host_label(raw_host: str, fallback: str) -> str:
    h = str(raw_host or "").split(",")[0].strip()
    if h and _SAFE_HOST_RE.fullmatch(h):
        return h
    return fallback


def build_pwa_manifest_bytes(
    *,
    url_prefix: str = "",
    brand_name: str = "Swarmunity",
    description: str = "Swarmunity 多 Agent 工作台（同域全屏体验）",
) -> bytes:
    prefix = normalize_url_prefix(url_prefix)
    root_url = f"{prefix}/" if prefix else "/"
    pwa_id = f"{prefix}/pwa/" if prefix else "/pwa/"
    name = (brand_name or "Swarmunity").strip() or "Swarmunity"
    payload = {
        "id": pwa_id,
        "name": name,
        "short_name": name,
        "lang": "zh-CN",
        "description": description,
        "start_url": root_url,
        "scope": root_url,
        "display": "standalone",
        "theme_color": "#151619",
        "background_color": "#151619",
        "icons": [
            {
                "src": "./icons/icon-192.png",
                "sizes": "192x192",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "./icons/icon-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "any",
            },
            {
                "src": "./icons/maskable-512.png",
                "sizes": "512x512",
                "type": "image/png",
                "purpose": "maskable",
            },
        ],
    }
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def build_pwa_index_html_bytes(
    *,
    url_prefix: str = "",
    host_label: str = "",
    brand_name: str = "Swarmunity",
) -> bytes:
    prefix = normalize_url_prefix(url_prefix)
    primary_href = f"{prefix}/" if prefix else "/"
    brand = html.escape((brand_name or "Swarmunity").strip() or "Swarmunity")
    domain = html.escape(_sanitize_host_label(host_label, brand_name or "Swarmunity"))
    doc = f"""<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
  <meta name="color-scheme" content="light dark">
  <meta name="theme-color" media="(prefers-color-scheme: light)" content="#fafaf8">
  <meta name="theme-color" media="(prefers-color-scheme: dark)" content="#141619">
  <meta name="referrer" content="no-referrer">
  <meta name="apple-mobile-web-app-capable" content="yes">
  <meta name="apple-mobile-web-app-title" content="{brand}">
  <title>{brand}</title>
  <link rel="manifest" href="./manifest.webmanifest">
  <link rel="apple-touch-icon" href="./icons/apple-touch-icon.png">
  <link rel="icon" type="image/png" sizes="192x192" href="./icons/icon-192.png">
  <link rel="stylesheet" href="./app.css">
  <script defer src="./app.js"></script>
  <script defer src="./register.js"></script>
</head>
<body>
  <main>
    <img class="brand" src="./icons/icon-512.png" alt="" width="100" height="100">
    <h1>{brand}</h1>
    <p class="domain" lang="en">{domain}</p>
    <div class="actions">
      <a id="login" href="{html.escape(primary_href, quote=True)}">
        进入工作台
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M7 7h10v10M7 17 17 7"/></svg>
      </a>
      <button id="install" type="button" hidden>
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M12 15V3M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5"/></svg>
        <span>安装到主屏幕</span>
      </button>
      <p id="installed" role="status" hidden>
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M20 6 9 17l-5-5"/></svg>
        已安装
      </p>
    </div>
    <p id="status" role="status"></p>
    <p class="alt-note">工作台同域全屏入口 · 安装到主屏幕后直接留在工作台，不弹浏览器地址栏</p>
  </main>
  <canvas aria-hidden="true"></canvas>
  <dialog aria-labelledby="help-title" aria-describedby="instructions">
    <div class="heading">
      <h2 id="help-title">安装到主屏幕</h2>
      <button type="button" id="close" aria-label="关闭" autofocus>
        <svg aria-hidden="true" viewBox="0 0 24 24"><path d="M18 6 6 18M6 6l12 12"/></svg>
      </button>
    </div>
    <ol id="instructions"></ol>
  </dialog>
</body>
</html>
"""
    return doc.encode("utf-8")


def build_pwa_redirect(*, url_prefix: str = "") -> RedirectResponse:
    prefix = normalize_url_prefix(url_prefix)
    target = f"{prefix}/pwa/" if prefix else "/pwa/"
    return RedirectResponse(url=target, status_code=302, headers=_base_pwa_headers())


def serve_pwa_asset(
    rel_path: str,
    *,
    url_prefix: str = "",
    host_label: str = "",
    brand_name: str = "Swarmunity",
    description: str = "Swarmunity 多 Agent 工作台（同域全屏体验）",
    head_only: bool = False,
    static_dir: Path | None = None,
) -> Response:
    """Serve an allowlisted public PWA asset with strict security headers and MIME types."""
    headers = _base_pwa_headers()
    clean = _sanitize_rel_path(rel_path)
    if clean is None:
        return Response(
            content=b"" if head_only else b"Not Found",
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )

    if clean in ("", "index.html"):
        body = build_pwa_index_html_bytes(
            url_prefix=url_prefix,
            host_label=host_label,
            brand_name=brand_name,
        )
        return Response(
            content=b"" if head_only else body,
            status_code=200,
            media_type="text/html; charset=utf-8",
            headers=headers,
        )

    if clean == "manifest.webmanifest":
        body = build_pwa_manifest_bytes(
            url_prefix=url_prefix,
            brand_name=brand_name,
            description=description,
        )
        return Response(
            content=b"" if head_only else body,
            status_code=200,
            media_type="application/manifest+json; charset=utf-8",
            headers=headers,
        )

    mime = PWA_DISK_FILES.get(clean)
    if not mime:
        return Response(
            content=b"" if head_only else b"Not Found",
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )

    base = (static_dir or PWA_STATIC_DIR).resolve()
    file_path = (base / clean).resolve()
    try:
        file_path.relative_to(base)
    except ValueError:
        return Response(
            content=b"" if head_only else b"Not Found",
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )

    if not file_path.is_file():
        return Response(
            content=b"" if head_only else b"Not Found",
            status_code=404,
            media_type="text/plain; charset=utf-8",
            headers=headers,
        )

    body = file_path.read_bytes()
    return Response(
        content=b"" if head_only else body,
        status_code=200,
        media_type=mime,
        headers=headers,
    )
