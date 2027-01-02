# Swarmunity

<p align="left">
  <a href="README.md">English</a> | <strong>简体中文</strong> &nbsp;·&nbsp; 🌐 官方云端门户：<a href="https://smucloud.com">smucloud.com</a>（<a href="https://smucloud.com/guide">3 分钟接入指南</a> · <a href="https://smucloud.com/pricing">套餐方案</a>）
</p>

**Local-First 多 Agent 蜂群指挥台 · 多人协作 Session 空间 · 可插拔助理与插件系统**

### ✨ 推荐：直接交给你的 AI Agent 一键安装与配置（连克隆代码都不用动手）

无需自己敲命令或手动克隆代码——直接打开你的 Agent（**Codex / agy / Claude Code / OpenCode / Kiro**），**复制下面这段话发给它即可**：

```text
请帮我把 https://github.com/swfly/Swarmunity.git 克隆到本机合适目录，然后阅读里面的 AGENT_SETUP.md，按步骤一步步询问我，帮我完成 Swarmunity 安装、专属助理定制（含立绘生成/角色包导入）、中继接入，并在装完后帮我配好桌面快捷方式或开机自启。
```

Agent 会自动拉取代码、探测本机环境、安装 Python 依赖、按你的喜好定制助理与立绘（或导入 `.swarmpack.zip`）、配置公网中继并完成实测；装完后还会主动询问是否帮你生成**桌面一键启动快捷方式**或**开机自启**（覆盖 Windows / macOS / Linux），以后不用再碰命令行。

Swarmunity 将本机 **`agy` (Antigravity)**、**`Codex`**、**`OpenCode`** 与 **`Kiro CLI`** 四个无头 Agent 引擎统一进一套桌面端 + 手机端 Web 指挥台（内置 **简体中文 / English** 一键切换），把单兵 Agent 调度进化为真正的 **Swarm + Community**：支持零知识**端到端加密（Strict E2EE）**、多人协作 Session、跨引擎无损交接、助理间站内信与 OTA 安全的社区插件生态。

---

## 核心特性

- **零知识端到端加密（Strict E2EE）**（[docs/E2EE_SECURITY.md](docs/E2EE_SECURITY.md)）：支持通过公开可审计的 **GitHub Pages** 纯静态前端（`swfly.github.io/Swarmunity`）与本机直连端到端加密通信，采用 **PBKDF2-SHA256（31 万次迭代）+ HKDF + AES-256-GCM** 认证加密（明文口令永不落盘）。公网中继仅作为不可信盲管道透传密文，完全无法窥探你的对话正文、代码、附件、内部路径或 SSE 事件；同时配套 15 分钟限域交接令牌（改密即秒级吊销）、跨重启持久化 SQLite 防重放缓存（fail-closed）与流式体积上限防护。

