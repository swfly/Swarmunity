"""Unit tests for Binary Frame tunnel streaming, Server-Timing, per-node relay media LRU cache,
WebP image preview caching, and faststart video preview + graceful fallbacks."""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import os
import tempfile
import time
from pathlib import Path
from unittest import mock

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from zhongling import media_viewer, relay, ui_server
from zhongling.relay import (
    _NodeTunnel,
    _forward_http_stream_via_tunnel,
    _forward_http_via_tunnel,
    relay_state,
)
from zhongling.tunnel_proto import (
    NodeMediaLRUCache,
    format_server_timing,
    pack_binary_frame,
    unpack_binary_frame,
)


def test_binary_frame_pack_unpack_and_validation():
    payload = bytes(range(256)) * 100
    hdr = {"type": "http_resp_bin", "id": "abc123", "status": 200, "local_ms": 4.2}
    frame = pack_binary_frame(hdr, payload)
    # Zero base64 overhead: frame length is 4 + len(json) + len(payload)
    assert len(frame) < len(payload) + 120
    got_hdr, got_payload = unpack_binary_frame(frame)
    assert got_hdr == hdr
    assert got_payload == payload

    # Empty payload works cleanly
    f_empty = pack_binary_frame({"type": "http_stream_chunk", "id": "x"}, b"")
    h2, p2 = unpack_binary_frame(f_empty)
    assert h2["type"] == "http_stream_chunk" and p2 == b""

    with pytest.raises(ValueError):
        unpack_binary_frame(b"\x00\x01")
    with pytest.raises(ValueError):
        unpack_binary_frame(b"\x00\x00\x00\x99{}")


def test_format_server_timing_sanitizes():
    s = format_server_timing([("local", 12.34, "3721"), ("tunnel_ttfb", 45.6, 'bin;stream"x')])
    assert 'local;dur=12.3;desc="3721"' in s
    assert 'tunnel_ttfb;dur=45.6;desc="binstreamx"' in s


def test_node_media_lru_cache_strict_isolation_and_eviction():
    cache = NodeMediaLRUCache(max_bytes=100, max_entry_bytes=60, ttl_sec=60.0)
    assert cache.put("nodeA", "/api/media/render", "path=a.png", "", 200, {"content-type": "image/webp", "ETag": 'W/"1"'}, b"A" * 50)
    # Strict node_id isolation: nodeB MUST NEVER see nodeA's cached bytes
    assert cache.get("nodeB", "/api/media/render", "path=a.png", "") is None
    hit_a = cache.get("nodeA", "/api/media/render", "path=a.png", "")
    assert hit_a is not None
    assert hit_a[2] == b"A" * 50 and hit_a[3] == 'W/"1"'

    # NodeB stores its own entry at the exact same path -> both coexist (total = 100)
    assert cache.put("nodeB", "/api/media/render", "path=a.png", "", 200, {"content-type": "image/webp"}, b"B" * 50)
    assert cache.total_bytes == 100
    assert cache.get("nodeA", "/api/media/render", "path=a.png", "")[2] == b"A" * 50
    assert cache.get("nodeB", "/api/media/render", "path=a.png", "")[2] == b"B" * 50

    # Adding a 3rd 40-byte entry evicts least-recently-used (nodeA was accessed before nodeB)
    assert cache.put("nodeA", "/api/media/raw", "path=v.mp4", "bytes=0-39", 206, {"content-type": "video/mp4"}, b"C" * 40)
    assert cache.total_bytes <= 100
    assert cache.get("nodeA", "/api/media/render", "path=a.png", "") is None
    assert cache.get("nodeB", "/api/media/render", "path=a.png", "") is not None

    # clear_node only affects target node
    cache.clear_node("nodeA")
    assert cache.get("nodeA", "/api/media/raw", "path=v.mp4", "bytes=0-39") is None
    assert cache.get("nodeB", "/api/media/render", "path=a.png", "") is not None

    # TTL expiration
    short_cache = NodeMediaLRUCache(max_bytes=100, max_entry_bytes=60, ttl_sec=0.01)
    short_cache.put("nodeA", "/api/media/render", "q", "", 200, {}, b"12345")
    time.sleep(0.05)
    assert short_cache.get("nodeA", "/api/media/render", "q", "") is None


