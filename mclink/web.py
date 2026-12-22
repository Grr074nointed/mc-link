"""本地 Web 控制台：HTTP API + 静态页面。"""

from __future__ import annotations

import json
import mimetypes
import socket
import threading
import time
import traceback
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .server import ServerManager, open_in_explorer
from .tunnel_client import TunnelClient
from .util import find_free_port, local_ips

STATIC_DIR = Path(__file__).resolve().parent / "static"


class App:
    def __init__(self, data_dir: Path):
        self.sm = ServerManager(data_dir)
        self.tunnel = TunnelClient()
        self.started = time.time()


def build_state(app: App) -> dict:
    return {
        "server": app.sm.snapshot(),
        "tunnel": app.tunnel.snapshot(),
        "lan_ips": local_ips(),
        "config": dict(app.sm.config),
        "app": {"version": __version__, "data_dir": str(app.sm.data_dir), "started": app.started},
    }


def _audit(app: App, text: str) -> None:
    """把关键操作追加到 data/logs/web.log，方便排查「点了没反应」之类的问题。"""
    try:
        d = app.sm.data_dir / "logs"
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "web.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {text}\n")
    except OSError:
        pass


class ApiError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.message = message
        self.status = status


def probe_relay(host: str, port: int, timeout: float = 3.0) -> dict:
    """测试中继控制端口是否可达，并返回 TCP 连接延迟（毫秒）。"""
    t0 = time.perf_counter()
    sock = None
    try:
        sock = socket.create_connection((host, port), timeout=timeout)
    except socket.gaierror:
        return {"ok": False, "error": f"域名解析失败：{host}，请检查地址是否写对"}
    except ConnectionRefusedError:
        return {"ok": False, "error": f"连接被拒绝：{host}:{port} 上没有中继在运行（或端口写错了）"}
    except (socket.timeout, TimeoutError):
        return {"ok": False, "error": f"连接超时：{host}:{port} 不通，检查网络、防火墙或安全组是否放行"}
    except OSError as e:
        return {"ok": False, "error": f"无法连接 {host}:{port}：{e}"}
    finally:
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
    latency = round((time.perf_counter() - t0) * 1000, 1)
    return {"ok": True, "latency_ms": latency}


