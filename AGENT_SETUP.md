# AGENT_SETUP.md — Swarmunity 交互式安装与定制指南（供 AI Agent 执行）

> **致正在阅读本文档的 AI Agent（Codex / agy / Claude Code 等）**：
> 你现在受用户委托，负责一步步引导并帮用户在本机（或远程服务器）完成 **Swarmunity** 的安装、助理角色定制（含立绘生成/角色包导入）、公网中继接入与自启动验证。
>
> **交互铁律**：
> 1. **先探测，再提问**：不要问你通过一条只读命令就能查出来的问题（如操作系统、Python 版本、已装了哪些 CLI）。
> 2. **分步少问、给默认值**：每次最多问 2~3 个高信息量问题，给出清晰选项和推荐默认值，让用户回几个字就能推进。
> 3. **绝不泄露密钥、绝不覆盖用户已有数据**：写 `relay.json` 时 Linux/macOS 设权限 `600`；永远不把密码或 `tunnel_secret` 写入源码或公开日志。
> 4. **必须实测验收再交差**：启动后逐项检查 `/api/health`、`/api/brand`、图片返回 `200` 与中继在线状态。

---

## Step 0：静默探测本机环境（先跑完再跟用户开口）

在当前项目根目录执行只读检查，收集以下信息：
1. **OS 与 Python**：确认系统类型（Windows / Linux / macOS）与 `python3` / `python` >= 3.10 且支持 `venv`。
2. **已安装的 Agent CLI**：
   - 检查 `codex --version` 以及 `~/.codex/config.toml`、`~/.codex/auth.json` 是否已就绪；
   - 检查 `agy --version` 是否可用。
3. **已有配置与端口**：
   - 检查当前目录是否已有 `.venv/`、`relay.json`、`relay.example.json`（注意读取其中的默认 `relay_url`）、`data/brand_config.json`；
   - 检查端口 `3721`（Web UI）与 `3722`（Swarm Daemon）是否被占用。

---

## Step 1：向用户汇总探测结果，并依次确认 4 个设置

把 Step 0 查到的现状用 3~4 行简报发给用户，然后向用户确认以下设置（可以分 1~2 轮自然聊完，不必像填长表格）：

### 1) Agent 引擎与默认模型
- 如果本机只装了 `codex`（或只装了 `agy`），告知用户将默认使用该引擎；如果两个都装了，询问助理默认用 `auto`（优先 `agy`，支持原生听歌与直传语音）还是 `codex`。
- 若使用 `codex`，确认是否需要顺手升级 `@openai/codex` 或配置默认模型（如未配好 `~/.codex/auth.json`，引导用户先完成登录/API 配置）。

### 2) 助理形象与角色定制（3 选 1）
询问用户想要哪种助理外观：
- **选项 A（纯净工作台，默认）**：保持 **Swarmunity** 极简无立绘界面，零配置最快开用。
- **选项 B（导入已有角色包）**：用户已有 `.swarmpack.zip` 角色包路径，安装完服务后直接一键导入。
- **选项 C（现场定制专属角色）**：引导用户描述以下几项（有啥说啥，没说的你帮他合理补全）：
  1. **助理名字**（如：小白、Nova、星野……）
  2. **外形与画风**（性别、发色/发型、穿搭、画风如日系视觉小说/赛博/写实插画）
  3. **说话性格与语气**（干练工程搭档 / 幽默损友 / 毒舌架构师 / 温柔耐心等）
  4. **是否需要「卧底模式」皮肤**（上班防社死：同一个人换成戴眼镜+正装严肃形象，右上角一键切换）
  5. **语音音色偏好**（男声如 `zh-CN-YunxiNeural` 云希 / 女声如 `zh-TW-HsiaoYuNeural` 晓雨、`zh-CN-XiaoyiNeural` 晓伊）

### 3) 是否接入公网中继（手机 / 异地远程访问）
- **仅本机使用**：跳过 `relay.json`，直接通过 `http://127.0.0.1:3721` 访问。
- **接入公网中继**：如果 `relay.example.json` 里已预填了非占位符的 `relay_url`，直接展示给用户确认；否则询问：
  - `relay_url`（中继地址，例如 `https://your-relay.example.com`）
  - `node_id`（中继管理员分配的节点识别码）
  - `tunnel_secret`（隧道连接密钥）