def test_relay_forward_binary_and_legacy_json_fallback():
    async def _run():
        class _FakeWS:
            def __init__(self, mode: str) -> None:
                self.mode = mode
                self.sent: list[dict] = []

            async def send_text(self, raw: str) -> None:
                msg = json.loads(raw)
                self.sent.append(msg)
                if msg.get("type") == "http_req":
                    rid = msg["id"]
                    fut = tunnel.pending_http.pop(rid)
                    if self.mode == "bin":
                        fut.set_result(
                            {
                                "type": "http_resp_bin",
                                "id": rid,
                                "status": 200,
                                "headers": {"content-type": "image/webp"},
                                "body_bytes": b"\x89PNG-raw-bin-data",
                                "local_ms": 7.5,
                                "_proto": "bin",
                            }
                        )
                    elif self.mode == "bin_gz":
                        gz = gzip.compress(b"hello-bin-gz" * 50)
                        fut.set_result(
                            {
                                "type": "http_resp_bin",
                                "id": rid,
                                "status": 200,
                                "headers": {"content-type": "application/json"},
                                "body_bytes": gz,
                                "body_gz": True,
                                "local_ms": 3.0,
                                "_proto": "bin",
                            }
                        )
                    else:
                        # Legacy JSON + base64 bridge response
                        fut.set_result(
                            {
                                "type": "http_resp",
                                "id": rid,
                                "status": 200,
                                "headers": {"content-type": "text/plain"},
                                "body_b64": base64.b64encode(b"legacy-ok").decode("ascii"),
                            }
                        )

        old_tunnels = dict(relay_state.tunnels)
        try:
            for mode in ("bin", "bin_gz", "legacy"):
                ws = _FakeWS(mode)
                tunnel = _NodeTunnel(node_id="test-bin-node", ws=ws)  # type: ignore[arg-type]
                relay_state.tunnels["test-bin-node"] = tunnel
                st, hdrs, body = await _forward_http_via_tunnel("test-bin-node", "GET", "/api/ping")
                assert st == 200
                assert "server-timing" in hdrs
                if mode == "bin":
                    assert body == b"\x89PNG-raw-bin-data"
                    assert 'desc="bin"' in hdrs["server-timing"]
                    assert "local;dur=7.5" in hdrs["server-timing"]
                elif mode == "bin_gz":
                    assert body == b"hello-bin-gz" * 50
                    assert 'desc="bin-gz"' in hdrs["server-timing"]
                else:
                    assert body == b"legacy-ok"
                    assert 'desc="json"' in hdrs["server-timing"]
        finally:
            relay_state.tunnels.clear()
            relay_state.tunnels.update(old_tunnels)

    asyncio.run(_run())


def test_relay_binary_stream_and_cancel_and_cache_capture():
    async def _run():
        sent_msgs: list[dict] = []

        class _FakeStreamWS:
            async def send_text(self, raw: str) -> None:
                msg = json.loads(raw)
                sent_msgs.append(msg)
                if msg.get("type") == "http_req" and msg.get("stream"):
                    rid = msg["id"]
                    start_fut, chunk_q = tunnel.pending_streams[rid]
                    start_fut.set_result(
                        {
                            "type": "http_stream_start",
                            "id": rid,
                            "status": 206,
                            "headers": {
                                "content-type": "video/mp4",
                                "content-range": "bytes 0-11/100",
                                "content-length": "12",
                                "etag": 'W/"vid1"',
                            },
                            "local_ms": 5.2,
                        }
                    )
                    await chunk_q.put(b"AAAA")
                    await chunk_q.put(b"BBBB")
                    await chunk_q.put(b"CCCC")
                    await chunk_q.put(None)

        old_tunnels = dict(relay_state.tunnels)
        relay_state.media_cache.clear_node("stream-node")
        try:
            tunnel = _NodeTunnel(
                node_id="stream-node",
                ws=_FakeStreamWS(),  # type: ignore[arg-type]
                capabilities={"http_resp_bin", "http_stream_bin"},
            )
            relay_state.tunnels["stream-node"] = tunnel
            ckey = ("stream-node", "/api/media/raw", "path=v.mp4", "bytes=0-11")
            st, hdrs, it = await _forward_http_stream_via_tunnel(
                "stream-node",
                "GET",
                "/api/media/raw",
                "path=v.mp4",
                headers={"range": "bytes=0-11"},
                cache_key=ckey,
            )
            assert st == 206
            assert 'desc="bin-stream"' in hdrs.get("server-timing", "")
            assert "local;dur=5.2" in hdrs.get("server-timing", "")
            chunks = [c async for c in it]
            assert chunks == [b"AAAA", b"BBBB", b"CCCC"]

            # Clean EOF should have populated per-node relay media cache
            cached = relay_state.media_cache.get(*ckey)
            assert cached is not None
            assert cached[0] == 206 and cached[2] == b"AAAABBBBCCCC" and cached[3] == 'W/"vid1"'
            # Different node cannot read it
            assert relay_state.media_cache.get("other-node", "/api/media/raw", "path=v.mp4", "bytes=0-11") is None
        finally:
            relay_state.media_cache.clear_node("stream-node")
            relay_state.tunnels.clear()
            relay_state.tunnels.update(old_tunnels)

    asyncio.run(_run())


