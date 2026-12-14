#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
test_server.py —— 本地测试服务器，用来验证 chunkdl.py

提供三种端点，覆盖真实世界的各种情况：
  /file           支持 Range 的普通静态文件（正常路径）
  /norange        不支持 Range（总是返回 200 全量）—— 测降级
  /nolength       不给 Content-Length（chunked 传输）—— 测流式降级
  /flaky          前 N 次请求故意断开 / 返回 500 —— 测重试与断点
  /slow           限速，方便中途 Ctrl+C 测断点续传
  /redirect       302 跳转到 /file —— 测重定向跟随
  /waf            返回「人机验证页」（200 + text/html，无 Content-Length）
                  —— 测防护页识别：这种响应绝不能算下载成功
  /empty          200 但响应体为空 —— 测空响应识别
"""

import os
import re
import sys
import time
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "_testdata")
os.makedirs(DATA_DIR, exist_ok=True)

BIG = os.path.join(DATA_DIR, "big.bin")

# /waf 用的验证页：结构照着阿里云 WAF 的滑块页抄，关键是含
# 「Page Verification」「acw_sc__v2」这些特征串，且看起来就是个网页
WAF_PAGE = """<!DOCTYPE html><html><head><meta charset="UTF-8">\
<title>Page Verification</title><meta name="viewport" content="width=device-width">\
<style>body{margin:0;background:#fff}</style><script type="text/javascript">\
void 0===window.console&&(console={log:function(){}}),\
window._waf_is_mobile=!1,function(i){return i}(1);\
function setCookie(){document.cookie="acw_sc__v2=abc123;path=/"}setCookie();\
</script></head><body><div class="captcha-wrap"><p>请拖动滑块完成验证</p>\
<div class="slider"></div></div></body></html>"""

# flaky 端点的计数器：前 3 次请求故意失败
_flaky_lock = threading.Lock()
_flaky_count = 0
FLAKY_FAIL_TIMES = 3


def ensure_big_file(size_mb=120):
    """
    造一个字节可验证的测试文件：第 i 字节 = i % 251
    已存在且不小于目标大小就保留（避免反复重建 120MB）。
    """
    path = BIG
    want = size_mb * 1024 * 1024
    if os.path.exists(path) and os.path.getsize(path) >= want:
        print(f"复用已有测试文件 {path} ({os.path.getsize(path)} 字节)")
        return
    print(f"生成测试文件 {path} ({size_mb}MB)...")
    chunk = bytes(range(251)) * (256 * 1024 // 251 + 1)
    with open(path, "wb") as f:
        written = 0
        while written < want:
            n = min(len(chunk), want - written)
            f.write(chunk[:n])
            written += n
    print("就绪。")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        # 静音，只保留错误
        pass

    # ---- 工具 ----

    def _parse_range(self):
        r = self.headers.get("Range")
        if not r:
            return None
        m = re.match(r"bytes=(\d*)-(\d*)", r.strip())
        if not m:
            return None
        s, e = m.group(1), m.group(2)
        start = int(s) if s else None
        end = int(e) if e else None
        return start, end

    def _send_file_range(self, path, force_no_range=False):
        size = os.path.getsize(path)
        rng = None if force_no_range else self._parse_range()

        if rng is None:
            # 全量
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            if not force_no_range:
                self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Disposition",
                             'attachment; filename="big.bin"')
            self.end_headers()
            with open(path, "rb") as f:
                while True:
                    buf = f.read(256 * 1024)
                    if not buf:
                        break
                    self.wfile.write(buf)
            return

        start, end = rng
        if start is None:
            # bytes=-500 → 最后 500 字节
            start = max(0, size - (end or 0))
            end = size - 1
        if end is None or end >= size:
            end = size - 1
        if start > end or start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        length = end - start + 1
        self.send_response(206)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        self.end_headers()
        with open(path, "rb") as f:
            f.seek(start)
            remaining = length
            while remaining > 0:
                buf = f.read(min(256 * 1024, remaining))
                if not buf:
                    break
                self.wfile.write(buf)
                remaining -= len(buf)

    # ---- 路由 ----

    def do_GET(self):
        global _flaky_count
        path = self.path.split("?")[0]

        if path == "/file":
            self._send_file_range(BIG)
            return

        if path == "/norange":
            # 无视 Range，永远返回 200 全量
            self._send_file_range(BIG, force_no_range=True)
            return

        if path == "/nolength":
            # 不给 Content-Length，用 chunked 编码
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            with open(BIG, "rb") as f:
                while True:
                    buf = f.read(64 * 1024)
                    if not buf:
                        break
                    self.wfile.write(b"%x\r\n" % len(buf) + buf + b"\r\n")
                    time.sleep(0.002)
            self.wfile.write(b"0\r\n\r\n")
            return

        if path == "/waf":
            # 复刻阿里云 WAF 的滑块验证页（机械革命驱动站 2026-12-14 实测形态）：
            # 200 + text/html + chunked、没有 Content-Length。
            # 状态码完全合法，只有看内容才知道这不是文件。
            body = WAF_PAGE.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            for i in range(0, len(body), 2048):
                piece = body[i:i + 2048]
                self.wfile.write(b"%x\r\n" % len(piece) + piece + b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            return

        if path == "/empty":
            # 200 + Content-Length: 0 —— 「什么都没下到」却被当成成功的那种情况
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/flaky":
            with _flaky_lock:
                _flaky_count += 1
                n = _flaky_count
            if n <= FLAKY_FAIL_TIMES:
                if n % 2 == 1:
                    # 模拟服务端临时故障：5xx
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.close_connection = True
                else:
                    # 模拟传输中途被掐断：
                    # 声明正确的 Content-Length，但只发一小部分就关掉 socket
                    size = os.path.getsize(BIG)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/octet-stream")
                    self.send_header("Content-Length", str(size))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    try:
                        with open(BIG, "rb") as f:
                            self.wfile.write(f.read(512 * 1024))
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        pass
                    self.close_connection = True
                    # 直接关掉底层 socket，让客户端读到 EOF
                    try:
                        self.connection.shutdown(2)
                    except OSError:
                        pass
                    self.connection.close()
                return
            self._send_file_range(BIG)
            return

        if path == "/slow":
            # 限速版 Range 服务器：每 64KB 睡 100ms ≈ 0.64MB/s（便于测试中断）
            size = os.path.getsize(BIG)
            rng = self._parse_range()
            if rng is None:
                start, end = 0, size - 1
                self.send_response(200)
            else:
                start, end = rng
                if start is None:
                    start, end = 0, size - 1
                if end is None or end >= size:
                    end = size - 1
                self.send_response(206)
                self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            length = end - start + 1
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(length))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            with open(BIG, "rb") as f:
                f.seek(start)
                remaining = length
                while remaining > 0:
                    buf = f.read(min(64 * 1024, remaining))
                    if not buf:
                        break
                    try:
                        self.wfile.write(buf)
                        self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError):
                        return
                    remaining -= len(buf)
                    time.sleep(0.1)
            return

        if path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/file")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if path == "/reset":
            with _flaky_lock:
                _flaky_count = 0
            body = b"reset ok"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_HEAD(self):
        if self.path.split("?")[0] in ("/file", "/flaky", "/slow", "/redirect"):
            size = os.path.getsize(BIG)
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Content-Length", str(size))
            self.send_header("Accept-Ranges", "bytes")
            self.end_headers()
            return
        self.send_response(404)
        self.send_header("Content-Length", "0")
        self.end_headers()


def serve(port=0):
    """
    port=0 → 让操作系统挑一个空闲端口（推荐，天然避开占用）。
    启动后把真实端口打到 stdout 第一行，格式 `PORT <n>`，方便外部脚本读取。
    """
    ensure_big_file()
    srv = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    real = srv.server_address[1]
    print(f"PORT {real}", flush=True)
    print(f"测试服务器已启动：http://127.0.0.1:{real}/", flush=True)
    print("端点：", flush=True)
    print(f"  /file      支持 Range（{os.path.getsize(BIG)} 字节）", flush=True)
    print("  /norange   不支持 Range", flush=True)
    print("  /nolength  无 Content-Length（chunked）", flush=True)
    print(f"  /flaky     前 {FLAKY_FAIL_TIMES} 次请求失败", flush=True)
    print("  /slow      限速约 0.64MB/s", flush=True)
    print("  /redirect  302 → /file", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    try:
        serve(port)
    except KeyboardInterrupt:
        print("\n关闭。")
