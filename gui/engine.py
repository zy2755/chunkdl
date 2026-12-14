# -*- coding: utf-8 -*-
"""
engine.py —— 把 chunkdl.py 这个命令行引擎，包成「界面能驱动」的任务对象。

设计要点（这几条决定了整个软件的脾气）：

1. **一行都不改 chunkdl.py。**
   引擎已经跑通了 18 条自动化测试，我不想去动它。界面需要的三样东西
   （日志、进度、停止）全部用「运行时替换模块属性」拿到。

2. **每个任务加载一份独立的引擎模块副本。**
   这是关键技巧。如果所有任务共用同一个 chunkdl 模块，那我替换进去的
   日志/进度回调就只有一个全局的 —— 两个任务同时下载时，A 的日志会跑到
   B 的窗口里，进度条也会互相污染。
   用 importlib 给每个任务加载一份独立实例（约 10ms 编译开销），
   彼此的全局变量天然隔离，patch 也就互不干扰。

3. **暂停 = 停止 + 保留断点，继续 = 用同样的参数再跑一遍。**
   引擎的断点续传只认「磁盘上的分片文件」，所以暂停不需要任何花招：
   发停止信号 → 引擎把已下数据 fsync 落盘 → 下次启动自动补齐缺口。

4. **UI 只读快照，不直接碰引擎对象。**
   界面线程每 250ms 调一次 tick()，拿到的都是普通数值，没有任何跨线程
   的控件操作 —— Tk 不是线程安全的，这条红线不能破。
"""

from __future__ import annotations

import importlib.util
import itertools
import os
import shutil
import sys
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import unquote, urlparse

def _engine_dir() -> Path:
    """
    找到 chunkdl.py 所在的目录。

    源码运行时它在 gui/ 的上一级（项目根）。
    但 PyInstaller 单文件打包后，模块被放进临时解压目录，`__file__` 的层级
    不再是 gui/engine.py，往上两级会跑到 %TEMP% 根去 —— 那里当然没有引擎。
    所以打包运行时要直接认 sys._MEIPASS（解压根目录，chunkdl.py 由
    --add-data 放在这里）。
    """
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base)
    return Path(__file__).resolve().parent.parent


ENGINE_DIR = _engine_dir()
ENGINE_FILE = ENGINE_DIR / "chunkdl.py"

# 任务状态机
QUEUED = "queued"
PROBING = "probing"        # 正在探测文件大小 / 是否支持分片
RUNNING = "running"
MERGING = "merging"        # 分片下完了，正在拼接
PAUSING = "pausing"        # 已请求暂停，等引擎收尾
PAUSED = "paused"
DONE = "done"
ERROR = "error"

ACTIVE_STATUSES = (PROBING, RUNNING, MERGING, PAUSING)

# 同一个链接在这段时间内再次出现，当成连点/手滑，直接跳过不再下一遍。
# 超过这个窗口就理解为「我还想再下一份」，照旧在后面加 (2)(3)。
# 想改行为只改这一个数：调小 = 更容易重复下载，调大 = 更容易被挡。
DEDUP_WINDOW = 120.0


# ---------------------------------------------------------------------------
# 数字格式化
# ---------------------------------------------------------------------------

def human(n: Optional[float]) -> str:
    """1536 → '1.5 KB'。和引擎里的口径保持一致。"""
    if n is None:
        return "—"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            if unit == "B":
                return f"{int(n)} B"
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def fmt_eta(sec: Optional[float]) -> str:
    if sec is None or sec <= 0 or sec > 86400 * 3:
        return "—"
    sec = int(sec)
    if sec < 60:
        return f"{sec} 秒"
    if sec < 3600:
        return f"{sec // 60}:{sec % 60:02d}"
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def guess_name_from_url(url: str) -> str:
    try:
        path = urlparse(url).path
        name = unquote(Path(path).name)
        return name or urlparse(url).hostname or "下载文件"
    except Exception:
        return "下载文件"


_BAD_CHARS = set('<>:"/\\|?*')


