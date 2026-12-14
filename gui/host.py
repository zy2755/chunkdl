# -*- coding: utf-8 -*-
"""
host.py —— 原生消息宿主（Native Messaging Host）。

Edge 加载扩展后，扩展用 chrome.runtime.sendNativeMessage 找到本进程，
通过「4 字节小端长度 + UTF-8 JSON」的报文跟它说话（Chrome 的官方协议，不是自创的）。

它干的事很少，这是故意的：
  收到 {cmd:add, items:[...]} → 追加进收件箱 → 界面没在跑就拉起来 → 回执。
真正的下载、命名、去重全在界面那边做，宿主只管搬运，这样出问题好定位。

注意：本进程是被 Edge 用 stdio 管道拉起来的，**绝对不要往 stdout 打日志**
（一个多余字符就会让报文长度错位，扩展那边报 "message port closed"）。
要留痕请用 ipc.host_log()。
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ipc  # noqa: E402

MAX_MESSAGE = 4 * 1024 * 1024        # 协议上限 4MB，超了直接拒，别把内存吃满


def _read_exact(stream, n: int) -> bytes:
    buf = b""
    while len(buf) < n:
        chunk = stream.read(n - len(buf))
        if not chunk:
            break
        buf += chunk
    return buf


def read_message(stream) -> dict | None:
    header = _read_exact(stream, 4)
    if len(header) < 4:
        return None
    length = int.from_bytes(header, "little")
    if length <= 0 or length > MAX_MESSAGE:
        raise ValueError(f"报文长度异常：{length}")
    body = _read_exact(stream, length)
    if len(body) < length:
        return None
    return json.loads(body.decode("utf-8"))


def write_message(stream, payload: dict) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    stream.write(len(data).to_bytes(4, "little"))
    stream.write(data)
    stream.flush()


# ---------------------------------------------------------------------------
# 命令处理
# ---------------------------------------------------------------------------

def _clean_items(raw) -> list[dict]:
    """把扩展递来的条目整理成收件箱里的 job 格式。"""
    if isinstance(raw, dict):
        raw = [raw]
    if not isinstance(raw, list):
        return []

    jobs: list[dict] = []
    for item in raw[:50]:                    # 一次最多 50 条，防止误触发刷屏
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            continue
        job = {
            "url": url[:4000],
            "filename": str(item.get("filename") or "")[:260],
            "referrer": str(item.get("referrer") or "")[:2000],
            "cookie": str(item.get("cookie") or "")[:16000],
            "user_agent": str(item.get("user_agent") or "")[:400],
            "mime": str(item.get("mime") or "")[:120],
            "from": "edge",
        }
        jobs.append(job)
    return jobs


def handle(msg: dict) -> dict:
    cmd = str(msg.get("cmd") or "").lower()

    if cmd == "ping":
        pid = ipc.running_pid()
        return {
            "ok": True, "v": ipc.HOST_VERSION, "host": ipc.HOST_NAME,
            "running": bool(pid), "pid": pid,
            "registered": ipc.is_registered(),
        }

    if cmd in ("add", "download"):
        jobs = _clean_items(msg.get("items") or msg.get("jobs") or msg.get("url"))
        if not jobs:
            return {"ok": False, "error": "没有可用的链接（只接 http/https）"}
        n = ipc.append_jobs(jobs)
        started, note = ipc.launch_app()
        ipc.host_log(f"add {n} job(s): {note}")
        return {
            "ok": True, "added": n, "running": bool(ipc.running_pid()),
            "launched": started, "note": note,
        }

    if cmd in ("open", "show"):
        started, note = ipc.launch_app()
        ipc.host_log(f"open: {note}")
        return {"ok": started, "note": note, "running": bool(ipc.running_pid())}

    if cmd == "status":
        pid = ipc.running_pid()
        return {
            "ok": True, "running": bool(pid), "pid": pid,
            "registered": ipc.is_registered(),
            "inbox": str(ipc.INBOX),
        }

    return {"ok": False, "error": f"未知命令：{cmd or '(空)'}"}


def main() -> int:
    stdin = getattr(sys.stdin, "buffer", None)
    stdout = getattr(sys.stdout, "buffer", None)
    if stdin is None or stdout is None:
        # pythonw 在没有有效 std 句柄时会这样 —— 说明启动器没把管道接上
        ipc.host_log("宿主启动失败：stdin/stdout 不可用（请用 host_launcher.bat 启动）")
        return 2

    while True:
        try:
            msg = read_message(stdin)
        except Exception as exc:                    # noqa: BLE001
            ipc.host_log(f"读报文失败：{exc}")
            try:
                write_message(stdout, {"ok": False, "error": f"报文解析失败：{exc}"})
            except Exception:
                pass
            return 1
        if msg is None:
            return 0
        try:
            reply = handle(msg if isinstance(msg, dict) else {})
        except Exception as exc:                    # noqa: BLE001
            ipc.host_log(f"处理失败：{type(exc).__name__}: {exc}")
            reply = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        try:
            write_message(stdout, reply)
        except Exception as exc:                    # noqa: BLE001
            ipc.host_log(f"回执失败：{exc}")
            return 1


if __name__ == "__main__":
    raise SystemExit(main())
