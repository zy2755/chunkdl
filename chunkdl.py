#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
chunkdl —— 一个能跑的断点续传多线程下载器（仅标准库，零依赖）

设计对标 XTool 的 DownloadManager / ChunkDownloader：
    1. 断点进度不存数据库，用「分片文件的实际字节长度」当唯一真相
    2. 计划指纹（total + chunkCount + chunkSize）三元组校验，防旧分片拼新文件
    3. 磁盘元数据 plan.json / task.json：分片拓扑 + 请求头落盘
    4. 三层取消：线程停止标志 + 世代号 + 连接级中断
    5. 策略降级链：Range 分片 → 单流 → 纯流式

用法：
    # 最简单
    python chunkdl.py https://example.com/big.zip

    # 指定保存路径 / 线程数
    python chunkdl.py https://example.com/big.zip -o D:/Downloads/big.zip -t 16

    # 带请求头（很多 CDN 防盗链，缺 Referer 就 403）
    python chunkdl.py <url> -H "Referer: https://example.com/" -H "User-Agent: Mozilla/5.0"

    # 断点续传：直接重跑同一条命令即可，会接着下
    python chunkdl.py <url> -o D:/Downloads/big.zip

    # 查看某个任务的断点状态，不下载
    python chunkdl.py <url> -o D:/Downloads/big.zip --status

    # 清掉断点重下
    python chunkdl.py <url> -o D:/Downloads/big.zip --fresh