def safe_filename(name: str, fallback: str = "") -> str:
    r"""
    把浏览器给的文件名收拾成 Windows 能接受的样子。

    浏览器给的 item.filename 可能带子目录（比如 "图片/a.png"），我们先取最后一段；
    再把 \ / : * ? " < > | 和所有控制字符剔掉 —— 否则 open() 会直接抛错。
    """
    name = (name or "").strip().strip("\"'")
    base = name.replace("/", "\\").split("\\")[-1]
    base = "".join(ch for ch in base if ch not in _BAD_CHARS and ord(ch) >= 32)
    base = base.strip().rstrip(". ")          # Windows 不允许结尾的点和空格
    if not base:
        return fallback
    if len(base) > 150:                       # 留出 .parts 目录和 .tmp 后缀的余量
        stem, dot, ext = base.rpartition(".")
        if dot and len(ext) <= 12:
            base = stem[:150 - len(ext) - 1] + "." + ext
        else:
            base = base[:150]
    return base


def unique_path(folder: Path, name: str, taken=()) -> Path:
    """同名就加 (1)(2)：既不覆盖已经下好的文件，也不跟列表里的任务撞车。"""
    taken_set = {str(Path(p)) for p in taken}
    stem, dot, ext = name.rpartition(".")
    if not dot or len(ext) > 12:
        stem, ext = name, ""
    target = folder / name
    n = 1
    while target.exists() or str(target) in taken_set:
        n += 1
        target = folder / (f"{stem} ({n})" + (f".{ext}" if ext else ""))
    return target


# ---------------------------------------------------------------------------
# 日志/进度接收器：引擎 → 任务对象
# ---------------------------------------------------------------------------

class Sink:
    """挂在某个任务上的接收器。引擎的三类输出都会流到这里。"""

    def __init__(self, task: "Task"):
        self.task = task

    def log(self, line: str) -> None:
        self.task.push_log(line)

    def err(self, line: str) -> None:
        self.task.error = line.strip()
        self.task.push_log(line)

    def progress(self, n: int) -> None:
        with self.task.lock:
            self.task.done += n

    def engine_print(self, *args, sep: str = " ", end: str = "\n", file=None, flush=False):
        """
        替换引擎模块里的 print。

        引擎自己会往 stdout 刷进度条（\\r + 方块字符）。界面里进度是画出来的，
        那串东西必须丢掉，否则日志面板会被刷屏。
        但「分片 3 第 1 次失败，2s 后重试」这类 print 是有效信息，要留下。
        """
        text = sep.join(str(a) for a in args)
        if "\r" in text:
            text = text.split("\r")[-1]
            if "█" in text or "·" in text:
                return
        text = text.strip()
        if text:
            self.log(text)


_engine_seq = itertools.count(1)


def load_engine(sink: Sink):
    """
    加载一份独立的 chunkdl 模块副本，并把它的输出接到 sink 上。

    为什么每次都要重新加载：见文件头第 2 条。
    """
    if not ENGINE_FILE.exists():
        raise RuntimeError(f"找不到下载引擎：{ENGINE_FILE}")

    name = f"_chunkdl_task_{next(_engine_seq)}"
    spec = importlib.util.spec_from_file_location(name, ENGINE_FILE)
    if spec is None or spec.loader is None:
        raise RuntimeError("下载引擎加载失败")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)

    def writer(prefix: str = ""):
        def _write(msg):
            for line in str(msg).splitlines() or [""]:
                sink.log(prefix + line)
        return _write

    mod.log = writer()
    mod.warn = writer("[提示] ")
    mod.err = lambda msg: sink.err(str(msg))
    mod.print = sink.engine_print          # 模块级同名变量会遮蔽内置 print

    # 进度：引擎每写进 256KB 就调一次 Progress.add
    base_progress = mod.Progress

    class _UiProgress(base_progress):     # type: ignore[misc,valid-type]
        def add(self, n):                 # noqa: D102
            base_progress.add(self, n)
            if n:
                sink.progress(n)

    _UiProgress.__name__ = "Progress"
    _UiProgress.__qualname__ = "Progress"
    mod.Progress = _UiProgress
    return mod


# ---------------------------------------------------------------------------
# 任务
# ---------------------------------------------------------------------------

