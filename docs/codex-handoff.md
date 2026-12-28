# Swarmunity 与 Linux 版 Codex 桌面端交接会话

## 使用方式

- 在 Swarmunity 点击已托管会话的「唤醒」。普通恢复遇到同一会话的写锁冲突时，Swarmunity 会请桌面端确认空闲并取消订阅。成功后会重新载入原会话的最新记录。
- 正在执行、刚提交和等待审批的桌面任务保留在 Codex。等任务结束后可以再点一次「唤醒」。无法确认状态时会拒绝交接。
- 最后一个网页断开后等待 5 秒，期间刷新、重连或仍有其他网页在线都会保留会话。浏览器长时间断网也会触发交还。
- Swarmunity 会先交还空闲会话。执行中或待审批的任务结束后再交还。若任务等着确认，请重新打开网页处理。
- 停止后台服务会关闭 Swarmunity 的 Codex 进程并释放所有写锁，正在执行的任务可能中断。重新启动服务时不自动唤醒 Codex 会话。
- 交还后可在原 Codex 窗口直接发送。仅对本次桌面进程交出去的会话，交接脚本会在首次发送前调用 `thread/resume` 恢复订阅。如果桌面端已经恢复，脚本会跳过这一步。原消息只发送一次。交接不归档、不复制会话，也不主动切换桌面窗口。

## 桌面启动入口

适用于同一台 Linux 主机、同一用户和同一 `CODEX_HOME` 下的桌面版与 Swarmunity。桌面版需要使用标准输入输出启动 Codex app-server，并支持 `thread/read`、`thread/unsubscribe` 和 `thread_unload_delay_secs`。已用本机 0.179.0 系列验证。

在项目根目录执行以下命令，将独立的 Python 3.11 启动脚本安装到个人目录。

```sh
install -d "$HOME/bin"
install -m 700 zhongling/codex_handoff.py "$HOME/bin/swarmunity-codex"
```

在现有桌面启动脚本中，紧跟指向原版可执行文件的 `export CODEX_CLI_PATH=...` 加入下面的代码。保留已有的 Bubblewrap 路径、代理设置和桌面程序启动命令。

```sh
# Allow the local Swarmunity daemon to request idle Codex sessions.
if [ -x "$HOME/bin/swarmunity-codex" ] && [ -x /usr/bin/python3.11 ]; then
    export SWARMUNITY_CODEX_REAL="$CODEX_CLI_PATH"
    export CODEX_CLI_PATH="$HOME/bin/swarmunity-codex"
fi
```

保存工作后完全退出并重新启动桌面应用，使新连接生效。Swarmunity 的后台和网页服务也需要各加载一次新代码。后续每次交接都可以保持桌面打开。若要停用，移除上面的代码块并重启桌面应用。

## 范围与排查

- 桌面脚本通过 Linux 本机 Unix 套接字校验对端用户，只接受一个会话 UUID，返回交接状态。没有开放网络端口。会话内容不会经此套接字传递。
- 桌面和 Swarmunity 各自仅给本进程设置 `thread_unload_delay_secs=0`。最后一位订阅者退出后会异步卸载空闲会话，实际释放写锁可能稍晚于状态更新。全局配置保持原样。
- 如果提示无法确认持锁端，请检查桌面是否从已更新的启动入口启动。另一个未接入的 CLI、IDE 或旧桌面进程也可能持有该会话，需先从实际持锁端释放。请勿删除写锁文件。
- 更新启动脚本时，重新执行上述安装命令并在方便时重启桌面应用。普通 Swarmunity 后端更新无需重装桌面脚本。
