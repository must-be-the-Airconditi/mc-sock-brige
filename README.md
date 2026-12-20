# Meteor Client ⇄ DevSidecar SOCKS 桥

让 **Meteor Client 的 SOCKS4/SOCKS5 代理功能** 走 **DevSidecar**。

```
Minecraft + Meteor                   本桥                         DevSidecar
┌────────────────────┐    SOCKS     ┌──────────────────────┐   HTTP CONNECT   ┌─────────────────┐
│ Proxy 模块          │ ──────────▶ │ socks2http.py         │ ───────────────▶ │ 127.0.0.1:31181 │ ──▶ 互联网
│ 127.0.0.1:1080      │  SOCKS4/5   │ 127.0.0.1:1080        │  CONNECT host:port│  HTTP 代理      │
└────────────────────┘              └──────────────────────┘                  └─────────────────┘
```

Meteor 只能配 SOCKS，DevSidecar 只提供 HTTP 代理，所以中间需要这一跳。
因为 CONNECT 的域名是原样透传的，**DevSidecar 里的 DNS 映射依然生效**
（比如配置里的 `*.hypixel.* → cf-DoT`），这正是你想要的加速效果。

依赖：只需要 Python 3.8+，无任何第三方包。

---

## 1. 启动桥

```bash
cd ~/mc-socks-bridge

./run.sh              # 后台运行，日志追加到 bridge.log
./run.sh -f           # 前台运行，Ctrl-C 退出（调试用）
```

确认在监听：

```bash
ss -tlnp | grep 1080
# LISTEN 0 100 127.0.0.1:1080 ...
```

> 上游端口默认自动发现：先看 `HTTPS_PROXY/HTTP_PROXY` 环境变量，
> 再读 `~/.dev-sidecar/proxy.env`，最后回退到 `127.0.0.1:31181`。
> 如果 DevSidecar 换了端口，显式指定即可：`./run.sh --upstream 127.0.0.1:端口`。

## 2. 配置 Meteor Client

1. 启动游戏，`Right Shift` 打开 ClickGUI。
2. 找到 **Proxy** 模块（Modules 列表里直接搜 “Proxy”）。
3. 填写：

   | 设置项     | 值            |
   |------------|---------------|
   | Type       | **SOCKS5**    |
   | Host       | `127.0.0.1`   |
   | Port       | `1080`        |
   | Username   | 留空          |
   | Password   | 留空          |

4. 启用（Enable）Proxy 模块，然后正常连接服务器。

用 SOCKS4 也可以：Type 选 **SOCKS4**，Host/Port 同上，用户名密码留空。
（SOCKS4 本身没有认证；若你在桥那侧开了 `--username/--password`，就请用 SOCKS5。）

注意：Proxy 模块只影响「连接 Minecraft 服务器」这条连接；登录 Mojang/Microsoft
账号的 HTTPS 请求不走它，不需要额外配置。

## 3. 不启动游戏先验证

```bash
python3 verify_mc_ping.py mc.hypixel.net 25565
python3 verify_mc_ping.py --socks4 mc.hypixel.net 25565
```

期望输出类似：

```
✔ 成功：mc.hypixel.net:25565
  版本    : Requires MC 1.8 / 1.21
  在线    : 23616/200000
```

它做的是真实的 Minecraft Server List Ping，能通就说明桥、DevSidecar、DNS 全链路没问题。

## 4. 常见问题

**一直“正在连接”，连接超时**
- 先确认 DevSidecar 在跑：`curl -x http://127.0.0.1:31181 http://example.com`
- 看桥的日志：`tail -f bridge.log`，正常应有 `tunnel open`。
- DevSidecar 端口不是 31181 时，用 `--upstream` 指定。

**Minecraft 在另一台机器（比如 Windows 上的 MC，DevSidecar 在 Linux 上）**
- 桥改听所有网卡：`./run.sh --listen 0.0.0.0 -p 1080`（或改 systemd unit）。
- Meteor 里 Host 填 DevSidecar 那台机器的局域网 IP，Port 填 1080。
- 放行防火墙 1080/tcp。
- 若在 Windows 本机同时装 DevSidecar，直接在那台机器上跑 `py socks2http.py` 即可，
  脚本是纯标准库、跨平台的。

**报证书错误（只可能出现在 443 端口的服务器）**
DevSidecar 会对部分域名做 HTTPS 中间人。常规 Minecraft 端口 25565 是纯 TCP 隧道，
不受影响；若服务器恰好在 443 且证书校验失败，把该域名加入 DevSidecar 白名单/关闭
对该域名的 HTTPS 增强即可。

**会不会更慢？**
桥跑在本地回环上，只多一次 CONNECT 握手（亚毫秒级），且已开 TCP_NODELAY，
对游戏延迟影响可以忽略。

**开机自启（已安装）**
本机已把它装成 systemd 用户服务并 `enable`，登陆时自动启动、崩溃自动拉起；
日常管理命令：

```bash
systemctl --user status meteor-bridge.service          # 状态
systemctl --user restart meteor-bridge.service         # 重启
systemctl --user disable --now meteor-bridge.service   # 关闭自启
journalctl --user -u meteor-bridge -f                  # 跟踪日志
```

换机器时按同样步骤安装：

```bash
mkdir -p ~/.config/systemd/user
cp meteor-bridge.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now meteor-bridge.service
```

**内存占用**
常驻 RSS 约 20–24 MB，峰值约 30 MB（460 次连接压测时）；每条连接额外开销可忽略，
连接关闭后内存会回落。对比：DevSidecar 本体约 180 MB。

## 5. 安全提醒

默认只监听 `127.0.0.1`。**不要**在没开认证的情况下 `--listen 0.0.0.0` 并暴露到公网，
否则任何人都能借你的 DevSidecar 上网。局域网使用时建议加上认证：

```bash
./run.sh --listen 0.0.0.0 --username mc --password 换成强密码
# Meteor: Type=SOCKS5, Username=mc, Password=同上
```

## 文件说明

| 文件 | 作用 |
|------|------|
| `socks2http.py` | 桥本体：SOCKS4/4a/5 → HTTP CONNECT |
| `run.sh` | 启动脚本（默认后台，`-f` 前台） |
| `verify_mc_ping.py` | 用真实 Minecraft 协议验证链路 |
| `meteor-bridge.service` | systemd --user 单元（可选） |
| `bridge.log` | `run.sh` 后台模式下的日志 |
