"""Dynamic Brand & Visual Identity Manager for Swarmunity.

Allows users (or the Assistant itself via `python -m zhongling.ctl brand-*`) to
customize the assistant's display name, subtitle, portrait sprite, avatar, TV-bot,
and undercover appearance via `data/brand_config.json` & `data/brand_assets/`
WITHOUT touching the clean Swarmunity core codebase.
"""

from __future__ import annotations

from collections import deque
import json
import os
from pathlib import Path
import shutil
import threading
import time
from typing import Any

from .config import DATA_DIR, ensure_data_dirs


BRAND_CONFIG_FILE = DATA_DIR / "brand_config.json"
BRAND_ASSETS_DIR = DATA_DIR / "brand_assets"

VALID_IMAGE_SLOTS = frozenset({"portrait", "avatar", "undercover_portrait", "undercover_avatar", "tvhead"})
_SLOT_FIELD_MAP = {
    "portrait": "portrait_url",
    "avatar": "avatar_url",
    "undercover_portrait": "undercover_portrait_url",
    "undercover_avatar": "undercover_avatar_url",
    "tvhead": "tvhead_url",
}

# Clean neutral Swarmunity core defaults (zero bundled character art; character packs live in data/)
DEFAULT_BRAND: dict[str, Any] = {
    "name": "Swarmunity",
    "assistant_name": "Swarmunity 助理",
    "short_tab": "助理",
    "rail_tag": "⚡ SWARMUNITY",
    "doc_title": "Swarmunity — 多 Agent 托管指挥台",
    "undercover_name": "工作台",
    "undercover_assistant_name": "系统助理",
    "undercover_short_tab": "助理",
    "undercover_rail_tag": "💼 WORKSPACE",
    "undercover_doc_title": "Swarmunity Workspace — 多代理工作台",
    "avatar_url": "static/assets/swarmunity_avatar.svg?v=3",
    "portrait_url": "",
    "undercover_avatar_url": "static/assets/swarmunity_undercover.svg",
    "undercover_portrait_url": "",
    "tvhead_url": "",
    "hide_portrait": True,
    "hide_tvhead": True,
    "version": 1,
}