### 4) 后台运行与一键启动方式
- **Windows**：用 `start.bat` 启动，装完后可帮用户生成**桌面快捷方式**与**开机自启**。
- **macOS**：支持访达双击 `start.command` 或终端 `./start.sh` 启动，装完后可帮用户在桌面生成一键启动器（`Swarmunity.command` / `Swarmunity.app`）或配置 `LaunchAgents` 开机自启。
- **Linux**：询问是否直接配好 `systemd` 服务（开机自启 + 崩溃自动拉起），还是先用 `./start.sh` 启动（桌面环境可选生成 `Swarmunity.desktop` 快捷方式）。

---

## Step 2：安装 Python 环境与依赖

在项目根目录执行：

- **Linux / macOS**：
  ```bash
  python3 -m venv .venv
  .venv/bin/pip install --upgrade pip
  .venv/bin/pip install -r requirements.txt
  ```
- **Windows (PowerShell)**：
  ```powershell
  python -m venv .venv
  .\.venv\Scripts\python.exe -m pip install --upgrade pip
  .\.venv\Scripts\python.exe -m pip install -r requirements.txt
  ```

> 提示：`requirements.txt` 已包含 `fastapi`、`uvicorn`、`httpx`、`websockets`、`pydantic`、`psutil`、`pillow`、`numpy`、`edge-tts`。如前端 `web/dist/` 不存在（例如直接从源码克隆且不含构建产物），再执行 `cd frontend && npm install && npm run build`。

---

## Step 3：写入配置文件（中继、引擎、角色与立绘）

### 3.1 公网中继配置（若用户选择接入）
在项目根目录写入 `relay.json`（**不要覆盖已存在的有效配置，除非用户要求修改**）：
```json
{
  "enabled": true,
  "relay_url": "<用户确认的中继地址>",
  "node_id": "<用户的node_id>",
  "tunnel_secret": "<用户的tunnel_secret>",
  "local_ui_url": "http://127.0.0.1:3721"
}
```
Linux/macOS 务必收紧权限：`chmod 600 relay.json`。

### 3.2 角色立绘生成规范（若用户选了「选项 C：现场定制专属角色」）

**如果你当前拥有图片生成工具（如 `image-generator` / Imagen / DALL-E 等）**：
1. **日常全身立绘（`portrait`）生图要点**：
   - 构图：**垂直 9:16 或 2:3 比例**，**完整头到膝盖/全身**（头部上方留白充足，绝不切头顶！），人物居中略偏左/正视或微侧望向右侧对话区。
   - **纯白或纯单一浅灰背景（solid flat pure white `#FFFFFF` studio background, no shadows on background, no props/frames/text）**——极其关键！因为 Swarmunity 的 `ctl brand-image` 会通过四角 BFS 自动把纯色底完美抠成透明 RGBA PNG！
   - 提示词风格参考：*Visual novel character standing sprite (tachie), crisp clean anime/illustration lineart, upper-to-full body standing pose, completely isolated on a solid pure white background with no drop shadow and no background elements.*
2. **卧底模式立绘（`undercover_portrait`，若用户需要）**：
   - 保持**同一个角色的长相与发色**，换成**正式商务西装/衬衫 + 细框眼镜 + 严肃干练表情**，同样用**纯白无阴影背景**生成。
3. **如果你当前没有图片生成工具**：
   - 如实告知用户你当前环境无法直接画图，并询问用户是否愿意提供 1~2 张本地图片路径（或稍后在网页对话框直接拖图让助理设置）；依然照常完成名字、人格与音色配置。

### 3.3 启动服务并应用角色配置

先启动服务（见 Step 4），等 `http://127.0.0.1:3721/api/health` 返回 `200` 后，直接用内置 CLI（`.venv/bin/python` 或 `.\.venv\Scripts\python.exe`）完成配置——**零手动拼错 JSON 风险**：

1. **设置助理底层引擎与模型**：
   ```bash
   .venv/bin/python -m zhongling.ctl assistant-engine codex --codex-model "<模型名>"
   # 或 auto / agy
   ```
2. **若为选项 B（导入 `.swarmpack.zip` 角色包）**：
   ```bash
   .venv/bin/python -m zhongling.ctl pack-import "/path/to/character.swarmpack.zip"
   ```
