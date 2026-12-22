"""房主侧隧道客户端：把本地 Minecraft 服务端通过中继服务器暴露到公网端口。

运行在独立线程的 asyncio 事件循环里，对 Web 层暴露 start()/stop()/snapshot()。

稳定性设计：
  * 控制连接每 10s 发一次 ping，中继回 pong：既测量到中继的延迟，也用于发现「假死」连接；
  * 超过 32s 没收到任何数据即主动断开重连；
  * 断线后 0.6s 起指数退避重连（上限 5s），在房间里不断线；
  * 所有数据连接设置 TCP_NODELAY，降低游戏小包延迟；
  * 玩家接入失败（例如本机服务端没开）会记录到 last_player_error，在控制台大厅直接提示。
"""

from __future__ import annotations

import asyncio
import collections
import json
import socket
import threading
import time

from . import tunnel_proto as proto

LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "0.0.0.0"}

# 心跳：上线立刻发一次，之后每 10s 一次；32s 没有任何回包判定连接已死
HEARTBEAT_INTERVAL = 10.0
HEARTBEAT_TIMEOUT = 32.0
# 断线重连退避
RECONNECT_MIN = 0.6
RECONNECT_MAX = 5.0


def _now_str() -> str:
    return time.strftime("%H:%M:%S")


