"""MC Link 核心功能测试（python -m unittest discover -s tests -v）。"""

from __future__ import annotations

import asyncio
import json
import os
import socket
import socketserver
import sys
import tempfile
import threading
import time
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mclink import ping as mcping  # noqa: E402
from mclink.relay import Relay  # noqa: E402
from mclink.server import (  # noqa: E402
    ServerManager,
    escape_prop,
    normalize_prop_value,
    read_properties,
    unescape_prop,
    write_properties,
)
from mclink.tunnel_client import TunnelClient  # noqa: E402
from mclink.util import find_free_port  # noqa: E402


# --------------------------------------------------------------------------- 测试用桩
class EchoHandler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        while True:
            data = self.request.recv(65536)
            if not data:
                break
            self.request.sendall(data)


class EchoServer:
    def __init__(self) -> None:
        self.srv = socketserver.ThreadingTCPServer(("127.0.0.1", 0), EchoHandler)
        self.srv.daemon_threads = True
        self.port = self.srv.server_address[1]
        self.thread = threading.Thread(target=self.srv.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.srv.shutdown()
        self.srv.server_close()


class RelayThread:
    """在后台线程里跑一个 Relay 实例。"""

    def __init__(self, control_port: int, port_start: int, port_end: int) -> None:
        self.relay = Relay(
            host="127.0.0.1",
            control_port=control_port,
            port_start=port_start,
            port_end=port_end,
            verbose=False,
        )
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        # 等待端口就绪
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", control_port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_until_complete(self.relay.start())
        self.loop.run_forever()

    def stop(self) -> None:
        fut = asyncio.run_coroutine_threadsafe(self.relay.stop(), self.loop)
        try:
            fut.result(timeout=5)
        except Exception:  # noqa: BLE001
            pass

        async def _cancel_rest() -> None:
            current = asyncio.current_task()
            tasks = [t for t in asyncio.all_tasks() if t is not current]
            for t in tasks:
                t.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

        try:
            asyncio.run_coroutine_threadsafe(_cancel_rest(), self.loop).result(timeout=5)
        except Exception:  # noqa: BLE001
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)
        self.thread.join(timeout=3)
        try:
            self.loop.close()
        except Exception:  # noqa: BLE001
            pass


class FakeMCServer(threading.Thread):
    """最小化的 Minecraft 状态查询服务端，用来验证 ping 协议实现。"""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._stop = False

    def run(self) -> None:
        self.sock.settimeout(0.3)
        while not self._stop:
            try:
                conn, _ = self.sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._serve_conn(conn)
            except Exception:  # noqa: BLE001
                pass
            finally:
                conn.close()

    def _serve_conn(self, conn: socket.socket) -> None:
        conn.settimeout(2)
        f = conn.makefile("rb")

        def read_varint() -> int:
            n = 0
            shift = 0
            while True:
                b = f.read(1)
                if not b:
                    raise EOFError
                b = b[0]
                n |= (b & 0x7F) << shift
                if not (b & 0x80):
                    return n
                shift += 7

        ln = read_varint()
        f.read(ln)  # 握手包
        read_varint()  # 状态请求长度
        read_varint()  # 状态请求包 ID

        payload = json.dumps(
            {
                "version": {"name": "26.4", "protocol": 800},
                "players": {
                    "max": 10,
                    "online": 2,
                    "sample": [{"name": "Steve", "id": "1"}, {"name": "Alex", "id": "2"}],
                },
                "description": {"text": "§aHello ", "extra": [{"text": "§bWorld"}]},
            }
        ).encode("utf-8")
        packet = b"\x00" + mcping._pack_varint(len(payload)) + payload
        conn.sendall(mcping._pack_varint(len(packet)) + packet)

    def close(self) -> None:
        self._stop = True
        try:
            self.sock.close()
        except OSError:
            pass


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            break
        buf.extend(chunk)
    return bytes(buf)