def test_webp_image_preview_cache_and_original_mode():
    import numpy as np

    with tempfile.TemporaryDirectory() as tmp:
        img_path = Path(tmp) / "render_big.png"
        # Realistic smooth 2000x1200 render-like gradient + mild dithering (large PNG -> tiny WebP)
        rng = np.random.default_rng(42)
        yy, xx = np.mgrid[0:1200, 0:2000]
        r = np.clip((xx / 2000.0) * 230 + rng.integers(-6, 7, size=(1200, 2000)), 0, 255).astype(np.uint8)
        g = np.clip((yy / 1200.0) * 230 + rng.integers(-6, 7, size=(1200, 2000)), 0, 255).astype(np.uint8)
        b = np.clip(((xx + yy) / 3200.0) * 200 + rng.integers(-6, 7, size=(1200, 2000)), 0, 255).astype(np.uint8)
        Image.fromarray(np.stack([r, g, b], axis=-1)).save(img_path, format="PNG")
        orig_size = img_path.stat().st_size

        # 1) Preview WebP (max_dim=1440, quality=82): first call miss, second call hit
        d1, m1, et1, hit1 = media_viewer.render_media_image_cached(str(img_path), max_dim=1440, fmt="webp", quality=82)
        assert m1 == "image/webp"
        assert hit1 is False
        assert len(d1) < orig_size * 0.25  # Dramatic compression ratio on noisy/rendered PNG!
        d2, m2, et2, hit2 = media_viewer.render_media_image_cached(str(img_path), max_dim=1440, fmt="webp", quality=82)
        assert hit2 is True and d2 == d1 and et2 == et1

        # 2) Original 1:1 mode (max_dim=0): returns exact lossless PNG bytes
        raw_d, raw_m, _, _ = media_viewer.render_media_image_cached(str(img_path), max_dim=0, fmt="png")
        assert raw_m == "image/png"
        assert raw_d == img_path.read_bytes()

        # 3) /api/media/render returns ETag + 304 Not Modified on If-None-Match
        client = TestClient(ui_server.app)
        r1 = client.get("/api/media/render", params={"path": str(img_path), "max_dim": 1440, "fmt": "webp", "quality": 82})
        assert r1.status_code == 200
        assert r1.headers.get("etag") == et1
        assert "server-timing" in r1.headers
        r304 = client.get(
            "/api/media/render",
            params={"path": str(img_path), "max_dim": 1440, "fmt": "webp", "quality": 82},
            headers={"If-None-Match": et1},
        )
        assert r304.status_code == 304


def test_video_preview_fallback_when_no_ffmpeg_and_lru_eviction():
    with tempfile.TemporaryDirectory() as tmp:
        vid = Path(tmp) / "clip.mp4"
        # Fake 5MB mp4 with mdat before moov (non-faststart)
        vid.write_bytes(b"\x00\x00\x00\x18ftypisom" + b"mdat" + (b"\x00" * (5 * 1024 * 1024)) + b"moov")
        cdir = Path(tmp) / "vcache"

        assert media_viewer.is_mp4_moov_at_head(vid) is False

        # When ffmpeg is unavailable -> graceful fallback to original without modifying it
        with mock.patch.object(
            media_viewer,
            "detect_ffmpeg_capabilities",
            return_value={"ffmpeg": "", "has_nvenc": False, "has_x264": False, "preferred_encoder": ""},
        ):
            out_p, tag = media_viewer.get_or_build_video_preview(str(vid), cache_dir=cdir)
            assert out_p == vid.resolve()
            assert tag == "fallback-original"

        # Verify disk LRU eviction respects max_cache_bytes
        cdir.mkdir(parents=True, exist_ok=True)
        f1 = cdir / "vp_old.mp4"
        f2 = cdir / "vp_mid.mp4"
        f3 = cdir / "vp_new.mp4"
        f1.write_bytes(b"1" * 1000)
        f2.write_bytes(b"2" * 1000)
        f3.write_bytes(b"3" * 1000)
        os.utime(f1, (1000, 1000))
        os.utime(f2, (2000, 2000))
        os.utime(f3, (3000, 3000))
        media_viewer._evict_video_cache_lru(cdir, max_bytes=2100)
        assert not f1.exists()
        assert f2.exists() and f3.exists()