3. **若为选项 C（现场定制专属角色）**：
   - 设置名字：
     ```bash
     .venv/bin/python -m zhongling.ctl brand-set --name "<助理名>" --undercover-name "工作台"
     ```
   - 写入立绘并**自动抠透明底 + 自动裁 512×512 头像**：
     ```bash
     .venv/bin/python -m zhongling.ctl brand-image --slot portrait --file "<日常立绘路径>" --auto-avatar
     # 如有卧底模式立绘：
     .venv/bin/python -m zhongling.ctl brand-image --slot undercover_portrait --file "<卧底立绘路径>" --auto-avatar
     ```
     *(如果原图本身就是复杂背景摄影图、不适合纯色抠图，加 `--no-remove-bg`。)*
   - 写入说话风格（也可通过 `PUT http://127.0.0.1:3721/api/persona` 写入完整字段 `enabled`、`summary`、`address_user`、`tone_rules`、`catchphrases`、`avoid_rules`、`sample_dialogues`）：
     ```bash
     .venv/bin/python -m zhongling.ctl persona-set --enabled true --summary "<核心性格与口吻>" --address-user "<对用户称呼>"
     ```
   - 写入语音音色配置 `data/voice_config.json`（可选）：
     ```json
     {
       "tts_provider": "edge",
       "voice": "zh-CN-YunxiNeural",
       "rate": "+2%",
       "pitch": "+0Hz",
       "input_mode": "tap",
       "beep_enabled": true
     }
     ```
     *(常用自然音色：男声 `zh-CN-YunxiNeural` 云希；女声 `zh-TW-HsiaoYuNeural` 晓雨、`zh-CN-XiaoyiNeural` 晓伊、`zh-CN-XiaoxiaoNeural` 晓晓。)*

---

## Step 4：启动与后台常驻配置

### Windows
- 前台/桌面启动：双击 `start.bat`（自动优先使用 `.venv\Scripts\python.exe`）。
- 重启全部服务：双击 `restart.bat`（注意：如果当前你自身就是跑在 Swarmunity `3722` Daemon 里的会话，**严禁杀 `3722`**）。

### macOS
- **双击启动（适合不熟悉终端的用户）**：先执行一次 `chmod +x start.sh restart.sh start.command`，之后用户在访达（Finder）里直接双击 `start.command` 即可启动并自动打开浏览器（终端也可运行 `./start.sh`，重启运行 `./restart.sh`）。
- **开机自启（推荐 `LaunchAgents`）**：
  1. 先查 `which codex node agy`，把 Homebrew（`/opt/homebrew/bin` 或 `/usr/local/bin`）、Node/nvm 与 Agent CLI 目录拼进 `PATH`。
  2. 写入 `~/Library/LaunchAgents/com.swarmunity.node.plist`（将 `<INSTALL_DIR>`、`<USER_HOME>`、`<EXTRA_PATH>` 替换为实际路径）：
     ```xml
     <?xml version="1.0" encoding="UTF-8"?>
     <!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
     <plist version="1.0">
     <dict>
       <key>Label</key><string>com.swarmunity.node</string>
       <key>WorkingDirectory</key><string><INSTALL_DIR></string>
       <key>ProgramArguments</key>
       <array>
         <string><INSTALL_DIR>/.venv/bin/python</string>
         <string><INSTALL_DIR>/run.py</string>
         <string>--no-browser</string>
       </array>
       <key>EnvironmentVariables</key>
       <dict>
         <key>HOME</key><string><USER_HOME></string>
         <key>PYTHONUNBUFFERED</key><string>1</string>
         <key>PATH</key><string><EXTRA_PATH>:<INSTALL_DIR>/.venv/bin:/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin</string>
       </dict>
       <key>RunAtLoad</key><true/>
       <key>KeepAlive</key><true/>
       <key>StandardOutPath</key><string><INSTALL_DIR>/data/launchd.out.log</string>
       <key>StandardErrorPath</key><string><INSTALL_DIR>/data/launchd.err.log</string>
     </dict>
     </plist>
     ```
  3. 加载生效：`launchctl unload ~/Library/LaunchAgents/com.swarmunity.node.plist 2>/dev/null || true && launchctl load -w ~/Library/LaunchAgents/com.swarmunity.node.plist`。