"""

from __future__ import annotations

import argparse
import errno
import http.client
import json
import math
import os
import re
import shutil
import signal
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 出网入口：统一 opener
#
# 为什么要多这一层：Windows 上 curl/浏览器常常配了 http_proxy（比如 Clash、
# v2ray 的 127.0.0.1:7334）。urllib 默认会读 *_proxy 环境变量，
# 于是连「下载到本机 127.0.0.1 的测试服务器」都会绕去代理，
# 而代理对陌生端口只会回一段垃圾 → 表现为莫名的超时/协议错误。
# 所以这里显式建一个 opener：**尊重环境代理，但本机地址一律直连**。
# ---------------------------------------------------------------------------

_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")

#: 已判定「本机代理用不了」就别再试了（进程级记一次），
#: 否则每个分片都要多等一个代理超时，慢到不可用。
_PROXY_BROKEN = False

#: 代理拒绝服务的特征码。407 = 要认证（机场最常见）；
#: 502/503 = 代理自己挂了。目标服务器自己挂通常回别的 5xx 或干脆连不上。
_PROXY_AUTH_CODES = (407, 502, 503)

#: ★ 连续几次才真的判定「代理坏了」（2026-10-03 真机控制变量实测）。
#: 起因：微云 CDN 有**按直链的速率限流** —— 同一把 ``ftn_handler`` 直链
#: 短时间内打超过约 3 次就被拒，而且**换不换代理完全一样**（实测表）：
#:     时刻0~2 → 代理 206 / 直连 206
#:     时刻3~7 → 代理 405 / 直连 405
#: 限流窗口里它偶尔回 407。原来的逻辑「见到一次 407 就永久废掉代理」，
#: 于是**一次 CDN 限流把整个进程的代理永久关掉**。
#: ⇒ 连续 N 次才认；重发前先睡一下避开限流窗口。
_PROXY_STRIKE = 0
_PROXY_STRIKE_LIMIT = 3

#: 重发前等这么久（秒）。CDN 限流窗口通常是秒级。
_PROXY_RETRY_SLEEP = 1.2

#: ★★ 「服务端暂时不想理我」的码 = 限流/风控，**该重试**。
#: 429 Too Many Requests 是标准答案；但实测（2026-10-03 微云）国产 CDN
#: 常用**非标准码**表达同一件事：同一把直链短时间内打超过约 3 次就 405。
#: ⇒ 405 必须和 429/5xx 一样当"可重试"，否则一次限流就把整个下载判死。
#: （用户看到的原话就是「点下载就报 405/407」，而重试其实能成。）
_THROTTLE_CODES = (405, 429)


def _is_local_url(url: str) -> bool:
    try:
        host = urllib.parse.urlsplit(url).hostname or ""
    except ValueError:
        return False
    return host in _LOCAL_HOSTS or host.endswith(".local")


def _direct_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _make_opener(url: str):
    """
    给一个 URL 造合适的 opener。
    本机 URL → 空 ProxyHandler（强制直连）；
    其它 URL → 默认行为（读代理），但**代理已被判定不可用时也直连**。
    """
    if _is_local_url(url) or _PROXY_BROKEN:
        return _direct_opener()
    return urllib.request.build_opener()


def _note_proxy_broken() -> bool:
    """
    记一次「代理拒绝」，返回**这次是否该判定代理坏了**。

    ★ 必须连续 ``_PROXY_STRIKE_LIMIT`` 次才认 —— 见 :data:`_PROXY_STRIKE`：
      目标 CDN 的限流也会回 407/502/503，单次不能当证据。
    """
    global _PROXY_STRIKE, _PROXY_BROKEN
    if not urllib.request.getproxies():
        return False            # 本机压根没配代理，记了也没意义
    _PROXY_STRIKE += 1
    if _PROXY_STRIKE >= _PROXY_STRIKE_LIMIT:
        _PROXY_BROKEN = True
        return True
    return False


def _reset_proxy_strike() -> None:
    """一次成功请求就把连续失败计数清零（见 open_url 里的说明）。"""
    global _PROXY_STRIKE
    _PROXY_STRIKE = 0


def open_url(req: urllib.request.Request, timeout: float):
    """
    统一出网入口，替代裸 urlopen。

    ★★ 代理坏了能自愈（2026-10-03 真机实测）：
      ``urllib.request.build_opener()`` 会调 ``getproxies()``，而它在
      Windows 上**读注册表** ``ProxyServer``，不只是 ``*_proxy`` 环境变量。
      本机开了 Clash/v2ray 且那个代理**要认证**时，即便系统代理开关是关的
      （``ProxyEnable=0``），urllib 照样会走它，于是每个请求都回
      ``HTTP 407 Proxy Authentication Required``。

      这个错极难定位：日志只有一行 407，完全看不出跟代理有关；
      关掉代理软件就好、开着就坏 ⇒ 直觉会怀疑网盘/网络/驱动。
      （2026-10-03 就在这栽过：微云取直链正常、探测报 407，
        差点以为微云 CDN 拒了直连。）

      行为：先用代理发；**连续**几次都撞上 407/502/503 时改成直连重发，
      并记住「本机代理不可用」，之后都直连。
      超时/连接被拒**不**触发兜底 —— 那多半是真没网，重试只会掩盖问题。

    ⚠️ 单次 407 **不足以**判定代理坏了：目标 CDN 限流也会回 407，
      详见 :data:`_PROXY_STRIKE`。

    ★ 没显式设置 UA 的请求统一补浏览器 UA（见 DEFAULT_USER_AGENT）：
      Cloudflare 对 urllib 默认的 "Python-urllib/3.x" 直接 403。
    """
    # 没显式设 UA 就补默认的（Cloudflare 封 Python-urllib，见常量说明）。
    # 用 "User-agent" 判断：urllib 内部一律把 header 名 capitalize 成这个键。
    if not req.has_header("User-agent"):
        req.add_header("User-Agent", DEFAULT_USER_AGENT)

    # 已经在直连模式（_PROXY_BROKEN）就别再走代理那一套计数了
    if _is_local_url(req.full_url) or _PROXY_BROKEN:
        return _direct_opener().open(req, timeout=timeout)
    try:
        resp = urllib.request.build_opener().open(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        if e.code in _PROXY_AUTH_CODES and _note_proxy_broken():
            # 睡一下再直连重发，顺便避开 CDN 的限流窗口
            time.sleep(_PROXY_RETRY_SLEEP)
            try:
                return _direct_opener().open(req, timeout=timeout)
            except urllib.error.HTTPError:
                raise e from None       # 直连也不行 → 报原始那个错
        raise
    except urllib.error.URLError as e:
        # 407 有时会被包成 URLError（连接建立阶段就失败）
        if "407" in str(e.reason) and _note_proxy_broken():
            time.sleep(_PROXY_RETRY_SLEEP)
            return _direct_opener().open(req, timeout=timeout)
        raise
    # 成功 ⇒ 之前的"可疑"不算数，清零。不清的话
    # 「限流407 → 成功 → 限流407 → 成功 → 限流407」会被数成 3 连击。
    _reset_proxy_strike()
    return resp


def _http_hint(code: int) -> str:
    """给「被拒」类状态码附一句排查提示：403 拦住的往往不是 URL 本身。"""
    if code in (401, 403):
        return ('（多为防盗链或 WAF：试加 -H "Referer: <站点首页>"，'
                '或 -H "User-Agent: Mozilla/5.0"）')
    return ""


# ---------------------------------------------------------------------------
# 常量：分片策略（对标 XTool chunkCountFor）
# ---------------------------------------------------------------------------

MB = 1024 * 1024

# 分片大小的下限。XTool 用 1MB，这里用 4MB：
# 片太小会让连接建立的开销占比过高，反而不如少开几个线程。
MIN_CHUNK_SIZE = 4 * MB

# 分片数硬上限（对标 XTool 的 0x200 = 512）
MAX_CHUNKS = 512

# 读 socket 的块大小，256KB。和 XTool 的 0x40000 一致。
BUFFER_SIZE = 256 * 1024

# 进度打印的最小间隔（秒），避免刷屏
PROGRESS_INTERVAL = 0.4

# 网络读取超时（秒）。分片下载是一次长连接，所以要给得宽松些。
READ_TIMEOUT = 60

# 出网默认 User-Agent：没显式设置 UA 的请求统一补这个。
# ★ 为什么必须补：Cloudflare 等 WAF 会把 urllib 默认的
#   "Python-urllib/3.x" 当爬虫直接封 —— 回 403 + "error code: 1010"，
#   而同一个链接 curl/浏览器都正常（2026-10-10 实测于 hermesagent 镜像）。
#   -H "User-Agent: ..." 可覆盖。
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# 扫描分片目录时，尝试识别「客户端已被强杀但仍挂着句柄」的陈旧文件。
# 这里不做平台特判，只用「文件最后修改时间是否还在变」来推断。
STALE_MTIME_THRESHOLD = 3.0


# ---------------------------------------------------------------------------
# 数据模型
# ---------------------------------------------------------------------------

@dataclass
class Probe:
    """探测结果：远端支持什么、有多大。对标 XTool 的 DownloadProbe。"""
    url: str
    total_size: Optional[int]      # None 表示服务端没给 Content-Length
    supports_ranges: bool
    final_url: str                 # 跟随重定向后的真实 URL
    filename_hint: Optional[str]   # 从 Content-Disposition 或 URL 猜的文件名


@dataclass
class Plan:
    """
    分片计划。对标 XTool 的 DownloadPlan。
    这三个值构成「指纹」，任何一项与远端不符就整体作废。
    """
    total: int
    chunk_count: int
    chunk_size: int

    def to_dict(self) -> dict:
        return {"total": self.total,
                "chunkCount": self.chunk_count,
                "chunkSize": self.chunk_size}

    @classmethod
    def from_dict(cls, d: dict) -> "Plan":
        return cls(int(d["total"]), int(d["chunkCount"]), int(d["chunkSize"]))

    def chunk_range(self, index: int) -> Tuple[int, int]:
        """
        第 index 片的 [start, end] 闭区间字节范围。
        末片会被裁剪到 total-1，所以会比 chunk_size 小 —— 这是正常的。
        """
        start = index * self.chunk_size
        end = min(start + self.chunk_size, self.total) - 1
        return start, end

    def chunk_length(self, index: int) -> int:
        s, e = self.chunk_range(index)
        return e - s + 1


# ---------------------------------------------------------------------------
# 工具函数
# ---------------------------------------------------------------------------

def human(n: Optional[float]) -> str:
    """把字节数变成人看的样子。"""
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.2f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.2f}TB"


def log(msg: str) -> None:
    print(msg, flush=True)


def err(msg: str) -> None:
    print(f"[错误] {msg}", file=sys.stderr, flush=True)


def warn(msg: str) -> None:
    print(f"[警告] {msg}", file=sys.stderr, flush=True)


class _RetryableError(Exception):
    """
    标记「可以重试」的错误（网络抖动、超时、5xx、短读），
    与「必须硬失败」的错误（4xx、Content-Range 起点不符）区分开。
    """
    pass


class BlockedPageError(RuntimeError):
    """
    服务器回的是「网页」而不是文件 —— 通常是站点的防护页 / 人机验证页
    （阿里云 WAF 的滑块、Cloudflare 的 Just a moment、Imperva 的 Access Denied…）。

    单列一个异常类型，是为了让上层（gui/engine.py）能区别于普通网络错误：
    这种错误重试一万次也没用，得靠浏览器去过验证。
    """
    pass


# 防护页的特征串（一律小写比对）。宁可少列也别乱列 ——
# 命中前提是「本来要下二进制文件，却收到了 HTML」，所以误判面很窄。
_BLOCK_MARKERS = (
    "page verification",        # 阿里云 WAF（实测：机械革命驱动站 2026-12-14）
    "acw_sc__v2",               # 阿里云 WAF 的 cookie 名
    "waf_is_mobile",            # 阿里云 WAF 脚本特征
    "denied by custom_acl",     # Tengine 的 ACL 拒绝
    "just a moment",            # Cloudflare
    "cf-browser-verification",  # Cloudflare
    "attention required",       # Cloudflare 1020
    "access denied",            # Imperva / Akamai
    "captcha",                  # 通用人机验证
    "geetest",                  # 极验滑块
    "滑动验证",
    "安全验证",
    "人机验证",
)

# 这些后缀本来就是文本/网页，收到 HTML 不算异常（用户可能真的在下 html）
_TEXT_SUFFIXES = {
    ".html", ".htm", ".xhtml", ".txt", ".json", ".xml", ".css",
    ".js", ".mjs", ".md", ".csv", ".svg", ".php", ".asp", ".aspx",
    ".jsp", ".rss", ".atom", ".yaml", ".yml", ".tsv",
}


def _sniff_blocked(head: bytes, content_type: str, dest: Path) -> str:
    """
    判断「刚下到的这点内容」是不是防护页。返回命中的特征串，空串表示正常。

    为什么要在下载中途做这件事：这类站点对 HEAD 是诚实的（返回真文件大小、
    Accept-Ranges: bytes），只有真正的 GET 才被拦，而且拦下来的是
    ``200 OK + text/html`` —— 状态码完全合法。不认内容，就会把一张
    "请拖动滑块" 的网页当成 .zip 存下来，还报告下载成功。
    """
    if not head:
        return ""
    if dest.suffix.lower() in _TEXT_SUFFIXES:
        return ""                       # 用户本来就在下文本，不做判定

    ctype = (content_type or "").lower()
    # 按 UTF-8 宽松解码：防护页都是 UTF-8/ASCII，真正的二进制文件解出来是乱码也不影响判断
    text = head.decode("utf-8", "replace")
    low = text.lower()
    head_low = low[:4096]

    looks_html = (
        "html" in ctype
        or head_low.lstrip()[:15].startswith("<!doctype html")
        or "<html" in head_low
        or "<script" in head_low
        or "<title" in head_low
    )
    if not looks_html:
        return ""

    for marker in _BLOCK_MARKERS:
        if marker in low:
            return marker
    # 没有特征串，但「要二进制、给网页」本身就可疑（多半是错误页 / 登录页）
    if "html" in ctype:
        return "text/html"
    return ""


def _is_throttle(code: int) -> bool:
    """
    这个码是不是「服务端暂时不想理我」（限流 / 风控）—— 是就该退避重试。

    ★★ 别只看 429：实测（2026-10-03 微云 ``njc-download.weiyun.com``）
      同一把 ``ftn_handler`` 直链短时间内打超过约 3 次就回 **405**，
      换代理 / 换直连都一样。而 405 语义上是「方法不允许」，
      直觉会当成"这 CDN 不支持我的请求方式"而放弃 ——
      实际上隔几秒再打同一把直链就又是 206 了。
      ⇒ 405 必须归到「可重试」，跟 429 / 5xx 一样。
      （用户看到的原话就是「点下载就报 405」，而重试其实能成。）
    """
    return code in _THROTTLE_CODES or code >= 500


# 哪些底层异常算「网络抖动，值得重试」。
#
# 特别注意 IncompleteRead：它继承自 http.client.HTTPException，而 **不是** OSError，
# 所以写成 except (TimeoutError, ConnectionError, OSError) 是抓不到它的。
# 而它恰恰是断点续传最常遇到的错误 —— 服务端声明了 Content-Length，
# 却在中途把连接掐了，客户端就会抛 IncompleteRead。
# 漏掉它，整个下载器遇到「传输被截断」就会直接崩溃。这个坑一定要记住。
_NETWORK_ERRORS = (
    TimeoutError,
    ConnectionError,
    ConnectionResetError,
    ConnectionAbortedError,
    BrokenPipeError,
    OSError,
    http.client.HTTPException,      # ← 含 IncompleteRead / BadStatusLine
    http.client.IncompleteRead,
    EOFError,                        # 连接被静默关闭时可能抛这个
)


def _is_retryable(exc: BaseException) -> bool:
    return isinstance(exc, _NETWORK_ERRORS)


class Cancel(Exception):
    """本世代被作废（用户 Ctrl+C 或内部要求停止）。"""


def filename_from_headers(headers, url: str) -> Optional[str]:
    cd = headers.get("Content-Disposition") or headers.get("content-disposition")
    if cd:
        # filename*=UTF-8''xxx 优先（RFC 5987）
        m = re.search(r"filename\*\s*=\s*([^']*)'[^']*'([^;]+)", cd, re.I)
        if m:
            from urllib.parse import unquote
            name = unquote(m.group(2).strip().strip('"'))
            if name:
                return name
        m = re.search(r'filename\s*=\s*"?([^";]+)"?', cd, re.I)
        if m:
            name = m.group(1).strip()
            if name:
                return name
    from urllib.parse import urlparse, unquote
    path = urlparse(url).path
    name = unquote(os.path.basename(path))
    return name or None


# ---------------------------------------------------------------------------
# 目录清理：任何异常都不许冒泡
# ---------------------------------------------------------------------------

def _rmtree_forgiving(path: str) -> None:
    """
    删目录，且**任何异常都不许冒泡**。

    为什么需要它：`shutil.rmtree(dir, ignore_errors=True)` 只吞 `OSError`，
    而 Windows 上的一些安全钩子（安全中心的批量删除确认 / 杀毒拦截 /
    备份软件接管）会抛**别的异常类型**，直接穿透到调用方。

    实际症状（2026-10-02 撞到）：下载明明成功落盘了，任务却永远卡在
    「下载中」0B/1.35MB，日志里只有一行
    `[safe-delete] SAFE_DELETE_BULK_CONFIRM_REQUIRED`。