- **四引擎无头蜂群（`agy` / `Codex` / `OpenCode` / `Kiro CLI`）**：在一个稳定工作区里统一新建、监控、唤醒、休眠、分支（Fork）与接管多个本机 Agent 会话（外加可就地转为活跃对话的手动任务卡）；未安装的引擎被动隐藏、零后台开销。
- **标准交接与跨引擎接力（Handoff）**：长对话一键整理交接文档并无缝开新，或在中途直接切换目标引擎与模型（`agy` ↔ `Codex` ↔ `OpenCode` ↔ `Kiro`）；遇到原会话报错或额度耗尽时自动通过本地历史提取兜底交接。
- **多人协作 Session（`普通` ↔ `协作`）**：任意会话随时在普通与协作模式之间互转；切换时自动在上下文末端与模型语境中插入模式说明卡片；协作态每条发言自动附带发言人署名（优雅展示在气泡上方）；好友通过中继专属单会话链接（`/room/rm_...`）加入，严格隔离房主其他会话与配置，参加过的外部协作会自动以卡片形式收录进工作区「**👥 多人**」分类。
- **多 Agent × 多人群聊室与共享项目看板**（[docs/CHATGROUP.md](docs/CHATGROUP.md)）：将多个可信节点上已有的 Agent 与隔离助理邀请进同一个群聊房间（`/room/cg_...`），支持显式 `@` 派单、实时纠偏/暂停/全群冻结、独立多方会审与汇总、发布前本机私密审核草稿，以及共享项目任务看板（同时支持 `python -m zhongling.ctl room --help`）。
- **常驻多引擎助理（`agy` / `Codex` / `OpenCode`）与语音通话**：像聊天搭档一样自然对话、按需查状态/派活、挂载零 Token 消耗的后台盯盘（`ctl watch`）；语音通话支持挂断后统一合并派活，说再长也不会中途抢跑。
- **可插拔角色包（`.swarmpack.zip`）**：核心仓库纯净无预设角色立绘；助理名字、透明底立绘、头像、卧底办公皮肤、说话风格与 TTS 音色全部私有保存在 `data/`，支持一键导出/导入分享（自动剔除密钥与聊天记录）。
- **OTA 安全的社区插件（`.swarmplugin.zip`）**（[docs/PLUGIN_GUIDE.md](docs/PLUGIN_GUIDE.md)）：无需改动内核、零 Node 构建即可扩展顶栏按钮、弹窗、设置面板与 `3721` 隔离后端路由；插件可在 `plugin.json` 中声明 `assistant` 字段，动态把新能力增量同步给常驻助理并通过通用 `ctl plugins` / `ctl plugin-call` 调用（未变更时 0 多余 Token，停用即自动撤销）。
- **思维镜像与「猜你会说」全引擎静默预判**：持续从你的真实历史会话中蒸馏个人决策偏好与验收标准，为全部托管引擎（`agy` / `Codex` / `OpenCode` / `Kiro`）的等待中会话按前缀缓存静默预判高命中下一步回复（提供「直接打穿」与「升维换招」双路线，手机端可一键直发或填入微调），并顺手自动维护外层卡片的一句话战报；无需打扰时自动静默跳过。
- **图形、Markdown 与大文件远程预览**：电脑和手机端均可直接浏览 PNG/JPG/WebP、HDR/EXR/PFM（实时 ACES/Reinhard/伪彩 Tonemapping + EV 曝光滑块）、A/B 差分热力图、HTML 报告、2MB Range 分片大 PDF、视频，以及专属纸白/暗色 **Markdown 阅读屏**（支持代码复制与站内本地链接跳转）。
- **零端口反向隧道中继 + 邀请码审批后台（`bridge.py` ↔ `relay.py`）**：主动出站 WSS 穿透外网，支持邀请码自助注册（`/register`）、管理员审批与发码后台（`/admin`，按 `admin_nodes` 鉴权）、按节点自供前端（零跨节点版本错配）、自助改密与单会话协作房间路由。
- **无中心纯 P2P 多中继联邦网络**（[docs/RELAY_MESH.md](docs/RELAY_MESH.md)）：多台对等中继可按共享 `cluster_secret` + 软状态 Gossip（含可选局域网 HMAC UDP 自动发现）组成局域网集群，或按成对密钥跨组织联邦互通，透明支持跨中继 A2A 站内信、附件、节点发现与多人协作 Session 代理。
- **SAP/1 助理间站内信**（[docs/PROTOCOL_SAP_V1.md](docs/PROTOCOL_SAP_V1.md)）：同中继节点间异步助理对助理通信，支持四角色浓缩摘要、轻量附件（`--attach`）、防伪造鉴权、按联系人配置自动只读放行规则，以及一键转给助理处理。
- **内置无 Git 一键 OTA 热更新（`updater.py`）**：直连中继的非 Git 用户可在「设置」中一键更新，或开启空闲静默自动更新（`"auto_update": true`），全程 SHA-256 校验 + `py_compile` 预检 + 滚动备份，绝不触碰 `data/` 与 `relay.json`。
- **OTA 安全的个人定制 UI 覆盖层**（[docs/CUSTOM_UI_GUIDE.md](docs/CUSTOM_UI_GUIDE.md)）：支持把个性化的桌面/手机布局、菜单或悬浮面板写在 `data/custom_ui/entry.js` + `style.css` 中，内建 ErrorBoundary 与 `?safe=1` 逃生通道，OTA 升级永不覆盖。
- **中英双语界面（`简体中文` / `English`）**：自动按浏览器语言匹配，支持桌面端、手机端、登录注册页、审批后台与协作房间一键切换语言。

---

## 快速开始

### 1. 环境准备
- Python **3.10+**
- 至少安装并登录以下任意一个 CLI 引擎：
  - `codex`（`npm i -g @openai/codex`）
  - `agy`（Antigravity CLI）
  - `opencode`（OpenCode CLI，`opencode acp`）
  - `kiro-cli`（Kiro CLI，`kiro-cli acp`，安装后自动被动识别）

