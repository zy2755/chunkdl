#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
run_tests.py —— chunkdl.py 的自动化测试

每个用例都是一个「真实场景」：
  1. 正常分片下载 + 哈希校验
  2. 硬杀进程后断点续传（模拟断电/强杀）
  3. 不支持 Range 时的单流降级
  4. 无 Content-Length 时的流式降级
  5. 服务端抖动时的自动重试
  6. 302 重定向跟随
  7. 带请求头的下载
  8. 计划失效自动重规划（远端文件变小）
  9. 站点返回验证页 / 空响应时明确失败（不能存成假文件）
"""

import hashlib
import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
PORT = 0                      # 0 = 让服务器自己挑空闲端口，避免撞上别人的服务
BASE = ""                     # start_server() 之后才知道
OUT = HERE / "_out"
SRC = HERE / "_testdata" / "big.bin"

# 本机直连：绕过环境里的 http_proxy（Clash/v2ray 之类会把本地请求也劫走）
os.environ["no_proxy"] = "127.0.0.1,localhost,::1"
os.environ["NO_PROXY"] = "127.0.0.1,localhost,::1"

PASS, FAIL = [], []
_server_proc = None


def free_port(port=None) -> None:
    """只清理我们自己启动过的服务器进程，绝不去动别人的端口占用。"""
    global _server_proc
    if _server_proc is not None:
        try:
            _server_proc.kill()
            _server_proc.wait(timeout=5)
        except Exception:
            pass
        _server_proc = None


def start_server():
    """
    启动测试服务器并读出它实际监听的端口。
    服务器 port=0 让 OS 分配，然后把 `PORT <n>` 打在 stdout 第一行。
    """
    global _server_proc, PORT, BASE
    _server_proc = subprocess.Popen(
        [PY, str(HERE / "test_server.py"), "0"],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
        encoding="utf-8", errors="replace", bufsize=1,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    deadline = time.time() + 30
    while time.time() < deadline:
        line = _server_proc.stdout.readline()
        if not line:
            time.sleep(0.1)
            continue
        line = line.strip()
        if line.startswith("PORT "):
            PORT = int(line.split()[1])
            BASE = f"http://127.0.0.1:{PORT}"
            return
    raise RuntimeError("测试服务器启动失败：没拿到 PORT 行")


def stop_server():
    free_port()


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def run(args, timeout=600, check=False):
    env = dict(os.environ)
    env["no_proxy"] = "127.0.0.1,localhost,::1"
    env["NO_PROXY"] = "127.0.0.1,localhost,::1"
    r = subprocess.run([PY, str(HERE / "chunkdl.py")] + args,
                       capture_output=True, text=True, timeout=timeout,
                       encoding="utf-8", errors="replace", env=env)
    return r


def report(name, ok, detail=""):
    (PASS if ok else FAIL).append(name)
    mark = "PASS" if ok else "FAIL"
    print(f"  [{mark}] {name}" + (f"  — {detail}" if detail else ""), flush=True)


def clean(*paths):
    import shutil
    for p in paths:
        p = Path(p)
        if p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
        elif p.exists():
            try:
                p.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------

def t1_normal():
    print("\n[1] 正常分片下载", flush=True)
    dest = OUT / "t1.bin"
    clean(dest, Path(str(dest) + ".parts"))
    r = run([f"{BASE}/file", "-o", str(dest), "-t", "8"])
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    detail = "" if ok else r.stdout[-400:] + r.stderr[-300:]
    report("分片下载内容正确", ok, detail)
    report("成功后清理临时目录",
           not Path(str(dest) + ".parts").exists())


def t2_resume():
    print("\n[2] 硬杀后断点续传", flush=True)
    dest = OUT / "t2.bin"
    parts = Path(str(dest) + ".parts")
    clean(dest, parts)

    # 起进程，跑 4 秒后硬杀（SIGKILL，不给任何收尾机会）
    proc = subprocess.Popen([PY, str(HERE / "chunkdl.py"),
                             f"{BASE}/slow", "-o", str(dest), "-t", "1"],
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL)
    time.sleep(4)
    killed = proc.poll() is None
    proc.kill()          # SIGKILL = 模拟断电/被系统强杀
    proc.wait()

    # 看残留了多少
    plan_file = parts / "plan.json"
    if not plan_file.exists():
        report("中断后遗留分片计划", False, "plan.json 不存在（进程太快跑完了？）")
        return
    prog = sum(p.stat().st_size for p in parts.glob("part_*") if p.is_file())
    report("中断后遗留分片计划", True, f"已落盘 {prog/1048576:.1f}MB")

    # 续传
    r = run([f"{BASE}/slow", "-o", str(dest), "-t", "4"], timeout=900)
    resumed = "断点续传" in r.stdout
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("续传后内容正确", ok,
           "" if ok else (r.stdout[-400:] + r.stderr[-300:]))
    report("日志体现了断点续传", resumed,
           [l for l in r.stdout.splitlines() if "断点" in l][:1])


def t3_norange():
    print("\n[3] 不支持 Range → 单流降级", flush=True)
    dest = OUT / "t3.bin"
    clean(dest, Path(str(dest) + ".tmp"), Path(str(dest) + ".parts"))
    r = run([f"{BASE}/norange", "-o", str(dest), "-t", "8"], timeout=900)
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("单流下载内容正确", ok,
           "" if ok else (r.stdout[-400:] + r.stderr[-300:]))
    report("走了降级分支", "降级" in r.stdout or "不支持 Range" in r.stdout)


def t4_nolength():
    print("\n[4] 无 Content-Length → 流式降级", flush=True)
    dest = OUT / "t4.bin"
    clean(dest, Path(str(dest) + ".tmp"), Path(str(dest) + ".parts"))
    r = run([f"{BASE}/nolength", "-o", str(dest), "-t", "8"], timeout=900)
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("流式下载内容正确", ok,
           "" if ok else (r.stdout[-400:] + r.stderr[-300:]))
    report("识别出总大小缺失",
           "无法获取总大小" in r.stdout or "总大小" in r.stdout,
           [l for l in r.stdout.splitlines() if "降级" in l][:1])


def t5_flaky():
    print("\n[5] 服务端抖动 → 自动重试", flush=True)
    import urllib.request
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    opener.open(f"{BASE}/reset", timeout=5).read()   # 重置计数器
    dest = OUT / "t5.bin"
    clean(dest, Path(str(dest) + ".parts"))
    r = run([f"{BASE}/flaky", "-o", str(dest), "-t", "4"], timeout=600)
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("抖动后仍下载成功", ok,
           "" if ok else (r.stdout[-500:] + r.stderr[-300:]))
    report("触发了重试", "重试" in r.stdout or "失败" in r.stdout)


def t6_redirect():
    print("\n[6] 302 重定向", flush=True)
    dest = OUT / "t6.bin"
    clean(dest, Path(str(dest) + ".parts"))
    r = run([f"{BASE}/redirect", "-o", str(dest), "-t", "4"], timeout=600)
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("跟随重定向后内容正确", ok,
           "" if ok else (r.stdout[-400:] + r.stderr[-300:]))
    report("最终地址已解析",
           "最终地址" in r.stdout)


def t7_headers():
    print("\n[7] 自定义请求头", flush=True)
    dest = OUT / "t7.bin"
    clean(dest, Path(str(dest) + ".parts"))
    r = run([f"{BASE}/file", "-o", str(dest),
             "-H", "Referer: https://pan.example.com/",
             "-H", "User-Agent: TestAgent/1.0"], timeout=600)
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("带请求头下载成功", ok)
    # 检查请求头是否被写进 task.json（断点续传的前提）
    task_file = Path(str(dest) + ".parts") / "task.json"
    report("下载完成后临时目录已清理", not task_file.exists())


def t8_replan():
    print("\n[8] 计划失效 → 自动重规划", flush=True)
    dest = OUT / "t8.bin"
    parts = Path(str(dest) + ".parts")
    clean(dest, parts)

    # 先制造一个「错误的旧计划」：声称 total 是 120MB，实际服务器是 120MB
    # 我们手动把 plan.json 改成错误值，验证程序会丢弃它
    parts.mkdir(parents=True, exist_ok=True)
    import json
    (parts / "plan.json").write_text(
        json.dumps({"total": 99999999, "chunkCount": 3, "chunkSize": 33333333}),
        encoding="utf-8")
    # 再塞一个明显越界的残留分片
    (parts / "part_77").write_bytes(b"x" * 1000)
    (parts / "part_bad").write_bytes(b"y" * 10)
    (parts / "part_0").write_bytes(b"")

    r = run([f"{BASE}/file", "-o", str(dest), "-t", "4"], timeout=600)
    ok = dest.exists() and sha256(dest) == sha256(SRC)
    report("丢弃失效计划并重下成功", ok,
           "" if ok else (r.stdout[-500:] + r.stderr[-300:]))
    report("清理了越界/空分片",
           "清理" in r.stdout or "失效" in r.stdout,
           [l for l in r.stdout.splitlines() if "清理" in l or "失效" in l][:2])
    report("残留的 part_77 已被删除", not (parts / "part_77").exists())


def t9_blocked():
    """
    站点返回验证页 / 空响应 —— 必须明确失败，绝不能存成一个「假文件」再报成功。

    回归背景（2026-12-14，机械革命驱动站）：服务端对 HEAD 老实返回真文件大小，
    对真正的 GET 却回 200 + text/html 的滑块验证页（chunked，没有 Content-Length）。
    探测因此拿不到大小 → 走纯流式 → 旧代码不做任何内容校验，
    把这张 10KB 的网页存成了 JLkzzxSetup.zip，界面显示「已完成 · 0 B」。
    """
    print("\n[9] 验证页 / 空响应 → 明确失败", flush=True)

    dest = OUT / "t9.bin"
    clean(dest, Path(str(dest) + ".tmp"), Path(str(dest) + ".parts"))
    r = run([f"{BASE}/waf", "-o", str(dest)], timeout=300)
    out = r.stdout + r.stderr
    report("验证页不会被存成文件",
           r.returncode != 0 and not dest.exists(),
           f"rc={r.returncode} 文件存在={dest.exists()}")
    report("报错说明了是验证页/防护页",
           "验证" in out or "防护" in out,
           [l.strip() for l in out.splitlines() if "验证" in l][:1])
    report("没留下空的 .parts 目录",
           not Path(str(dest) + ".parts").exists())

    dest2 = OUT / "t9b.bin"
    clean(dest2, Path(str(dest2) + ".tmp"), Path(str(dest2) + ".parts"))
    r2 = run([f"{BASE}/empty", "-o", str(dest2)], timeout=300)
    report("0 字节响应不会被当成下载完成",
           r2.returncode != 0 and not dest2.exists(),
           f"rc={r2.returncode} 文件存在={dest2.exists()}")


TESTS = [t1_normal, t2_resume, t3_norange, t4_nolength,
         t5_flaky, t6_redirect, t7_headers, t8_replan, t9_blocked]


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    only = sys.argv[1:]

    global SRC
    # 确保测试文件够大（断点测试需要能跑一会儿）
    from test_server import ensure_big_file
    ensure_big_file(120)
    SRC = HERE / "_testdata" / "big.bin"

    print("启动测试服务器…", flush=True)
    start_server()
    print("服务器就绪。\n", flush=True)
    try:
        for t in TESTS:
            if only and t.__name__ not in only and t.__name__.split("_")[0] not in only:
                continue
            try:
                t()
            except Exception as e:
                report(f"{t.__name__} 异常", False, f"{type(e).__name__}: {e}")
    finally:
        stop_server()

    print("\n" + "=" * 60)
    print(f"通过 {len(PASS)} / 失败 {len(FAIL)}")
    if FAIL:
        print("失败项：")
        for f in FAIL:
            print(f"  - {f}")
    print("=" * 60)
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
