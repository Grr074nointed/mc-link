"""通用小工具：本地 IP、端口探测、日志格式化等。"""

from __future__ import annotations

import socket
import threading
import time

_ips_lock = threading.Lock()
_ips_cache: tuple[float, list[str]] | None = None


def local_ips(force: bool = False, ttl: float = 20.0) -> list[str]:
    """尽量列出本机的局域网 IPv4 地址（按可用性排序），结果缓存 20 秒。"""
    global _ips_cache
    now = time.monotonic()
    if not force:
        with _ips_lock:
            if _ips_cache is not None and now - _ips_cache[0] < ttl:
                return list(_ips_cache[1])

    ips: list[str] = []

    def _add(ip: str) -> None:
        if ip and ip not in ips and not ip.startswith("127.") and not ip.startswith("169.254."):
            ips.append(ip)

    # 1) 通过 UDP 连接外部地址探测默认出口网卡（不会真的发包）
    for probe in ("223.5.5.5", "8.8.8.8", "10.255.255.255"):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect((probe, 80))
                _add(s.getsockname()[0])
            finally:
                s.close()
        except OSError:
            pass

    # 2) 枚举主机名解析出的所有地址
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            _add(info[4][0])
    except OSError:
        pass

    # 3) 常见私网网段优先排在前面
    def _rank(ip: str) -> int:
        if ip.startswith("192.168."):
            return 0
        if ip.startswith("10."):
            return 1
        if ip.startswith("172."):
            return 2
        return 3

    ips.sort(key=_rank)
    with _ips_lock:
        _ips_cache = (now, list(ips))
    return ips


def is_port_free(port: int, host: str = "127.0.0.1") -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind((host, port))
        return True
    except OSError:
        return False
    finally:
        s.close()


def find_free_port(start: int, end: int | None = None, host: str = "0.0.0.0") -> int | None:
    """在 [start, end] 内找一个空闲端口；end 为 None 时只试 start 起 50 个。"""
    end = end if end is not None else start + 50
    for p in range(start, end + 1):
        if is_port_free(p, host):
            return p
    return None


def now_str() -> str:
    return time.strftime("%H:%M:%S")


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024
    return f"{n:.1f} GB"
