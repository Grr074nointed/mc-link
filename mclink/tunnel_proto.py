"""中继隧道的数据帧协议。

控制通道（TCP 同一端口）：每行一条 JSON
  {"type":"register", ...}   房主注册房间
  {"type":"attach", ...}     房主为某个玩家流回连
  {"type":"open"/"player_join"/"player_leave"/"ping"/"pong"/"error"}  中继下行通知

数据通道（房主回连 attach 之后）：二进制帧
  [4 字节 stream_id 大端][2 字节 payload 长度 大端][payload]
  payload 长度为 0 表示该流 EOF（半关闭）。
"""

from __future__ import annotations

import asyncio
import json
import socket
import struct

HEADER = struct.Struct("!IH")
MAX_CHUNK = 65535  # 单帧最大负载（2 字节长度上限，兼顾吞吐与延迟）

# read_json_event 的返回值标记
EV_MSG = "msg"
EV_TIMEOUT = "timeout"
EV_EOF = "eof"
EV_BAD = "bad"


def set_nodelay(writer: asyncio.StreamWriter) -> None:
    """关闭 Nagle 算法：游戏操作都是小包，开启后延迟更稳更低。"""
    sock = writer.get_extra_info("socket")
    if sock is None:
        return
    try:
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except (OSError, AttributeError):
        pass


async def write_frame(writer: asyncio.StreamWriter, stream_id: int, payload: bytes) -> None:
    # 头部 + 负载一次写出，减少系统调用
    writer.write(HEADER.pack(stream_id, len(payload)) + payload)
    await writer.drain()


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    header = await reader.readexactly(HEADER.size)
    stream_id, length = HEADER.unpack(header)
    payload = await reader.readexactly(length) if length else b""
    return stream_id, payload


def send_json(writer: asyncio.StreamWriter, obj: dict) -> None:
    """写入一行 JSON（不 await drain，调用方在合适的时机 drain）。"""
    writer.write(json.dumps(obj, ensure_ascii=False).encode("utf-8") + b"\n")


async def read_json(reader: asyncio.StreamReader, timeout: float | None = None) -> dict | None:
    """读取一行 JSON；对端关闭、超时或数据非法返回 None。"""
    try:
        coro = reader.readline()
        line = await (asyncio.wait_for(coro, timeout) if timeout else coro)
    except (asyncio.TimeoutError, ConnectionError, asyncio.IncompleteReadError):
        return None
    if not line:
        return None
    try:
        obj = json.loads(line.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return None
    return obj if isinstance(obj, dict) else None


async def read_json_event(
    reader: asyncio.StreamReader, timeout: float | None = None
) -> tuple[str, dict | None]:
    """读取一行 JSON，并明确区分「空闲超时」与「连接关闭」，供心跳逻辑使用。"""
    try:
        coro = reader.readline()
        line = await (asyncio.wait_for(coro, timeout) if timeout else coro)
    except asyncio.TimeoutError:
        return EV_TIMEOUT, None
    except (ConnectionError, asyncio.IncompleteReadError):
        return EV_EOF, None
    if not line:
        return EV_EOF, None
    try:
        obj = json.loads(line.decode("utf-8", "replace"))
    except (ValueError, UnicodeDecodeError):
        return EV_BAD, None
    if not isinstance(obj, dict):
        return EV_BAD, None
    return EV_MSG, obj
