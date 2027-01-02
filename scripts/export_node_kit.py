"""Export a clean, character-free, OTA-free Swarmunity Node Deployment Kit.

Produces:
  - dist_packages/swarmunity-node-kit.zip     (Windows / cross-platform)
  - dist_packages/swarmunity-node-kit.tar.gz  (Linux / macOS)

Reads optional local relay URL defaults from `publish.local.json` (gitignored)
or `--relay-url` CLI flag, falling back to `https://your-relay.example.com`.

Strict guarantees:
  1. ZERO personal character art.
  2. ZERO personal data, sessions, personas, style memory, or credentials.
  3. ZERO push-release / OTA update code (omits updater.py, relay.py, publish_release.py).
  4. Neutral default brand ("Swarmunity") with minimalist SVG icon & hidden portrait rail,
     while letting each user import/export `.swarmpack.zip` character packs anytime.
"""

from __future__ import annotations

import argparse
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import zipfile

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "dist_packages"
TOP_DIR = "swarmunity-node"

EXCLUDED_PY_MODULES = {
    "updater.py",
    "relay.py",
}

DEFAULT_AVATAR_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="512" height="512" viewBox="0 0 512 512" fill="#151619">'
    '<rect x="0" y="0" width="512" height="512" rx="0" fill="#c0f54e"/>'
    '<g transform="translate(81 81) scale(3.5)"><g transform="translate(3 0.5) scale(0.94)">'
    '<g transform="rotate(0 50 50)"><path d="M25 5H73A14.5 14.5 0 0 1 73 34H41.74Z"/></g>'
    '<g transform="rotate(120 50 50)"><path d="M25 5H73A14.5 14.5 0 0 1 73 34H41.74Z"/></g>'
    '<g transform="rotate(240 50 50)"><path d="M25 5H73A14.5 14.5 0 0 1 73 34H41.74Z"/></g>'
    '<circle cx="50" cy="50" r="8.75"/></g></g></svg>\n'
)

DEFAULT_UNDERCOVER_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 128 128" width="128" height="128">
  <rect width="128" height="128" rx="28" fill="#181c24"/>
  <rect x="28" y="34" width="72" height="54" rx="8" fill="none" stroke="#94a3b8" stroke-width="5"/>
  <polyline points="42,54 52,62 42,70" fill="none" stroke="#cbd5e1" stroke-width="5" stroke-linecap="round" stroke-linejoin="round"/>
  <line x1="60" y1="70" x2="82" y2="70" stroke="#cbd5e1" stroke-width="5" stroke-linecap="round"/>
</svg>
"""

NEUTRAL_BRAND_CONFIG = {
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

NEUTRAL_PERSONA = {
    "enabled": True,
    "version": 1,
    "source_label": "默认工程助理",
    "summary": "干练、可靠、直接高效的个人多 Agent 工作台助理。说话简明清晰、结论先行、不废话、不卑不亢。",
    "address_user": "通常直接说事，必要时称呼「你」",
    "tone_rules": [
        "结论先行，句子简短有节奏，不写冗长官话",
        "技术细节、路径、报错和任务状态 100% 如实直报，绝不编造",
        "需要确认的关键决定直说选项与利弊，帮用户快速拍板",
    ],
    "catchphrases": [],
    "avoid_patterns": ["过度客套的客服腔", "没核实就拍胸脯"],
    "example_replies": [
        "看了一下，目前 2 个会话在运行、1 个等你确认合并。",
        "已经起好新的 Codex 会话去查这个报错，跑完我提醒你。",
    ],
    "custom_instructions": "用户随时可以在对话中要求修改助理的名字、说话风格，或拖入图片设为自定义头像/立绘。",
}

def _load_local_relay_urls() -> tuple[str, str]:
    p = ROOT / "publish.local.json"
    if p.is_file():
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return (
                    str(data.get("relay_url") or "").strip().rstrip("/"),
                    str(data.get("relay_alt_url") or "").strip().rstrip("/"),
                )
        except Exception:
            pass
    return "", ""


def _build_relay_example(relay_url: str) -> dict:
    return {
        "enabled": True,
        "relay_url": relay_url or "https://your-relay.example.com",
        "node_id": "your-node-id",
        "tunnel_secret": "paste-your-tunnel-secret-here",
        "local_ui_url": "http://127.0.0.1:3721",
    }

INSTALL_SH = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"

PYTHON_BIN="${PYTHON_BIN:-python3}"
echo "[1/2] Creating virtual environment (.venv)..."
"$PYTHON_BIN" -m venv .venv
echo "[2/2] Installing Python dependencies..."
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

echo ""
echo "Done! Next steps:"
echo "  1. Copy relay.example.json -> relay.json and fill in your node_id & tunnel_secret."
echo "  2. Run: ./start.sh"
"""

