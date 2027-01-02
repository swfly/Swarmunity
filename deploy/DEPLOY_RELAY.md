# 钟灵公网中转部署指南 (Zhongling Relay)

这套方案让你的公网主机（Linux VPS / 云服务器）同时提供 **网页服务（100% 复用 `web/` 前端）** 和 **反向 WebSocket 消息中转**。家里的 Windows 电脑无需公网 IP、无需端口映射，只需主动连向公网主机即可。

---

## 架构一览

```text
手机 / 外部浏览器
   │  HTTPS + 识别码/密码登录（签名 HttpOnly Cookie）
   ▼
公网主机 (`python -m zhongling.relay`, 默认 8721)
   │  ▲  单一持久反向 WebSocket 隧道 (/tunnel/ws)
   │  │  （承载全部 HTTP API、贴图上传下载、SSE 实时流）
   ▼  │
家里 Windows 主机 (`python -m zhongling.bridge`)
   │
   ▼
本机钟灵 Web UI (3721) ──► Swarm Daemon (3722) ──► agy acp 线程
```

---

## 一、公网主机部署（Linux VPS）

1. **上传代码**（只需同步本仓库目录，重点是 `zhongling/` 和 `web/`）：
   ```bash
   cd /opt/zhongling
   pip install -r deploy/requirements-relay.txt
   ```

2. **配置约定好的识别码和密码**（两种方式任选其一）：
   - **方式 A（最简环境变量）**：
     ```bash
     export ZHONGLING_NODE_ID="my-home-pc"
     export ZHONGLING_ACCESS_PASSWORD="你的强密码"
     # 可选：单独指定隧道密钥（不设则默认与访问密码一致）
     # export ZHONGLING_TUNNEL_SECRET="单独的隧道密钥"
     python3 -m zhongling.relay --host 0.0.0.0 --port 8721
     ```
   - **方式 B（配置文件，支持多台家里主机）**：
     复制 `deploy/relay_server.example.json` 为 `/opt/zhongling/relay_server.json` 并修改，然后直接运行：
     ```bash
     python3 -m zhongling.relay --host 0.0.0.0 --port 8721
     ```

3. **强烈建议：前面挂 HTTPS（Caddy 一行自动申请证书，支持 WebSocket + SSE）**
   ```caddyfile
   zl.yourdomain.com {
       reverse_proxy 127.0.0.1:8721 {
           flush_interval -1
       }
   }
   ```
   Relay 默认只信任来自本机回环代理的 `X-Real-IP` / `X-Forwarded-For`。如果反向代理部署在另一台受控主机，须给 relay 设置 `ZHONGLING_TRUSTED_PROXY_IPS` 为代理的精确 IP 列表；不要设通配符。`/tunnel/ws` 会拒绝与 Host 不一致的浏览器 Origin，原生 bridge 不发送 Origin 时照常连接。
   如果用 **Nginx**：
   ```nginx
   location / {
       proxy_pass http://127.0.0.1:8721;
       proxy_http_version 1.1;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-Proto $scheme;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header Upgrade $http_upgrade;
       proxy_set_header Connection "upgrade";
       proxy_buffering off;
       proxy_read_timeout 3600s;
       client_max_body_size 25M;
   }
   ```

4. **常驻后台（systemd 示例）**：
   ```ini
   [Unit]
   Description=Zhongling Public Relay Server
   After=network.target

   [Service]
   WorkingDirectory=/opt/zhongling
   Environment=ZHONGLING_NODE_ID=my-home-pc
   Environment=ZHONGLING_ACCESS_PASSWORD=你的强密码
   ExecStart=/usr/bin/python3 -m zhongling.relay --host 127.0.0.1 --port 8721
   Restart=always
   RestartSec=3

   [Install]
   WantedBy=multi-user.target
   ```

---

## 二、家里 Windows 电脑接入

1. 复制 `relay.example.json` 为项目根目录下的 `relay.json`，填入与公网主机约定好的信息：
   ```json
   {
     "enabled": true,
     "relay_url": "https://zl.yourdomain.com",
     "node_id": "my-home-pc",
     "tunnel_secret": "你的强密码",
     "local_ui_url": "http://127.0.0.1:3721"
   }
   ```
   （如果公网主机还没配域名，也可以直接写 `"http://你的公网IP:8721"`，桥接客户端会自动转换成 `ws://.../tunnel/ws`。）

2. 启动方式二选一：
   - **随 `start.bat` / `start.sh` 自动拉起（推荐）**：只要 `relay.json` 里 `"enabled": true`，正常启动时会自动在后台无窗口拉起桥接客户端；
   - **独立调试桥接**：在终端执行 `python -m zhongling.bridge`，可在前台直观看到连接与自动重连日志。

3. 打开手机或外网电脑浏览器访问 `https://zl.yourdomain.com`，输入 **主机识别码 (`node_id`)** + **访问密码** 即可进入与本机完全一致的钟灵指挥台！
