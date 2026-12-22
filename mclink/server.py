"""Minecraft 服务端管理：下载、启动/停止、日志、配置、备份。"""

from __future__ import annotations

import collections
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
import zipfile
from pathlib import Path

from . import ping as mcping
from .util import human_size, now_str

MANIFEST_URL = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
UA = {"User-Agent": "MCLink/1.0 (+local tool)"}
IS_WIN = os.name == "nt"
CREATE_NO_WINDOW = 0x08000000 if IS_WIN else 0

DEFAULT_CONFIG = {
    "version": None,          # None = 最新正式版
    "memory_mb": 2048,
    "accept_eula": False,
    "java_path": "",
    "relay_host": "",
    "relay_port": 7000,
    "room_code": "",
    "public_host": "",
}

DEFAULT_PROPERTIES = [
    ("motd", "&aMC Link &r联机小服 &7- 欢迎来玩"),
    ("server-port", "25565"),
    ("max-players", "10"),
    # 默认离线模式：离线账号 / 第三方启动器（PCL2、HMCL 等）可直接进服
    ("online-mode", "false"),
    ("gamemode", "survival"),
    ("difficulty", "normal"),
    ("pvp", "true"),
    ("allow-nether", "true"),
    ("allow-flight", "false"),
    ("view-distance", "8"),
    ("simulation-distance", "8"),
    ("white-list", "false"),
    ("enforce-secure-profile", "false"),
    ("enable-command-block", "false"),
    ("spawn-protection", "16"),
    ("level-name", "world"),
    ("level-seed", ""),
    ("player-idle-timeout", "0"),
]

COLOR_CODE_RE = re.compile(r"&([0-9a-fk-orA-FK-OR])")
JOIN_RE = re.compile(r"^([^\s]+) joined the game$")
LEAVE_RE = re.compile(r"^([^\s]+) left the game$")


# --------------------------------------------------------------------------- properties 工具
def unescape_prop(value: str) -> str:
    out: list[str] = []
    i = 0
    n = len(value)
    while i < n:
        c = value[i]
        if c == "\\" and i + 1 < n:
            nxt = value[i + 1]
            if nxt == "u" and i + 6 <= n:
                try:
                    out.append(chr(int(value[i + 2 : i + 6], 16)))
                    i += 6
                    continue
                except ValueError:
                    pass
            mapping = {"n": "\n", "t": "\t", "r": "\r", "f": "\f", "\\": "\\", ":": ":", "=": "=", " ": " ", "#": "#", "!": "!"}
            if nxt in mapping:
                out.append(mapping[nxt])
                i += 2
                continue
        out.append(c)
        i += 1
    return "".join(out)


def escape_prop(value: str) -> str:
    out: list[str] = []
    for ch in value:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\r":
            out.append("\\r")
        elif ch == "\t":
            out.append("\\t")
        elif ord(ch) < 0x20 or ord(ch) > 0x7E:
            out.append("\\u%04x" % ord(ch))
        else:
            out.append(ch)
    return "".join(out)


def normalize_prop_value(key: str, value: str) -> str:
    """motd 支持 & 颜色代码与多行输入。"""
    if key == "motd":
        value = value.replace("\r\n", "\n").strip()
        value = COLOR_CODE_RE.sub(lambda m: "§" + m.group(1), value)
    return value


def read_properties(path: Path) -> dict[str, str]:
    result: dict[str, str] = {}
    if not path.exists():
        return result
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or line.startswith("!"):
            continue
        if "=" in line:
            k, v = line.split("=", 1)
        elif ":" in line:
            k, v = line.split(":", 1)
        else:
            continue
        result[k.strip()] = unescape_prop(v.lstrip())
    return result


def write_properties(path: Path, updates: dict[str, str]) -> None:
    """在保留注释与顺序的前提下更新键值。"""
    norm = {k: normalize_prop_value(k, str(v)) for k, v in updates.items()}
    lines: list[str] = []
    seen: set[str] = set()
    if path.exists():
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    out: list[str] = []
    for raw in lines:
        stripped = raw.strip()
        if stripped and not stripped.startswith("#") and not stripped.startswith("!") and ("=" in stripped or ":" in stripped):
            key = re.split(r"[=:]", stripped, maxsplit=1)[0].strip()
            if key in norm:
                out.append(f"{key}={escape_prop(norm[key])}")
                seen.add(key)
                continue
        out.append(raw)
    for k, v in norm.items():
        if k not in seen:
            out.append(f"{k}={escape_prop(v)}")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(out) + "\n", encoding="utf-8", newline="\n")