@dataclass
class Task:
    id: str
    url: str
    out_dir: str
    threads: int = 8
    headers: dict = field(default_factory=dict)
    title: str = ""
    path: str = ""
    status: str = QUEUED
    total: int = 0
    done: int = 0
    speed: float = 0.0
    error: str = ""
    single_stream: bool = False
    blocked: bool = False          # 站点返回验证页（需要浏览器过验证）
    added_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    # 以下是运行时字段，不落盘
    lock: Any = field(default_factory=threading.RLock, repr=False)
    logs: deque = field(default_factory=lambda: deque(maxlen=500), repr=False)
    dl: Any = field(default=None, repr=False)
    stop_requested: bool = field(default=False, repr=False)
    removed: bool = field(default=False, repr=False)
    _last_done: int = field(default=0, repr=False)
    _last_t: float = field(default=0.0, repr=False)

    # -- 派生量 --
    @property
    def pct(self) -> float:
        if self.total <= 0:
            return 0.0
        return max(0.0, min(100.0, self.done * 100.0 / self.total))

    @property
    def eta(self) -> Optional[float]:
        if self.status in (DONE,):
            return 0.0
        if self.total <= 0 or self.speed <= 1024:
            return None
        remain = max(0, self.total - self.done)
        return remain / self.speed

    @property
    def name(self) -> str:
        if self.path:
            return Path(self.path).name
        return self.title or guess_name_from_url(self.url)

    @property
    def ext(self) -> str:
        suffix = Path(self.name).suffix.lstrip(".").upper()
        return (suffix[:4] or "FILE")

    # -- 日志 --
    def push_log(self, line: str) -> None:
        line = (line or "").rstrip()
        if not line:
            return
        with self.lock:
            stamp = time.strftime("%H:%M:%S")
            self.logs.append(f"{stamp}  {line}")

    def set_status(self, status: str) -> None:
        with self.lock:
            self.status = status

    # -- 落盘 --
    def to_dict(self) -> dict:
        return {
            "id": self.id, "url": self.url, "out_dir": self.out_dir,
            "threads": self.threads, "headers": self.headers,
            "title": self.title, "path": self.path, "status": self.status,
            "total": self.total, "done": self.done, "error": self.error,
            "blocked": self.blocked,
            "added_at": self.added_at, "finished_at": self.finished_at,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Task":
        status = d.get("status") or QUEUED
        # 上次是「下载中」说明进程被关掉了：降级为暂停，等他点继续
        if status in ACTIVE_STATUSES:
            status = PAUSED
        return cls(
            id=d.get("id") or uuid.uuid4().hex[:12],
            url=d["url"],
            out_dir=d.get("out_dir") or "",
            threads=int(d.get("threads") or 8),
            headers=d.get("headers") or {},
            title=d.get("title") or "",
            path=d.get("path") or "",
            status=status,
            total=int(d.get("total") or 0),
            done=int(d.get("done") or 0),
            error=d.get("error") or "",
            blocked=bool(d.get("blocked")),
            added_at=float(d.get("added_at") or time.time()),
            finished_at=float(d.get("finished_at") or 0),
        )


# ---------------------------------------------------------------------------
# 任务管理器
# ---------------------------------------------------------------------------

class TaskManager:
    """负责调度、线程、状态流转，以及把状态变化通知给界面。"""

    def __init__(self, store, on_change: Optional[Callable[[], None]] = None):
        self.store = store
        self.settings: dict = store.settings
        self.tasks: list[Task] = [Task.from_dict(d) for d in store.tasks]
        self.on_change = on_change or (lambda: None)
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.RLock()
        self._dirty = False
        self._save_at = 0.0

    # -- 增删 --
    def recent_duplicate(self, url: str) -> Optional[Task]:
        """
        刚才是不是已经把这个链接下完了（文件还在）？

        三个条件缺一不可，少一个都会误伤：
          · 同一个 URL
          · 状态 DONE —— 失败/暂停的任务不算，那种情况本来就该让它重来
          · 文件真的存在于磁盘上 —— 用户删了文件就是想重下，不能挡
        再加一个时间窗：只有 DEDUP_WINDOW 秒内完成的才算「刚下过」。
        """
        now = time.time()
        newest: Optional[Task] = None
        for t in self.tasks:
            if t.url != url or t.status != DONE:
                continue
            if not t.path:
                continue
            try:
                if not Path(t.path).exists():
                    continue
            except OSError:
                continue
            stamp = t.finished_at or t.added_at
            if now - stamp > DEDUP_WINDOW:
                continue
            if newest is None or stamp > (newest.finished_at or newest.added_at):
                newest = t
        return newest

    def add(self, urls: list[str], out_dir: Optional[str] = None) -> tuple[list[Task], list[str]]:
        """批量添加。返回 (新增的任务, 被跳过的 URL 说明)。"""
        added: list[Task] = []
        skipped: list[str] = []
        target_dir = out_dir or self.settings.get("out_dir") or str(Path.home() / "Downloads")
        # 关键：先把目录建出来。
        # 引擎判断 -o 是"目录"还是"文件名"的依据之一是「这个路径是不是已存在的目录」，
        # 目录不存在时它会当成文件名 —— 结果就是文件被存成 <目录名> 这个文件，
        # 而且两个任务会落到同一个路径上抢同一把锁。界面层必须保证目录已存在。
        try:
            Path(target_dir).expanduser().mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        with self._lock:
            for raw in urls:
                url = (raw or "").strip().strip('"\'')
                if not url:
                    continue
                if not url.lower().startswith(("http://", "https://")):
                    skipped.append(f"{url[:60]}（不是 http/https 链接）")
                    continue
                if any(t.url == url and t.status in ACTIVE_STATUSES + (QUEUED,) for t in self.tasks):
                    skipped.append(f"{url[:60]}（已在列表里）")
                    continue
                dup = self.recent_duplicate(url)
                if dup is not None:
                    skipped.append(f"{Path(dup.path).name}（刚下过，没重复下载）")
                    continue
                task = Task(
                    id=uuid.uuid4().hex[:12],
                    url=url,
                    out_dir=target_dir,
                    threads=int(self.settings.get("threads", 8)),
                    title=guess_name_from_url(url),
                )
                self.tasks.append(task)
                added.append(task)
            if added:
                self._mark_dirty()
        if added:
            self.on_change()
            self.tick()
        return added, skipped

    def add_job(self, job: dict) -> tuple[Optional[Task], str]:
        """
        浏览器扩展送来的任务入队。返回 (任务, 跳过原因)。

        和 add() 的差别有三点，每一点都是踩过才知道的：
          1) 用扩展建议的文件名。浏览器已经按 Content-Disposition 猜过一遍了，
             比我们从 URL 末尾猜准得多（尤其是 download?id=123 这种）。
          2) 带上 Referer / Cookie / UA。少任何一个，防盗链的 CDN 就直接 403 ——
             这是「扩展接管了但下载失败」最常见的原因。
          3) out 传的是**完整文件路径**而不是目录。引擎看到路径不是已有目录时，
             会把它当文件名，这样浏览器给的名字才真正生效。
        """
        url = str(job.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            return None, "不是 http/https 链接"

        with self._lock:
            for t in self.tasks:
                if t.url == url and t.status in ACTIVE_STATUSES + (QUEUED,):
                    return None, "已在列表里"

            # 刚下完、文件还在 → 当成连点，别白耗一遍流量。
            # 超过 DEDUP_WINDOW 的重复请求不在这里挡，交给下面的 unique_path 加 (2)。
            dup = self.recent_duplicate(url)
            if dup is not None:
                return None, f"刚下过 {Path(dup.path).name}，没有重复下载"

            folder = Path(self.settings.get("out_dir")
                          or str(Path.home() / "Downloads")).expanduser()
            try:
                folder.mkdir(parents=True, exist_ok=True)
            except Exception:
                pass

            name = safe_filename(job.get("filename") or "",
                                 guess_name_from_url(url))
            # 只有「还没结束」的任务才占地名。已 DONE / ERROR 的不算：
            # 它们到底占不占这个名字，由 unique_path 里的 target.exists() 判断 ——
            # 文件还在就自动加 (2)，文件已经被用户删了就该用回原名。
            # （漏掉这条的后果：删了文件重下，变成 xxx (2).zip，越删号越大）
            taken = [t.out_dir for t in self.tasks
                     if t.out_dir and t.status not in (DONE, ERROR)]
            dest = unique_path(folder, name, taken)

            headers: dict[str, str] = {}
            if job.get("referrer"):
                headers["Referer"] = str(job["referrer"])
            if job.get("cookie"):
                headers["Cookie"] = str(job["cookie"])
            if job.get("user_agent"):
                headers["User-Agent"] = str(job["user_agent"])

            task = Task(
                id=uuid.uuid4().hex[:12],
                url=url,
                out_dir=str(dest),
                threads=int(self.settings.get("threads", 8)),
                headers=headers,
                title=dest.name,
            )
            self.tasks.append(task)
            self._mark_dirty()

        self.on_change()
        self.tick()
        return task, ""

    def remove(self, task: Task, delete_parts: bool = False) -> None:
        task.removed = True
        task.stop_requested = True
        if task.dl is not None:
            try:
                task.dl.stop.set()
            except Exception:
                pass
        with self._lock:
            self.tasks = [t for t in self.tasks if t.id != task.id]
            self._threads.pop(task.id, None)
        if delete_parts and task.path:
            parts = Path(str(task.path) + ".parts")
            if parts.exists():
                shutil.rmtree(str(parts), ignore_errors=True)
        self._mark_dirty()
        self.on_change()

    # -- 控制 --
    def pause(self, task: Task) -> None:
        if task.status in (QUEUED, PAUSED, DONE, ERROR):
            # 还没开始（排队中）→ 直接标记暂停，不用惊动引擎；
            # 已经停在 PAUSED 的再点暂停没有意义
            if task.status == QUEUED:
                task.stop_requested = True
                task.set_status(PAUSED)
                self._mark_dirty()
                self.on_change()
            return
        task.stop_requested = True
        if task.dl is not None:
            try:
                task.dl.stop.set()
            except Exception:
                pass
        # 探测阶段 dl 还没建好也要标 PAUSING，构造完成后会立刻收到停止信号
        task.set_status(PAUSING)
        self.on_change()

    def resume(self, task: Task) -> None:
        if task.status in ACTIVE_STATUSES:
            return
        task.stop_requested = False
        task.error = ""
        task.set_status(QUEUED)
        self._mark_dirty()
        self.on_change()
        self.tick()

    def retry(self, task: Task) -> None:
        # 失败重试 = 保留断点再跑一遍，引擎会自己补齐缺的分片
        self.resume(task)

    # -- 调度 --
    def tick(self) -> None:
        """
        界面每 250ms 调一次。这里同时做三件事：算速度、判合并、开新任务。

        用「轮询」而不是「事件回调」是有意的：
        轮询在空转时几乎不耗 CPU（就是几个加法），而事件回调要维护一套队列，
        还得处理 Tk 的线程安全问题。载量这么大点儿，轮询划算得多。
        """
        now = time.time()
        with self._lock:
            active = [t for t in self.tasks if t.status in ACTIVE_STATUSES]

            for t in active:
                with t.lock:
                    if t._last_t and t.done >= t._last_done:
                        dt = now - t._last_t
                        if dt > 0.05:
                            inst = (t.done - t._last_done) / dt
                            # 指数平滑：瞬时速度抖动很大，直接显示会像心电图
                            t.speed = inst if t.speed <= 0 else t.speed * 0.55 + inst * 0.45
                    t._last_done = t.done
                    t._last_t = now

            # 单流降级没有进度回调，只能靠「临时文件有多大」来兜底
            for t in active:
                if t.single_stream and t.path and t.status == RUNNING:
                    try:
                        size = os.path.getsize(t.path + ".tmp")
                        with t.lock:
                            t.done = size
                    except OSError:
                        pass

            # 分片都下完了，引擎正在拼文件 —— 这个阶段没有进度回调
            for t in self.tasks:
                if t.status == RUNNING and t.total and t.done >= t.total:
                    t.set_status(MERGING)
                    t.speed = 0.0

            running = [t for t in self.tasks if t.status in ACTIVE_STATUSES]
            limit = max(1, int(self.settings.get("max_concurrent", 2) or 1))
            for t in list(self.tasks):
                if len(running) >= limit:
                    break
                if t.status == QUEUED and not t.removed:
                    self._start(t)
                    running.append(t)

            # 配置/任务列表的落盘做个节流，别每个 tick 都写盘
            if self._dirty and now - self._save_at > 2.0:
                self._flush()

    def total_speed(self) -> float:
        return sum(t.speed for t in self.tasks if t.status == RUNNING)

    def active_count(self) -> int:
        return sum(1 for t in self.tasks if t.status in ACTIVE_STATUSES)

    # -- 内部 --
    def _start(self, task: Task) -> None:
        task.set_status(PROBING)
        task._last_t = time.time()
        task._last_done = task.done
        thread = threading.Thread(
            target=self._run, args=(task,), name=f"task-{task.id}", daemon=True
        )
        self._threads[task.id] = thread
        thread.start()

    def _run(self, task: Task) -> None:
        sink = Sink(task)
        mod = None
        try:
            mod = load_engine(sink)
            task.push_log(f"开始解析：{task.url[:100]}")

            dl = mod.Downloader(
                url=task.url,
                out=task.out_dir,
                threads=task.threads,
                headers=dict(task.headers),
                fresh=False,
                query_only=False,
                quiet=False,
            )
            task.dl = dl

            probe = dl.probe_result
            with task.lock:
                task.total = int(probe.total_size or 0)
                task.path = str(dl.dest)
                task.title = Path(dl.dest).name
                task.single_stream = (not probe.supports_ranges) or probe.total_size is None

            # 断点基线：把已经下好的分片算进去，界面一上来就显示续传点
            try:
                plan = dl.meta.load_plan()
                if plan is not None:
                    with task.lock:
                        task.done = dl.meta.scan_progress(plan.chunk_count)
            except Exception:
                pass

            if task.stop_requested:
                dl.stop.set()

            task.set_status(RUNNING)
            task._last_t = time.time()
            task._last_done = task.done
            self.on_change()

            rc = dl.run()

            if task.removed:
                return
            if rc == 0:
                with task.lock:
                    # total 未知（服务端没给 Content-Length）时，用落盘文件的真实大小。
                    # 否则界面会显示「已完成 · 0 B」—— 明明下到手了，看着却像什么都没下到。
                    if not task.total:
                        try:
                            task.total = os.path.getsize(task.path)
                        except OSError:
                            pass
                    task.done = task.total or task.done
                    task.blocked = False
                    task.speed = 0.0
                    task.finished_at = time.time()
                task.set_status(DONE)
                task.push_log(f"完成 → {task.path}（{human(task.total)}）")
            elif rc == 130:
                task.set_status(PAUSED)
                task.push_log("已暂停，断点已保存，点「继续」可从原处接着下")
            else:
                task.set_status(ERROR)
                if rc == 3:
                    task.error = "这个文件正被另一个任务下载（或上次异常退出留下了锁文件）"
                elif not task.error:
                    task.error = f"下载失败（退出码 {rc}）"
                task.push_log(f"失败：{task.error}")
        except BaseException as exc:                    # noqa: BLE001
            # 连 BaseException 一起兜：安全软件的钩子可能抛非 Exception
            if task.removed:
                return
            task.set_status(ERROR)
            name = type(exc).__name__
            if name == "BlockedPageError":
                # chunkdl 是运行时动态加载的独立模块副本，类型对象对不上，
                # 按类名判断最稳。这类错误重试没用 —— 界面会给「浏览器下载」的出路。
                task.blocked = True
                task.error = str(exc)
            else:
                task.blocked = False
                task.error = f"{name}: {exc}"
            task.push_log(f"异常：{task.error}")
        finally:
            task.dl = None
            if mod is not None:
                sys.modules.pop(mod.__name__, None)     # 让这份模块副本可以被回收
            self._mark_dirty()
            self.on_change()

    def _mark_dirty(self) -> None:
        self._dirty = True

    def _flush(self) -> None:
        with self._lock:
            snapshot = [t.to_dict() for t in self.tasks]
            self.store.tasks = snapshot
            self._save_at = time.time()
            self._dirty = False
        self.store.save_tasks()
        self.store.save_settings()

    def save_now(self) -> None:
        self._dirty = True
        self._flush()

    def shutdown(self, timeout: float = 3.0) -> None:
        for t in list(self.tasks):
            if t.status in ACTIVE_STATUSES:
                t.stop_requested = True
                if t.dl is not None:
                    try:
                        t.dl.stop.set()
                    except Exception:
                        pass
        deadline = time.time() + timeout
        for thread in list(self._threads.values()):
            remaining = max(0.0, deadline - time.time())
            if remaining <= 0:
                break
            thread.join(timeout=remaining)
        self.save_now()