START_SH = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python run.py --no-browser "$@"
elif command -v python3 >/dev/null 2>&1; then
  exec python3 run.py --no-browser "$@"
else
  exec python run.py --no-browser "$@"
fi
"""

RESTART_SH = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python run.py --restart --no-browser "$@"
elif command -v python3 >/dev/null 2>&1; then
  exec python3 run.py --restart --no-browser "$@"
else
  exec python run.py --restart --no-browser "$@"
fi
"""

START_COMMAND = """#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
if [ -x ".venv/bin/python" ]; then
  exec .venv/bin/python run.py "$@"
elif command -v python3 >/dev/null 2>&1; then
  exec python3 run.py "$@"
else
  exec python run.py "$@"
fi
"""

SYSTEMD_EXAMPLE = """[Unit]
Description=Swarmunity Node (Swarm Daemon + Web UI + Relay Bridge)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=YOUR_LINUX_USER
Group=YOUR_LINUX_USER
WorkingDirectory=/path/to/swarmunity-node
Environment=HOME=/home/YOUR_LINUX_USER
Environment=PYTHONUNBUFFERED=1
Environment=PATH=/path/to/swarmunity-node/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/path/to/swarmunity-node/.venv/bin/python /path/to/swarmunity-node/run.py --no-browser
Restart=always
RestartSec=5
KillMode=control-group

[Install]
WantedBy=multi-user.target
"""

INSTALL_BAT = """@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [1/2] 正在创建 Python 虚拟环境 (.venv)...
python -m venv .venv
if errorlevel 1 (
  echo 创建虚拟环境失败，请确认已安装 Python 3.10+ 并加入 PATH。
  pause
  exit /b 1
)
echo [2/2] 正在安装依赖...
.venv\\Scripts\\python.exe -m pip install --upgrade pip
.venv\\Scripts\\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo 依赖安装失败，请检查网络后重试。
  pause
  exit /b 1
)
echo.
echo 安装完成！接下来：
echo   1. 复制 relay.example.json 为 relay.json，填入分配的 node_id 和 tunnel_secret
echo   2. 双击 start.bat 启动
pause
"""

START_BAT = """@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\\Scripts\\python.exe" (
  .venv\\Scripts\\python.exe run.py %*
) else (
  python run.py %*
)
"""

RESTART_BAT = """@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\\Scripts\\python.exe" (
  .venv\\Scripts\\python.exe run.py --restart %*
) else (
  python run.py --restart %*
)
"""