def test_relay_api_proxy_media_cache_hit_304_and_isolation():
    relay_state.media_cache.clear_node("node-x")
    relay_state.media_cache.clear_node("node-y")
    try:
        # Unversioned media requests MUST NOT hit the 600s VPS media cache (edited files would serve stale!)
        assert relay._is_cacheable_media_request("GET", "media/raw", "path=paper.pdf") is False
        assert relay._is_cacheable_media_request("GET", "media/render", "path=test.png&max_dim=1440") is False
        assert relay._is_cacheable_media_request("GET", "media/raw", "path=paper.pdf&v=1000_200&download=1") is False
        assert relay._is_cacheable_media_request("GET", "media/raw", "path=paper.pdf&v=1000_200") is True
        assert relay._is_cacheable_media_request("GET", "media/render", "path=test.png&max_dim=1440&v=1000_200") is True

        relay_state.media_cache.put(
            "node-x",
            "/api/media/render",
            "path=test.png&max_dim=1440&v=1000_200",
            "",
            200,
            {"content-type": "image/webp", "etag": 'W/"etag-x"', "cache-control": "private, max-age=300"},
            b"WEBP-BYTES-NODE-X",
        )
        client = TestClient(relay.app, raise_server_exceptions=False)

        # node-x hits cache directly with zero tunnel call when content-versioned (`v=...`)
        with mock.patch.object(relay, "_require_authed_node", return_value="node-x"):
            r1 = client.get("/api/media/render", params={"path": "test.png", "max_dim": "1440", "v": "1000_200"})
            assert r1.status_code == 200
            assert r1.content == b"WEBP-BYTES-NODE-X"
            assert r1.headers.get("x-swarmunity-media-cache") == "hit"
            assert 'cache;dur=' in (r1.headers.get("server-timing") or "")

            r304 = client.get(
                "/api/media/render",
                params={"path": "test.png", "max_dim": "1440", "v": "1000_200"},
                headers={"If-None-Match": 'W/"etag-x"'},
            )
            assert r304.status_code == 304

            # Unversioned request bypasses media_cache (falls through to offline tunnel 503 instead of stale hit)
            r_unver = client.get("/api/media/render", params={"path": "test.png", "max_dim": "1440"})
            assert r_unver.status_code == 503

        # node-y MUST NOT hit node-x's cache (falls through to offline tunnel 503)
        with mock.patch.object(relay, "_require_authed_node", return_value="node-y"):
            ry = client.get("/api/media/render", params={"path": "test.png", "max_dim": "1440", "v": "1000_200"})
            assert ry.status_code == 503
    finally:
        relay_state.media_cache.clear_node("node-x")
        relay_state.media_cache.clear_node("node-y")


def test_ui_media_cache_headers_and_fresh_read_after_edit(tmp_path):
    from zhongling import ui_server

    f = tmp_path / "draft.txt"
    f.write_text("version-1", encoding="utf-8")
    client = TestClient(ui_server.app)

    r_insp = client.get("/api/media/inspect", params={"path": str(f)})
    assert r_insp.status_code == 200
    assert "no-store" in (r_insp.headers.get("cache-control") or "")

    r_unver = client.get("/api/media/raw", params={"path": str(f)})
    assert r_unver.status_code == 200
    assert r_unver.text == "version-1"
    assert "no-cache" in (r_unver.headers.get("cache-control") or "")

    r_ver = client.get("/api/media/raw", params={"path": str(f), "v": "1000_9"})
    assert r_ver.status_code == 200
    assert "max-age=300" in (r_ver.headers.get("cache-control") or "")

    # Edit file in place -> unversioned and new-versioned reads must return updated bytes immediately
    f.write_text("version-2-updated", encoding="utf-8")
    r_after = client.get("/api/media/raw", params={"path": str(f)})
    assert r_after.status_code == 200
    assert r_after.text == "version-2-updated"