class TunnelClient:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._stop_evt: asyncio.Event | None = None
        self._gen = 0
        self._logs: collections.deque[dict] = collections.deque(maxlen=200)
        self._log_seq = 0
        self._state: dict = {
            "running": False,
            "connected": False,
            "code": None,
            "port": None,
            "address": None,
            "relay": None,
            "local": None,
            "error": None,
            "connections": 0,
            "total": 0,
            "latency_ms": None,
            "last_player_error": None,
            "reconnects": 0,
            "since": None,
        }

    # ------------------------------------------------------------------ 日志
    def _log(self, text: str) -> None:
        with self._lock:
            self._log_seq += 1
            self._logs.append({"id": self._log_seq, "t": _now_str(), "text": text})

    def logs(self, since: int = 0) -> dict:
        with self._lock:
            lines = [x for x in self._logs if x["id"] > since]
            return {"lines": lines, "last": self._log_seq}

    # ------------------------------------------------------------------ 状态
    def _update(self, gen: int | None = None, **kw) -> None:
        with self._lock:
            if gen is not None and gen != self._gen:
                return
            self._state.update(kw)

    def snapshot(self) -> dict:
        with self._lock:
            st = dict(self._state)
            st["logs"] = list(self._logs)[-8:]
        return st

    def clear_player_error(self) -> None:
        """服务端重新启动后清掉旧的「本机服务端没开」提示。"""
        self._update(last_player_error=None)

    # ------------------------------------------------------------------ 启停
    def start(
        self,
        relay_host: str,
        relay_port: int,
        code: str | None = None,
        local_host: str = "127.0.0.1",
        local_port: int = 25565,
        public_host: str | None = None,
    ) -> dict:
        with self._lock:
            if self._state["running"]:
                return {"ok": False, "error": "联机隧道已在运行"}
            self._gen += 1
            gen = self._gen
            self._state.update(
                running=True,
                connected=False,
                code=None,
                port=None,
                address=None,
                error=None,
                connections=0,
                total=0,
                latency_ms=None,
                last_player_error=None,
                reconnects=0,
                since=time.time(),
                relay=f"{relay_host.strip()}:{relay_port}",
                local=f"{local_host}:{local_port}",
            )
        params = {
            "relay_host": relay_host.strip(),
            "relay_port": int(relay_port),
            "code": (code or "").strip().upper() or None,
            "local_host": local_host,
            "local_port": int(local_port),
            "public_host": (public_host or "").strip() or None,
        }
        th = threading.Thread(
            target=self._thread_main, args=(params, gen), daemon=True, name="mclink-tunnel"
        )
        self._thread = th
        th.start()
        return {"ok": True}

    def stop(self) -> dict:
        with self._lock:
            loop, evt, th = self._loop, self._stop_evt, self._thread
            was_running = bool(self._state["running"])
        if loop is not None and evt is not None:
            try:
                loop.call_soon_threadsafe(evt.set)
            except RuntimeError:
                pass
        if th is not None and th.is_alive() and th is not threading.current_thread():
            th.join(timeout=4)
        with self._lock:
            self._state.update(running=False, connected=False, connections=0, latency_ms=None)
        if was_running:
            self._log("联机隧道已停止")
        return {"ok": True}

    # ------------------------------------------------------------------ 线程入口
    def _thread_main(self, params: dict, gen: int) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        with self._lock:
            if gen != self._gen:  # 已被新的 start 取代
                loop.close()
                return
            self._loop = loop
            self._stop_evt = asyncio.Event()
        try:
            loop.run_until_complete(self._run(params, gen))
        except Exception as e:  # noqa: BLE001
            self._log(f"隧道线程异常：{e}")
        finally:
            with self._lock:
                if gen == self._gen:
                    self._loop = None
                    self._stop_evt = None
                    self._thread = None
                    self._state.update(running=False, connected=False, connections=0, latency_ms=None)
            try:
                loop.run_until_complete(loop.shutdown_asyncgens())
            except Exception:  # noqa: BLE001
                pass
            try:
                loop.close()
            except Exception:  # noqa: BLE001
                pass

    async def _run(self, p: dict, gen: int) -> None:
        stop = self._stop_evt
        assert stop is not None
        first_attempt = True
        delay = RECONNECT_MIN
        while not stop.is_set():
            tasks: set[asyncio.Task] = set()
            writer: asyncio.StreamWriter | None = None
            try:
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(p["relay_host"], p["relay_port"]), timeout=10
                )
                proto.set_nodelay(writer)
                reg = {"type": "register", "code": p["code"] or "", "name": socket.gethostname()}
                proto.send_json(writer, reg)
                await writer.drain()

                resp = await proto.read_json(reader, timeout=10)
                if resp is None:
                    raise ConnectionError("中继服务器没有响应")
                if resp.get("type") == "error":
                    raise ConnectionError(resp.get("message") or "注册房间失败")

                code = resp["code"]
                port = resp["port"]
                token = resp["token"]
                relay_host = p["relay_host"]
                if p["public_host"]:
                    ph = p["public_host"]
                elif relay_host.lower() not in LOCAL_HOSTS:
                    ph = relay_host
                else:
                    ph = resp.get("public_host") or "127.0.0.1"
                address = f"{ph}:{port}"

                self._update(
                    gen,
                    connected=True,
                    code=code,
                    port=port,
                    address=address,
                    error=None,
                    connections=0,
                    latency_ms=None,
                    last_player_error=None,
                )
                self._log(f"已连接中继 {relay_host}:{p['relay_port']}，房间 {code}，公网地址 {address}")
                first_attempt = True
                delay = RECONNECT_MIN

                last_ping = 0.0
                last_data = time.monotonic()
                while not stop.is_set():
                    now = time.monotonic()
                    if now - last_ping >= HEARTBEAT_INTERVAL:
                        last_ping = now
                        proto.send_json(writer, {"type": "ping", "t": time.time()})
                        await writer.drain()
                    if now - last_data > HEARTBEAT_TIMEOUT:
                        raise ConnectionError("中继心跳超时，连接可能已假死")

                    ev, msg = await proto.read_json_event(reader, timeout=1.0)
                    if ev == proto.EV_TIMEOUT:
                        continue
                    if ev == proto.EV_EOF:
                        raise ConnectionError("与中继服务器的连接已断开")
                    if ev == proto.EV_BAD or msg is None:
                        continue
                    last_data = time.monotonic()
                    mtype = msg.get("type")
                    if mtype == "pong":
                        t = msg.get("t")
                        if isinstance(t, (int, float)):
                            self._update(gen, latency_ms=max(0.0, round((time.time() - t) * 1000, 1)))
                    elif mtype == "open":
                        sid = msg.get("stream")
                        task = asyncio.create_task(
                            self._handle_stream(
                                p, relay_host, p["relay_port"], code, token, sid, msg.get("peer", "?"), gen
                            )
                        )
                        tasks.add(task)
                        task.add_done_callback(tasks.discard)
                    elif mtype == "player_leave":
                        self._update(gen, connections=int(msg.get("connections", 0)))
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                msg = str(e) or type(e).__name__
                self._update(gen, connected=False, error=msg, connections=0, latency_ms=None)
                self._log(("连接中继失败：" if first_attempt else "隧道断开，正在自动重连：") + msg)
                first_attempt = False
            finally:
                for t in list(tasks):
                    t.cancel()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)
                if writer is not None:
                    try:
                        writer.close()
                    except Exception:  # noqa: BLE001
                        pass
            if stop.is_set():
                break
            self._update(gen, connected=False, connections=0, latency_ms=None)
            with self._lock:
                if gen == self._gen:
                    self._state["reconnects"] = int(self._state.get("reconnects") or 0) + 1
            try:
                await asyncio.wait_for(stop.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
            delay = min(RECONNECT_MAX, delay * 2)

    # ------------------------------------------------------------------ 单个玩家流
    def _note_player_error(self, gen: int, text: str) -> None:
        stamp = _now_str()
        with self._lock:
            if gen == self._gen:
                self._state["last_player_error"] = f"{stamp} {text}"

    async def _handle_stream(
        self,
        p: dict,
        relay_host: str,
        relay_port: int,
        code: str,
        token: str,
        sid: int,
        peer: str,
        gen: int,
    ) -> None:
        h_writer: asyncio.StreamWriter | None = None
        l_writer: asyncio.StreamWriter | None = None
        self._log(f"玩家 {peer} 尝试加入（流 #{sid}）")
        try:
            h_reader, h_writer = await asyncio.wait_for(
                asyncio.open_connection(relay_host, relay_port), timeout=8
            )
            proto.set_nodelay(h_writer)
            proto.send_json(h_writer, {"type": "attach", "code": code, "token": token, "stream": sid})
            await h_writer.drain()
            try:
                l_reader, l_writer = await asyncio.wait_for(
                    asyncio.open_connection(p["local_host"], p["local_port"]), timeout=8
                )
            except ConnectionRefusedError:
                raise ConnectionError(
                    f"本机服务端没有运行（{p['local_host']}:{p['local_port']}），先启动服务器再让朋友进"
                ) from None
            proto.set_nodelay(l_writer)
        except Exception as e:  # noqa: BLE001
            text = f"玩家 {peer} 接入失败：{e}"
            self._log(text)
            self._note_player_error(gen, text)
            for w in (h_writer, l_writer):
                if w is not None:
                    try:
                        w.close()
                    except Exception:  # noqa: BLE001
                        pass
            return

        with self._lock:
            if gen == self._gen:
                self._state["connections"] += 1
                self._state["total"] += 1
                self._state["last_player_error"] = None
        try:
            t1 = asyncio.create_task(self._pump_raw_to_frames(l_reader, h_writer, sid))
            t2 = asyncio.create_task(self._pump_frames_to_raw(h_reader, l_writer, sid))
            done, pending = await asyncio.wait({t1, t2}, return_when=asyncio.FIRST_COMPLETED)
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            for w in (h_writer, l_writer):
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass
            with self._lock:
                if gen == self._gen:
                    self._state["connections"] = max(0, self._state["connections"] - 1)
            self._log(f"玩家 {peer} 已断开（流 #{sid}）")

    @staticmethod
    async def _pump_raw_to_frames(src: asyncio.StreamReader, dst: asyncio.StreamWriter, sid: int) -> None:
        try:
            while True:
                data = await src.read(proto.MAX_CHUNK)
                if not data:
                    await proto.write_frame(dst, sid, b"")
                    break
                await proto.write_frame(dst, sid, data)
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    async def _pump_frames_to_raw(src: asyncio.StreamReader, dst: asyncio.StreamWriter, sid: int) -> None:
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
