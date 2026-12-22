"""Minecraft Server List Ping 协议实现（纯 socket，无第三方依赖）。

用于查询服务器是否在线、版本、MOTD 与在线玩家列表。
参考：https://wiki.vg/Server_List_Ping
"""

from __future__ import annotations

import json
import re
import socket
import struct
import time

_COLOR_RE = re.compile(r"§.")


def _pack_varint(value: int) -> bytes:
    value &= 0xFFFFFFFF
    out = bytearray()
    while True:
        b = value & 0x7F
        value >>= 7
        if value:
            out.append(b | 0x80)
        else:
            out.append(b)
            break
    return bytes(out)


def _pack_string(text: str) -> bytes:
    raw = text.encode("utf-8")
    return _pack_varint(len(raw)) + raw


class _Reader:
    def __init__(self, sock: socket.socket):
        self.sock = sock
        self.buf = bytearray()

    def read_exact(self, n: int) -> bytes:
        while len(self.buf) < n:
            chunk = self.sock.recv(max(4096, n - len(self.buf)))
            if not chunk:
                raise ConnectionError("连接被服务器关闭")
            self.buf.extend(chunk)
        data = bytes(self.buf[:n])
        del self.buf[:n]
        return data

    def read_varint(self) -> int:
        result = 0
        for i in range(5):
            b = self.read_exact(1)[0]
            result |= (b & 0x7F) << (7 * i)
            if not (b & 0x80):
                return result
        raise ValueError("VarInt 过长")


def flatten_motd(desc) -> str:
    """把聊天组件（str / dict / list）拍平成纯文本。"""
    if desc is None:
        return ""
    if isinstance(desc, str):
        return desc
    if isinstance(desc, list):
        return "".join(flatten_motd(x) for x in desc)
    if isinstance(desc, dict):
        text = desc.get("text", "")
        if "translate" in desc:
            text += str(desc.get("translate", ""))
        for extra in desc.get("extra", []) or []:
            text += flatten_motd(extra)
        return text
    return str(desc)


def strip_colors(text: str) -> str:
    return _COLOR_RE.sub("", text or "")


def ping(host: str, port: int, timeout: float = 1.2) -> dict:
    """查询服务器状态。失败返回 {"online": False, "error": ...}，不抛异常。"""
    t0 = time.perf_counter()
    sock: socket.socket | None = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
        sock.settimeout(timeout)

        # Handshake: protocol=769 (1.21.4 的占位值，状态查询不校验), next_state=1
        handshake = (
            _pack_varint(0x00)
            + _pack_varint(769)
            + _pack_string(host)
            + struct.pack(">H", port & 0xFFFF)
            + _pack_varint(1)
        )
        sock.sendall(_pack_varint(len(handshake)) + handshake)
        # Status Request
        sock.sendall(_pack_varint(1) + _pack_varint(0x00))

        reader = _Reader(sock)
        reader.read_varint()  # packet length
        packet_id = reader.read_varint()
        if packet_id != 0x00:
            raise ValueError(f"意外的包 ID: {packet_id}")
        json_len = reader.read_varint()
        raw = reader.read_exact(json_len)
        obj = json.loads(raw.decode("utf-8", "replace"))
        latency = (time.perf_counter() - t0) * 1000

        players = obj.get("players") or {}
        sample = [p.get("name", "") for p in (players.get("sample") or []) if isinstance(p, dict)]
        motd_raw = flatten_motd(obj.get("description"))
        version = obj.get("version") or {}

        return {
            "online": True,
            "latency_ms": round(latency, 1),
            "version": version.get("name", ""),
            "protocol": version.get("protocol"),
            "players": {
                "online": players.get("online", 0),
                "max": players.get("max", 0),
                "sample": sample,
            },
            "motd": strip_colors(motd_raw).strip(),
            "motd_raw": motd_raw,
        }
    except Exception as e:  # noqa: BLE001 - 探测失败一律转为 offline
        return {"online": False, "error": f"{type(e).__name__}: {e}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
