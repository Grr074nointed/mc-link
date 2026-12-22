#!/usr/bin/env python3
"""MC Link - 我的世界联机工具 启动入口。

用法:
    python mc_link.py                          # 启动网页控制台（默认 http://127.0.0.1:8765）
    python mc_link.py --port 9000              # 指定控制台端口
    python mc_link.py relay --port 7000 --range 30000-30010 --public-host 1.2.3.4
                                               # 在有公网 IP 的机器上启动中继服务器
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from mclink import __version__  # noqa: E402


def _parse_range(text: str) -> tuple[int, int]:
    try:
        a, b = text.split("-", 1)
        start, end = int(a), int(b)
    except ValueError:
        raise SystemExit(f"端口范围格式错误：{text}（示例：30000-30010）")
    if not (1 <= start <= end <= 65535):
        raise SystemExit(f"端口范围无效：{text}")
    return start, end


def main() -> None:
    parser = argparse.ArgumentParser(prog="mc_link", description="MC Link - 我的世界联机工具")
    parser.add_argument("--version", action="version", version=f"MC Link {__version__}")
    parser.add_argument("--port", type=int, default=8765, help="网页控制台端口（默认 8765）")
    parser.add_argument("--host", default="127.0.0.1", help="网页控制台监听地址（默认仅本机）")
    parser.add_argument("--data-dir", default=str(ROOT / "data"), help="数据目录（默认 ./data）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")

    sub = parser.add_subparsers(dest="cmd")
    p_relay = sub.add_parser("relay", help="启动中继服务器（部署在有公网 IP 的机器上）")
    p_relay.add_argument("--host", default="0.0.0.0", help="监听地址（默认 0.0.0.0）")
    p_relay.add_argument("--port", type=int, default=7000, help="控制端口（默认 7000）")
    p_relay.add_argument("--range", default="30000-30010", help="房间端口池（默认 30000-30010）")
    p_relay.add_argument("--public-host", default="", help="中继的公网 IP/域名，会显示给房主和朋友")

    args = parser.parse_args()

    if args.cmd == "relay":
        from mclink.relay import run_relay

        start, end = _parse_range(args.range)
        print(f"MC Link 中继服务器启动中：控制端口 {args.port}，房间端口池 {start}-{end}")
        run_relay(args.host, args.port, start, end, args.public_host)
        return

    from mclink.web import run_web

    run_web(Path(args.data_dir).resolve(), host=args.host, port=args.port, open_browser=not args.no_browser)


if __name__ == "__main__":
    main()
