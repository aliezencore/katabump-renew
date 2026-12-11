# scripts 说明

这个目录放的是 KataBump 容器里跑的脚本（续期用的 GitHub Actions 在仓库根目录，见根目录 README）。

KataBump 免费机通常只给**一个公网端口**（一个端口号，TCP 和 UDP 各一份）。下面几个脚本都是围绕「单端口复用」做的：代理和一个 MyBox Web 面板（文件传输 / 笔记 / WebDAV / Webhook→Telegram）挤在同一个端口号上对外。

## 脚本一览

| 脚本 | 用途 | 公网端口占用 | 面板 |
|---|---|---|---|
| `app.py` | VLESS+REALITY（rust-reality）+ 面板 | TCP 分诊：TLS→REALITY，HTTP→面板 | 内部 45455 |
| `app_hysteria2.py` | Hysteria2 + 面板 | UDP→Hy2，TCP→面板 | 公网 TCP |
| `app_dual.py` | **双代理共存**：Hy2 + REALITY + 面板，客户端自动切换 | UDP→Hy2，TCP 分诊：TLS→REALITY，HTTP→面板 | 内部 45455 |
| `setup_proxy.sh` | GitHub Actions 里用节点链接搭本地 sing-box 代理（续期脚本过 Cloudflare 用） | 本地代理端口 | — |

选哪个：

- 只想用 REALITY → `app.py`
- 只想用 Hysteria2 → `app_hysteria2.py`（改名为 `app.py` 放容器根目录）
- 两个都想要、哪个通走哪个 → `app_dual.py`（见下面「双代理部署」）

## app.py（REALITY 版）

asyncio 分诊器读 TCP 连接第一个字节：`0x16`（TLS）转发给内部端口的 rust-reality，非 REALITY 流量由 rust-reality 回落到伪装站点；其他（HTTP）转发给内部 Web 端口的 MyBox 面板。节点身份持久化在 `~/.rust-reality-node/`，重启后 vless 链接不变。

主要环境变量：

- `SERVER_PORT` / `RR_PORT` / `PORT`：公网端口（必需，按此优先级）
- `SERVER_IP` / `RR_SERVER_ADDRESS`：公网地址（必需，生成链接用）
- `RR_INTERNAL_PORT`：rust-reality 内部端口（默认 45454）
- `RR_WEB_PORT`：面板内部端口（默认 45455）
- `RR_SNI`：强制伪装 SNI（默认自动探测候选站点选最快的）
- `RR_REGENERATE=1`：重建节点身份（旧链接失效）
- `RR_NODE_NAME`、`RR_LOG_OUTPUT`：节点名、日志输出
- `APP_TOKEN`：面板与 WebDAV 令牌
- `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`：配置后 `/notify` 转发 Telegram

## app_hysteria2.py（Hysteria2 版）

Hysteria2 跑在 QUIC/UDP 上，没有 TLS 首字节可分诊，所以直接按协议分：公网端口 UDP 给 hysteria2 子进程，TCP 给 MyBox 面板。节点身份/证书持久化在 `~/.hysteria2-node/`，重启后 hysteria2 链接不变。可以直接改名为 `app.py` 使用，启动方式与 REALITY 版一致。

**唯一前提：平台必须放行 UDP。** 只映射 TCP 时日志一切正常但客户端永远连不上，且不报错。先用 `HY_UDP_ECHO=1` 启动进入 UDP 回声自检模式，在自己电脑上发一个 UDP `ping` 包确认能收到回包，再正常启动。

主要环境变量：

- `SERVER_PORT` / `RR_PORT` / `PORT`：公网端口（必需）
- `SERVER_IP` / `RR_SERVER_ADDRESS`：公网地址（必需）
- `HY_VERSION`：hysteria 版本 tag（默认 `app/v2.13.0`）
- `HY_PASSWORD`：认证密码（不设自动生成并持久化）
- `HY_OBFS_PASSWORD`：设置后启用 salamander 混淆
- `HY_SNI`：证书 CN / 客户端 SNI（默认 `www.bing.com`）
- `HY_MASQUERADE_URL`：masquerade 反代目标（默认 `https://www.bing.com`）
- `HY_CERT` / `HY_KEY`：使用已有证书（不设自动生成自签）
- `HY_REGENERATE=1`：重建密码与证书（旧链接失效）
- `HY_NODE_NAME`：节点显示名
- `HY_UDP_ECHO=1`：只做 UDP 回声自检，不启动代理
- `HY_DEBUG=1`：打印面板访问日志
- `APP_TOKEN`、`TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID`：同上

## app_dual.py（双代理共存版）

常驻启动器，把上面两个代理叠到同一个公网端口上，面板也保留：

```
公网端口 (SERVER_PORT)
├── UDP ───────────────→ hysteria2（app_hysteria2.py 子进程，链接不变）
└── TCP → 分诊器（读首字节）
          ├── 0x16 (TLS) → 127.0.0.1:45454 rust-reality（VLESS+REALITY）
          └── 其他 (HTTP) → 127.0.0.1:45455 MyBox 面板
```