def pick_port_range(count: int) -> int:
    """找一段连续的 count 个空闲端口，返回起始端口。"""
    for start in range(33000, 45000, 10):
        if all(find_free_port(p, p, "0.0.0.0") == p for p in range(start, start + count)):
            return start
    raise RuntimeError("找不到连续空闲端口")


# --------------------------------------------------------------------------- 测试
class PropertiesTests(unittest.TestCase):
    def test_unicode_escape_roundtrip(self) -> None:
        text = "§a你好世界\n第二行 & 特殊=字符:冒号\\反斜杠"
        esc = escape_prop(text)
        self.assertTrue(esc.isascii())
        self.assertEqual(unescape_prop(esc), text)

    def test_motd_color_code(self) -> None:
        self.assertEqual(normalize_prop_value("motd", "&a绿色 &l粗体"), "§a绿色 §l粗体")
        self.assertEqual(normalize_prop_value("motd", "第一行\n第二行"), "第一行\n第二行")

    def test_write_read_preserve_comments_and_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "server.properties"
            p.write_text("# keep-comment\nmotd=old\nserver-port=25565\nunknown-key=keep-me\n", encoding="utf-8")
            write_properties(p, {"motd": "&a新标语", "max-players": "20"})
            raw = p.read_text(encoding="utf-8")
            self.assertTrue(raw.startswith("# keep-comment"))
            self.assertLess(raw.index("motd="), raw.index("server-port="))
            self.assertIn("unknown-key=keep-me", raw)
            self.assertIn("max-players=20", raw)
            self.assertTrue(raw.isascii())
            props = read_properties(p)
            self.assertEqual(props["motd"], "§a新标语")
            self.assertEqual(props["server-port"], "25565")


class PingTests(unittest.TestCase):
    def test_ping_fake_server(self) -> None:
        srv = FakeMCServer()
        srv.start()
        try:
            res = mcping.ping("127.0.0.1", srv.port, timeout=2)
            self.assertTrue(res["online"], res)
            self.assertEqual(res["version"], "26.4")
            self.assertEqual(res["players"]["online"], 2)
            self.assertEqual(res["players"]["max"], 10)
            self.assertEqual(res["players"]["sample"], ["Steve", "Alex"])
            self.assertEqual(res["motd"], "Hello World")
            self.assertGreaterEqual(res["latency_ms"], 0)
        finally:
            srv.close()

    def test_ping_offline(self) -> None:
        port = find_free_port(46000, 46100, "127.0.0.1")
        self.assertIsNotNone(port)
        res = mcping.ping("127.0.0.1", port, timeout=0.5)
        self.assertFalse(res["online"])


class TunnelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.echo = EchoServer()
        cls.ctrl_port = find_free_port(32000, 32500, "127.0.0.1")
        cls.range_start = pick_port_range(3)
        cls.relay = RelayThread(cls.ctrl_port, cls.range_start, cls.range_start + 2)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.relay.stop()
        cls.echo.close()

    def _start_tunnel(self, code: str = "TEST01") -> tuple[TunnelClient, dict]:
        tc = TunnelClient()
        r = tc.start("127.0.0.1", self.ctrl_port, code=code, local_port=self.echo.port)
        self.assertTrue(r["ok"])
        deadline = time.time() + 6
        snap = tc.snapshot()
        while time.time() < deadline:
            snap = tc.snapshot()
            if snap["connected"]:
                break
            time.sleep(0.05)
        self.assertTrue(snap["connected"], snap)
        self.assertEqual(snap["code"], code)
        self.assertEqual(snap["address"], f"127.0.0.1:{snap['port']}")
        return tc, snap

    def test_echo_and_large_payload(self) -> None:
        tc, snap = self._start_tunnel("TEST01")
        try:
            s = socket.create_connection(("127.0.0.1", snap["port"]), timeout=5)
            s.settimeout(10)
            s.sendall(b"hello minecraft")
            self.assertEqual(recv_exact(s, len(b"hello minecraft")), b"hello minecraft")

            big = os.urandom(400_000)
            s.sendall(big)
            got = recv_exact(s, len(big))
            self.assertEqual(len(got), len(big))
            self.assertEqual(got, big)
            s.close()
        finally:
            tc.stop()

    def test_concurrent_connections(self) -> None:
        tc, snap = self._start_tunnel("CONC01")
        errors: list[str] = []

        def worker(idx: int) -> None:
            try:
                s = socket.create_connection(("127.0.0.1", snap["port"]), timeout=5)
                s.settimeout(10)
                data = (f"player-{idx}-" * 4000).encode()
                s.sendall(data)
                got = recv_exact(s, len(data))
                if got != data:
                    errors.append(f"worker {idx}: mismatch {len(got)} != {len(data)}")
                s.close()
            except Exception as e:  # noqa: BLE001
                errors.append(f"worker {idx}: {e!r}")

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20)
        self.assertEqual(errors, [])
        # 玩家断开后，房主侧连接计数应尽快归零
        deadline = time.time() + 3
        while time.time() < deadline and tc.snapshot()["connections"] != 0:
            time.sleep(0.05)
        self.assertEqual(tc.snapshot()["connections"], 0)
        tc.stop()

    def test_duplicate_code_rejected(self) -> None:
        tc1, _ = self._start_tunnel("DUPE01")
        try:
            tc2 = TunnelClient()
            tc2.start("127.0.0.1", self.ctrl_port, code="DUPE01", local_port=self.echo.port)
            deadline = time.time() + 4
            err = None
            while time.time() < deadline:
                snap = tc2.snapshot()
                if snap.get("error"):
                    err = snap["error"]
                    break
                time.sleep(0.05)
            tc2.stop()
            self.assertIsNotNone(err)
            self.assertIn("占用", err or "")
        finally:
            tc1.stop()

    def test_stop_frees_room_port(self) -> None:
        tc, snap = self._start_tunnel("FREE01")
        port = snap["port"]
        tc.stop()
        deadline = time.time() + 4
        freed = False
        while time.time() < deadline:
            if find_free_port(port, port, "127.0.0.1") == port:
                freed = True
                break
            time.sleep(0.1)
        self.assertTrue(freed, "房间端口在停止后没有释放")

    def test_heartbeat_measures_latency(self) -> None:
        from mclink import tunnel_client as tc_mod

        old = tc_mod.HEARTBEAT_INTERVAL
        tc_mod.HEARTBEAT_INTERVAL = 0.2
        try:
            tc, snap = self._start_tunnel("PING01")
            try:
                deadline = time.time() + 4
                lat = None
                while time.time() < deadline:
                    lat = tc.snapshot().get("latency_ms")
                    if lat is not None:
                        break
                    time.sleep(0.05)
                self.assertIsNotNone(lat, "连接成功后应立即通过心跳测出到中继的延迟")
                self.assertGreaterEqual(lat, 0)
                self.assertTrue(tc.snapshot()["connected"])
                self.assertIn("room_count", self.relay.relay.stats())
            finally:
                tc.stop()
        finally:
            tc_mod.HEARTBEAT_INTERVAL = old

    def test_player_error_reported_when_local_server_down(self) -> None:
        # 指向一个没人监听的本地端口：玩家接入时应给出明确提示而不是静默失败
        dead_port = find_free_port(47000, 48000, "127.0.0.1")
        self.assertIsNotNone(dead_port)
        tc = TunnelClient()
        r = tc.start("127.0.0.1", self.ctrl_port, code="FAIL01", local_port=dead_port)
        self.assertTrue(r["ok"])
        try:
            deadline = time.time() + 6
            snap = {}
            while time.time() < deadline:
                snap = tc.snapshot()
                if snap["connected"]:
                    break
                time.sleep(0.05)
            self.assertTrue(snap["connected"], snap)
            s = socket.create_connection(("127.0.0.1", snap["port"]), timeout=5)
            err = None
            deadline = time.time() + 5
            while time.time() < deadline:
                err = tc.snapshot().get("last_player_error")
                if err:
                    break
                time.sleep(0.05)
            s.close()
            self.assertIsNotNone(err, "本机服务端未运行时，应记录玩家接入失败原因")
            self.assertIn("没有运行", err)
        finally:
            tc.stop()