def _edge_floodfill_remove_bg(img: Any, tolerance: int = 34) -> Any:
    """Remove solid/near-solid outer backdrop from an RGB/RGBA portrait using corner BFS."""
    from PIL import Image

    rgba = img.convert("RGBA")
    w, h = rgba.size
    if w < 16 or h < 16:
        return rgba

    # If image ALREADY has substantial transparent border (>12% alpha < 16), preserve its native alpha!
    px = rgba.load()
    border_pts = (
        [(x, 0) for x in range(0, w, max(1, w // 40))]
        + [(x, h - 1) for x in range(0, w, max(1, w // 40))]
        + [(0, y) for y in range(0, h, max(1, h // 40))]
        + [(w - 1, y) for y in range(0, h, max(1, h // 40))]
    )
    trans_cnt = sum(1 for x, y in border_pts if px[x, y][3] < 20)
    if trans_cnt >= max(4, int(len(border_pts) * 0.12)):
        return rgba

    # Sample top-left & top-right corners as reference backdrop colors
    seeds = [(0, 0), (w - 1, 0), (0, h - 1), (w - 1, h - 1), (w // 2, 0)]
    ref_colors = [px[x, y][:3] for x, y in seeds]

    # Pick dominant corner color cluster (if corners agree roughly)
    def _dist(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> int:
        return abs(c1[0] - c2[0]) + abs(c1[1] - c2[1]) + abs(c1[2] - c2[2])

    bg = ref_colors[0]
    best_votes = 0
    for rc in ref_colors:
        votes = sum(1 for other in ref_colors if _dist(rc, other) <= tolerance * 2)
        if votes > best_votes:
            best_votes = votes
            bg = rc

    if best_votes < 2:
        # Complex photographic scene without a uniform backdrop; keep as-is instead of mangling!
        return rgba

    visited = bytearray(w * h)
    q: deque[tuple[int, int]] = deque()
    max_d = tolerance * 3

    for sx, sy in seeds:
        if _dist(px[sx, sy][:3], bg) <= max_d:
            idx = sy * w + sx
            if not visited[idx]:
                visited[idx] = 1
                q.append((sx, sy))

    removed = 0
    while q:
        x, y = q.popleft()
        r, g, b, _ = px[x, y]
        px[x, y] = (r, g, b, 0)
        removed += 1
        for nx, ny in ((x - 1, y), (x + 1, y), (x, y - 1), (x, y + 1)):
            if 0 <= nx < w and 0 <= ny < h:
                nidx = ny * w + nx
                if not visited[nidx]:
                    if _dist(px[nx, ny][:3], bg) <= max_d:
                        visited[nidx] = 1
                        q.append((nx, ny))

    # Feather 1px boundary slightly for clean anti-aliased edges
    if removed > 0:
        for y in range(1, h - 1):
            for x in range(1, w - 1):
                if px[x, y][3] == 0:
                    continue
                if (
                    px[x - 1, y][3] == 0
                    or px[x + 1, y][3] == 0
                    or px[x, y - 1][3] == 0
                    or px[x, y + 1][3] == 0
                ):
                    r, g, b, a = px[x, y]
                    d = _dist((r, g, b), bg)
                    if d <= int(max_d * 1.45):
                        new_a = max(0, min(a, int(a * (d / (max_d * 1.45)))))
                        px[x, y] = (r, g, b, new_a)

    # Trim empty transparent margins neatly
    bbox = rgba.getbbox()
    if bbox:
        rgba = rgba.crop(bbox)
    return rgba


def _process_brand_image(src_path: Path, dst_dir: Path, slot: str, remove_bg: bool = True) -> str:
    """Process an image into `data/brand_assets/` and return its saved filename."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time() * 1000)

    try:
        from PIL import Image

        with Image.open(src_path) as im:
            im.load()
            if slot in ("portrait", "undercover_portrait", "tvhead"):
                out = _edge_floodfill_remove_bg(im) if remove_bg else im.convert("RGBA")
                max_h = 960
                if out.height > max_h:
                    scale = max_h / out.height
                    out = out.resize((max(1, int(out.width * scale)), max_h), Image.Resampling.LANCZOS)
                fname = f"{slot}-{ts}.png"
                out.save(dst_dir / fname, format="PNG", optimize=True)
                return fname

            # Avatar / undercover_avatar -> clean upper-center square 512x512 JPEG
            rgb = im.convert("RGB")
            w, h = rgb.size
            side = min(w, h)
            left = (w - side) // 2
            # Bias crop upward (~12% from top) for portrait photos so the face stays centered!
            top = max(0, min(h - side, int((h - side) * 0.14))) if h > w else 0
            sq = rgb.crop((left, top, left + side, top + side))
            if side != 512:
                sq = sq.resize((512, 512), Image.Resampling.LANCZOS)
            fname = f"{slot}-{ts}.jpg"
            sq.save(dst_dir / fname, format="JPEG", quality=90, optimize=True)
            return fname
    except ImportError:
        ext = src_path.suffix.lower() or ".png"
        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
            ext = ".png"
        fname = f"{slot}-{ts}{ext}"
        shutil.copy2(src_path, dst_dir / fname)
        return fname


class BrandManager:
    """Persists dynamic assistant brand name & visual assets (defaults to Zhongling)."""

    def __init__(self, config_path: Path | None = None, assets_dir: Path | None = None) -> None:
        self._path = config_path or BRAND_CONFIG_FILE
        self._assets_dir = assets_dir or BRAND_ASSETS_DIR
        self._lock = threading.RLock()
        self._cfg: dict[str, Any] = dict(DEFAULT_BRAND)
        self._load()

    def _load(self) -> None:
        try:
            if self._path.exists():
                raw = json.loads(self._path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged = dict(DEFAULT_BRAND)
                    for k in DEFAULT_BRAND:
                        if k in raw and raw[k] is not None:
                            merged[k] = raw[k]
                    # Backward-compat for existing character packs (e.g. Xiaobai) that predate hide_portrait/hide_tvhead
                    if "hide_portrait" not in raw and str(merged.get("portrait_url") or "").strip():
                        merged["hide_portrait"] = False
                    if "hide_tvhead" not in raw and str(merged.get("tvhead_url") or "").strip():
                        merged["hide_tvhead"] = False
                    self._cfg = merged
        except Exception:
            self._cfg = dict(DEFAULT_BRAND)

    def _save_locked(self) -> None:
        ensure_data_dirs()
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self._path)

    def get_config(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._cfg)

    def resolve_asset_path(self, filename: str) -> Path | None:
        if not filename or "/" in filename or "\\" in filename or ".." in filename:
            return None
        p = self._assets_dir / filename
        return p if p.is_file() else None

    def update_brand(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            p = {k: v for k, v in (patch or {}).items() if v is not None}
            new_name = str(p.get("name") or "").strip()
            if new_name:
                self._cfg["name"] = new_name[:24]
                if "assistant_name" not in p:
                    self._cfg["assistant_name"] = f"{new_name[:20]}助理" if not new_name.endswith("助理") else new_name[:24]
                if "short_tab" not in p:
                    self._cfg["short_tab"] = new_name[:6]
                if "rail_tag" not in p:
                    self._cfg["rail_tag"] = f"✨ {new_name[:16]}"
                if "doc_title" not in p:
                    self._cfg["doc_title"] = f"{new_name[:24]} — 多 Agent 托管指挥台"

            new_uc = str(p.get("undercover_name") or "").strip()
            if new_uc:
                self._cfg["undercover_name"] = new_uc[:24]
                if "undercover_assistant_name" not in p:
                    self._cfg["undercover_assistant_name"] = f"{new_uc[:18]}助理"
                if "undercover_short_tab" not in p:
                    self._cfg["undercover_short_tab"] = new_uc[:6]
                if "undercover_rail_tag" not in p:
                    self._cfg["undercover_rail_tag"] = f"💼 {new_uc[:16]}"
                if "undercover_doc_title" not in p:
                    self._cfg["undercover_doc_title"] = f"{new_uc[:24]} — 多代理工作台"

            for field in (
                "assistant_name",
                "short_tab",
                "rail_tag",
                "doc_title",
                "undercover_assistant_name",
                "undercover_short_tab",
                "undercover_rail_tag",
                "undercover_doc_title",
            ):
                if field in p and str(p[field]).strip():
                    self._cfg[field] = str(p[field]).strip()[:80]

            self._cfg["version"] = int(self._cfg.get("version") or 1) + 1
            self._save_locked()
            return dict(self._cfg)

    def set_image_from_path(
        self,
        slot: str,
        file_path: str,
        remove_bg: bool = True,
        auto_avatar: bool = False,
    ) -> dict[str, Any]:
        clean_slot = str(slot or "").strip().lower()
        if clean_slot not in VALID_IMAGE_SLOTS:
            raise ValueError(f"无效形象槽位：{slot}（可选：{', '.join(sorted(VALID_IMAGE_SLOTS))}）")
        src = Path(str(file_path or "").strip())
        if not src.is_file():
            raise FileNotFoundError(f"找不到图片文件：{src}")

        ensure_data_dirs()
        fname = _process_brand_image(src, self._assets_dir, clean_slot, remove_bg=remove_bg)
        avatar_fname = ""
        if auto_avatar and clean_slot in ("portrait", "undercover_portrait"):
            av_slot = "avatar" if clean_slot == "portrait" else "undercover_avatar"
            avatar_fname = _process_brand_image(src, self._assets_dir, av_slot, remove_bg=False)

        with self._lock:
            self._cfg[_SLOT_FIELD_MAP[clean_slot]] = f"api/brand/assets/{fname}"
            if clean_slot in ("portrait", "undercover_portrait"):
                self._cfg["hide_portrait"] = False
            elif clean_slot == "tvhead":
                self._cfg["hide_tvhead"] = False
            if avatar_fname:
                av_field = "avatar_url" if clean_slot == "portrait" else "undercover_avatar_url"
                self._cfg[av_field] = f"api/brand/assets/{avatar_fname}"
            self._cfg["version"] = int(self._cfg.get("version") or 1) + 1
            self._save_locked()
            return dict(self._cfg)

    def set_image_from_bytes(
        self,
        slot: str,
        raw_bytes: bytes,
        filename: str = "upload.png",
        remove_bg: bool = True,
        auto_avatar: bool = False,
    ) -> dict[str, Any]:
        if not raw_bytes:
            raise ValueError("上传图片为空")
        if len(raw_bytes) > 20 * 1024 * 1024:
            raise ValueError("图片超过 20MB 限制")
        ensure_data_dirs()
        self._assets_dir.mkdir(parents=True, exist_ok=True)
        ext = Path(filename or "upload.png").suffix.lower() or ".png"
        if ext not in (".png", ".jpg", ".jpeg", ".webp"):
            ext = ".png"
        tmp = self._assets_dir / f"_tmp_{int(time.time() * 1000)}{ext}"
        try:
            tmp.write_bytes(raw_bytes)
            return self.set_image_from_path(slot, str(tmp), remove_bg=remove_bg, auto_avatar=auto_avatar)
        finally:
            try:
                tmp.unlink(missing_ok=True)
            except Exception:
                pass

    def replace_config(self, new_cfg: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            next_v = int(self._cfg.get("version") or 1) + 1
            merged = dict(DEFAULT_BRAND)
            for k in DEFAULT_BRAND:
                if k in new_cfg and new_cfg[k] is not None:
                    merged[k] = new_cfg[k]
            merged["version"] = next_v
            self._cfg = merged
            self._save_locked()
            return dict(self._cfg)

    def reset_brand(self) -> dict[str, Any]:
        with self._lock:
            next_v = int(self._cfg.get("version") or 1) + 1
            self._cfg = dict(DEFAULT_BRAND)
            self._cfg["version"] = next_v
            self._save_locked()
            return dict(self._cfg)