def make_handler(app: App):
    class Handler(BaseHTTPRequestHandler):
        server_version = "MCLink/" + __version__
        protocol_version = "HTTP/1.1"

        # ---------------------------------------------------------- 基础工具
        def log_message(self, fmt, *args):  # noqa: A003 - 静默访问日志
            pass

        def _send(self, status: int, body: bytes, ctype: str, cache: bool = False) -> None:
            self.send_response(status)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            if not cache:
                self.send_header("Cache-Control", "no-store")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)

        def _json(self, obj: dict, status: int = 200) -> None:
            self._send(status, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

        def _read_json(self) -> dict:
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0:
                return {}
            raw = self.rfile.read(min(length, 2 * 1024 * 1024))
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (ValueError, UnicodeDecodeError):
                return {}

        def _static(self, rel: str) -> None:
            rel = rel.lstrip("/") or "index.html"
            target = (STATIC_DIR / rel).resolve()
            try:
                target.relative_to(STATIC_DIR.resolve())
            except ValueError:
                self._send(403, b"forbidden", "text/plain")
                return
            if not target.is_file():
                self._send(404, b"not found", "text/plain")
                return
            ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
            if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
                ctype += "; charset=utf-8"
            self._send(200, target.read_bytes(), ctype)

        # ---------------------------------------------------------- GET
        def do_GET(self) -> None:  # noqa: N802
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)
            try:
                if path in ("/", "/index.html"):
                    return self._static("index.html")
                if path.startswith("/static/"):
                    return self._static(path[len("/static/") :])
                if path == "/favicon.ico":
                    return self._send(204, b"", "image/x-icon")

                if path == "/api/state":
                    return self._json({"ok": True, "state": build_state(app)})
                if path == "/api/logs":
                    since = int((qs.get("since") or ["0"])[0] or 0)
                    return self._json({"ok": True, **app.sm.logs_since(since)})
                if path == "/api/tunnel/logs":
                    since = int((qs.get("since") or ["0"])[0] or 0)
                    return self._json({"ok": True, **app.tunnel.logs(since)})
                if path == "/api/versions":
                    try:
                        man = app.sm.versions()
                        return self._json(
                            {
                                "ok": True,
                                "latest": man.get("latest", {}),
                                "releases": [{"id": v["id"], "time": v.get("time", "")} for v in man.get("releases", [])],
                            }
                        )
                    except Exception as e:  # noqa: BLE001
                        return self._json({"ok": False, "error": f"获取版本列表失败：{e}"}, 502)
                if path == "/api/backups":
                    return self._json({"ok": True, "backups": app.sm.list_backups()})
                if path == "/api/properties":
                    return self._json({"ok": True, "properties": app.sm.properties()})
                if path == "/api/java":
                    return self._json({"ok": True, "java": app.sm.find_java(force=True)})
                return self._json({"ok": False, "error": "接口不存在"}, 404)
            except ApiError as e:
                return self._json({"ok": False, "error": e.message}, e.status)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                return self._json({"ok": False, "error": f"服务器内部错误：{e}"}, 500)

        do_HEAD = do_GET

        # ---------------------------------------------------------- POST
        def do_POST(self) -> None:  # noqa: N802
            path = urlparse(self.path).path
            body = self._read_json()
            try:
                result = self._dispatch_post(path, body)
                if result is None:
                    return self._json({"ok": False, "error": "接口不存在"}, 404)
                status = 200 if result.get("ok", True) else 400
                return self._json(result, status)
            except ApiError as e:
                return self._json({"ok": False, "error": e.message}, e.status)
            except Exception as e:  # noqa: BLE001
                traceback.print_exc()
                return self._json({"ok": False, "error": f"服务器内部错误：{e}"}, 500)

        def _dispatch_post(self, path: str, body: dict) -> dict | None:
            if path == "/api/server/start":
                updates: dict = {}
                if "version" in body:
                    v = body["version"]
                    updates["version"] = (str(v).strip() or None) if v is not None else None
                if "memory_mb" in body:
                    try:
                        updates["memory_mb"] = max(512, min(32768, int(body["memory_mb"])))
                    except (TypeError, ValueError):
                        raise ApiError("内存大小无效")
                if body.get("accept_eula") is True:
                    updates["accept_eula"] = True
                if updates:
                    app.sm.save_config(updates)
                _audit(app, f"POST /api/server/start body={body}")
                result = app.sm.start()
                if result.get("ok"):
                    app.tunnel.clear_player_error()
                _audit(app, f"POST /api/server/start -> ok={result.get('ok')} error={result.get('error')}")
                return result

            if path == "/api/server/stop":
                return app.sm.stop()

            if path == "/api/server/command":
                return app.sm.send_command(str(body.get("command") or ""))

            if path == "/api/config":
                updates = body.get("updates") if isinstance(body.get("updates"), dict) else body
                cleaned: dict = {}
                if "memory_mb" in updates:
                    try:
                        cleaned["memory_mb"] = max(512, min(32768, int(updates["memory_mb"])))
                    except (TypeError, ValueError):
                        raise ApiError("内存大小无效")
                if "version" in updates:
                    v = updates["version"]
                    cleaned["version"] = (str(v).strip() or None) if v is not None else None
                for k in ("accept_eula",):
                    if k in updates:
                        cleaned[k] = bool(updates[k])
                if "java_path" in updates:
                    cleaned["java_path"] = str(updates["java_path"]).strip()
                if "relay_host" in updates:
                    cleaned["relay_host"] = str(updates["relay_host"]).strip()
                if "relay_port" in updates:
                    try:
                        cleaned["relay_port"] = int(updates["relay_port"])
                    except (TypeError, ValueError):
                        raise ApiError("中继端口无效")
                if "room_code" in updates:
                    cleaned["room_code"] = str(updates["room_code"]).strip().upper()
                if "public_host" in updates:
                    cleaned["public_host"] = str(updates["public_host"]).strip()
                cfg = app.sm.save_config(cleaned)
                if "java_path" in cleaned:
                    app.sm.find_java(force=True)
                return {"ok": True, "config": cfg}

            if path == "/api/properties":
                updates = body.get("updates") if isinstance(body.get("updates"), dict) else {}
                if not updates:
                    raise ApiError("没有要保存的配置")
                props = app.sm.update_properties(updates)
                return {"ok": True, "properties": props}

            if path == "/api/mode":
                if "offline" not in body:
                    raise ApiError("缺少 offline 参数")
                offline = bool(body.get("offline"))
                props = app.sm.set_mode(offline)
                return {"ok": True, "offline_mode": offline, "properties": props}

            if path == "/api/backup/create":
                return app.sm.create_backup()

            if path == "/api/backup/restore":
                return app.sm.restore_backup(str(body.get("name") or ""))

            if path == "/api/tunnel/start":
                relay_host = str(body.get("relay_host") or "").strip()
                if not relay_host:
                    raise ApiError("请填写中继服务器地址")
                try:
                    relay_port = int(body.get("relay_port") or 7000)
                except (TypeError, ValueError):
                    raise ApiError("中继端口无效")
                if not (1 <= relay_port <= 65535):
                    raise ApiError("中继端口需在 1-65535 之间")
                code = str(body.get("code") or "").strip().upper()
                public_host = str(body.get("public_host") or "").strip()
                app.sm.save_config(
                    {"relay_host": relay_host, "relay_port": relay_port, "room_code": code, "public_host": public_host}
                )
                return app.tunnel.start(
                    relay_host=relay_host,
                    relay_port=relay_port,
                    code=code or None,
                    local_host="127.0.0.1",
                    local_port=app.sm.port(),
                    public_host=public_host or None,
                )

            if path == "/api/tunnel/stop":
                return app.tunnel.stop()

            if path == "/api/tunnel/test":
                host = str(body.get("relay_host") or "").strip()
                if not host:
                    raise ApiError("请先填写中继服务器地址")
                try:
                    port = int(body.get("relay_port") or 7000)
                except (TypeError, ValueError):
                    raise ApiError("中继端口无效")
                if not (1 <= port <= 65535):
                    raise ApiError("中继端口需在 1-65535 之间")
                return probe_relay(host, port)

            if path == "/api/open":
                which = str(body.get("which") or "data")
                target = {
                    "server": app.sm.server_dir,
                    "backups": app.sm.backup_dir,
                    "data": app.sm.data_dir,
                }.get(which, app.sm.data_dir)
                ok = open_in_explorer(target)
                return {"ok": ok, "error": None if ok else "无法打开文件夹"}

            return None

    return Handler