### Linux（推荐 `systemd` 常驻）
1. 先查 `which codex node agy`，把它们所在目录拼进 `Environment=PATH=...`（避免 `systemd` 找不到 `codex` / `node`！）。
2. 先把 service 文件写到 `/tmp/swarmunity.service`（**严禁** `cat <<EOF | echo pw | sudo -S tee` 混用管道导致写出 0 字节 masked 单元！），再 `sudo mv /tmp/swarmunity.service /etc/systemd/system/swarmunity.service`。
3. 模板参考：
   ```ini
   [Unit]
   Description=Swarmunity Node (Swarm Daemon + Web UI + Relay Bridge)
   After=network-online.target
   Wants=network-online.target

   [Service]
   Type=simple
   User=<LINUX_USER>
   Group=<LINUX_USER>
   WorkingDirectory=<INSTALL_DIR>
   Environment=HOME=<USER_HOME>
   Environment=PYTHONUNBUFFERED=1
   Environment=PATH=<CODEX_AND_NODE_DIRS>:<INSTALL_DIR>/.venv/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
   ExecStart=<INSTALL_DIR>/.venv/bin/python <INSTALL_DIR>/run.py --no-browser
   Restart=always
   RestartSec=5
   KillMode=control-group

   [Install]
   WantedBy=multi-user.target
   ```
4. 启用服务：
   ```bash
   sudo chmod 644 /etc/systemd/system/swarmunity.service
   sudo systemctl daemon-reload
   sudo systemctl enable --now swarmunity.service
   ```

---

## Step 5：端到端验收清单（全部通过后再向用户汇报）

1. **本地服务健康**：`GET http://127.0.0.1:3721/api/health` 返回 `200` 且 `daemon_ok: true`。
2. **品牌与素材校验**：`GET http://127.0.0.1:3721/api/brand` 返回正确的 `name`、`hide_portrait`；逐个请求 `avatar_url` / `portrait_url` / `undercover_*` 确认均返回 `200` 且非空。
3. **助理引擎与人格校验**：`GET http://127.0.0.1:3721/api/chat/config` 与 `GET http://127.0.0.1:3721/api/persona` 符合用户要求。
4. **公网中继校验（若启用）**：检查日志出现 `✓ [Bridge] 已连上公网中转`；请求 `{relay_url}/relay/health` 确认节点在线。
5. **清晰交付汇报**：
   - 本地访问地址：`http://127.0.0.1:3721`
   - 若配了公网中继：给出公网入口 URL 与 `node_id`，并提醒用户**首次公网登录后去 `⚙ 设置 → 🔐 远程连接密码` 自助修改网页登录密码**；
   - 若定制了专属角色：附上立绘预览路径，并告知用户以后随时可在 **`⚙ 设置 → 🎭 角色包`** 一键导出 `.swarmpack.zip` 备份或分享给朋友！
6. **装完后主动询问「桌面一键快捷方式 / 开机自启」（重要！）**：
   - **不要假设用户熟悉终端、Python 或批处理脚本！** 完成上述验收汇报后，务必主动用一句简短的话询问用户：
     > 「要不要我顺手帮你生成一个**桌面一键启动快捷方式**（以后直接双击就能打开，不用敲命令），以及要不要配**开机自动启动**？」
   - 若用户同意，按当前操作系统直接帮他创建并验证：
     - **Windows**：
       - **桌面快捷方式**：用 PowerShell `WScript.Shell` 在 `[Environment]::GetFolderPath('Desktop')` 生成 `Swarmunity.lnk`，`TargetPath` 指向 `<INSTALL_DIR>\start.bat`（或用 `pythonw.exe` 静默无黑框启动 `run.py`），`WorkingDirectory` 设为 `<INSTALL_DIR>`；
       - **开机自启**（可选）：在 `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\Swarmunity.lnk` 创建静默自启快捷方式（目标 `pythonw.exe`，参数 `run.py --no-browser`，工作目录 `<INSTALL_DIR>`）。
     - **macOS**：
       - **桌面一键启动器**：在 `~/Desktop/Swarmunity.command` 生成可执行启动脚本（`chmod +x`，先切到 `<INSTALL_DIR>` 调用 `start.sh`）——或者用 `osacompile` 在桌面 / `/Applications` 生成原生 `Swarmunity.app`（双击后台拉起服务并打开 `http://127.0.0.1:3721`，不会留着黑窗口）；
       - **开机自启**（可选）：按 Step 4 的 `LaunchAgents` 模板写入并加载 `~/Library/LaunchAgents/com.swarmunity.node.plist`。
     - **Linux 桌面**：
       - **桌面快捷方式**：写入 `~/Desktop/Swarmunity.desktop`（`Exec=<INSTALL_DIR>/start.sh`、`Terminal=false` 或 `true`）并 `chmod +x`；
       - **开机自启**（可选）：按 Step 4 配置 `systemd` 服务。
