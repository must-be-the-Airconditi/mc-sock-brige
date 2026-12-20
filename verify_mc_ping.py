#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""不经 Minecraft，直接对本桥做一次真实的 Minecraft Server List Ping。

用法：
    ./verify_mc_ping.py mc.hypixel.net 25565
    ./verify_mc_ping.py --socks4 mc.hypixel.net 25565
    ./verify_mc_ping.py --proxy-port 1080 --proxy-host 127.0.0.1 mc.hypixel.net 25565
"""

from __future__ import annotations

import argparse
import json
import socket
import struct
import sys


def varint(n: int) -> bytes:
    n &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        out.append(b | (0x80 if n else 0))
        if not n:
            return bytes(out)


def read_varint(sock: socket.socket) -> int:
    num = 0
    shift = 0
    while True:
        raw = sock.recv(1)
        if not raw:
            raise EOFError("connection closed while reading varint")
        num |= (raw[0] & 0x7F) << shift
        if not raw[0] & 0x80:
            return num
        shift += 7


def socks5_connect(proxy_host: str, proxy_port: int, host: str, port: int) -> socket.socket:
    s = socket.create_connection((proxy_host, proxy_port), timeout=15)
    s.sendall(b"\x05\x01\x00")
    if s.recv(2) != b"\x05\x00":
        raise RuntimeError("SOCKS5 无认证协商被拒绝（桥是否要求用户名密码？）")
    body = bytes([len(host)]) + host.encode("idna") + struct.pack("!H", port)
    s.sendall(b"\x05\x01\x00\x03" + body)
    rep = s.recv(10)
    if not rep or rep[1] != 0:
        raise RuntimeError("SOCKS5 CONNECT 失败，rep=0x%02x" % (rep[1] if rep else -1))
    return s


def socks4a_connect(proxy_host: str, proxy_port: int, host: str, port: int) -> socket.socket:
    s = socket.create_connection((proxy_host, proxy_port), timeout=15)
    req = b"\x04\x01" + struct.pack("!H", port) + b"\x00\x00\x00\x01" + b"\x00" + host.encode("idna") + b"\x00"
    s.sendall(req)
    rep = s.recv(8)
    if not rep or rep[1] != 90:
        raise RuntimeError("SOCKS4 CONNECT 失败，cd=%d" % (rep[1] if rep else -1))
    return s


def mc_status(s: socket.socket, host: str, port: int, protocol: int = 767) -> dict:
    payload = (
        b"\x00"
        + varint(protocol)
        + varint(len(host))
        + host.encode("idna")
        + struct.pack("!H", port)
        + b"\x01"
    )
    s.sendall(varint(len(payload)) + payload)
    s.sendall(b"\x01\x00")

    length = read_varint(s)
    data = b""
    while len(data) < length:
        chunk = s.recv(length - len(data))
        if not chunk:
            break
        data += chunk
    i = 1 if data[0] < 0x80 else 2  # 跳过 packet id varint
    n = 0
    shift = 0
    while True:
        b = data[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            break
        shift += 7
    return json.loads(data[i : i + n].decode("utf-8"))


def main() -> int:
    ap = argparse.ArgumentParser(description="通过 SOCKS 桥对 Minecraft 服务器做 Server List Ping")
    ap.add_argument("server", help="Minecraft 服务器地址，如 mc.hypixel.net")
    ap.add_argument("port", nargs="?", type=int, default=25565, help="服务器端口（默认 25565）")
    ap.add_argument("--proxy-host", default="127.0.0.1", help="桥的地址（默认 127.0.0.1）")
    ap.add_argument("--proxy-port", type=int, default=1080, help="桥的端口（默认 1080）")
    ap.add_argument("--socks4", action="store_true", help="改用 SOCKS4a（默认 SOCKS5）")
    args = ap.parse_args()

    try:
        if args.socks4:
            s = socks4a_connect(args.proxy_host, args.proxy_port, args.server, args.port)
        else:
            s = socks5_connect(args.proxy_host, args.proxy_port, args.server, args.port)
    except Exception as exc:
        print("连接桥失败：%s" % exc, file=sys.stderr)
        return 1

    try:
        info = mc_status(s, args.server, args.port)
    except Exception as exc:
        print("MC 状态查询失败：%s" % exc, file=sys.stderr)
        return 1
    finally:
        s.close()

    version = info.get("version", {}).get("name", "?")
    players = info.get("players", {})
    motd = info.get("description", "")
    if isinstance(motd, dict):
        motd = motd.get("text", "")
    print("✔ 成功：%s:%d" % (args.server, args.port))
    print("  版本    : %s" % version)
    print("  在线    : %s/%s" % (players.get("online", "?"), players.get("max", "?")))
    if motd:
        print("  MOTD    : %s" % motd.replace("\n", " / "))
    return 0


if __name__ == "__main__":
    sys.exit(main())
