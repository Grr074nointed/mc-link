"""MC Link 中继服务器（部署在有公网 IP 的机器上）。

一个端口同时承担：
  1. 房主客户端的控制连接（register / attach）
  2. 为每个房间分配一个独立的公网端口（port range），朋友直接连这个端口即可

用法:
    python mc_link.py relay --port 7000 --range 30000-30010 --public-host 1.2.3.4
"""

from __future__ import annotations

import asyncio
import secrets
import socket
import time
from dataclasses import dataclass, field

from . import tunnel_proto as proto

CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # 去掉易混淆的 I/O/0/1


def gen_code(length: int = 6) -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(length))


@dataclass
class Stream:
    id: int
    player_reader: asyncio.StreamReader
    player_writer: asyncio.StreamWriter
    peer: str
    host_reader: asyncio.StreamReader | None = None
    host_writer: asyncio.StreamWriter | None = None
    attached: asyncio.Event = field(default_factory=asyncio.Event)
    finished: asyncio.Event = field(default_factory=asyncio.Event)


@dataclass
class Room:
    code: str
    token: str
    port: int
    control_writer: asyncio.StreamWriter
    name: str
    created_at: float
    server: asyncio.AbstractServer | None = None
    streams: dict[int, Stream] = field(default_factory=dict)
    next_stream_id: int = 1
    total_connections: int = 0
    closed: bool = False
    player_server: asyncio.AbstractServer | None = None
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