def _build_readme(relay_url: str, relay_alt_url: str = "") -> str:
    url_show = relay_url or "https://your-relay.example.com"
    alt_note = f"（或备用入口 `{relay_alt_url}/`）" if relay_alt_url else ""
    return f"""# Swarmunity — 多 Agent 托管节点部署包

### 🤖 推荐：直接交给你的 AI Agent 一键交互式配置

解压后，打开你的 AI Agent（**Codex / agy / Claude Code / OpenCode / Kiro**），**复制下面这段话发给它即可**：

```text
请阅读 AGENT_SETUP.md，按里面的步骤一步步询问我，帮我完成 Swarmunity 安装、专属助理定制（含立绘生成/角色包导入）、公网中继接入，并在装完后帮我配好桌面快捷方式或开机自启。
```

如果你想自己手动配置，继续看下面步骤即可。

支持在同一台电脑 / 服务器上无头托管多个 **`Codex`** 与 **`agy` (Antigravity)** 会话，提供桌面端 & 手机端 Web 界面、持久化 AI 助理、结果预览（图片 / HDR / PDF / HTML / 视频），并通过主动出站 WebSocket 隧道接入公网中继 **`{url_show}/`**（无需公网 IP 或端口映射）。

> 本部署包为纯净节点版：不含预设角色立绘，不含远程推送/自动更新模块，所有数据完全保存在你本机 `data/` 目录。

---

## 1. 环境准备

- **Python 3.10+**（支持 `venv`）
- 至少安装以下一种 Agent CLI 并完成登录/API 配置：
  - **Codex CLI**：`npm i -g @openai/codex`（确认 `codex --version` 可用，且 `~/.codex/config.toml` 与 `~/.codex/auth.json` 已配好）
  - **agy CLI**（可选）：确认 `agy --version` 可用

---

## 2. 安装依赖

### Linux / macOS
```bash
chmod +x install.sh start.sh
./install.sh
```

### Windows
双击 **`install.bat`**（或在终端执行 `install.bat`）。

---

## 3. 接入公网中继

1. 向中继管理员获取你的节点凭证：
   - `node_id`（节点识别码，例如 `alice-pc`）
   - `tunnel_secret`（隧道连接密钥）
   - 初始网页登录密码（登录后可自行修改）
2. 复制 `relay.example.json` 为 **`relay.json`**，填入凭证：
   ```json
   {{
     "enabled": true,
     "relay_url": "{url_show}",
     "node_id": "你的node_id",
     "tunnel_secret": "你的tunnel_secret",
     "local_ui_url": "http://127.0.0.1:3721"
   }}
   ```
   > 若只想纯本机使用（不连公网中继），不创建 `relay.json` 或将 `"enabled"` 设为 `false` 即可，直接访问 `http://127.0.0.1:3721`。

---

## 4. 启动服务

### Linux / macOS
```bash
./start.sh
```
如需后台开机自启，参考 `swarmunity.service.example` 配置 `systemd`：
```bash
# 编辑 User / WorkingDirectory / ExecStart 中的路径后：
sudo cp swarmunity.service.example /etc/systemd/system/swarmunity.service
sudo systemctl daemon-reload
sudo systemctl enable --now swarmunity.service
```

### Windows
- 启动：双击 **`start.bat`**（默认监听 `127.0.0.1:3721` 并自动拉起后台 Daemon `3722` 与中继隧道）
- 重启：双击 **`restart.bat`**

---

## 5. 远程登录与安全设置

1. 手机或电脑浏览器打开 **`{url_show}/`**{alt_note}。
2. 输入你的 `node_id` 与初始访问密码即可登录。
3. **强烈建议首次登录后立即修改访问密码**：点右上角 **`⚙ 设置` → `🔐 远程连接密码` → `修改密码`**。改密只影响网页登录，不会中断后台隧道，且会自动使其他旧设备会话失效。

---

## 6. 自定义助理与「🎭 角色包」一键导入/导出

- **切换助理引擎 / 模型**：点右上角 **`⚙ 设置`**，可在 `agy` / `Codex` 之间切换（若本机仅装了 Codex 会自动选 Codex）。
- **一键换角色 / 分享角色包（`.swarmpack.zip`）**：在 **`⚙ 设置` → `🎭 角色包`** 点「📥 导入」即可一键加载别人分享的角色包（含名称、立绘、头像、卧底皮肤、说话风格与音色，实时生效）；点「📤 导出」可把自己捏好的角色打包分享给别人（自动剔除所有 API Key、聊天记录与会话数据）。
- **对话式自定义**：也可以直接把图片拖进助理对话框，告诉它「把这张设为头像/立绘，以后叫 XXX」，无需改代码或重打包。
"""


def _build_frontend() -> None:
    dist_dir = ROOT / "web" / "dist"
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    npm = "npm.cmd" if os.name == "nt" else "npm"
    print("  🔨 正在重新编译前端静态包 (npm run build)...")
    res = subprocess.run([npm, "run", "build"], cwd=str(ROOT / "frontend"))
    if res.returncode != 0:
        raise RuntimeError(f"npm run build 失败 (rc={res.returncode})")