class RelayProbeTests(unittest.TestCase):
    def test_probe_reachable_and_refused(self) -> None:
        from mclink.web import probe_relay

        echo = EchoServer()
        try:
            res = probe_relay("127.0.0.1", echo.port, timeout=2.0)
            self.assertTrue(res["ok"], res)
            self.assertGreaterEqual(res["latency_ms"], 0)
        finally:
            echo.close()
        free = find_free_port(48100, 48200, "127.0.0.1")
        self.assertIsNotNone(free)
        res2 = probe_relay("127.0.0.1", free, timeout=1.5)
        self.assertFalse(res2["ok"])
        self.assertTrue(res2.get("error"))


class BackupTests(unittest.TestCase):
    def test_backup_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            world = sm.server_dir / "world"
            (world / "region").mkdir(parents=True)
            (world / "level.dat").write_bytes(b"LEVELDATA")
            (world / "region" / "r.0.0.mca").write_bytes(b"REGION")

            r = sm.create_backup()
            self.assertTrue(r["ok"], r)
            backups = sm.list_backups()
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0]["name"], r["name"])

            # 改坏存档再恢复
            (world / "level.dat").write_bytes(b"BROKEN")
            (world / "region" / "r.0.0.mca").unlink()
            r2 = sm.restore_backup(r["name"])
            self.assertTrue(r2["ok"], r2)
            self.assertEqual((world / "level.dat").read_bytes(), b"LEVELDATA")
            self.assertEqual((world / "region" / "r.0.0.mca").read_bytes(), b"REGION")

    def test_backup_without_world(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            r = sm.create_backup()
            self.assertFalse(r["ok"])

    def test_restore_rejects_bad_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            r = sm.restore_backup("../evil.zip")
            self.assertFalse(r["ok"])

    def test_hot_backup_skips_locked_files(self) -> None:
        """运行中热备份：被 Java 独占的文件（如 session.lock）应被跳过而不是整体失败。"""
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            world = sm.server_dir / "world"
            (world / "region").mkdir(parents=True)
            (world / "level.dat").write_bytes(b"LEVELDATA")
            (world / "region" / "r.0.0.mca").write_bytes(b"REGION")
            (world / "session.lock").write_bytes(b"LOCKED")
            sm.status = "running"  # 没有真实进程：save-off/save-all 发不出去，跳过等待直接热备份
            real_write = zipfile.ZipFile.write

            def flaky_write(self, filename, arcname=None, *a, **kw):
                if str(filename).endswith("session.lock"):
                    raise PermissionError(13, "Permission denied", str(filename))
                return real_write(self, filename, arcname, *a, **kw)

            with mock.patch.object(zipfile.ZipFile, "write", flaky_write):
                r = sm.create_backup()
            self.assertTrue(r["ok"], r)
            self.assertTrue(r["hot"])
            self.assertEqual(r["skipped"], ["session.lock"])
            with zipfile.ZipFile(sm.backup_dir / r["name"]) as zf:
                names = set(zf.namelist())
            self.assertIn("world/level.dat", names)
            self.assertIn("world/region/r.0.0.mca", names)
            self.assertNotIn("world/session.lock", names)


class ConfigTests(unittest.TestCase):
    def test_config_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            self.assertFalse(sm.config["accept_eula"])
            sm.save_config({"memory_mb": 4096, "relay_host": "example.com", "accept_eula": True})
            sm2 = ServerManager(Path(td))
            self.assertEqual(sm2.config["memory_mb"], 4096)
            self.assertEqual(sm2.config["relay_host"], "example.com")
            self.assertTrue(sm2.config["accept_eula"])

    def test_default_properties_written(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            sm._ensure_properties()
            self.assertTrue(sm.properties_path.exists())
            self.assertEqual(sm.port(), 25565)
            # 默认离线模式：离线账号可直接联机
            self.assertEqual(sm.properties()["online-mode"], "false")
            self.assertEqual(sm.properties()["enforce-secure-profile"], "false")
            self.assertTrue(sm.offline_mode())

    def test_update_properties(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            sm._ensure_properties()
            props = sm.update_properties({"server-port": "25570", "max-players": "20"})
            self.assertEqual(props["server-port"], "25570")
            self.assertEqual(sm.port(), 25570)
            self.assertEqual(props["max-players"], "20")
            self.assertIn("motd", props)

    def test_mode_switch_and_secure_profile_guard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            sm._ensure_properties()
            # 切到正版验证
            props = sm.set_mode(False)
            self.assertEqual(props["online-mode"], "true")
            self.assertFalse(sm.offline_mode())
            # 切回离线模式：即使调用方想开 enforce-secure-profile 也会被强制关掉
            props = sm.update_properties({"online-mode": "false", "enforce-secure-profile": "true"})
            self.assertEqual(props["online-mode"], "false")
            self.assertEqual(props["enforce-secure-profile"], "false")
            self.assertTrue(sm.offline_mode())
            raw = read_properties(sm.properties_path)
            self.assertEqual(raw["enforce-secure-profile"], "false")

    def test_start_fixes_legacy_offline_properties(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            # 模拟原版服务端自己生成的配置：离线模式 + 默认的 enforce-secure-profile=true
            sm.properties_path.write_text(
                "online-mode=false\nenforce-secure-profile=true\nserver-port=25565\n", encoding="utf-8"
            )
            sm._ensure_properties()
            sm._enforce_offline_compat()
            raw = read_properties(sm.properties_path)
            self.assertEqual(raw["enforce-secure-profile"], "false")
            self.assertEqual(raw["online-mode"], "false")
            # 正版验证模式不应改动该值
            sm.set_mode(False)
            sm.properties_path.write_text(
                "online-mode=true\nenforce-secure-profile=true\n", encoding="utf-8"
            )
            sm._enforce_offline_compat()
            self.assertEqual(read_properties(sm.properties_path)["enforce-secure-profile"], "true")

    def test_portable_java_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            exe = "java.exe" if os.name == "nt" else "java"
            fake = sm.java_dir / "jdk-21.0.13-jre" / "bin" / exe
            fake.parent.mkdir(parents=True)
            fake.write_text("", encoding="utf-8")
            # 系统里没有 Java 时，应能从 data/java 下发现便携版
            seen: list[str] = []

            def fake_probe(path: str):
                seen.append(path)
                if Path(path) == fake:
                    return {"found": True, "path": path, "version": "21.0.13", "major": 21, "checked": True}
                return None

            sm._probe_java = fake_probe  # type: ignore[method-assign]
            info = sm.find_java(force=True)
            self.assertTrue(info["found"])
            self.assertEqual(Path(info["path"]), fake)
            self.assertEqual(info["major"], 21)
            self.assertIn(str(fake), seen)
            os_name, arch = ServerManager._jre_platform()
            self.assertIn(os_name, ("windows", "linux", "mac"))
            self.assertIn(arch, ("x64", "aarch64"))

    def test_required_java_major_from_version_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            sm._details["26.4"] = {"javaVersion": {"majorVersion": 25}}
            sm._details["1.20.4"] = {"javaVersion": {"majorVersion": 17}}
            sm._details["broken"] = {}
            self.assertEqual(sm.required_java_major("26.4"), 25)
            self.assertEqual(sm.required_java_major("1.20.4"), 17)
            self.assertEqual(sm.required_java_major("broken"), 21)

    def test_portable_java_prefers_higher_major(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sm = ServerManager(Path(td))
            exe = "java.exe" if os.name == "nt" else "java"
            old = sm.java_dir / "java21" / "jdk-21-jre" / "bin" / exe
            new = sm.java_dir / "java25" / "jdk-25-jre" / "bin" / exe
            for p in (old, new):
                p.parent.mkdir(parents=True)
                p.write_text("", encoding="utf-8")
            cands = sm._candidate_javas()
            self.assertLess(cands.index(str(new)), cands.index(str(old)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