class Relay:
    def __init__(
        self,
        host: str = "0.0.0.0",
        control_port: int = 7000,
        port_start: int = 30000,
        port_end: int = 30010,
        public_host: str = "",
        verbose: bool = True,
        host_idle_timeout: float = 45.0,
    ):
        self.host = host
        self.control_port = control_port
        self.port_start = port_start
        self.port_end = port_end
        self.public_host = public_host
        self.verbose = verbose
        self.host_idle_timeout = host_idle_timeout
        self.started_at = time.time()
        self.rooms: dict[str, Room] = {}
        self._control_server: asyncio.AbstractServer | None = None
        self._log_cb = None

    # ------------------------------------------------------------------ 日志
    def log(self, msg: str) -> None:
        line = f"[relay {time.strftime('%H:%M:%S')}] {msg}"
        if self.verbose:
            print(line, flush=True)
        if self._log_cb:
            try:
                self._log_cb(line)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 生命周期
    async def start(self) -> None:
        self._control_server = await asyncio.start_server(
            self._handle_control, self.host, self.control_port
        )
        self.log(
            f"中继已启动：控制端口 {self.control_port}，房间端口池 {self.port_start}-{self.port_end}"
            + (f"，公网地址 {self.public_host}" if self.public_host else "")
        )

    async def serve_forever(self) -> None:
        if self._control_server is None:
            await self.start()
        async with self._control_server:
            await self._control_server.serve_forever()

    async def stop(self) -> None:
        if self._control_server is not None:
            self._control_server.close()
            try:
                await asyncio.wait_for(self._control_server.wait_closed(), timeout=3)
            except Exception:  # noqa: BLE001
                pass
        for room in list(self.rooms.values()):
            await self._close_room(room)
        # 给各连接处理协程一点时间自然退出
        await asyncio.sleep(0.05)

    def stats(self) -> dict:
        return {
            "rooms": [
                {
                    "code": r.code,
                    "port": r.port,
                    "name": r.name,
                    "connections": len(r.streams),
                    "total": r.total_connections,
                    "created_at": r.created_at,
                }
                for r in self.rooms.values()
            ],
            "port_range": [self.port_start, self.port_end],
            "uptime": int(time.time() - self.started_at),
            "room_count": len(self.rooms),
        }

    # ------------------------------------------------------------------ 房间管理
    def _alloc_port(self) -> int | None:
        used = {r.port for r in self.rooms.values()}
        for p in range(self.port_start, self.port_end + 1):
            if p in used:
                continue
            # 再确认一次系统层面没被占用
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind(("0.0.0.0", p))
                return p
            except OSError:
                continue
            finally:
                s.close()
        return None

    async def _close_room(self, room: Room) -> None:
        if room.closed:
            return
        room.closed = True
        self.rooms.pop(room.code, None)
        srv = room.player_server
        if srv is not None:
            try:
                srv.close()
            except Exception:  # noqa: BLE001
                srv = None
        for st in list(room.streams.values()):
            st.finished.set()
            for w in (st.player_writer, st.host_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:  # noqa: BLE001
                        pass
        room.streams.clear()
        try:
            room.control_writer.close()
        except Exception:  # noqa: BLE001
            pass
        if srv is not None:
            try:
                await asyncio.wait_for(srv.wait_closed(), timeout=3)
            except Exception:  # noqa: BLE001
                pass
        self.log(f"房间 {room.code} 已关闭（端口 {room.port} 已释放）")

    async def _ctl_send(self, room: Room, obj: dict) -> bool:
        """线程安全地向房主控制连接写一行 JSON（多个玩家流可能并发调用）。"""
        if room.closed:
            return False
        try:
            async with room.send_lock:
                proto.send_json(room.control_writer, obj)
                await room.control_writer.drain()
            return True
        except Exception:  # noqa: BLE001
            return False

    # ------------------------------------------------------------------ 控制端口入口
    async def _handle_control(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        proto.set_nodelay(writer)
        peer = writer.get_extra_info("peername") or ("?", 0)
        peer_str = f"{peer[0]}:{peer[1]}"
        first = await proto.read_json(reader, timeout=10)
        if not first:
            writer.close()
            return
        mtype = first.get("type")
        if mtype == "register":
            await self._handle_host(reader, writer, first, peer_str)
        elif mtype == "attach":
            await self._handle_attach(reader, writer, first, peer_str)
        else:
            proto.send_json(writer, {"type": "error", "message": "未知的消息类型"})
            await writer.drain()
            writer.close()

    # ------------------------------------------------------------------ 房主注册
    async def _handle_host(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        msg: dict,
        peer_str: str,
    ) -> None:
        code = str(msg.get("code") or "").strip().upper()
        if code and (not code.isalnum() or not (4 <= len(code) <= 8)):
            proto.send_json(writer, {"type": "error", "message": "房间码需为 4-8 位字母数字"})
            await writer.drain()
            writer.close()
            return
        if code and code in self.rooms:
            proto.send_json(writer, {"type": "error", "message": f"房间码 {code} 已被占用，请换一个"})
            await writer.drain()
            writer.close()
            return
        if not code:
            for _ in range(20):
                cand = gen_code()
                if cand not in self.rooms:
                    code = cand
                    break

        port = self._alloc_port()
        if port is None:
            proto.send_json(writer, {"type": "error", "message": "中继的房间端口池已满，请稍后再试"})
            await writer.drain()
            writer.close()
            return

        room = Room(
            code=code,
            token=secrets.token_hex(8),
            port=port,
            control_writer=writer,
            name=str(msg.get("name") or peer_str)[:40],
            created_at=time.time(),
        )
        try:
            room.player_server = await asyncio.start_server(
                lambda r, w: self._handle_player(room, r, w), "0.0.0.0", port
            )
        except OSError as e:
            proto.send_json(writer, {"type": "error", "message": f"无法监听房间端口 {port}: {e}"})
            await writer.drain()
            writer.close()
            return

        self.rooms[code] = room
        proto.send_json(
            writer,
            {
                "type": "registered",
                "code": code,
                "port": port,
                "token": room.token,
                "public_host": self.public_host,
            },
        )
        await writer.drain()
        self.log(f"房间 {code} 已创建（房主 {room.name} @ {peer_str}，公网端口 {port}）")

        try:
            while not room.closed:
                ev, msg2 = await proto.read_json_event(reader, timeout=self.host_idle_timeout)
                if ev == proto.EV_TIMEOUT:
                    self.log(f"房间 {code}：房主超过 {self.host_idle_timeout:.0f}s 无心跳，判定离线并释放端口")
                    break
                if ev == proto.EV_EOF:
                    break
                if ev == proto.EV_BAD or msg2 is None:
                    continue
                if msg2.get("type") == "ping":
                    await self._ctl_send(room, {"type": "pong", "t": msg2.get("t")})
                elif msg2.get("type") == "unregister":
                    break
        except Exception:  # noqa: BLE001
            pass
        finally:
            await self._close_room(room)

    # ------------------------------------------------------------------ 房主回连（数据通道）
    async def _handle_attach(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        msg: dict,
        peer_str: str,
    ) -> None:
        code = str(msg.get("code") or "").strip().upper()
        token = str(msg.get("token") or "")
        sid = msg.get("stream")
        proto.set_nodelay(writer)
        room = self.rooms.get(code)
        st = room.streams.get(sid) if room and isinstance(sid, int) else None
        if room is None or st is None or token != room.token or st.host_writer is not None:
            proto.send_json(writer, {"type": "error", "message": "attach 被拒绝：房间、令牌或流无效"})
            await writer.drain()
            writer.close()
            return
        st.host_reader = reader
        st.host_writer = writer
        st.attached.set()
        # 保持连接直到该流结束（由 _handle_player 负责收尾）
        try:
            await st.finished.wait()
        finally:
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------------ 玩家连接（房间公网端口）
    async def _handle_player(
        self,
        room: Room,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        peer = writer.get_extra_info("peername") or ("?", 0)
        peer_str = f"{peer[0]}:{peer[1]}"
        proto.set_nodelay(writer)
        if room.closed:
            writer.close()
            return
        sid = room.next_stream_id
        room.next_stream_id += 1
        st = Stream(id=sid, player_reader=reader, player_writer=writer, peer=peer_str)
        room.streams[sid] = st
        room.total_connections += 1

        if not await self._ctl_send(room, {"type": "open", "stream": sid, "peer": peer_str}):
            room.streams.pop(sid, None)
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            return

        # 等待房主回连（attach），同时监听房间关闭，避免关房后还空等 8 秒
        att = asyncio.create_task(st.attached.wait())
        fin = asyncio.create_task(st.finished.wait())
        try:
            done, _pending = await asyncio.wait(
                {att, fin}, timeout=8, return_when=asyncio.FIRST_COMPLETED
            )
        finally:
            for t in (att, fin):
                if not t.done():
                    t.cancel()
            await asyncio.gather(att, fin, return_exceptions=True)
        if fin in done or att not in done or st.host_writer is None or room.closed:
            if not room.closed:
                self.log(f"房间 {room.code}：玩家 {peer_str} 等待房主连接超时")
            room.streams.pop(sid, None)
            st.finished.set()
            try:
                writer.close()
            except Exception:  # noqa: BLE001
                pass
            return

        await self._ctl_send(room, {"type": "player_join", "stream": sid, "peer": peer_str})
        self.log(f"房间 {room.code}：玩家 {peer_str} 已接入（流 #{sid}）")

        t1 = asyncio.create_task(self._pump_raw_to_frames(reader, st.host_writer, sid))
        t2 = asyncio.create_task(self._pump_frames_to_raw(st.host_reader, writer, sid))
        try:
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            st.finished.set()
            room.streams.pop(sid, None)
            for w in (writer, st.host_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:  # noqa: BLE001
                        pass
            await self._ctl_send(
                room,
                {"type": "player_leave", "stream": sid, "peer": peer_str, "connections": len(room.streams)},
            )
            self.log(f"房间 {room.code}：玩家 {peer_str} 已断开（流 #{sid}）")

    # ------------------------------------------------------------------ 数据搬运
    @staticmethod
    async def _pump_raw_to_frames(
        src: asyncio.StreamReader, dst: asyncio.StreamWriter, sid: int
    ) -> None:
        """玩家原始字节 -> 帧发给房主。"""
        try:
            while True:
                data = await src.read(proto.MAX_CHUNK)
                if not data:
                    await proto.write_frame(dst, sid, b"")  # EOF 标记
                    break
                await proto.write_frame(dst, sid, data)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    async def _pump_frames_to_raw(
        src: asyncio.StreamReader, dst: asyncio.StreamWriter, sid: int
    ) -> None:
        """房主帧 -> 写回玩家连接。"""
        try:
            while True:
                frame_sid, payload = await proto.read_frame(src)
                if frame_sid != sid:
                    continue
                if not payload:
                    break
                dst.write(payload)
                await dst.drain()
        except Exception:  # noqa: BLE001
            pass


def run_relay(host: str, port: int, port_start: int, port_end: int, public_host: str) -> None:
    relay = Relay(
        host=host,
        control_port=port,
        port_start=port_start,
        port_end=port_end,
        public_host=public_host,
    )

    async def _main() -> None:
        await relay.start()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            pass
        finally:
            await relay.stop()

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        print("\n中继已停止。")