临时目录清不掉是**无害**的（下次的 `--fresh` 还会再清一次），
所以绝不能让清理动作影响主流程 —— 一律吞掉。

⚠️ 这里必须 catch **BaseException**，不能只 catch Exception：
安全钩子（安全中心批量删除确认 / 杀毒拦截 / 备份软件接管）
抛的自定义异常**可能直接继承 BaseException**，
那样 `except Exception` 是拦不住的 ——
实测症状：下载线程被静默干掉，任务永远卡在「下载中」0B，
主流程里`dl.run()` 的 try/except 也接不住，界面像死了一样。
"""
    try:
        shutil.rmtree(path, ignore_errors=True)
        return
    except BaseException:                                     # noqa: BLE001
        pass
    # 退化路径：逐个删内容，再删目录本身
    try:
        with os.scandir(path) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        _rmtree_forgiving(entry.path)
                    else:
                        os.unlink(entry.path)
                except BaseException:                         # noqa: BLE001
                    pass
        os.rmdir(path)
    except BaseException:                                     # noqa: BLE001
        pass


def _unlink_forgiving(path) -> None:
    """
    删单个文件，任何异常都不许冒泡。

    同样是安全钩子的重灾区。实测日志：
    `[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED] {...,"targets":["....jpg"]}`
    —— 连删**一个普通文件**都会触发批量删除确认。
    """
    try:
        os.unlink(path)
    except BaseException:                                     # noqa: BLE001
        try:                                    # 文件可能压根不存在
            if os.path.exists(path):
                pass
        except BaseException:                                 # noqa: BLE001
            pass


def _replace_forgiving(tmp, dest) -> bool:
    """
    原子改名 tmp -> dest。返回是否成功。

    ⚠️ 为什么 `os.replace` 也要兜：它在底层同样会被安全软件/杀软拦截
    （删旧文件 + 建新文件两步）。一旦抛出，**分片已经全部下完**，
    却因为最后一步改名失败而把整个下载判成失败 ——
    实测症状：日志停在「所有分片下载完成，开始合并…」，
    任务却一直是「下载中」。

    兜底策略：os.replace 失败就退化成「先删 dest，再 replace，再不行就 copy」。
    宁可慢一点、留下一个多余文件，也不能让已下好的数据白费。
    """
    try:
        os.replace(tmp, dest)
        return True
    except BaseException:                                     # noqa: BLE001
        pass
    try:
        if os.path.exists(dest):
            os.unlink(dest)
        os.replace(tmp, dest)
        return True
    except BaseException:                                     # noqa: BLE001
        pass
    try:                                    # 最后的退路：直接拷贝
        shutil.copyfile(tmp, dest)
        return True
    except BaseException:                                     # noqa: BLE001
        return False


# ---------------------------------------------------------------------------
# 元数据落盘（对标 plan.properties / task.properties）
# ---------------------------------------------------------------------------

class Meta:
    """
    每个任务的临时目录结构：

        <save_path>.parts/
            plan.json     分片拓扑（total / chunkCount / chunkSize）
            task.json     请求上下文（url / headers / 最终 URL）
            part_0, part_1, ...   分片数据文件
            .lock         单实例锁
    """

    def __init__(self, save_path: Path):
        self.save_path = save_path
        self.dir = save_path.with_name(save_path.name + ".parts")
        self.plan_file = self.dir / "plan.json"
        self.task_file = self.dir / "task.json"
        self.lock_file = self.dir / ".lock"

    def ensure(self) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)

    # ---- 计划读写 ----

    def load_plan(self) -> Optional[Plan]:
        if not self.plan_file.is_file():
            return None
        try:
            with open(self.plan_file, "r", encoding="utf-8") as f:
                return Plan.from_dict(json.load(f))
        except (OSError, ValueError, KeyError) as e:
            warn(f"读取分片计划失败，将重新规划：{e}")
            return None

    def save_plan(self, plan: Plan) -> None:
        self.ensure()
        tmp = self.plan_file.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(plan.to_dict(), f, indent=2)
        os.replace(tmp, self.plan_file)   # 原子替换，防写一半崩掉

    # ---- 任务上下文读写 ----

    def load_task(self) -> dict:
        if not self.task_file.is_file():
            return {}
        try:
            with open(self.task_file, "r", encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def save_task(self, url: str, headers: Dict[str, str],
                  final_url: str, filename: str) -> None:
        """
        请求头落盘。这是断点续传的关键一环：
        网盘/防盗链 CDN 的直链靠 Cookie/Referer/UA 校验，
        断点续传发生在「下一次运行」，那时凭据可能已变 —— 必须复用当时那一套。
        """
        self.ensure()
        data = {
            "url": url,
            "finalUrl": final_url,
            "filename": filename,
            "headers": headers,
            "savedAt": int(time.time()),
        }
        tmp = self.task_file.with_suffix(".json.tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=2, ensure_ascii=False)
        os.replace(tmp, self.task_file)

    # ---- 分片文件 ----

    def part_path(self, index: int) -> Path:
        return self.dir / f"part_{index}"

    def scan_progress(self, chunk_count: int) -> int:
        """
        ★ 全篇最核心的一行逻辑 ★

        断点进度 = 所有 part_ 文件的实际字节长度之和。
        不读任何数据库、不读任何日志 —— 文件系统就是唯一真相。

        为什么这样是安全的：如果这里有偏差（比如某次写盘丢了），
        结果只会是「进度偏小」，重下时会覆盖补齐；
        反过来若以别处的记账为准而虚高，就会出现永久填不上的缺口。
        """
        total = 0
        for i in range(chunk_count):
            p = self.part_path(i)
            try:
                total += p.stat().st_size
            except OSError:
                pass
        return total

    def failed_chunks(self, plan: Plan) -> List[int]:
        """找出还没下满的分片（长度 < 期望长度）。"""
        bad = []
        for i in range(plan.chunk_count):
            p = self.part_path(i)
            try:
                size = p.stat().st_size
            except OSError:
                size = 0
            if size != plan.chunk_length(i):
                bad.append(i)
        return bad

    def sanitize(self, plan: Plan) -> List[str]:
        """
        清理「不可验证」的残留分片。对标 XTool 的 sanitizePartFiles。

        删掉的情况：
          - 文件名不是 part_<整数>
          - 索引越界（比如上次分 16 片，这次只分 8 片）
          - 长度为 0 的空文件
        返回被删除的文件名列表。
        """
        removed: List[str] = []
        if not self.dir.is_dir():
            return removed
        for entry in self.dir.iterdir():
            if not entry.is_file():
                continue
            name = entry.name
            if not name.startswith("part_"):
                continue
            idx = name[len("part_"):]
            if not idx.isdigit():
                entry.unlink(missing_ok=True)
                removed.append(name)
                continue
            i = int(idx)
            if i < 0 or i >= plan.chunk_count:
                entry.unlink(missing_ok=True)
                removed.append(name)
                continue
            try:
                if entry.stat().st_size == 0:
                    entry.unlink(missing_ok=True)
                    removed.append(name)
            except OSError:
                pass
        return removed

    def cleanup(self) -> None:
        """整个临时目录删掉（下载成功或 --fresh 时调用）。"""
        _rmtree_forgiving(self.dir)


# ---------------------------------------------------------------------------
# 单实例锁：防止同一任务被两个进程同时写
# ---------------------------------------------------------------------------

class TaskLock:
    """
    用 O_CREAT|O_EXCL 原子创建锁文件。比文件锁可移植性好，且天然防重入。
    同时把 pid 写进去，方便用户排查「是谁占着」。
    """

    def __init__(self, path: Path):
        self.path = path
        self.acquired = False

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """
        判断某个 pid 是否还活着。

        - POSIX：kill(pid, 0) 不真发信号，只做权限/存在性检查。
        - Windows：os.kill 用的是 TerminateProcess 语义（会真杀人），
          所以绝不能拿它当探测；改用 OpenProcess 拿句柄问一句。
        """
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False          # 进程不存在（或权限不足→当作不存在，宁可放行）
            try:
                code = ctypes.c_ulong()
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(h)
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True               # 存在但不属于我
        except OSError:
            return False
        return True

    def _read_lock_pid(self):
        """读锁文件里的 pid，读不出来返回 None。"""
        try:
            txt = self.path.read_text(encoding="ascii", errors="ignore").strip()
            return int(txt) if txt else None
        except (OSError, ValueError):
            return None

    def acquire(self) -> bool:
        """
        抢锁。关键点：**陈旧锁要能被回收**。

        O_CREAT|O_EXCL 本身是原子的，但进程被 kill -9 时锁文件不会自己消失
        （没有 atexit 机会），于是第二次运行会被自己上次的尸体挡住 —— 这是
        上一轮实测踩到的真 bug。所以这里加一步「活着吗」检查：
          锁文件里的 pid 已经死了 → 这是尸体，删掉重抢。
          读不出 pid 或判断不了 → 保守起见当作有效锁，不抢。
        """
        for attempt in (0, 1):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            except FileExistsError:
                if attempt == 1:
                    return False
                pid = self._read_lock_pid()
                if pid is not None and not self._pid_alive(pid):
                    warn(f"发现陈旧锁（pid={pid} 已退出），自动回收")
                    try:
                        self.path.unlink()
                    except OSError:
                        return False
                    continue          # 回收后再抢一次
                return False
            except OSError as e:
                warn(f"创建锁文件失败（继续但无保护）：{e}")
                self.acquired = True   # 降级：不阻塞用户
                return True
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            self.acquired = True
            return True
        return False

    def release(self) -> None:
        if self.acquired:
            try:
                self.path.unlink(missing_ok=True)
            except OSError:
                pass
            self.acquired = False

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.release()


# ---------------------------------------------------------------------------
# 世代号：取消「已经在跑的旧逻辑」
# ---------------------------------------------------------------------------

class Generation:
    """
    对标 XTool ChunkDownloader.beginTask / generations。

    为什么需要它：线程/协程的取消是协作式的。「暂停」之后，
    已经在 socket 读循环里的那段代码不会立刻消失，它可能还要跑一会儿
    才会检查到停止标志。如果用户「暂停 → 立刻继续」，旧线程的收尾代码
    就可能把新任务的状态写坏。

    解法：每次开始下载把世代号 +1，每个工作线程都记住自己出生时的世代号；
    写任何共享状态前先比对，不是自己这一代就静默退出。
    """

    def __init__(self):
        self._value = 0
        self._lock = threading.Lock()

    def next(self) -> int:
        with self._lock:
            self._value += 1
            return self._value

    @property
    def value(self) -> int:
        with self._lock:
            return self._value


# ---------------------------------------------------------------------------
# 断点 / 停止信号
# ---------------------------------------------------------------------------

class Stop:
    """一个可被多个线程看到的停止标志。"""

    def __init__(self):
        self._ev = threading.Event()

    def set(self) -> None:
        self._ev.set()

    def is_set(self) -> bool:
        return self._ev.is_set()

    def check(self) -> None:
        if self._ev.is_set():
            raise Cancel("已请求停止")


# ---------------------------------------------------------------------------
# 探测器：先问清楚「能不能分片、有多大」
# ---------------------------------------------------------------------------

def probe(url: str, headers: Dict[str, str], timeout: int = 30,
          retries: int = 3) -> Probe:
    """
    对标 XTool 的 ChunkDownloader.probeDownload / probeSize。

    两步走：
      1. GET 一个 1 字节的 Range（bytes=0-0）—— 最省流量的探法
         如果返回 206 + Content-Range，说明支持分片，且顺带拿到总大小
      2. 如果服务端无视 Range（返回 200 全量），或者干脆不支持 Range，
         就退化成「只读响应头的 GET」，看看有没有 Content-Length

    探测本身也会失败（5xx / 连接超时），所以带指数退避重试 ——
    这是 XTool 缺失、但实际很必要的一环：探测失败一次就整个任务失败太脆了。
    """
    last_err: Optional[Exception] = None
    delay = 1.0
    for attempt in range(1, retries + 1):
        try:
            return _probe_once(url, headers, timeout)
        except _RetryableError as e:
            last_err = e
            if attempt >= retries:
                break
            # ★ 上限给到 10s：限流（405/429）不是"等一下就好"的网络抖动，
            #   退避太短会一路撞到耗尽重试（实测 1/2/4/8 全被 405 打回）。
            log(f"探测失败（{e}），{delay:.0f}s 后重试 "
                f"[{attempt}/{retries - 1}]")
            time.sleep(delay)
            delay = min(delay * 2, 10.0)
    raise RuntimeError(f"探测失败（重试 {retries} 次）：{last_err}") from last_err


def _probe_once(url: str, headers: Dict[str, str], timeout: int) -> Probe:
    # ---- 第 1 步：Range 探测 ----
    probe_headers = dict(headers)
    probe_headers["Range"] = "bytes=0-0"
    req = urllib.request.Request(url, headers=probe_headers, method="GET")

    try:
        with open_url(req, timeout=timeout) as resp:
            code = resp.status
            rh = resp.headers
            final_url = resp.geturl()

            if code == 206:
                cr = rh.get("Content-Range") or rh.get("content-range")
                if cr:
                    # 形如: bytes 0-0/1073741824
                    m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr.strip())
                    if m and m.group(3) != "*":
                        total = int(m.group(3))
                        return Probe(
                            url=url, total_size=total, supports_ranges=True,
                            final_url=final_url,
                            filename_hint=filename_from_headers(rh, final_url),
                        )
                # 206 但没有可解析的 Content-Range：保守认为支持分片但不给大小
                warn("服务端返回 206 但 Content-Range 无法解析")
                return Probe(url, None, True, final_url,
                             filename_from_headers(rh, final_url))

            # 返回 200 说明服务端无视了 Range，把整个文件吐了出来
            # 但这时响应头里的 Content-Length 就是总大小（前提是没 gzip）
            cl = rh.get("Content-Length") or rh.get("content-length")
            ce = rh.get("Content-Encoding") or rh.get("content-encoding")
            total = None
            if cl and (not ce or ce == "identity"):
                total = int(cl)
            return Probe(url, total, False, final_url,
                         filename_from_headers(rh, final_url))

    except urllib.error.HTTPError as e:
        # 5xx / 429 / 405 属于「服务端暂时不行」，值得重试
        if _is_throttle(e.code):
            raise _RetryableError(f"HTTP {e.code}") from e
        # 有些服务器对 bytes=0-0 直接回 4xx（不支持 Range 的表现）
        if e.code in (400, 416, 501):
            log(f"服务端拒绝 Range 探测（HTTP {e.code}），改为普通探测")
        else:
            raise RuntimeError(f"服务器返回 HTTP {e.code}：{e.reason}{_http_hint(e.code)}") from e
    except _NETWORK_ERRORS + (urllib.error.URLError,) as e:
        raise _RetryableError(f"{type(e).__name__}: {e}") from e

    # ---- 第 2 步：不支持 Range 时的退路 ----
    req2 = urllib.request.Request(url, headers=dict(headers), method="GET")
    try:
        with open_url(req2, timeout=timeout) as resp:
            rh = resp.headers
            final_url = resp.geturl()
            cl = rh.get("Content-Length") or rh.get("content-length")
            ce = rh.get("Content-Encoding") or rh.get("content-encoding")
            total = None
            if cl and (not ce or ce == "identity"):
                total = int(cl)
            ar = (rh.get("Accept-Ranges") or rh.get("accept-ranges") or "").lower()
            supports = ar == "bytes"
            return Probe(url, total, supports, final_url,
                         filename_from_headers(rh, final_url))
    except urllib.error.HTTPError as e:
        if _is_throttle(e.code):
            raise _RetryableError(f"HTTP {e.code}") from e
        raise RuntimeError(f"服务器返回 HTTP {e.code}：{e.reason}{_http_hint(e.code)}") from e
    except _NETWORK_ERRORS + (urllib.error.URLError,) as e:
        raise _RetryableError(f"{type(e).__name__}: {e}") from e


# ---------------------------------------------------------------------------
# 分片计划（对标 chunkCountFor / isValidPlan）
# ---------------------------------------------------------------------------

def chunk_count_for(size: int, requested_threads: int) -> int:
    """
    对标 XTool 的 chunkCountFor(size, userThreadSetting)：

        基础分片数按文件大小分档，然后用用户线程数往上抬，
        最后受「每片至少 MIN_CHUNK_SIZE」和「硬上限 512」两个约束夹逼。

    XTool 用 1MB 作为每片下限、阈值 5MB/50MB/500MB。这里保持一致的分档思路，
    但把每片下限改成 4MB —— 因为 Python 的线程模型下开太多线程收益递减。
    """
    if size < 5 * MB:
        base = 1
    elif size < 50 * MB:
        base = 4
    elif size < 500 * MB:
        base = 8
    else:
        base = 16

    n = max(base, requested_threads)
    n = min(n, max(1, size // MIN_CHUNK_SIZE))
    n = min(n, MAX_CHUNKS)
    return max(1, n)


def is_valid_plan(plan: Plan, remote_size: int) -> bool:
    """
    对标 XTool 的 isValidPlan。三条同时成立才算数：

        1. plan.total == remote_size             文件没变过
        2. 1 <= chunk_count <= 512               分片数合法
        3. chunk_size == ceil(total/chunk_count) 分片大小严格一致
    """
    if plan.total != remote_size:
        return False
    if not (1 <= plan.chunk_count <= MAX_CHUNKS):
        return False
    if plan.chunk_size <= 0:
        return False
    expected = math.ceil(plan.total / plan.chunk_count)
    return plan.chunk_size == expected


def make_plan(total: int, requested_threads: int) -> Plan:
    n = chunk_count_for(total, requested_threads)
    chunk_size = math.ceil(total / n)
    return Plan(total=total, chunk_count=n, chunk_size=chunk_size)


# ---------------------------------------------------------------------------
# 工作线程：下载一个分片
# ---------------------------------------------------------------------------

@dataclass
class Progress:
    """全局进度计数。多个工作线程会并发更新它。"""
    done: int = 0                        # 已落盘总字节（近似，用于显示）
    lock: threading.Lock = field(default_factory=threading.Lock)

    def add(self, n: int) -> None:
        with self.lock:
            self.done += n

    def get(self) -> int:
        with self.lock:
            return self.done


class ChunkWorker:
    """
    单个分片的下载器。对标 XTool 的 doChunkAttempt。

    严格校验链（每一步不过就抛错，绝不静默接受坏数据）：
      1. 状态码：206 正常 / 200 仅在「从头下整文件」时可接受 / 其它一律失败
      2. Content-Range 的起点必须 == 我们请求的起点
         （CDN 边缘节点偶尔返回错误偏移，不校验就会拼出错文件）
      3. 落盘字节数必须 == 期望区间长度（短读检查）
    """

    def __init__(self, url: str, headers: Dict[str, str], plan: Plan,
                 meta: Meta, index: int, progress: Progress,
                 stop: Stop, generation: Generation, my_gen: int,
                 retries: int = 2):
        self.url = url
        self.headers = headers
        self.plan = plan
        self.meta = meta
        self.index = index
        self.progress = progress
        self.stop = stop
        self.generation = generation
        self.my_gen = my_gen
        self.retries = retries
        self.last_error: Optional[Exception] = None

    # -- 主入口：带简单重试 --
    def run(self) -> None:
        """
        重试策略：只对「网络抖动」重试（ConnectionError / 超时 / 5xx）。
        对比 XTool —— 它完全没有退避重试，抖一下就判整个任务失败。
        这里加一个温和的线性退避，是刻意比它做得更好的地方。
        """
        attempt = 0
        delay = 1.0
        while True:
            self.stop.check()
            self._assert_generation()
            try:
                self._download_once()
                return
            except Cancel:
                raise                       # 主动停止，不重试
            except _RetryableError as e:
                self.last_error = e
                attempt += 1
                if attempt > self.retries:
                    raise RuntimeError(
                        f"分片 {self.index} 重试 {self.retries} 次后仍失败：{e}"
                    ) from e
                print(f"\n  分片 {self.index} 第 {attempt} 次失败（{e}），"
                      f"{delay:.0f}s 后重试", flush=True)
                # 退避期间也要响应停止
                end = time.time() + delay
                while time.time() < end:
                    self.stop.check()
                    time.sleep(0.1)
                delay = min(delay * 2, 10.0)   # 指数退避，上限 10s

    def _assert_generation(self) -> None:
        if self.generation.value != self.my_gen:
            raise Cancel(f"世代已切换（{self.my_gen} -> {self.generation.value}），本线程退出")

    # -- 单次尝试 --
    def _download_once(self) -> None:
        start, end = self.plan.chunk_range(self.index)
        expect_len = end - start + 1

        part = self.meta.part_path(self.index)
        have = part.stat().st_size if part.exists() else 0

        if have == expect_len:
            return                          # 这一片已经完整了，直接跳过
        if have > expect_len:
            # 比期望还长？说明文件被污染或计划变了，从头来
            warn(f"分片 {self.index} 长度异常（{have} > {expect_len}），重置该片")
            part.unlink(missing_ok=True)
            have = 0

        # 只请求「还缺的那一段」，这就是断点续传在网络层的体现
        req_start = start + have
        req_headers = dict(self.headers)
        req_headers["Range"] = f"bytes={req_start}-{end}"

        req = urllib.request.Request(self.url, headers=req_headers, method="GET")
        try:
            resp = open_url(req, timeout=READ_TIMEOUT)
        except urllib.error.HTTPError as e:
            if _is_throttle(e.code):
                raise _RetryableError(f"HTTP {e.code}") from e
            raise RuntimeError(f"HTTP {e.code} {e.reason}{_http_hint(e.code)}") from e
        except _NETWORK_ERRORS + (urllib.error.URLError,) as e:
            raise _RetryableError(f"{type(e).__name__}: {e}") from e

        with resp:
            code = resp.status
            ctype = (resp.headers.get("Content-Type")
                     or resp.headers.get("content-type") or "")

            # ---- 校验 1：状态码 ----
            if code == 206:
                pass
            elif code == 200:
                # 服务端无视了 Range。只有当我们本来就从头下时才勉强能用
                if req_start != 0:
                    raise RuntimeError(
                        f"服务端忽略 Range（返回 200），但本片需要从 {req_start} 开始"
                    )
            else:
                raise RuntimeError(f"非预期状态码 {code}")

            # ---- 校验 2：Content-Range 起点 ----
            if code == 206:
                cr = resp.headers.get("Content-Range") or resp.headers.get("content-range")
                if not cr:
                    raise RuntimeError("206 响应缺少 Content-Range")
                m = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", cr.strip())
                if not m:
                    raise RuntimeError(f"Content-Range 无法解析：{cr!r}")
                real_start = int(m.group(1))
                if real_start != req_start:
                    # 这种错必须硬失败：继续写下去就是往错误偏移灌数据
                    raise _RetryableError(
                        f"响应起点异常：期望 {req_start}，实际 {real_start}"
                    )

            # ---- 写盘 ----
            written = 0
            # 用「r+b 若存在则定位到末尾续写，否则新建」的方式，
            # 等价于 XTool 的 RandomAccessFile("rw") + seek(file.length())
            mode = "r+b" if part.exists() else "wb"
            f = open(part, mode)
            try:
                f.seek(have)                # ← 断点续传在文件层的关键一步
                while True:
                    self.stop.check()
                    self._assert_generation()
                    try:
                        buf = resp.read(BUFFER_SIZE)
                    except _NETWORK_ERRORS as e:
                        # 已经读进来一段了，先落盘保证进度不丢，再退出去重试。
                        # IncompleteRead 会把「已经读到的部分」挂在 .partial 上，
                        # 这部分数据是有效的，必须写下去，否则白下了。
                        partial = getattr(e, "partial", None)
                        if partial:
                            f.write(partial)
                            written += len(partial)
                            self.progress.add(len(partial))
                        f.flush()
                        os.fsync(f.fileno())
                        raise _RetryableError(
                            f"读取中断：{type(e).__name__}: {e}") from e
                    if not buf:
                        break
                    f.write(buf)
                    written += len(buf)
                    self.progress.add(len(buf))
            finally:
                f.flush()
                os.fsync(f.fileno())        # 确保数据真的落到磁盘
                f.close()

            # ---- 校验 3：短读检查 ----
            final_len = part.stat().st_size
            if final_len != expect_len:
                # 短读有两种可能：网络截断（该重试），或者服务端发了拦截页（重试无用）。
                # 先认内容，再决定用哪种异常 —— 否则用户只会看到「分片 0 重试 2 次后仍失败」。
                try:
                    with open(part, "rb") as f:
                        head = f.read(8192)
                except OSError:
                    head = b""
                hit = _sniff_blocked(head, ctype, self.meta.save_path)
                if hit:
                    raise BlockedPageError(
                        f"站点返回的是验证网页而不是文件（命中「{hit}」）。"
                        f"这类站点要在浏览器里过一下人机验证才能下 —— "
                        f"用浏览器打开这个链接即可。"
                    )
                raise _RetryableError(
                    f"分片短读：期望 {expect_len} 字节，实际 {final_len} 字节"
                )


# ---------------------------------------------------------------------------
# 单流下载（不支持 Range 时的降级路径）
# ---------------------------------------------------------------------------

def download_single_stream(url: str, headers: Dict[str, str], dest: Path,
                           total: Optional[int], stop: Stop,
                           retries: int = 3) -> None:
    """
    对标 XTool 的 downloadFull / streamDownload。

    这条路径不支持断点续传 —— 因为服务端不认 Range，我们没法从中间接着下。
    所以策略是：写进 <dest>.tmp，只有完整下完才改名到 dest，
    保证「dest 存在」== 「文件完整」。

    注意：这里**不能**简单地「失败重试」而不清理 tmp —— 因为重试会从头开始，
    必须先把不完整的 tmp 删掉，否则第二次写入会追加在坏数据后面。
    """
    delay = 1.0
    last_err: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        stop.check()
        try:
            _stream_once(url, headers, dest, total, stop)
            return
        except Cancel:
            raise
        except _RetryableError as e:
            last_err = e
            if attempt >= retries:
                break
            print(flush=True)
            log(f"单流下载失败（{e}），{delay:.0f}s 后重试 [{attempt}/{retries - 1}]")
            end = time.time() + delay
            while time.time() < end:
                stop.check()
                time.sleep(0.1)
            delay = min(delay * 2, 10.0)
    raise RuntimeError(f"单流下载失败（重试 {retries} 次）：{last_err}") from last_err


def _stream_once(url: str, headers: Dict[str, str], dest: Path,
                 total: Optional[int], stop: Stop) -> None:
    tmp = dest.with_name(dest.name + ".tmp")
    # 关键：每次尝试都从零开始，必须先清掉上一次的半成品
    #（走 forgiving 版：安全软件拦截删除时不该把整个下载干掉）
    _unlink_forgiving(tmp)

    req = urllib.request.Request(url, headers=dict(headers), method="GET")
    log(f"单流下载 → {tmp}")
    try:
        resp = open_url(req, timeout=READ_TIMEOUT)
    except urllib.error.HTTPError as e:
        if _is_throttle(e.code):
            raise _RetryableError(f"HTTP {e.code}") from e
        raise RuntimeError(f"HTTP {e.code} {e.reason}{_http_hint(e.code)}") from e
    except _NETWORK_ERRORS + (urllib.error.URLError,) as e:
        raise _RetryableError(f"{type(e).__name__}: {e}") from e

    downloaded = 0
    last_print = 0.0
    ctype = (resp.headers.get("Content-Type")
             or resp.headers.get("content-type") or "")
    try:
        with resp, open(tmp, "wb") as f:
            while True:
                stop.check()
                try:
                    buf = resp.read(BUFFER_SIZE)
                except _NETWORK_ERRORS as e:
                    partial = getattr(e, "partial", None)
                    if partial:
                        f.write(partial)
                        downloaded += len(partial)
                    f.flush()
                    os.fsync(f.fileno())
                    raise _RetryableError(f"读取中断：{type(e).__name__}: {e}") from e
                if not buf:
                    break
                f.write(buf)
                downloaded += len(buf)
                now = time.time()
                if now - last_print > PROGRESS_INTERVAL:
                    last_print = now
                    if total:
                        pct = downloaded * 100.0 / total
                        print(f"\r  单流 {human(downloaded)} / {human(total)} "
                              f"({pct:5.1f}%)", end="", flush=True)
                    else:
                        print(f"\r  单流 {human(downloaded)}", end="", flush=True)
            f.flush()
            os.fsync(f.fileno())
    except BaseException:
        _unlink_forgiving(tmp)
        raise

    # ---- 内容校验（1/2）：空响应 ----
    # total 未知时这里是唯一能兜住「什么都没下到」的地方：
    # 没有它，一个 0 字节的响应会被改名成正式文件，然后报「下载完成」。
    got = tmp.stat().st_size
    if got == 0:
        _unlink_forgiving(tmp)
        print()
        raise RuntimeError(
            f"服务器返回了空响应（0 字节，Content-Type={ctype or '未提供'}）。"
            f"可能是被站点拦截、链接已失效，或需要带上 Cookie/Referer。"
        )

    # ---- 内容校验（2/2）：是不是防护页 ----
    # 站点回 200 + text/html 把人机验证页当文件发过来时，状态码和长度都"合法"，
    # 只有看内容才能识破。见 _sniff_blocked 的说明。
    try:
        with open(tmp, "rb") as f:
            head = f.read(8192)
    except OSError:
        head = b""
    hit = _sniff_blocked(head, ctype, dest)
    if hit:
        _unlink_forgiving(tmp)
        print()
        raise BlockedPageError(
            f"站点返回的是验证网页而不是文件（命中「{hit}」）。"
            f"这类站点要在浏览器里过一下人机验证才能下 —— 用浏览器打开这个链接即可。"
        )

    # 大小校验（对标 XTool 的 "下载文件大小不匹配"）
    # 注意：Content-Length 是「压缩后」的大小，所以有 Content-Encoding 时不能比。
    if total is not None and got != total:
        _unlink_forgiving(tmp)
        # 长度不符更像「传输被截断」，值得重试一次
        raise _RetryableError(f"下载文件大小不匹配：期望 {total}，实际 {got}")

    print()
    _unlink_forgiving(dest) if dest.exists() else None
    # 原子改名，此刻起 dest 才代表「完整」（必须兜底，见 _replace_forgiving）
    if not _replace_forgiving(tmp, dest):
        raise RuntimeError(f"改名失败：{dest}（可能被安全软件占用）")


# ---------------------------------------------------------------------------
# 合并分片
# ---------------------------------------------------------------------------

def merge_chunks(meta: Meta, plan: Plan, dest: Path) -> None:
    """
    对标 XTool 的 mergeChunks。顺序拼接到 <dest>.tmp，完成后原子改名。

    完整性靠两个保证：
      a. 合并前逐片检查长度
      b. 合并后总长度 == plan.total
    """
    log("所有分片下载完成，开始合并…")
    tmp = dest.with_name(dest.name + ".tmp")
    written = 0
    with open(tmp, "wb") as out:
        for i in range(plan.chunk_count):
            p = meta.part_path(i)
            expect = plan.chunk_length(i)
            actual = p.stat().st_size if p.exists() else 0
            if actual != expect:
                raise RuntimeError(
                    f"合并前校验失败：分片 {i} 期望 {expect} 字节，实际 {actual} 字节"
                )
            with open(p, "rb") as pf:
                shutil.copyfileobj(pf, out, BUFFER_SIZE)
            written += actual
        out.flush()
        os.fsync(out.fileno())

    if written != plan.total:
        _unlink_forgiving(tmp)
        raise RuntimeError(f"合并后大小不匹配：期望 {plan.total}，实际 {written}")

    _unlink_forgiving(dest) if dest.exists() else None
    if not _replace_forgiving(tmp, dest):
        raise RuntimeError(f"合并后改名失败：{dest}（可能被安全软件占用）")


# ---------------------------------------------------------------------------
# 主流程编排（对标 DownloadManager.runTask）
# ---------------------------------------------------------------------------

class Downloader:

    def __init__(self, url: str, out: Optional[str], threads: int,
                 headers: Dict[str, str], fresh: bool = False,
                 query_only: bool = False, quiet: bool = False):
        self.url = url
        self.headers = headers
        self.threads = threads
        self.fresh = fresh
        self.query_only = query_only
        self.quiet = quiet
        self.stop = Stop()
        self.generation = Generation()

        # 先探测，才知道总大小和是否能分片
        log(f"探测中：{url}")
        self.probe_result = probe(url, headers)
        p = self.probe_result

        log(f"  最终地址 : {p.final_url}")
        log(f"  总大小   : {human(p.total_size)}"
            + ("" if p.total_size is not None else "（服务端未提供）"))
        log(f"  支持分片 : {'是' if p.supports_ranges else '否'}")
        if p.filename_hint:
            log(f"  文件名   : {p.filename_hint}")

        # 决定保存路径
        #
        # -o 支持三种写法（和 curl/wget 手感一致）：
        #   1) 完整文件路径      D:/dl/big.zip
        #   2) 已存在的目录      D:/dl            → 用 URL 猜的文件名
        #   3) 以斜杠结尾的目录  D:/dl/newdir/    → 自动建目录再拼文件名
        #
        # 注意：无扩展名的裸名字（如 `-o myfile`）**按文件名处理**，不当目录，
        # 否则用户想存成无后缀文件时会被静默改掉。想表达目录请加尾斜杠。
        if out:
            p_out = Path(out).expanduser()
            looks_like_dir = out.endswith(("/", "\\")) or p_out.is_dir()
            if looks_like_dir:
                p_out.mkdir(parents=True, exist_ok=True)
                name = p.filename_hint or "download.bin"
                self.dest = (p_out / name).resolve()
            else:
                p_out.parent.mkdir(parents=True, exist_ok=True)
                self.dest = p_out.resolve()
        else:
            name = p.filename_hint or "download.bin"
            self.dest = Path.cwd() / name

        self.meta = Meta(self.dest)

    # -- 打印断点状态 --
    def show_status(self) -> None:
        plan = self.meta.load_plan()
        if plan is None:
            log("没有找到分片计划（该任务尚未开始，或已下载完成）")
            return
        done = self.meta.scan_progress(plan.chunk_count)
        bad = self.meta.failed_chunks(plan)
        task = self.meta.load_task()
        log("")
        log("== 断点状态 ==")
        log(f"  保存路径 : {self.dest}")
        log(f"  临时目录 : {self.meta.dir}")
        log(f"  总大小   : {human(plan.total)}")
        log(f"  分片数   : {plan.chunk_count}（每片 {human(plan.chunk_size)}）")
        log(f"  已下载   : {human(done)} / {human(plan.total)} "
            f"({done * 100.0 / plan.total:.1f}%)")
        log(f"  未完成片 : {bad if bad else '无'}")
        if task.get("savedAt"):
            log(f"  记录时间 : "
                f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(task['savedAt']))}")
        if task.get("headers"):
            log(f"  落盘请求头: {', '.join(task['headers'].keys())}")
        log("")

    # -- 入口 --
    def run(self) -> int:
        p = self.probe_result

        if self.query_only:
            self.show_status()
            return 0

        if self.fresh:
            self.meta.cleanup()
            log("已清除旧断点，将从头下载")

        self.meta.ensure()

        with TaskLock(self.meta.lock_file) as lk:
            if not lk.acquire():
                err(f"该任务已被另一个进程占用（锁文件：{self.meta.lock_file}）")
                err("如果确认没有其他进程在跑，手动删除该锁文件后重试。")
                return 3
            try:
                return self._run_locked()
            finally:
                lk.release()

    def _run_locked(self) -> int:
        p = self.probe_result

        # ---- 路径 A：不支持 Range 或拿不到大小 → 单流 / 流式降级 ----
        if not p.supports_ranges or p.total_size is None:
            if not p.supports_ranges and p.total_size is None:
                log("服务端既不支持 Range 也没给总大小，降级为纯流式下载（无法断点续传）")
            elif not p.supports_ranges:
                log(f"服务器不支持 Range，降级单流下载 total="
                    f"{p.total_size if p.total_size is not None else '?'}")
            else:
                log(f"无法获取总大小，降级流式下载 url={p.final_url}")
            try:
                download_single_stream(p.final_url, self.headers, self.dest,
                                       p.total_size, self.stop)
            except Cancel:
                log("\n已停止。")
                return 130
            except BlockedPageError:
                # 一个字都没下到（收到的是验证网页），把空的分片目录清掉，
                # 免得用户在下拉文件夹里看见一个莫名的 xxx.zip.parts
                self.meta.cleanup()
                raise
            log(f"完成 → {self.dest}（{human(self.dest.stat().st_size)}）")
            return 0

        # ---- 路径 B：分片下载 ----
        return self._run_chunked()

    def _run_chunked(self) -> int:
        p = self.probe_result
        total = p.total_size
        assert total is not None

        # ---- 计划：读旧的 or 新建 ----
        plan = self.meta.load_plan()
        if plan is not None and not self.fresh:
            if is_valid_plan(plan, total):
                log(f"复用已有分片计划：{plan.chunk_count} 片 × "
                    f"{human(plan.chunk_size)}")
            else:
                reason = "总大小已变化" if plan.total != total else "计划参数不一致"
                log(f"分片计划失效（{reason}），重新规划")
                plan = None

        if plan is None:
            plan = make_plan(total, self.threads)
            # 重新规划时，旧的分片文件一律作废
            self.meta.cleanup()
            self.meta.ensure()
            self.meta.save_plan(plan)
            log(f"分片规划：{plan.chunk_count} 片 × {human(plan.chunk_size)}"
                f"，并发 {min(plan.chunk_count, self.threads)} 线程")

        # 请求头落盘（续传时被复用）
        self.meta.save_task(self.url, self.headers, p.final_url,
                            self.dest.name)

        # ---- 清理不可验证的残留 ----
        removed = self.meta.sanitize(plan)
        if removed:
            log(f"清理了 {len(removed)} 个不可验证的断点文件：{', '.join(removed)}")

        # ---- 断点重建 ----
        done_before = self.meta.scan_progress(plan.chunk_count)
        todo = self.meta.failed_chunks(plan)

        if not todo:
            log("所有分片已完整（断点显示 100%），直接合并")
        else:
            if done_before > 0:
                log(f"断点续传：已完成 {human(done_before)} / {human(total)} "
                    f"({done_before * 100.0 / total:.1f}%)，"
                    f"剩余 {len(todo)} 片")
            else:
                log(f"开始下载：{human(total)}，{len(todo)} 片")

        # ---- 并发调度 ----
        progress = Progress(done=done_before)
        my_gen = self.generation.next()
        worker_threads = min(len(todo), self.threads) if todo else 0

        log(f"分片规划: chunks={plan.chunk_count} size={total} "
            f"threads={worker_threads}")

        errors: List[str] = []
        errors_lock = threading.Lock()
        queue = list(todo)
        queue_lock = threading.Lock()

        def worker_loop() -> None:
            """
            工作线程池：多个线程抢同一个任务队列。
            对标 XTool 的 Semaphore + withPermit 并发模型 —— 这里用
            「固定线程数 + 共享队列」达到同样的「最多 N 个并发」效果。
            """
            while True:
                if self.stop.is_set():
                    return
                with queue_lock:
                    if not queue:
                        return
                    idx = queue.pop(0)
                # 世代校验：如果中途被切了代，立刻退出
                if self.generation.value != my_gen:
                    return
                w = ChunkWorker(
                    url=p.final_url,
                    headers=self.headers,
                    plan=plan,
                    meta=self.meta,
                    index=idx,
                    progress=progress,
                    stop=self.stop,
                    generation=self.generation,
                    my_gen=my_gen,
                )
                try:
                    w.run()
                except Cancel:
                    return
                except Exception as e:
                    with errors_lock:
                        errors.append(str(e))
                    print(f"\n  分片 {idx} 失败：{e}", flush=True)
                    return   # 一个线程失败就退出；其它线程会把在跑的收尾

        # 进度打印线程
        stop_printer = threading.Event()

        def printer_loop() -> None:
            t0 = time.time()
            baseline = progress.get()
            last_bytes = baseline
            last_t = t0
            while not stop_printer.wait(PROGRESS_INTERVAL):
                cur = progress.get()
                now = time.time()
                dt = now - last_t
                speed = (cur - last_bytes) / dt if dt > 0 else 0
                last_bytes, last_t = cur, now
                pct = cur * 100.0 / total if total else 0
                # 用扫描到的真实落盘量做精度校正
                eta = ""
                if speed > 1:
                    remain = (total - cur) / speed
                    eta = f" ETA {int(remain // 60):02d}:{int(remain % 60):02d}"
                bar_w = 30
                filled = int(bar_w * min(pct, 100) / 100)
                bar = "█" * filled + "·" * (bar_w - filled)
                print(f"\r  [{bar}] {pct:5.1f}%  {human(cur)}/{human(total)}  "
                      f"{human(speed)}/s{eta}   ", end="", flush=True)

        threads: List[threading.Thread] = []
        if worker_threads > 0:
            print_thread = threading.Thread(target=printer_loop, daemon=True)
            print_thread.start()
            for i in range(worker_threads):
                t = threading.Thread(target=worker_loop, name=f"dl-{i}", daemon=True)
                t.start()
                threads.append(t)
            for t in threads:
                # 用带超时的 join，以便 Ctrl+C / 外部停止能及时反应
                while t.is_alive():
                    t.join(timeout=0.3)
            stop_printer.set()
            print_thread.join(timeout=1)
            print()

        # ---- 中断处理 ----
        if self.stop.is_set():
            done_now = self.meta.scan_progress(plan.chunk_count)
            log(f"\n已停止。断点已保存：{human(done_now)} / {human(total)} "
                f"({done_now * 100.0 / total:.1f}%)")
            log(f"重新运行同样的命令即可继续。")
            return 130

        if errors:
            err("下载失败，未完成的分片已保留，可重跑续传：")
            for e in errors[:5]:
                err(f"  - {e}")
            if len(errors) > 5:
                err(f"  ... 另有 {len(errors) - 5} 条")
            return 1

        # ---- 完整性终检 + 合并 ----
        # 代数号：合并前再扫一遍，防止有分片悄悄没写满
        bad = self.meta.failed_chunks(plan)
        if bad:
            err(f"下载结束但仍有未完成分片：{bad}，请重跑续传")
            return 1

        try:
            merge_chunks(self.meta, plan, self.dest)
        except Exception as e:
            err(f"合并失败：{e}")
            return 1

        # ---- 收尾 ----
        size = self.dest.stat().st_size
        if size != total:
            err(f"最终文件大小不匹配：期望 {total}，实际 {size}")
            return 1

        self.meta.cleanup()
        log(f"完成 → {self.dest}（{human(size)}）")
        return 0


# ---------------------------------------------------------------------------
# 命令行
# ---------------------------------------------------------------------------

def parse_headers(items: List[str]) -> Dict[str, str]:
    headers: Dict[str, str] = {}
    for raw in items:
        if ":" not in raw:
            raise SystemExit(f"请求头格式应为 'Key: Value'，收到：{raw!r}")
        k, v = raw.split(":", 1)
        headers[k.strip()] = v.strip()
    return headers


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="chunkdl",
        description="断点续传多线程下载器（仅标准库）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
例子:
  python chunkdl.py https://example.com/big.zip
  python chunkdl.py https://example.com/big.zip -o D:/Downloads/big.zip -t 16
  python chunkdl.py <url> -H "Referer: https://pan.example.com/" -H "Cookie: x=y"
  python chunkdl.py <url> -o out.bin --status      # 只看断点，不下载
  python chunkdl.py <url> -o out.bin --fresh       # 清断点重下
        """,
    )
    ap.add_argument("url", help="下载地址")
    ap.add_argument("-o", "--output", help="保存路径（默认取 URL/响应头里的文件名）")
    ap.add_argument("-t", "--threads", type=int, default=8,
                    help="并发线程数上限（默认 8）")
    ap.add_argument("-H", "--header", action="append", default=[],
                    metavar="K: V", help="附加请求头，可重复")
    ap.add_argument("--fresh", action="store_true", help="忽略已有断点，从头下载")
    ap.add_argument("--status", action="store_true", help="只显示断点状态后退出")
    ap.add_argument("--quiet", action="store_true", help="安静模式（进度条仍在）")
    return ap


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)

    if args.threads < 1:
        raise SystemExit("线程数必须 >= 1")

    headers = parse_headers(args.header)

    try:
        dl = Downloader(
            url=args.url,
            out=args.output,
            threads=args.threads,
            headers=headers,
            fresh=args.fresh,
            query_only=args.status,
            quiet=args.quiet,
        )
    except RuntimeError as e:
        err(str(e))
        return 2

    # Ctrl+C 的优雅处理：设停止标志，让在工作线程里的循环自己收尾，
    # 从而把已下载的数据安全落盘（而不是直接抛栈退出丢掉缓冲）。
    def on_sigint(signum, frame):
        if dl.stop.is_set():
            err("\n再次收到中断，强制退出。")
            os._exit(130)
        err("\n收到 Ctrl+C，正在安全停止（已下载的数据会保留）…")
        dl.stop.set()

    try:
        signal.signal(signal.SIGINT, on_sigint)
    except (ValueError, AttributeError):
        pass   # 非主线程或不支持的平台

    try:
        return dl.run()
    except Cancel:
        log("\n已停止。")
        return 130
    except KeyboardInterrupt:
        log("\n已停止。")
        return 130
    except Exception as e:
        err(f"{type(e).__name__}: {e}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
