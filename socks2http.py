#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
socks2http — SOCKS4 / SOCKS4a / SOCKS5  ->  HTTP CONNECT 桥

用途：Meteor Client（以及任何只支持 SOCKS 的 Minecraft 代理 mod）只能走
SOCKS4/SOCKS5，而 DevSidecar 对外提供的是 HTTP 代理（默认 127.0.0.1:31181）。
本程序在本地监听一个 SOCKS 服务，把每个 CONNECT 请求翻译成发往 DevSidecar
的 HTTP CONNECT，然后双向转发字节流。

特性：
  * 纯标准库、单文件、无依赖（Python 3.8+）
  * 同时支持 SOCKS5（含用户名/密码认证）与 SOCKS4/4a
  * 域名直传上游（ATYP=3 / SOCKS4a），让 DevSidecar 用自己的 DNS 映射解析
  * TCP_NODELAY + 全双工中继，适合 Minecraft 这种延迟敏感的长连接
  * 可选自动从 ~/.dev-sidecar/proxy.env 或 HTTP(S)_PROXY 环境变量发现上游

示例：
  ./socks2http.py                          # 监听 127.0.0.1:1080 -> 127.0.0.1:31181
  ./socks2http.py -p 7890 --upstream 127.0.0.1:31181
  ./socks2http.py --username u --password p    # 要求 SOCKS5 认证
  ./socks2http.py --listen 0.0.0.0             # 允许局域网内其它机器（如 Windows 上的 MC）使用
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import contextlib
import errno
import logging
import os
import socket
import struct
import sys
from typing import Optional, Tuple
from urllib.parse import urlparse

try:
    import fcntl  # POSIX only
except ImportError:  # Windows
    fcntl = None

LOG = logging.getLogger("socks2http")

# --------------------------------------------------------------------------
# 常量
# --------------------------------------------------------------------------
SOCKS5_VERSION = 0x05
SOCKS4_VERSION = 0x04

AUTH_NONE = 0x00
AUTH_USERPASS = 0x02
AUTH_NO_ACCEPTABLE = 0xFF

CMD_CONNECT = 0x01

ATYP_IPV4 = 0x01
ATYP_DOMAIN = 0x03
ATYP_IPV6 = 0x04

# SOCKS5 回复码
REP_SUCCESS = 0x00
REP_GENERAL_FAILURE = 0x01
REP_NOT_ALLOWED = 0x02
REP_NETWORK_UNREACHABLE = 0x03
REP_HOST_UNREACHABLE = 0x04
REP_CONNECTION_REFUSED = 0x05
REP_TTL_EXPIRED = 0x06
REP_CMD_NOT_SUPPORTED = 0x07
REP_ATYP_NOT_SUPPORTED = 0x08

# SOCKS4 回复码
CD_GRANTED = 90
CD_REJECTED = 91

DEFAULT_UPSTREAM = ("127.0.0.1", 31181)  # DevSidecar 默认 HTTP 代理端口
DEFAULT_LISTEN_PORT = 1080
MAX_LINE = 65536


class ProxyError(Exception):
    """上游 HTTP 代理拒绝/失败，携带应回给 SOCKS 客户端的错误码。"""

    def __init__(self, message: str, rep: int = REP_GENERAL_FAILURE) -> None:
        super().__init__(message)
        self.rep = rep


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------
def tune_socket(sock: Optional[socket.socket]) -> None:
    """关闭 Nagle、开启 keepalive：Minecraft 小包多，延迟更稳。"""
    if sock is None:
        return
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    with contextlib.suppress(OSError):
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)


def fmt_peer(writer: asyncio.StreamWriter) -> str:
    peer = writer.get_extra_info("peername")
    if not peer:
        return "?"
    if isinstance(peer, tuple):
        return "%s:%s" % (peer[0], peer[1])
    return str(peer)


async def close_writer(writer: Optional[asyncio.StreamWriter]) -> None:
    if writer is None:
        return
    with contextlib.suppress(Exception):
        writer.close()
    with contextlib.suppress(Exception):
        await asyncio.wait_for(writer.wait_closed(), 2.0)


async def rexactly(reader: asyncio.StreamReader, n: int, timeout: float) -> bytes:
    return await asyncio.wait_for(reader.readexactly(n), timeout)


async def read_until_nul(reader: asyncio.StreamReader, limit: int, timeout: float) -> bytes:
    data = bytearray()
    while True:
        b = await rexactly(reader, 1, timeout)
        if b == b"\x00":
            return bytes(data)
        data += b
        if len(data) > limit:
            raise ValueError("field too long")