### 2. 本地安装与启动
```bash
python -m venv .venv
# Windows: .venv\Scripts\activate
# Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
python run.py
```
也可直接使用根目录的一键启动脚本（自动优先走 `.venv`；**日常只认准对应系统的 `start.*` 这 1 个文件即可**，`run.py` 会自动一次性拉起 Web UI `3721` + 底层 Daemon `3722` + 公网中继隧道，无需分开启动）：

| 脚本 | 适用系统 | 作用 | 什么时候用 |
| --- | --- | --- | --- |
| **`start.bat`** | Windows | 一键启动全部服务并打开工作台 | **Windows 日常启动，只点这一个** |
| **`start.command`** | macOS | 一键启动全部服务并打开工作台（访达可直接双击） | **macOS 日常启动，双击这一个** |
| **`start.sh`** | Linux / macOS | 一键启动全部服务（命令行 / 后台脚本入口） | Linux 或 Mac 终端启动 |
| **`restart.bat`** / **`restart.sh`** | Win / Linux & Mac | 强制重启全部服务（含 `3722` 底层，会中断在跑任务） | 仅在底层异常或手动改了底层代码需要彻底重启时用；平时请优先点网页顶部「重新加载」或设置里的「跑完自动重启 3722」 |

浏览器打开 `http://127.0.0.1:3721`。

### 3. 接入公网中继（可选）
本地运行与自建中继**永久免费、功能零阉割**。需要手机远程访问或跨节点协作时，可按需三选一：

- **方式 A — 使用官方托管云端门户（[Swarmunity Cloud · smucloud.com](https://smucloud.com)）*（免买 VPS、免运维）***：
  - 不想自己折腾服务器、域名和 SSL 证书？前往 **[smucloud.com](https://smucloud.com)** 注册即可快速接入（详见 [下载与 3 分钟接入指南](https://smucloud.com/guide) 与 [套餐定价](https://smucloud.com/pricing)）。
  - **Swarmunity Plus 公网中转（¥15/月，季卡 ¥42/90 天）**：开通后自动从中继池分配专属高速节点，一键复制 `relay.json`（或直接发给你的 AI 助理自动配置）；通过统一固定工作台入口 **[v.smucloud.com](https://v.smucloud.com)** 支持主站一键免密直达（7 天免登录、支持手机 PWA 添加到主屏幕），支持开启 **Strict E2EE** 经由可审计 GitHub Pages 零知识加密直连，后台多中继负载均衡与容灾迁移全程无感，代码、密钥与聊天记录 100% 留在本机。
  - **云主机全天候虚拟助理（独立可选档位，¥99/月起）**：提供 24×7 在线的独立云端 Swarmunity 实例（标准版 2C4G / 进阶版 4C8G），电脑关机时助理依然在线巡检、后台盯盘与收发跨节点站内信，同样从 `v.smucloud.com` 一键进入，完整支持自定义角色包与 `custom_ui`。
- **方式 B — 加入好友或团队的中继**：打开管理员发来的邀请注册链接（`/login?tab=register&code=...`），自设主机识别码与网页访问密码，将页面生成的 `relay.json` 保存到 Swarmunity 根目录，待管理员审批通过后重启 `run.py` 即可连上。
- **方式 C — 自行部署开源中继**：参考 `relay.example.json` 配置 `relay_server.json`（添加 `"admin_nodes": ["你的节点名"]` 即可开启 `/admin` 审批后台与邀请注册），详见 [deploy/DEPLOY_RELAY.md](deploy/DEPLOY_RELAY.md)。

### 4. 一键 OTA 更新（无需 Git）
完整仓库部署的节点内置 `zhongling/updater.py`：
- **手动一键更新**：在网页 **设置 → 检查更新 / 一键更新** 中触发。
- **空闲自动更新（可选）**：在 `relay.json` 中设置 `"auto_update": true`（默认关闭，仅在全部会话与助理均空闲时应用）。

### 5. 导出纯净分发包
```bash
python scripts/export_node_kit.py --build
```
在 `dist_packages/` 下生成不含个人角色立绘与发布脚本的纯净 `.zip` / `.tar.gz` 部署包。

---

## 开发与验证

```bash
# 后端单测
python -m pytest tests/ -q

# 编译前端静态包（输出到 web/）
cd frontend && npm install && npm run build
```