- 首次启动自动下载 rust-reality（校验 SHA256）、探测伪装 SNI 选最快的、生成节点身份并持久化在 `~/.rust-reality-node/`；REALITY 链接写到该目录的 `client-link.txt` 并打印到日志，Hy2 链接同样打印。
- 全部输出同时打控制台并写 `logs/debug.log`，单文件 100MB、最多 3 个文件轮换。
- 子进程崩溃自动退避重启；收到 SIGTERM/SIGINT 时转发给子进程干净退出。

### 双代理部署

1. `app_hysteria2.py` 放到容器根目录改名为 `app.py`（或用 `DUAL_APP_PY` 指定路径）。仓库版已包含两处关键修复（旧版或自备版需手动补）：
   - **hysteria 配置 listen 改为 `0.0.0.0:{port}`**。原版渲染的是 `listen: :{port}`，Go 会绑双栈 `[::]`，KataBump 的 NAT 转发的 IPv4 UDP 包送不到这个 socket，表现为服务端日志正常、客户端永远超时、debug 日志零握手。改成显式 IPv4 后即通（端口仍是动态的，不要写死数字）。
   - **`start_web_server` 支持 `HY_WEB_PORT`**：设置该变量时面板绑 `127.0.0.1:HY_WEB_PORT`（给分诊器腾公网 TCP），不设时行为与原版一致（绑公网端口）。参考实现：

     ```python
     def start_web_server() -> ThreadingHTTPServer:
         web_port = int(os.environ.get("HY_WEB_PORT") or PUBLIC_PORT)
         bind = "127.0.0.1" if os.environ.get("HY_WEB_PORT") else "0.0.0.0"
         server = ThreadingHTTPServer((bind, web_port), WebHandler)
         thread = threading.Thread(target=server.serve_forever, name="mybox-web", daemon=True)
         thread.start()
         log(f"web panel listening on tcp/{bind}:{web_port}")
         return server
     ```
2. `app_dual.py` 放到容器根目录（如改名为 `dual.py`），KataBump Startup 的 PY FILE 指向它，重启。
3. 从日志或 `~/.rust-reality-node/v1.6.1/client-link.txt` 取 vless 链接，连同原 hy2 链接一起导入客户端。
4. 回滚：PY FILE 改回 `app.py` 即回到纯 Hy2+面板（`HY_WEB_PORT` 不设时面板自动回公网端口）。

主要环境变量（其余同上面两个脚本）：

- `SERVER_PORT` / `RR_PORT` / `PORT`：公网端口（必需）
- `SERVER_IP` / `RR_SERVER_ADDRESS`：公网地址（缺省自动探测）
- `DUAL_APP_PY`：Hy2 脚本路径（默认 `~/app.py`，其次同目录 `app_hysteria2.py`）
- `RR_INTERNAL_PORT`：rust-reality 内部端口（默认 45454）
- `RR_WEB_PORT` / `HY_WEB_PORT`：面板内部端口（默认 45455，传给 Hy2 脚本）
- `RR_SNI` / `RR_REGENERATE=1` / `RR_NODE_NAME`：同 REALITY 版
- `HY_LOG_DIR`：日志目录（默认 `~/logs`）

### 客户端自动切换

两个节点是两个独立条目，靠客户端分组切换：v2rayN 里把 hy2 和 vless 两个节点放进一个负载均衡组（leastPing 模式），客户端定时测延迟自动挑活着且最快的。UDP 被封/限速时自动走 REALITY，恢复后自动切回（通常 Hy2 更快）。sing-box 的 `urltest` 出站同理。

## setup_proxy.sh（Actions 本地代理）

给续期工作流用的：在 GitHub Actions 里根据节点分享链接（`NODE_LINK`，支持 vless / vmess / trojan / tuic / anytls / hysteria2 / socks5）下载启动 sing-box 作为本地代理客户端，把代理地址写入 `GITHUB_ENV` 供后续步骤经代理访问目标站点（过 Cloudflare 防护）。和上面三个容器脚本没有运行时依赖关系，只是节点链接可以互通（双代理的两个链接都能喂给它）。

## 排障速记

- **Hy2 客户端超时、服务端 debug 日志零握手**：先查 listen 是不是双栈 `[::]`（见双代理部署第 1 步），再用 `HY_UDP_ECHO=1` 回声模式交叉测：echo 能收到客户端的 QUIC 包（1280 字节）说明包能到容器，问题在 hysteria 监听层；echo 收不到说明 UDP 路径/转发问题。
- **echo 收得到包也回了、客户端还是超时，TCP 直连各端口也全超时，但经其他代理出口连服务器正常**：这是公网 IP 被墙过滤回程（IP 级黑洞），不是脚本、不是运营商 QoS（QoS 是限速丢包，不会多端口多线路 100% 黑洞）。同 IP 换协议没用，只能等解封或重开换 IP。
- **面板打不开但代理通**：双代理模式下面板在内部端口，靠分诊器 HTTP 分支转发，地址仍是 `http://<IP>:<公网端口>/?token=...`；检查日志里 `web panel listening on tcp/127.0.0.1:45455` 和 `tcp demux listening` 两行是否都在。

## 安全提示

- `app.py` / `app_hysteria2.py` 里 `APP_TOKEN` 有硬编码默认值，仓库是公开的，等于面板令牌公开。建议部署时用环境变量覆盖成自己的随机值，并轮换掉默认值。
- 节点链接（含密码/UUID）不要发到公开渠道；截图分享前先打码。