# --------------------------------------------------------------------------- 管理器
class ServerManager:
    def __init__(self, data_dir: Path):
        self.data_dir = Path(data_dir)
        self.server_dir = self.data_dir / "server"
        self.cache_dir = self.data_dir / "cache"
        self.backup_dir = self.data_dir / "backups"
        self.java_dir = self.data_dir / "java"
        self.config_path = self.data_dir / "config.json"
        for d in (self.data_dir, self.server_dir, self.cache_dir, self.backup_dir):
            d.mkdir(parents=True, exist_ok=True)

        self.lock = threading.RLock()
        self.config: dict = self._load_config()

        self.proc: subprocess.Popen | None = None
        self.status = "stopped"  # stopped | starting | running | stopping
        self.started_at: float | None = None
        self.last_error: str | None = None
        self.download_progress: dict | None = None
        self._cancel_start = False
        self._player_set: set[str] = set()
        self._manifest: dict | None = None
        self._manifest_at = 0.0
        self._details: dict[str, dict] = {}
        self._java_info: dict = {"found": False, "path": "", "version": "", "major": 0, "checked": False}
        self._java_checked_at = 0.0
        # 属性文件 / 服务器状态查询（ping）的短时缓存，避免每次轮询都读盘或用网络阻塞
        self._props_cache: tuple[tuple[int, int], dict[str, str]] | None = None
        self._ping_cache: tuple[float, dict] | None = None

        self._log_lock = threading.Lock()
        self._logs: collections.deque[dict] = collections.deque(maxlen=4000)
        self._log_seq = 0

    # ------------------------------------------------------------------ 配置
    def _load_config(self) -> dict:
        cfg = dict(DEFAULT_CONFIG)
        if self.config_path.exists():
            try:
                cfg.update(json.loads(self.config_path.read_text(encoding="utf-8")))
            except (OSError, ValueError):
                pass
        return cfg

    def save_config(self, updates: dict | None = None) -> dict:
        with self.lock:
            if updates:
                for k, v in updates.items():
                    if k in DEFAULT_CONFIG:
                        self.config[k] = v
            self.config_path.write_text(json.dumps(self.config, ensure_ascii=False, indent=2), encoding="utf-8")
            return dict(self.config)

    # ------------------------------------------------------------------ 日志
    def _add_log(self, text: str, level: str | None = None) -> None:
        if level is None:
            upper = text.upper()
            if text.startswith("[MC Link]"):
                level = "sys"
            elif "ERROR" in upper or "SEVERE" in upper or "EXCEPTION" in upper or "FATAL" in upper:
                level = "error"
            elif "WARN" in upper:
                level = "warn"
            else:
                level = "info"
        with self._log_lock:
            self._log_seq += 1
            self._logs.append({"id": self._log_seq, "t": now_str(), "text": text, "level": level})

    def logs_since(self, since: int = 0, limit: int = 800) -> dict:
        with self._log_lock:
            lines = [x for x in self._logs if x["id"] > since]
            if len(lines) > limit:
                lines = lines[-limit:]
            return {"lines": lines, "last": self._log_seq}

    def _wait_log_contains(self, since: int, needle: str, timeout: float = 6.0) -> bool:
        """等待服务端日志里出现指定文本（如 save-all flush 后的「Saved the game」）。"""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(needle in x["text"] for x in self.logs_since(since)["lines"]):
                return True
            time.sleep(0.12)
        return False

    # ------------------------------------------------------------------ 属性文件
    @property
    def properties_path(self) -> Path:
        return self.server_dir / "server.properties"

    @property
    def eula_path(self) -> Path:
        return self.server_dir / "eula.txt"

    def properties(self) -> dict[str, str]:
        try:
            st = self.properties_path.stat()
            key = (st.st_mtime_ns, st.st_size)
        except OSError:
            key = None
        if key is not None:
            with self.lock:
                c = self._props_cache
                if c is not None and c[0] == key:
                    return dict(c[1])
        props = read_properties(self.properties_path)
        merged = {k: v for k, v in DEFAULT_PROPERTIES}
        merged.update(props)
        if key is not None:
            with self.lock:
                self._props_cache = (key, dict(merged))
        return merged

    def update_properties(self, updates: dict[str, str]) -> dict[str, str]:
        cleaned = {str(k): str(v) for k, v in updates.items() if str(k).strip()}
        # 离线模式下必须关闭聊天签名校验，否则离线客户端会无法发送聊天 / 被踢出
        if cleaned.get("online-mode", "").strip().lower() == "false":
            cleaned["enforce-secure-profile"] = "false"
        write_properties(self.properties_path, cleaned)
        with self.lock:
            self._props_cache = None
        return self.properties()

    def offline_mode(self) -> bool:
        return self.properties().get("online-mode", "false").strip().lower() != "true"

    def set_mode(self, offline: bool) -> dict[str, str]:
        """切换账号模式：offline=True 离线模式（离线账号可进），False 正版验证。"""
        return self.update_properties(
            {"online-mode": "false" if offline else "true", "enforce-secure-profile": "false"}
        )

    def _enforce_offline_compat(self) -> None:
        """离线模式下若 properties 里 enforce-secure-profile 不是 false，自动纠正。

        原版服务端首次生成配置时该项默认为 true，离线客户端会因此无法聊天甚至被拒绝进入。
        """
        raw = read_properties(self.properties_path)
        if raw.get("online-mode", "false").strip().lower() == "true":
            return
        if raw.get("enforce-secure-profile", "").strip().lower() == "false":
            return
        write_properties(self.properties_path, {"enforce-secure-profile": "false"})
        with self.lock:
            self._props_cache = None
        self._add_log("[MC Link] 离线模式：已关闭 enforce-secure-profile，保证离线客户端正常聊天", "sys")

    def port(self) -> int:
        try:
            return int(self.properties().get("server-port", "25565"))
        except ValueError:
            return 25565

    def _ensure_eula(self) -> None:
        self.eula_path.write_text(
            "#By changing the setting below to TRUE you are indicating your agreement to our EULA (https://aka.ms/MinecraftEULA).\n"
            f"eula={'true' if self.config.get('accept_eula') else 'false'}\n",
            encoding="utf-8",
            newline="\n",
        )

    def _ensure_properties(self) -> None:
        if not self.properties_path.exists():
            write_properties(self.properties_path, dict(DEFAULT_PROPERTIES))
            with self.lock:
                self._props_cache = None

    def eula_accepted(self) -> bool:
        if not self.eula_path.exists():
            return bool(self.config.get("accept_eula"))
        txt = self.eula_path.read_text(encoding="utf-8", errors="replace")
        return bool(re.search(r"^\s*eula\s*=\s*true\s*$", txt, re.M | re.I))

    # ------------------------------------------------------------------ 版本清单
    def _http_json(self, url: str, timeout: float = 15) -> dict:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode("utf-8"))

    def versions(self, force: bool = False) -> dict:
        cache_file = self.cache_dir / "manifest.json"
        now = time.time()
        with self.lock:
            if not force and self._manifest and now - self._manifest_at < 6 * 3600:
                return self._manifest
        manifest = None
        if not force and cache_file.exists() and now - cache_file.stat().st_mtime < 24 * 3600:
            try:
                manifest = json.loads(cache_file.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                manifest = None
        if manifest is None:
            raw = self._http_json(MANIFEST_URL)
            releases = [
                {"id": v["id"], "type": v["type"], "time": v.get("releaseTime", ""), "url": v.get("url", "")}
                for v in raw.get("versions", [])
                if v.get("type") == "release"
            ]
            manifest = {
                "latest": raw.get("latest", {}),
                "releases": releases[:80],
                "urls": {v["id"]: v.get("url", "") for v in raw.get("versions", [])},
            }
            try:
                cache_file.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
            except OSError:
                pass
        with self.lock:
            self._manifest = manifest
            self._manifest_at = now
        return manifest

    def latest_release(self) -> str:
        return self.versions().get("latest", {}).get("release", "")

    def _version_url(self, version: str) -> str:
        man = self.versions()
        url = man.get("urls", {}).get(version)
        if url:
            return url
        for v in man.get("releases", []):
            if v["id"] == version:
                return v["url"]
        raise RuntimeError(f"版本清单中找不到版本 {version}")

    # ------------------------------------------------------------------ Java 检测
    def _candidate_javas(self) -> list[str]:
        cands: list[str] = []
        exe = "java.exe" if IS_WIN else "java"
        custom = str(self.config.get("java_path") or "").strip()
        if custom:
            cands.append(custom)
        # 工具自己下载的便携版 Java（data/java/java<大版本>/...），大版本高的优先
        if self.java_dir.is_dir():
            portable: list[Path] = []
            for exe_path in self.java_dir.rglob(exe):
                if exe_path.parent.name != "bin" or not exe_path.is_file():
                    continue
                portable.append(exe_path)

            def _major_of(p: Path) -> int:
                for part in p.parts:
                    m = re.fullmatch(r"java(\d+)", part)
                    if m:
                        return int(m.group(1))
                return 0

            for cand in sorted(portable, key=lambda p: (_major_of(p), str(p)), reverse=True):
                cands.append(str(cand))
        jh = os.environ.get("JAVA_HOME", "").strip()
        if jh:
            cands.append(str(Path(jh) / "bin" / exe))
        w = shutil.which("java")
        if w:
            cands.append(w)
        if IS_WIN:
            roots = [
                r"C:\Program Files\Java",
                r"C:\Program Files\Eclipse Adoptium",
                r"C:\Program Files\AdoptOpenJDK",
                r"C:\Program Files\Microsoft",
                r"C:\Program Files\Zulu",
                r"C:\Program Files\BellSoft",
                r"C:\Program Files\Amazon Corretto",
                r"C:\Program Files\OpenJDK",
                r"C:\Program Files (x86)\Java",
            ]
            for root in roots:
                p = Path(root)
                if not p.is_dir():
                    continue
                try:
                    for sub in sorted(p.iterdir(), reverse=True):
                        cand = sub / "bin" / exe
                        if cand.exists():
                            cands.append(str(cand))
                except OSError:
                    pass
        # 去重保序
        seen: set[str] = set()
        out: list[str] = []
        for c in cands:
            if c and c not in seen:
                seen.add(c)
                out.append(c)
        return out

    def _probe_java(self, path: str) -> dict | None:
        try:
            proc = subprocess.run(
                [path, "-version"],
                capture_output=True,
                text=True,
                timeout=8,
                creationflags=CREATE_NO_WINDOW,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        text = (proc.stderr or "") + (proc.stdout or "")
        m = re.search(r'version "([^"]+)"', text)
        if not m:
            return None
        ver = m.group(1)
        nums = re.findall(r"\d+", ver)
        if not nums:
            return None
        major = int(nums[0])
        if major == 1 and len(nums) > 1:
            major = int(nums[1])
        return {"found": True, "path": path, "version": ver, "major": major, "checked": True}

    def find_java(self, force: bool = False) -> dict:
        with self.lock:
            cached = dict(self._java_info)
            checked_at = self._java_checked_at
        # 找到 Java 就长期缓存；没找到也缓存 15 秒，避免每秒轮询都反复探测
        fresh = cached.get("checked") and (cached.get("found") or time.time() - checked_at < 15)
        if not force and fresh:
            return cached
        found = None
        found_info = None
        for cand in self._candidate_javas():
            info = self._probe_java(cand)
            if info:
                found_info = info
                break
        if found_info is None:
            found = {"found": False, "path": "", "version": "", "major": 0, "checked": True}
        else:
            found = found_info
        with self.lock:
            self._java_info = found
            self._java_checked_at = time.time()
        return dict(found)

    # ------------------------------------------------------------------ 便携版 Java
    @staticmethod
    def _jre_platform() -> tuple[str, str]:
        """返回 Adoptium API 需要的 (os, arch)。"""
        import platform

        machine = platform.machine().lower()
        arm = machine in ("arm64", "aarch64")
        if IS_WIN:
            return "windows", ("aarch64" if arm else "x64")
        if sys.platform == "darwin":
            return "mac", ("aarch64" if arm else "x64")
        return "linux", ("aarch64" if arm else "x64")

    def _java_download_sources(self, major: int) -> list[tuple[str, str, Path]]:
        """便携版 Java 的下载源（按优先级）：微软 OpenJDK CDN → Adoptium Temurin JRE。"""
        os_name, arch = self._jre_platform()
        sources: list[tuple[str, str, Path]] = []
        if os_name == "windows":
            ms_url = f"https://aka.ms/download-jdk/microsoft-jdk-{major}-windows-{arch}.zip"
            ms_name = f"microsoft-jdk-{major}-windows-{arch}.zip"
        else:
            plat = "macos" if os_name == "mac" else "linux"
            ms_url = f"https://aka.ms/download-jdk/microsoft-jdk-{major}-{plat}-{arch}.tar.gz"
            ms_name = f"microsoft-jdk-{major}-{plat}-{arch}.tar.gz"
        sources.append(("Microsoft OpenJDK", ms_url, self.cache_dir / ms_name))
        adoptium_url = (
            f"https://api.adoptium.net/v3/binary/latest/{major}/ga/{os_name}/{arch}/jre/hotspot/normal/eclipse"
            "?project=jdk"
        )
        sources.append(("Adoptium Temurin", adoptium_url, self.cache_dir / f"temurin-{major}-jre-{os_name}-{arch}.zip"))
        return sources

    @staticmethod
    def _extract_archive(archive: Path, dest: Path) -> None:
        """解压 zip / tar.gz 到 dest，并防止路径穿越。"""
        base = dest.resolve()
        name = archive.name.lower()
        if name.endswith(".zip"):
            with zipfile.ZipFile(archive) as zf:
                for member in zf.infolist():
                    target = (dest / member.filename).resolve()
                    try:
                        target.relative_to(base)
                    except ValueError:
                        continue
                    zf.extract(member, dest)
            return
        import tarfile

        with tarfile.open(archive, "r:gz") as tf:
            for member in tf.getmembers():
                target = (dest / member.name).resolve()
                try:
                    target.relative_to(base)
                except ValueError:
                    continue
                if sys.version_info >= (3, 12):
                    tf.extract(member, dest, filter="data")
                else:
                    tf.extract(member, dest)

    def _install_portable_java(self, major: int = 21) -> dict:
        """未检测到合适的 Java 时，自动下载便携版 Java 运行时并解压到 data/java/java<major>/。"""
        root = self.java_dir / f"java{major}"
        root.mkdir(parents=True, exist_ok=True)
        sources = self._java_download_sources(major)
        archive: Path | None = None
        errors: list[str] = []
        for label, url, path in sources:
            if self._cancel_start:
                raise RuntimeError("已取消")
            if path.exists() and path.stat().st_size > 1024 * 1024:
                archive = path
                break
            tmp = path.with_name(path.name + ".part")
            try:
                self._add_log(f"[MC Link] 开始下载便携版 Java {major} 运行时（{label}，仅首次需要）...", "sys")
                self._download_file(url, tmp, 0, f"下载 Java {major} 运行时")
                tmp.replace(path)
                archive = path
                break
            except Exception as e:  # noqa: BLE001
                tmp.unlink(missing_ok=True)
                errors.append(f"{label}: {e}")
                self._add_log(f"[MC Link] 从 {label} 下载 Java 失败：{e}，尝试下一个下载源...", "warn")
        if archive is None:
            with self.lock:
                self.download_progress = None
            raise RuntimeError("Java 运行时下载失败（已尝试所有下载源）：" + "；".join(errors))
        self._add_log(f"[MC Link] Java {major} 运行时已下载，正在解压（约需十几秒）...", "sys")
        try:
            self._extract_archive(archive, root)
        except (zipfile.BadZipFile, OSError, EOFError) as e:
            archive.unlink(missing_ok=True)
            raise RuntimeError(f"Java 运行时压缩包损坏，已删除缓存，请重试（{e}）")
        # 给 bin 目录下的可执行文件补权限（Linux / macOS）
        if not IS_WIN:
            for exe in root.rglob("*"):
                if exe.is_file() and exe.parent.name == "bin":
                    try:
                        exe.chmod(exe.stat().st_mode | 0o111)
                    except OSError:
                        pass
        with self.lock:
            self.download_progress = None
        info = self.find_java(force=True)
        if info.get("found"):
            self._add_log(f"[MC Link] 便携版 Java 已就绪：Java {info['version']}", "sys")
        return info

    # ------------------------------------------------------------------ 版本所需的 Java
    def _version_detail(self, version: str) -> dict:
        if version not in self._details:
            self._details[version] = self._http_json(self._version_url(version))
        return self._details[version]

    def required_java_major(self, version: str) -> int:
        """从版本 JSON 的 javaVersion.majorVersion 读取所需 Java 大版本（如 26.4 需要 25）。"""
        try:
            major = int((self._version_detail(version).get("javaVersion") or {}).get("majorVersion") or 0)
            if major > 0:
                return major
        except Exception:  # noqa: BLE001
            pass
        return 21

    # ------------------------------------------------------------------ 下载服务端
    def _jar_version_file(self) -> Path:
        return self.server_dir / ".mclink_version"

    def jar_version(self) -> str | None:
        f = self._jar_version_file()
        if (self.server_dir / "server.jar").exists() and f.exists():
            return f.read_text(encoding="utf-8").strip() or None
        return None

    def _download_file(self, url: str, dest: Path, total_hint: int = 0, label: str = "") -> None:
        req = urllib.request.Request(url, headers=UA)
        with urllib.request.urlopen(req, timeout=30) as resp, open(dest, "wb") as fh:
            total = int(resp.headers.get("Content-Length") or total_hint or 0)
            done = 0
            last_report = 0.0
            while True:
                if self._cancel_start:
                    raise RuntimeError("已取消")
                chunk = resp.read(64 * 1024)
                if not chunk:
                    break
                fh.write(chunk)
                done += len(chunk)
                now = time.time()
                if now - last_report > 0.2:
                    last_report = now
                    with self.lock:
                        self.download_progress = {
                            "label": label,
                            "done": done,
                            "total": total,
                            "percent": round(done * 100 / total, 1) if total else 0,
                        }
        with self.lock:
            self.download_progress = {"label": label, "done": done, "total": total or done, "percent": 100}

    def _ensure_jar(self, version: str) -> None:
        jar = self.server_dir / "server.jar"
        cached = self.cache_dir / f"server-{version}.jar"
        if jar.exists() and self.jar_version() == version:
            return
        if not cached.exists():
            self._add_log(f"[MC Link] 获取 {version} 服务端信息...", "sys")
            detail = self._version_detail(version)
            server = (detail.get("downloads") or {}).get("server")
            if not server or not server.get("url"):
                raise RuntimeError(f"版本 {version} 没有可用的服务端下载")
            tmp = cached.with_suffix(".part")
            self._add_log(f"[MC Link] 开始下载服务端 {version}（{human_size(server.get('size', 0))}）...", "sys")
            self._download_file(server["url"], tmp, server.get("size", 0), f"下载服务端 {version}")
            sha1 = server.get("sha1")
            if sha1:
                h = hashlib.sha1()
                with open(tmp, "rb") as fh:
                    for block in iter(lambda: fh.read(1024 * 1024), b""):
                        h.update(block)
                if h.hexdigest().lower() != sha1.lower():
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError("服务端文件校验失败（SHA1 不匹配），请重试")
            tmp.replace(cached)
            self._add_log(f"[MC Link] 服务端 {version} 下载完成", "sys")
        shutil.copyfile(cached, jar)
        self._jar_version_file().write_text(version, encoding="utf-8")
        with self.lock:
            self.download_progress = None

    # ------------------------------------------------------------------ 启动 / 停止
    def start(self, overrides: dict | None = None) -> dict:
        with self.lock:
            if self.status != "stopped":
                return {"ok": False, "error": "服务器已经在运行或正在启动"}
            if overrides:
                self.save_config(overrides)
            if not self.config.get("accept_eula"):
                return {"ok": False, "error": "请先勾选同意 Minecraft EULA"}
            self.status = "starting"
            self.last_error = None
            self._cancel_start = False
            self._player_set.clear()
            self.download_progress = None
        try:
            self._ensure_properties()
            self._enforce_offline_compat()
            self._ensure_eula()
            version = self.config.get("version") or self.latest_release()
            if not version:
                raise RuntimeError("无法获取最新版本号，请检查网络")
            self._ensure_jar(version)
            need = self.required_java_major(version)
            java = self.find_java(force=True)
            have = int(java.get("major") or 0) if java.get("found") else 0
            if have < need:
                if have:
                    self._add_log(
                        f"[MC Link] 检测到 Java {have}，但服务端 {version} 需要 Java {need}，"
                        f"自动下载便携版 Java {need}（无需手动安装）...",
                        "sys",
                    )
                else:
                    self._add_log(
                        f"[MC Link] 未检测到 Java，自动下载便携版 Java {need} 运行时（无需手动安装）...", "sys"
                    )
                java = self._install_portable_java(need)
                have = int(java.get("major") or 0) if java.get("found") else 0
            if have < need:
                raise RuntimeError(
                    f"服务端 {version} 需要 Java {need}，自动下载便携版 Java {need} 失败。"
                    f"请检查网络后重试，或手动安装 Java {need}（https://adoptium.net/）。"
                )
            if self._cancel_start:
                raise RuntimeError("已取消启动")
            mem = int(self.config.get("memory_mb") or 2048)
            cmd = [
                java["path"],
                f"-Xms{min(mem, 512)}M",
                f"-Xmx{mem}M",
                # 让 Java 自身与子进程的控制台输出统一为 UTF-8，避免 Windows 下中文报错乱码
                "-Dfile.encoding=UTF-8",
                "-Dstdout.encoding=UTF-8",
                "-Dstderr.encoding=UTF-8",
                "-jar",
                "server.jar",
                "nogui",
            ]
            self._add_log(f"[MC Link] 启动服务器 {version}（Java {java['version']}，内存 {mem} MB）", "sys")
            flags = CREATE_NO_WINDOW if IS_WIN else 0
            proc = subprocess.Popen(
                cmd,
                cwd=str(self.server_dir),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
                creationflags=flags,
            )
            with self.lock:
                self.proc = proc
                self.status = "running"
                self.started_at = time.time()
            threading.Thread(target=self._read_output, args=(proc,), daemon=True, name="mclink-server-out").start()
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            msg = str(e)
            cancelled = self._cancel_start
            with self.lock:
                self.status = "stopped"
                self.last_error = None if cancelled else msg
                self.download_progress = None
                self.proc = None
            if cancelled:
                self._add_log("[MC Link] 已取消启动", "sys")
            else:
                self._add_log(f"[MC Link] 启动失败：{msg}", "error")
            return {"ok": False, "error": "已取消启动" if cancelled else msg}

    def _read_output(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    self._add_log(line)
                    self._parse_line(line)
        except Exception as e:  # noqa: BLE001
            self._add_log(f"[MC Link] 读取日志出错：{e}", "error")
        try:
            code = proc.wait()
        except Exception:  # noqa: BLE001
            code = -1
        with self.lock:
            if self.proc is proc:
                self.proc = None
                was_stopping = self.status == "stopping"
                self.status = "stopped"
                self.started_at = None
                self.download_progress = None
                if code not in (0, None) and not was_stopping and not self.last_error:
                    self.last_error = f"服务器进程异常退出（退出码 {code}），请查看控制台日志排查原因"
        self._add_log(f"[MC Link] 服务器进程已退出（退出码 {code}）", "sys")

    def _parse_line(self, line: str) -> None:
        if "Done (" in line and "For help, type" in line:
            self._add_log("[MC Link] 服务器已就绪，可以进入游戏了！", "sys")
            return
        m = JOIN_RE.match(line.strip())
        if m:
            self._player_set.add(m.group(1))
            return
        m = LEAVE_RE.match(line.strip())
        if m:
            self._player_set.discard(m.group(1))
            return

    def stop(self) -> dict:
        with self.lock:
            if self.status == "starting" and self.proc is None:
                self._cancel_start = True
                return {"ok": True}
            proc = self.proc
            if proc is None or self.status not in ("running",):
                return {"ok": False, "error": "服务器没有在运行"}
            self.status = "stopping"
        self._add_log("[MC Link] 正在保存并关闭服务器...", "sys")
        threading.Thread(target=self._graceful_stop, args=(proc,), daemon=True, name="mclink-stop").start()
        return {"ok": True}

    def _graceful_stop(self, proc: subprocess.Popen) -> None:
        try:
            if proc.stdin:
                proc.stdin.write("stop\n")
                proc.stdin.flush()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.wait(timeout=30)
        except subprocess.TimeoutExpired:
            self._add_log("[MC Link] 等待超时，强制结束服务器进程", "warn")
            try:
                proc.terminate()
                proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

    def send_command(self, command: str) -> dict:
        command = command.strip()
        if not command:
            return {"ok": False, "error": "命令为空"}
        with self.lock:
            proc = self.proc
            running = self.status == "running" and proc is not None and proc.stdin is not None
        if not running:
            return {"ok": False, "error": "服务器没有在运行"}
        try:
            assert proc is not None and proc.stdin is not None
            proc.stdin.write(command + "\n")
            proc.stdin.flush()
            self._add_log(f"> {command}", "cmd")
            return {"ok": True}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"发送命令失败：{e}"}

    # ------------------------------------------------------------------ 备份
    def create_backup(self) -> dict:
        props = self.properties()
        world_name = props.get("level-name") or "world"
        world_dir = self.server_dir / world_name
        if not world_dir.exists():
            return {"ok": False, "error": f"找不到存档目录 {world_name}/（服务器至少启动过一次后才会生成）"}
        name = f"{world_name}_{time.strftime('%Y%m%d_%H%M%S')}.zip"
        dest = self.backup_dir / name
        tmp = dest.with_suffix(".zip.part")
        hot = self.status == "running"
        save_paused = False
        if hot:
            # 运行中热备份：先暂停自动保存并强制把世界写盘，拿到尽量一致的存档
            marker = self.logs_since(0)["last"]
            save_paused = bool(self.send_command("save-off").get("ok"))
            self.send_command("save-all flush")
            if save_paused:
                self._wait_log_contains(marker, "Saved the game", timeout=6.0)
        skipped: list[str] = []
        try:
            with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                for root, _dirs, files in os.walk(world_dir):
                    for fn in files:
                        full = Path(root) / fn
                        rel = full.relative_to(world_dir).as_posix()
                        arc = f"{world_name}/{rel}"
                        if hot:
                            # Windows 上 Java 会独占 session.lock（重启后自动重建），直接跳过
                            if fn == "session.lock":
                                skipped.append(rel)
                                continue
                            try:
                                data = full.read_bytes()
                            except PermissionError:
                                skipped.append(rel)
                                continue
                            zf.writestr(arc, data, compress_type=zipfile.ZIP_DEFLATED, compresslevel=6)
                        else:
                            zf.write(full, arc)
            tmp.replace(dest)
        except Exception as e:  # noqa: BLE001
            tmp.unlink(missing_ok=True)
            return {"ok": False, "error": f"备份失败：{e}"}
        finally:
            if save_paused:
                self.send_command("save-on")
        note = ""
        if skipped:
            shown = "、".join(skipped[:3]) + (" 等" if len(skipped) > 3 else "")
            note = f"（已跳过 {len(skipped)} 个被占用的文件：{shown}）"
        self._add_log(f"[MC Link] 存档已备份{'（热备份）' if hot else ''}：{name}{note}", "sys")
        if hot and skipped:
            self._add_log("[MC Link] 被跳过的文件（如 session.lock）服务端重启时会自动重建，不影响恢复", "sys")
        return {"ok": True, "name": name, "hot": hot, "skipped": skipped}

    def list_backups(self) -> list[dict]:
        items = []
        for f in sorted(self.backup_dir.glob("*.zip"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = f.stat()
            items.append(
                {
                    "name": f.name,
                    "size": st.st_size,
                    "size_text": human_size(st.st_size),
                    "time": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)),
                }
            )
        return items

    def restore_backup(self, name: str) -> dict:
        with self.lock:
            if self.status != "stopped":
                return {"ok": False, "error": "请先停止服务器再恢复存档"}
        safe = Path(name).name
        src = self.backup_dir / safe
        if not safe.endswith(".zip") or not src.exists():
            return {"ok": False, "error": "备份文件不存在"}
        world_name = self.properties().get("level-name") or "world"
        world_dir = self.server_dir / world_name
        tmp_dir = self.server_dir / f".{world_name}.restore-tmp"
        old_dir = None
        try:
            with zipfile.ZipFile(src) as zf:
                names = zf.namelist()
                top = {n.split("/", 1)[0] for n in names}
                if world_name not in top:
                    return {"ok": False, "error": "备份内容与当前存档目录不匹配"}
                if tmp_dir.exists():
                    shutil.rmtree(tmp_dir, ignore_errors=True)
                # 先解压到临时目录，成功后再替换原存档，避免解压中途失败把存档弄丢
                zf.extractall(tmp_dir)
            if not (tmp_dir / world_name).is_dir():
                return {"ok": False, "error": "备份内容不完整"}
            if world_dir.exists():
                old_dir = self.server_dir / f"{world_name}.before-restore-{time.strftime('%Y%m%d_%H%M%S')}"
                world_dir.rename(old_dir)
            (tmp_dir / world_name).rename(world_dir)
        except Exception as e:  # noqa: BLE001
            if old_dir is not None and old_dir.exists() and not world_dir.exists():
                try:
                    old_dir.rename(world_dir)
                except OSError:
                    pass
            return {"ok": False, "error": f"恢复失败：{e}"}
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)
        kept = None
        if old_dir is not None and old_dir.exists():
            try:
                shutil.rmtree(old_dir)
            except BaseException:  # noqa: BLE001 - 旧存档清理失败不影响恢复结果
                kept = old_dir.name
        note = f"（旧存档保留在 {kept}/，可稍后手动删除）" if kept else ""
        self._add_log(f"[MC Link] 已从备份恢复存档：{safe}{note}", "sys")
        return {"ok": True, "kept_old": kept}

    # ------------------------------------------------------------------ 快照
    def _cached_ping(self, host: str, port: int, ttl: float = 0.8) -> dict:
        """缓存 Server List Ping 结果约 0.8 秒：页面每秒轮询、多个请求并发时不重复阻塞。"""
        now = time.monotonic()
        with self.lock:
            c = self._ping_cache
            if c is not None and now - c[0] < ttl:
                return copy.deepcopy(c[1])
        res = mcping.ping(host, port, timeout=0.8)
        with self.lock:
            self._ping_cache = (time.monotonic(), copy.deepcopy(res))
        return res

    def snapshot(self) -> dict:
        with self.lock:
            status = self.status
            started_at = self.started_at
            last_error = self.last_error
            download = dict(self.download_progress) if self.download_progress else None
            log_players = sorted(self._player_set)
            port = self.port()
            cfg = dict(self.config)
        ping = {"online": False}
        if status == "running":
            ping = self._cached_ping("127.0.0.1", port)
        else:
            with self.lock:
                self._ping_cache = None
        players: list[str] = []
        online = 0
        max_players = 0
        if ping.get("online"):
            p = ping.get("players", {})
            online = int(p.get("online", 0))
            max_players = int(p.get("max", 0))
            players = list(p.get("sample", []))
            if not players and log_players:
                players = log_players
        elif status == "running":
            players = log_players
            online = len(log_players)
        return {
            "status": status,
            "version": cfg.get("version") or "",
            "latest_release": (self._manifest or {}).get("latest", {}).get("release", ""),
            "jar_version": self.jar_version(),
            "port": port,
            "players": {"online": online, "max": max_players, "names": players},
            "ping": ping,
            "uptime": int(time.time() - started_at) if started_at else 0,
            "download": download,
            "last_error": last_error,
            "java": self.find_java(),
            "eula": self.eula_accepted(),
            "offline_mode": self.offline_mode(),
            "server_dir": str(self.server_dir),
            "data_dir": str(self.data_dir),
            "memory_mb": int(cfg.get("memory_mb") or 2048),
            "accept_eula": bool(cfg.get("accept_eula")),
        }


def open_in_explorer(path: Path) -> bool:
    try:
        if IS_WIN:
            os.startfile(str(path))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(path)])
        else:
            subprocess.Popen(["xdg-open", str(path)])
        return True
    except Exception:  # noqa: BLE001
        return False