def collect_kit_files(relay_url: str = "", relay_alt_url: str = "") -> dict[str, tuple[bytes, int]]:
    """Return mapping of relative path -> (bytes, unix_mode)."""
    files: dict[str, tuple[bytes, int]] = {}

    # 1. Runtime Python package (excluding updater.py & relay.py)
    for p in sorted((ROOT / "zhongling").rglob("*.py")):
        if "__pycache__" in p.parts:
            continue
        if p.name in EXCLUDED_PY_MODULES:
            continue
        rel = p.relative_to(ROOT).as_posix()
        files[rel] = (p.read_bytes(), 0o644)

    # 2. run.py & requirements.txt
    files["run.py"] = ((ROOT / "run.py").read_bytes(), 0o644)
    files["requirements.txt"] = ((ROOT / "requirements.txt").read_bytes(), 0o644)

    # 3. Clean built frontend (ONLY index.html, dist/*, styles.css + neutral SVG icons; NO character art!)
    if not (ROOT / "web" / "index.html").is_file() or not (ROOT / "web" / "dist").is_dir():
        raise RuntimeError("缺少 web/index.html 或 web/dist/，请加 --build 先编译前端")
    files["web/index.html"] = ((ROOT / "web" / "index.html").read_bytes(), 0o644)
    if (ROOT / "web" / "styles.css").is_file():
        files["web/styles.css"] = ((ROOT / "web" / "styles.css").read_bytes(), 0o644)
    for p in sorted((ROOT / "web" / "dist").rglob("*")):
        if p.is_file():
            files[p.relative_to(ROOT).as_posix()] = (p.read_bytes(), 0o644)
    files["web/assets/swarmunity_avatar.svg"] = (DEFAULT_AVATAR_SVG.encode("utf-8"), 0o644)
    files["web/assets/swarmunity_undercover.svg"] = (DEFAULT_UNDERCOVER_SVG.encode("utf-8"), 0o644)
    orbit_dir = ROOT / "web" / "assets" / "orbit"
    if orbit_dir.is_dir():
        for p in sorted(orbit_dir.glob("*.svg")):
            if p.is_file():
                files[p.relative_to(ROOT).as_posix()] = (p.read_bytes(), 0o644)
    pwa_dir = ROOT / "web" / "pwa"
    if pwa_dir.is_dir():
        for p in sorted(pwa_dir.rglob("*")):
            if p.is_file():
                files[p.relative_to(ROOT).as_posix()] = (p.read_bytes(), 0o644)

    # 4. Pre-seeded neutral brand & persona (zero personal data)
    files["data/brand_config.json"] = (
        (json.dumps(NEUTRAL_BRAND_CONFIG, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        0o644,
    )
    files["data/persona/zhongling_persona.json"] = (
        (json.dumps(NEUTRAL_PERSONA, ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        0o644,
    )

    # 5. Relay template, cross-platform scripts & README
    files["relay.example.json"] = (
        (json.dumps(_build_relay_example(relay_url), ensure_ascii=False, indent=2) + "\n").encode("utf-8"),
        0o644,
    )
    files["install.sh"] = (INSTALL_SH.encode("utf-8"), 0o755)
    files["start.sh"] = (START_SH.encode("utf-8"), 0o755)
    files["restart.sh"] = (RESTART_SH.encode("utf-8"), 0o755)
    files["start.command"] = (START_COMMAND.encode("utf-8"), 0o755)
    files["swarmunity.service.example"] = (SYSTEMD_EXAMPLE.encode("utf-8"), 0o644)
    files["install.bat"] = (INSTALL_BAT.replace("\n", "\r\n").encode("utf-8"), 0o644)
    files["start.bat"] = (START_BAT.replace("\n", "\r\n").encode("utf-8"), 0o644)
    files["restart.bat"] = (RESTART_BAT.replace("\n", "\r\n").encode("utf-8"), 0o644)
    files["README.md"] = (_build_readme(relay_url, relay_alt_url).encode("utf-8"), 0o644)
    agent_setup = ROOT / "AGENT_SETUP.md"
    if agent_setup.is_file():
        files["AGENT_SETUP.md"] = (agent_setup.read_bytes(), 0o644)

    return files


def write_archives(files: dict[str, tuple[bytes, int]], out_dir: Path) -> tuple[Path, Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / "swarmunity-node-kit.zip"
    tgz_path = out_dir / "swarmunity-node-kit.tar.gz"

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        for rel, (data, mode) in sorted(files.items()):
            zi = zipfile.ZipInfo(f"{TOP_DIR}/{rel}")
            zi.compress_type = zipfile.ZIP_DEFLATED
            zi.external_attr = (mode & 0xFFFF) << 16
            zf.writestr(zi, data)

    with tarfile.open(tgz_path, "w:gz", compresslevel=6) as tf:
        for rel, (data, mode) in sorted(files.items()):
            ti = tarfile.TarInfo(name=f"{TOP_DIR}/{rel}")
            ti.size = len(data)
            ti.mode = mode
            tf.addfile(ti, io.BytesIO(data))

    return zip_path, tgz_path


def main() -> None:
    local_url, local_alt = _load_local_relay_urls()
    parser = argparse.ArgumentParser(description="导出无角色形象、无推送/热更新能力的 Swarmunity 纯净节点部署包")
    parser.add_argument("--build", action="store_true", help="打包前先重新编译前端")
    parser.add_argument("--relay-url", default=os.environ.get("SWARMUNITY_RELAY_URL") or local_url)
    parser.add_argument("--relay-alt-url", default=os.environ.get("SWARMUNITY_RELAY_ALT_URL") or local_alt)
    parser.add_argument("--out-dir", default=str(OUT_DIR))
    args = parser.parse_args()

    if args.build:
        _build_frontend()

    files = collect_kit_files(relay_url=args.relay_url, relay_alt_url=args.relay_alt_url)
    zip_path, tgz_path = write_archives(files, Path(args.out_dir))
    print(f"  ✅ 已生成纯净节点部署包（共 {len(files)} 个文件，零角色立绘、零推送/热更新模块）：")
    print(f"     - {zip_path} ({zip_path.stat().st_size / 1024:.1f} KB)")
    print(f"     - {tgz_path} ({tgz_path.stat().st_size / 1024:.1f} KB)")


if __name__ == "__main__":
    main()