def test_video_preview_real_ffmpeg_faststart_and_cache_hit():
    import subprocess

    caps = media_viewer.detect_ffmpeg_capabilities(force=True)
    if not caps.get("ffmpeg"):
        pytest.skip("ffmpeg not installed on host")

    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "src_1080p.mp4"
        cdir = Path(tmp) / "vcache"
        # Create a 1-second 1280x1080 synthetic video (moov at tail by default)
        proc = subprocess.run(
            [
                caps["ffmpeg"], "-y", "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=duration=1:size=1280x1080:rate=24",
                "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                str(src),
            ],
            capture_output=True,
            timeout=20.0,
            **media_viewer._no_window_kwargs(),
        )
        if proc.returncode != 0 or not src.is_file():
            pytest.skip("Could not synthesize test mp4")
        orig_bytes = src.read_bytes()

        out1, tag1 = media_viewer.get_or_build_video_preview(str(src), max_height=720, cache_dir=cdir)
        assert out1.is_file() and out1.stat().st_size > 0
        assert tag1 in ("faststart-remux", "transcoded-nvenc", "transcoded-x264", "original-faststart")
        assert media_viewer.is_mp4_moov_at_head(out1) is True
        # Original file is strictly untouched!
        assert src.read_bytes() == orig_bytes

        if tag1 != "original-faststart":
            # Cache hit MUST succeed without probing ffmpeg (avoids ~160ms cold probe)
            with mock.patch.object(media_viewer, "detect_ffmpeg_capabilities", side_effect=AssertionError("should not probe ffmpeg on cache hit")):
                out2, tag2 = media_viewer.get_or_build_video_preview(str(src), max_height=720, cache_dir=cdir)
            assert out2 == out1 and tag2 == "cache-hit"


def test_tunnel_rate_limit_isolates_nodes_behind_shared_nat():
    st = relay._RelayState()
    shared_ip = "203.0.113.42"
    for _ in range(12):
        st.record_failed_tunnel(shared_ip, "stale-node")
    # Stale node is blocked after 10 failures...
    assert st.check_tunnel_rate_limit(shared_ip, "stale-node") is False
    # ...but a healthy sibling node on the same CGNAT/office NAT IP is NOT locked out!
    assert st.check_tunnel_ip_flood(shared_ip) is True
    assert st.check_tunnel_rate_limit(shared_ip, "healthy-node") is True
    # Web login rate limit for that IP is also unpoisoned
    assert st.check_rate_limit(shared_ip, "healthy-node") is True


