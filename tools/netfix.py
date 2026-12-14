"""名前解決（DNS）の一時的な失敗に強くする。

公衆 Wi-Fi などで「Temporary failure in name resolution」がときどき起きると、
Worker・R2・Drive への通信が途中で落ちて publish 全体が止まってしまう。
import するだけで socket.getaddrinfo を差し替え、
  1) 一時的な失敗（EAI_AGAIN）なら少し待って何回かやり直す
  2) それでも引けなければ、前回うまく引けた IP アドレス（.cache/dns.json）でつなぐ
https の証明書の確認は名前のまま行うので、安全性は変わらない。
"""
from __future__ import annotations

import json
import os
import socket
import sys
import time
from pathlib import Path

_ROOT = Path(os.environ.get("SITE_ROOT") or Path(__file__).resolve().parent.parent)
_FILE = _ROOT / ".cache" / "dns.json"
_orig = socket.getaddrinfo
_WAITS = (1, 2, 4, 8, 15)   # 合計 30 秒まで待つ
_told: set = set()


def _load() -> dict:
    try:
        return json.loads(_FILE.read_text())
    except Exception:  # noqa: BLE001
        return {}


def _save(host: str, ips: list) -> None:
    try:
        d = _load()
        if d.get(host) == ips:
            return
        d[host] = ips
        _FILE.parent.mkdir(parents=True, exist_ok=True)
        _FILE.write_text(json.dumps(d, indent=0))
    except Exception:  # noqa: BLE001
        pass


def _is_ip(h) -> bool:
    try:
        socket.inet_pton(socket.AF_INET6 if ":" in str(h) else socket.AF_INET, str(h))
        return True
    except (OSError, ValueError):
        return False


def getaddrinfo(host, port, *a, **k):
    if not host or _is_ip(host) or host in ("localhost",):
        return _orig(host, port, *a, **k)
    last = None
    for i in range(len(_WAITS) + 1):
        try:
            res = _orig(host, port, *a, **k)
            ips = sorted({r[4][0] for r in res})
            if ips:
                _save(str(host), ips)
            return res
        except socket.gaierror as e:
            if e.errno != socket.EAI_AGAIN:
                raise
            last = e
            if i < len(_WAITS):
                if host not in _told:
                    print(f"  ※ {host} の名前を引けません（DNS の一時的な不調）。待ってやり直します…", file=sys.stderr, flush=True)
                    _told.add(host)
                time.sleep(_WAITS[i])
    for ip in _load().get(str(host), []):
        try:
            res = _orig(ip, port, *a, **k)
            print(f"  ※ {host} は前回の IP アドレス（{ip}）でつなぎます", file=sys.stderr, flush=True)
            return res
        except OSError:
            continue
    raise last


socket.getaddrinfo = getaddrinfo