def hostport_str(host: str, port: int) -> str:
    if ":" in host and not host.startswith("["):
        return "[%s]:%d" % (host, port)
    return "%s:%d" % (host, port)


def decode_domain(raw: bytes) -> str:
    for enc in ("utf-8", "idna", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeError:
            continue
    return raw.decode("latin-1", "replace")


def parse_proxy_url(value: str) -> Optional[Tuple[str, int]]:
    """从 'http://127.0.0.1:31181' 之类的字符串里取出 (host, port)。"""
    value = value.strip()
    if not value:
        return None
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urlparse(value)
    except ValueError:
        return None
    if not parsed.hostname:
        return None
    return parsed.hostname, parsed.port or 80


def detect_upstream() -> Tuple[str, int]:
    """未指定 --upstream 时依次尝试：环境变量 -> DevSidecar proxy.env -> 默认值。"""
    for key in ("MC_SOCKS_BRIDGE_UPSTREAM", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
        parsed = parse_proxy_url(os.environ.get(key, ""))
        if parsed:
            return parsed

    env_file = os.path.expanduser("~/.dev-sidecar/proxy.env")
    with contextlib.suppress(OSError, UnicodeError):
        with open(env_file, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if line.startswith("export "):
                    line = line[len("export "):]
                if "=" not in line:
                    continue
                key, _, val = line.partition("=")
                if key.strip().lower() not in ("https_proxy", "http_proxy"):
                    continue
                parsed = parse_proxy_url(val.strip().strip('"').strip("'"))
                if parsed:
                    return parsed
    return DEFAULT_UPSTREAM


class LockBusy(Exception):
    """同一端口已有实例在运行。"""


def acquire_instance_lock(port: int) -> Optional[int]:
    """给端口加进程级互斥锁，避免重复启动时出现难懂的 EADDRINUSE。

    Windows 没有 fcntl，直接跳过（重复启动会由端口占用错误兜底）。
    """
    if fcntl is None:
        return None
    base = os.path.dirname(os.path.abspath(__file__))
    path = os.path.join(base, ".bridge-%d.lock" % port)
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        raise LockBusy(path)
    with contextlib.suppress(OSError):
        os.ftruncate(fd, 0)
        os.write(fd, str(os.getpid()).encode())
    return fd


# --------------------------------------------------------------------------
# 桥
# --------------------------------------------------------------------------
class SocksBridge:
    def __init__(
        self,
        upstream_host: str,
        upstream_port: int,
        *,
        require_auth: bool = False,
        username: str = "",
        password: str = "",
        upstream_username: Optional[str] = None,
        upstream_password: Optional[str] = None,
        enable_socks4: bool = True,
        handshake_timeout: float = 15.0,
        connect_timeout: float = 15.0,
    ) -> None:
        self.upstream_host = upstream_host
        self.upstream_port = upstream_port
        self.require_auth = require_auth
        self.username = username
        self.password = password
        self.upstream_username = upstream_username
        self.upstream_password = upstream_password or ""
        self.enable_socks4 = enable_socks4
        self.handshake_timeout = handshake_timeout
        self.connect_timeout = connect_timeout

    # ---------------- 入口 ----------------
    async def handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = fmt_peer(writer)
        tune_socket(writer.get_extra_info("socket"))
        try:
            first = await rexactly(reader, 1, self.handshake_timeout)
        except Exception:
            await close_writer(writer)
            return

        try:
            if first[0] == SOCKS5_VERSION:
                await self.do_socks5(reader, writer, peer)
            elif first[0] == SOCKS4_VERSION:
                if not self.enable_socks4:
                    LOG.info("%s: SOCKS4 disabled, dropping", peer)
                    return
                await self.do_socks4(reader, writer, peer)
            else:
                LOG.warning("%s: not a SOCKS handshake (first byte=0x%02x)", peer, first[0])
        except (asyncio.IncompleteReadError, asyncio.TimeoutError):
            LOG.debug("%s: client closed / timed out during handshake", peer)
        except ProxyError as exc:
            LOG.info("%s: proxy error: %s", peer, exc)
        except (ConnectionError, OSError) as exc:
            LOG.info("%s: connection error: %s", peer, exc)
        except Exception as exc:  # 防御：任何未知错误都不能拖垮服务
            LOG.exception("%s: unexpected error: %s", peer, exc)
        finally:
            await close_writer(writer)

    # ---------------- SOCKS5 ----------------
    async def do_socks5(self, reader, writer, peer) -> None:
        t = self.handshake_timeout
        nmethods = (await rexactly(reader, 1, t))[0]
        if nmethods == 0:
            writer.write(bytes([SOCKS5_VERSION, AUTH_NO_ACCEPTABLE]))
            await writer.drain()
            return
        methods = await rexactly(reader, nmethods, t)

        if self.require_auth:
            if AUTH_USERPASS not in methods:
                writer.write(bytes([SOCKS5_VERSION, AUTH_NO_ACCEPTABLE]))
                await writer.drain()
                return
            writer.write(bytes([SOCKS5_VERSION, AUTH_USERPASS]))
            await writer.drain()
            if not await self.socks5_userpass(reader, writer, t):
                return
        else:
            if AUTH_NONE not in methods:
                # 客户端不接受无认证：我们这里无法提供其它认证方式
                writer.write(bytes([SOCKS5_VERSION, AUTH_NO_ACCEPTABLE]))
                await writer.drain()
                return
            writer.write(bytes([SOCKS5_VERSION, AUTH_NONE]))
            await writer.drain()

        # 请求：VER CMD RSV ATYP
        header = await rexactly(reader, 4, t)
        cmd, atyp = header[1], header[3]
        if cmd != CMD_CONNECT:
            await self.socks5_reply(writer, REP_CMD_NOT_SUPPORTED)
            LOG.info("%s: unsupported SOCKS5 command 0x%02x", peer, cmd)
            return

        try:
            host, port = await self.read_socks5_target(reader, atyp, t)
        except ProxyError as exc:
            LOG.info("%s: %s", peer, exc)
            await self.socks5_reply(writer, exc.rep)
            return

        await self.open_tunnel(reader, writer, peer, host, port, socks_version=5)

    async def socks5_userpass(self, reader, writer, t) -> bool:
        ver = (await rexactly(reader, 1, t))[0]
        if ver != 0x01:
            writer.write(b"\x01\x01")
            await writer.drain()
            return False
        ulen = (await rexactly(reader, 1, t))[0]
        uname = decode_domain(await rexactly(reader, ulen, t))
        plen = (await rexactly(reader, 1, t))[0]
        passwd = decode_domain(await rexactly(reader, plen, t))
        if uname == self.username and passwd == self.password:
            writer.write(b"\x01\x00")
            await writer.drain()
            return True
        writer.write(b"\x01\x01")
        await writer.drain()
        LOG.info("auth failed for user %r", uname)
        return False

    async def read_socks5_target(self, reader, atyp, t) -> Tuple[str, int]:
        if atyp == ATYP_IPV4:
            host = socket.inet_ntoa(await rexactly(reader, 4, t))
        elif atyp == ATYP_DOMAIN:
            n = (await rexactly(reader, 1, t))[0]
            if n == 0:
                raise ProxyError("empty domain name", REP_ATYP_NOT_SUPPORTED)
            host = decode_domain(await rexactly(reader, n, t))
        elif atyp == ATYP_IPV6:
            raw = await rexactly(reader, 16, t)
            host = socket.inet_ntop(socket.AF_INET6, raw)
        else:
            raise ProxyError("unsupported address type %d" % atyp, REP_ATYP_NOT_SUPPORTED)
        port = struct.unpack("!H", await rexactly(reader, 2, t))[0]
        return host, port

    async def socks5_reply(self, writer, rep: int, bnd=("0.0.0.0", 0)) -> None:
        host, port = bnd
        try:
            packed = socket.inet_aton(host)
            atyp = ATYP_IPV4
        except OSError:
            packed = b"\x00\x00\x00\x00"
            atyp = ATYP_IPV4
        writer.write(bytes([SOCKS5_VERSION, rep, 0x00, atyp]) + packed + struct.pack("!H", port))
        with contextlib.suppress(Exception):
            await writer.drain()

    # ---------------- SOCKS4 / 4a ----------------
    async def do_socks4(self, reader, writer, peer) -> None:
        t = self.handshake_timeout
        if self.require_auth:
            # SOCKS4 没有认证，要求认证时直接拒绝
            writer.write(bytes([0x00, CD_REJECTED]) + b"\x00\x00" + b"\x00\x00\x00\x00")
            await writer.drain()
            return

        header = await rexactly(reader, 7, t)
        cd = header[0]
        port = struct.unpack("!H", header[1:3])[0]
        ip_raw = header[3:7]

        userid = decode_domain(await read_until_nul(reader, 255, t))
        if cd != 0x01:
            writer.write(bytes([0x00, CD_REJECTED]) + b"\x00\x00" + b"\x00\x00\x00\x00")
            await writer.drain()
            LOG.info("%s: unsupported SOCKS4 command 0x%02x", peer, cd)
            return

        if ip_raw[:3] == b"\x00\x00\x00" and ip_raw[3] != 0:
            host = decode_domain(await read_until_nul(reader, 255, t))  # SOCKS4a 域名
        elif ip_raw == b"\x00\x00\x00\x00":
            writer.write(bytes([0x00, CD_REJECTED]) + b"\x00\x00" + b"\x00\x00\x00\x00")
            await writer.drain()
            return
        else:
            host = socket.inet_ntoa(ip_raw)

        if userid:
            LOG.debug("%s: socks4 userid=%r", peer, userid)
        await self.open_tunnel(reader, writer, peer, host, port, socks_version=4)

    async def socks4_reply(self, writer, granted: bool) -> None:
        code = CD_GRANTED if granted else CD_REJECTED
        writer.write(bytes([0x00, code]) + b"\x00\x00" + b"\x00\x00\x00\x00")
        with contextlib.suppress(Exception):
            await writer.drain()

    # ---------------- 隧道 ----------------
    async def open_tunnel(self, reader, writer, peer, host: str, port: int, socks_version: int) -> None:
        try:
            up_reader, up_writer = await self.open_upstream(host, port)
        except ProxyError as exc:
            LOG.info("%s: %s:%d refused by upstream: %s", peer, host, port, exc)
            if socks_version == 5:
                await self.socks5_reply(writer, exc.rep)
            else:
                await self.socks4_reply(writer, False)
            return
        except (asyncio.TimeoutError, OSError) as exc:
            LOG.info("%s: cannot reach upstream proxy: %s", peer, exc)
            if socks_version == 5:
                await self.socks5_reply(writer, REP_GENERAL_FAILURE)
            else:
                await self.socks4_reply(writer, False)
            return

        if socks_version == 5:
            await self.socks5_reply(writer, REP_SUCCESS)
        else:
            await self.socks4_reply(writer, True)

        tune_socket(up_writer.get_extra_info("socket"))
        LOG.info("%s -> %s:%d  tunnel open", peer, host, port)
        try:
            await relay(reader, writer, up_reader, up_writer)
        finally:
            LOG.debug("%s -> %s:%d  tunnel closed", peer, host, port)
            await close_writer(up_writer)

    async def open_upstream(self, host: str, port: int) -> Tuple[asyncio.StreamReader, asyncio.StreamWriter]:
        """TCP 连上游代理，发 HTTP CONNECT，读到 200 才返回。"""
        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(self.upstream_host, self.upstream_port),
                self.connect_timeout,
            )
        except (asyncio.TimeoutError, OSError) as exc:
            raise ProxyError("cannot connect to %s:%d (%s)" % (self.upstream_host, self.upstream_port, exc))

        target = hostport_str(host, port)
        lines = [
            "CONNECT %s HTTP/1.1" % target,
            "Host: %s" % target,
            "User-Agent: socks2http/1.0",
            "Proxy-Connection: keep-alive",
        ]
        if self.upstream_username is not None:
            token = base64.b64encode(
                ("%s:%s" % (self.upstream_username, self.upstream_password)).encode("utf-8")
            ).decode("ascii")
            lines.append("Proxy-Authorization: Basic %s" % token)
        request = ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1", "replace")
        writer.write(request)
        await writer.drain()

        try:
            status_line = await asyncio.wait_for(reader.readline(), self.connect_timeout)
        except (asyncio.TimeoutError, OSError) as exc:
            await close_writer(writer)
            raise ProxyError("no reply from upstream proxy (%s)" % exc)
        if not status_line:
            await close_writer(writer)
            raise ProxyError("upstream proxy closed the connection (is DevSidecar running?)")

        status = 0
        parts = status_line.split(b" ", 2)
        if len(parts) >= 2:
            with contextlib.suppress(ValueError):
                status = int(parts[1])

        total = 0
        while True:
            try:
                line = await asyncio.wait_for(reader.readline(), self.connect_timeout)
            except (asyncio.TimeoutError, OSError):
                line = b""
            if not line or line in (b"\r\n", b"\n"):
                break
            total += len(line)
            if total > MAX_LINE:
                break

        LOG.debug("upstream CONNECT %s -> %s %s", target, status, status_line.decode("latin-1", "replace").strip())
        if status != 200:
            await close_writer(writer)
            rep = REP_NOT_ALLOWED if status == 407 else REP_GENERAL_FAILURE
            raise ProxyError("upstream returned HTTP %s" % status_line.decode("latin-1", "replace").strip(), rep)

        return reader, writer


async def relay(a_reader, a_writer, b_reader, b_writer) -> None:
    """全双工转发，任一方向 EOF 时半关闭另一端，等两边都结束。"""

    async def pump(src, dst) -> None:
        try:
            while True:
                chunk = await src.read(65536)
                if not chunk:
                    break
                dst.write(chunk)
                await dst.drain()
        except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
            pass
        except OSError:
            pass
        finally:
            with contextlib.suppress(Exception):
                if not dst.transport.is_closing():
                    dst.write_eof()

    t1 = asyncio.create_task(pump(a_reader, b_writer))
    t2 = asyncio.create_task(pump(b_reader, a_writer))
    await asyncio.gather(t1, t2, return_exceptions=True)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="SOCKS4/SOCKS5 -> HTTP CONNECT 桥（给 Meteor Client 接 DevSidecar 用）",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--listen", default="127.0.0.1", help="监听地址；0.0.0.0 表示允许局域网访问")
    p.add_argument("-p", "--port", type=int, default=DEFAULT_LISTEN_PORT, help="SOCKS 监听端口")
    p.add_argument("--upstream", default=None, help="上游 HTTP 代理 host:port，默认自动发现 DevSidecar")
    p.add_argument("--username", default=None, help="要求客户端使用的 SOCKS5 用户名（留空=不认证）")
    p.add_argument("--password", default=None, help="要求客户端使用的 SOCKS5 密码")
    p.add_argument("--upstream-username", default=None, help="上游 HTTP 代理认证用户名（DevSidecar 不需要）")
    p.add_argument("--upstream-password", default=None, help="上游 HTTP 代理认证密码")
    p.add_argument("--no-socks4", action="store_true", help="禁用 SOCKS4/4a，只提供 SOCKS5")
    p.add_argument("--handshake-timeout", type=float, default=15.0, help="SOCKS 握手超时（秒）")
    p.add_argument("--connect-timeout", type=float, default=15.0, help="上游连接超时（秒）")
    p.add_argument("-v", "--verbose", action="store_true", help="输出调试日志")
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)-7s %(message)s",
        datefmt="%H:%M:%S",
    )

    upstream = parse_proxy_url(args.upstream) if args.upstream else detect_upstream()
    if upstream is None:
        LOG.error("无法解析 --upstream %r", args.upstream)
        return 2
    up_host, up_port = upstream

    require_auth = bool(args.username is not None or args.password is not None)
    username = args.username or ""
    password = args.password or ""

    try:
        lock_fd = acquire_instance_lock(args.port)
    except LockBusy as exc:
        LOG.error("已经有一个桥在监听端口 %d（锁文件 %s）。", args.port, exc)
        LOG.error("如确认没有实例在跑，删除该锁文件后重试；或换端口：-p 1081")
        return 1

    bridge = SocksBridge(
        up_host,
        up_port,
        require_auth=require_auth,
        username=username,
        password=password,
        upstream_username=args.upstream_username,
        upstream_password=args.upstream_password,
        enable_socks4=not args.no_socks4,
        handshake_timeout=args.handshake_timeout,
        connect_timeout=args.connect_timeout,
    )

    async def run() -> None:
        server = await asyncio.start_server(
            bridge.handle,
            host=args.listen,
            port=args.port,
            reuse_address=True,
            limit=1 << 20,
        )
        addrs = ", ".join("%s:%s" % s.getsockname()[:2] for s in server.sockets or [])
        LOG.info("SOCKS 监听 %s  ->  HTTP 代理 %s:%d", addrs, up_host, up_port)
        if require_auth:
            LOG.info("客户端认证：已开启（SOCKS5 用户名/密码）")
        LOG.info("Meteor Client 配置：Proxy 模块 -> Type=%s，Host=%s，Port=%d",
                 "SOCKS5", args.listen, args.port)
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(run())
    except KeyboardInterrupt:
        LOG.info("已退出")
    except OSError as exc:
        if exc.errno in (errno.EADDRINUSE,):
            LOG.error("端口 %s:%d 已被占用，可能已经有一个桥在运行；换个端口：-p 1081", args.listen, args.port)
            return 1
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