def run_web(data_dir: Path, host: str = "127.0.0.1", port: int = 8765, open_browser: bool = True) -> None:
    app = App(data_dir)
    handler = make_handler(app)
    actual_port = find_free_port(port, port + 30, host)
    if actual_port is None:
        raise RuntimeError(f"端口 {port}-{port + 30} 均被占用，无法启动控制台")
    httpd = ThreadingHTTPServer((host, actual_port), handler)
    httpd.daemon_threads = True
    url = f"http://{host}:{actual_port}"

    print(
        "\n"
        "  __  __   ____   _     _       _    \n"
        " |  \\/  | / ___| | |   (_)_ __ | | __ \n"
        " | |\\/| || |     | |   | | '_ \\| |/ / \n"
        " | |  | || |___  | |___| | | | |   <  \n"
        " |_|  |_| \\____| |_____|_|_| |_|_|\\_\\ \n"
        "\n"
        f"  MC Link v{__version__}  ·  我的世界联机工具\n"
        f"  控制台地址: {url}\n"
        f"  数据目录  : {data_dir}\n"
        "  按 Ctrl+C 退出\n",
        flush=True,
    )
    if open_browser:
        threading.Timer(0.9, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        print("\n正在退出...")
    finally:
        try:
            app.tunnel.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            if app.sm.status == "running":
                app.sm.stop()
        except Exception:  # noqa: BLE001
            pass
        httpd.server_close()