def test_a2a_attachment_media_preview_and_sandbox_isolation(tmp_path):
    from zhongling import ui_server

    msg_id = "msg_test_preview_01"
    att_dir = tmp_path / "a2a_attachments" / msg_id
    att_dir.mkdir(parents=True)

    # Create sample PNG, HTML, SVG, MD, and ZIP attachments
    png_path = att_dir / "att_img_chart.png"
    Image.new("RGB", (64, 48), color=(40, 120, 210)).save(png_path, format="PNG")
    html_path = att_dir / "att_html_report.html"
    html_path.write_text("<html><body><h1>Report</h1><script>1+1</script></body></html>", encoding="utf-8")
    svg_path = att_dir / "att_svg_diagram.svg"
    svg_path.write_text("<svg xmlns='http://www.w3.org/2000/svg' width='10' height='10'></svg>", encoding="utf-8")
    md_path = att_dir / "att_md_notes.md"
    md_path.write_text("# Hello\n\nPreview body", encoding="utf-8")
    zip_path = att_dir / "att_zip_pkg.zip"
    zip_path.write_bytes(b"PK\x03\x04dummy")

    att_map = {
        "att_img": (png_path, {"id": "att_img", "name": "chart.png", "mime": "image/png", "size": png_path.stat().st_size}),
        "att_html": (html_path, {"id": "att_html", "name": "report.html", "mime": "text/html", "size": html_path.stat().st_size}),
        "att_svg": (svg_path, {"id": "att_svg", "name": "diagram.svg", "mime": "image/svg+xml", "size": svg_path.stat().st_size}),
        "att_md": (md_path, {"id": "att_md", "name": "notes.md", "mime": "text/markdown", "size": md_path.stat().st_size}),
        "att_zip": (zip_path, {"id": "att_zip", "name": "pkg.zip", "mime": "application/zip", "size": zip_path.stat().st_size}),
    }

    class _FakeA2A:
        def get_attachment_file(self, mid: str, aid: str):
            if mid != msg_id or aid not in att_map:
                raise KeyError(f"missing {mid}/{aid}")
            return att_map[aid]

        def list_message_attachments(self, mid: str):
            if mid != msg_id:
                return []
            return [dict(meta, mtime=fp.stat().st_mtime, local_size=fp.stat().st_size) for fp, meta in att_map.values()]

    client = TestClient(ui_server.app)
    with mock.patch.object(ui_server, "a2a_mgr", _FakeA2A()):
        # 1) Inspect PNG via a2a:// URI -> clean name, empty parent, siblings scoped to message
        r_img = client.get("/api/media/inspect", params={"path": f"a2a://{msg_id}/att_img"})
        assert r_img.status_code == 200
        d_img = r_img.json()
        assert d_img["kind"] == "image"
        assert d_img["name"] == "chart.png"
        assert d_img["path"] == f"a2a://{msg_id}/att_img"
        assert d_img["parent"] == ""
        assert d_img["source"] == "a2a"
        sib_names = [s["name"] for s in d_img["siblings"]]
        assert "chart.png" in sib_names
        assert "report.html" in sib_names
        assert "pkg.zip" not in sib_names

        # 2) Render PNG via /api/media/render
        r_ren = client.get("/api/media/render", params={"path": f"a2a://{msg_id}/att_img", "max_dim": 400})
        assert r_ren.status_code == 200
        assert r_ren.headers["content-type"].startswith("image/")

        # 3) Inspect HTML -> must return sandboxed /api/media/site/{token}/... and NEVER allow inline raw HTML
        r_html = client.get("/api/media/inspect", params={"path": f"a2a://{msg_id}/att_html"})
        assert r_html.status_code == 200
        d_html = r_html.json()
        assert d_html["kind"] == "html"
        assert d_html["name"] == "report.html"
        site_url = d_html["site_url"]
        assert site_url.startswith("/api/media/site/")

        r_site = client.get(site_url)
        assert r_site.status_code == 200
        csp = r_site.headers.get("content-security-policy", "")
        assert "sandbox allow-scripts" in csp
        assert "allow-same-origin" not in csp
        assert "connect-src 'none'" in csp

        # Direct /api/media/raw on a2a:// HTML must force attachment disposition + nosniff
        r_html_raw = client.get("/api/media/raw", params={"path": f"a2a://{msg_id}/att_html"})
        assert r_html_raw.status_code == 200
        assert "attachment" in (r_html_raw.headers.get("content-disposition") or "").lower()
        assert 'filename="report.html"' in (r_html_raw.headers.get("content-disposition") or "")
        assert r_html_raw.headers.get("x-content-type-options") == "nosniff"

        # 4) SVG via /api/media/raw has sandbox CSP + nosniff
        r_svg_raw = client.get("/api/media/raw", params={"path": f"a2a://{msg_id}/att_svg"})
        assert r_svg_raw.status_code == 200
        assert r_svg_raw.headers.get("content-security-policy") == "sandbox"
        assert r_svg_raw.headers.get("x-content-type-options") == "nosniff"

        # 5) Markdown inspect + raw read + download clean filename
        r_md = client.get("/api/media/inspect", params={"path": f"a2a://{msg_id}/att_md"})
        assert r_md.status_code == 200
        assert r_md.json()["kind"] == "text"
        assert r_md.json()["name"] == "notes.md"
        r_md_dl = client.get("/api/media/raw", params={"path": f"a2a://{msg_id}/att_md", "download": "1"})
        assert r_md_dl.status_code == 200
        assert 'filename="notes.md"' in (r_md_dl.headers.get("content-disposition") or "")
        assert "Preview body" in r_md_dl.text

        # 6) Traversal rejected with 400
        r_bad = client.get("/api/media/inspect", params={"path": "a2a://../secret/att_1"})
        assert r_bad.status_code == 400
        r_missing = client.get("/api/media/inspect", params={"path": f"a2a://{msg_id}/att_nope"})
        assert r_missing.status_code == 404
