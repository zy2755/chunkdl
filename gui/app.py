# -*- coding: utf-8 -*-
"""
app.py —— 小睦下载器（图形界面版）

用法：
    pythonw gui/app.py                 # 无控制台启动
    python  gui/app.py <链接>           # 启动并把链接加进列表
    python  gui/app.py --selftest <链接>   # 自检：不开窗，跑完打印结果

三件事值得先说清楚：

一、为什么是 tkinter 而不是 Qt / Electron
   Electron 起步一个 Chromium 就是 100MB+，Qt 也要拖 40MB 的 dll。
   tkinter 是 Python 自带的，用系统已有的 Tk 组件 —— 实测空闲 90MB，
   其中我们自己写的代码只占 ~6MB，剩下是 Python 解释器 + Tk 的底座
   （一个空白 Tk 窗口就要 84MB）。对比 AB DM 的 374MB，差 4 倍。
   AB DM 是 Kotlin + Compose Desktop，本质是 JVM + Skia 渲染管线，
   光那套渲染栈就几百 MB，跟下载本身没关系。

二、空闲时几乎不耗 CPU
   没有动画、没有 60fps 重绘。界面每 250ms 醒来算几个数字，
   没任务时降频到 800ms。任务全下完 → 就是个躺着的窗口。

三、界面线程永不阻塞
   所有网络动作都在 worker 线程里，Tk 只负责「把快照画出来」。

关于 DPI：这台机器是 2560x1600 @150%，字号会自动放大 1.5 倍，
但 Tk 的 padx/pady/width/height 全是**物理像素**、不会跟着放大。
所以下面所有像素尺寸都过一遍 px()，否则就会出现「字很大、窗口很小」的挤压感。
"""

from __future__ import annotations

import os
import sys
import time
import webbrowser
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Optional

GUI_DIR = Path(__file__).resolve().parent
ROOT_DIR = GUI_DIR.parent
for _p in (str(GUI_DIR), str(ROOT_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import engine as eng                                    # noqa: E402
import ipc                                              # noqa: E402
from engine import (                                    # noqa: E402
    ACTIVE_STATUSES, DONE, ERROR, MERGING, PAUSED, PAUSING,
    PROBING, QUEUED, RUNNING, Task, TaskManager, fmt_eta, human,
)
from store import AppStore                              # noqa: E402
from theme import (                                     # noqa: E402
    PALETTES, Palette, apply_tk_scaling, enable_dpi_awareness,
    font as ui_font, system_is_light, ui_family,
)


# ---------------------------------------------------------------------------
# 列表排列顺序
# ---------------------------------------------------------------------------
# True  = 新加的排最上面（默认，符合"刚点的就在眼前"）
# False = 老的在上，新的往下追加
# 只是"怎么摆"，不影响谁先下 —— 排队顺序在 engine.tasks 里，那个不能动。
NEWEST_FIRST = True


# ---------------------------------------------------------------------------
# 没有控制台时（pythonw）stdout 是 None，任何 print 都会炸
# ---------------------------------------------------------------------------

class _Null:
    def write(self, _s):
        return len(_s)

    def flush(self):
        pass


if sys.stdout is None:
    sys.stdout = _Null()
if sys.stderr is None:
    sys.stderr = _Null()


# ---------------------------------------------------------------------------
# DPI 缩放：所有像素尺寸都过这个函数
# ---------------------------------------------------------------------------

_SCALE = 1.0


def set_scale(scale: float) -> None:
    global _SCALE
    _SCALE = max(1.0, float(scale or 1.0))


def px(n: float) -> int:
    """96 DPI 下设计好的数值 → 当前屏幕的物理像素。"""
    return max(1, int(round(n * _SCALE)))


# ---------------------------------------------------------------------------
# 控件
# ---------------------------------------------------------------------------

class FlatButton(tk.Label):
    """
    扁按钮。用 Label 自己实现而不是 ttk.Button，是因为 ttk 的按钮
    在各版本 Windows 上长得不一样、还改不动背景色。自己画最稳。
    """

    KINDS = ("primary", "ghost", "danger", "plain")

    def __init__(self, master, text, command=None, pal: Optional[Palette] = None,
                 kind: str = "ghost", size: int = 10, bold: bool = False,
                 padx: int = 12, pady: int = 5):
        self.pal = pal or PALETTES["light"]
        self.kind = kind if kind in self.KINDS else "ghost"
        self._enabled = True
        self._command = command
        super().__init__(
            master, text=text, font=ui_font(size, bold),
            padx=px(padx), pady=px(pady), bd=0, cursor="hand2",
        )
        self._paint()
        self.bind("<Enter>", self._on_enter)
        self.bind("<Leave>", self._on_leave)
        self.bind("<Button-1>", self._on_click)

    # -- 颜色 --
    def _host_bg(self) -> str:
        """取父容器底色。plain 按钮要"透明"在父容器上，不能固定用卡片色。"""
        try:
            return self.master.cget("bg") or self.pal.surface
        except Exception:
            return self.pal.surface

    def _colors(self, hover: bool = False, disabled: bool = False):
        p = self.pal
        if disabled:
            return self._host_bg(), p.sub
        if self.kind == "primary":
            return (p.accent_hover if hover else p.accent), "#FFFFFF"
        if self.kind == "danger":
            return ("#FBE9E9" if p.name == "light" else "#3A2426"), p.err
        if self.kind == "plain":
            return self._host_bg(), p.accent if hover else p.sub
        return (p.btn_hover if hover else p.btn), p.text

    def _paint(self, hover: bool = False):
        bg, fg = self._colors(hover, not self._enabled)
        self.configure(bg=bg, fg=fg)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled
        self.configure(cursor="hand2" if enabled else "arrow")
        self._paint()

    def set_text(self, text: str) -> None:
        self.configure(text=text)

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self._paint()

    # -- 事件 --
    def _on_enter(self, _e=None):
        if self._enabled:
            self._paint(hover=True)

    def _on_leave(self, _e=None):
        self._paint(hover=False)

    def _on_click(self, _e=None):
        if self._enabled and self._command:
            self._command()


class ProgressBar(tk.Canvas):
    """圆头进度条。用「两个半圆 + 一个矩形」拼，比 polygon 平滑更干净。"""

    def __init__(self, master, pal: Palette, height: int = 7):
        self.bar_h = px(height)
        super().__init__(master, height=self.bar_h, bd=0, highlightthickness=0,
                         bg=pal.surface)
        self.pal = pal
        self._pct = 0.0
        self._color = None
        self.bind("<Configure>", lambda _e: self._redraw())

    def set_palette(self, pal: Palette) -> None:
        self.pal = pal
        self.configure(bg=pal.surface)
        self._redraw()

    def set(self, pct: float, color: Optional[str] = None) -> None:
        pct = max(0.0, min(100.0, pct))
        if abs(pct - self._pct) < 0.35 and color == self._color:
            return                                  # 没变化就不重画，省 CPU
        self._pct = pct
        self._color = color
        self._redraw()

    def _redraw(self) -> None:
        self.delete("all")
        w = self.winfo_width()
        h = self.bar_h
        if w <= 2:
            return
        r = h / 2

        def pill(x1, x2, fill):
            if x2 - x1 <= 0.5:
                return
            x2 = max(x2, x1 + h)
            self.create_oval(x1, 0, x1 + h, h, fill=fill, outline=fill)
            self.create_oval(x2 - h, 0, x2, h, fill=fill, outline=fill)
            self.create_rectangle(x1 + r, 0, x2 - r, h, fill=fill, outline=fill)

        pill(0, w, self.pal.track)
        if self._pct > 0:
            pill(0, max(h, w * self._pct / 100.0), self._color or self.pal.accent)


class TaskRow(tk.Frame):
    """一个下载任务的卡片。只做「显示 + 转发点击」，不含任何下载逻辑。"""

    def __init__(self, master, app: "App", task: Task):
        self.app = app
        self.task = task
        pal = app.pal
        super().__init__(master, bg=pal.surface, highlightthickness=1,
                         highlightbackground=pal.border, bd=0)

        self._icon_size = px(42)
        grid = tk.Frame(self, bg=pal.surface)
        grid.pack(fill="x", padx=px(16), pady=px(14))
        grid.columnconfigure(1, weight=1)

        # 左侧：后缀色块
        self.icon = tk.Canvas(grid, width=self._icon_size, height=self._icon_size,
                              bd=0, highlightthickness=0, bg=pal.surface)
        self.icon.grid(row=0, column=0, rowspan=2, sticky="nw",
                       padx=(0, px(14)))
        self._draw_icon()

        # 中间：文件名
        self.lbl_name = tk.Label(grid, text=task.name, bg=pal.surface, fg=pal.text,
                                 font=ui_font(10, True), anchor="w", justify="left")
        self.lbl_name.grid(row=0, column=1, sticky="ew")

        # 右侧：按钮组。用 grid 而不是 pack，是为了能"临时隐藏"某个按钮
        # 又不打乱其余按钮的顺序（grid_remove 会记住原来的位置）
        self.acts = tk.Frame(grid, bg=pal.surface)
        self.acts.grid(row=0, column=2, rowspan=2, sticky="ne", padx=(px(12), 0))

        self.btn_main = FlatButton(self.acts, "暂停", self._on_main, pal, size=9,
                                   padx=11, pady=4)
        self.btn_main.grid(row=0, column=0, padx=(0, px(6)))
        self.btn_open = FlatButton(self.acts, "打开", self._on_open, pal, size=9,
                                   padx=11, pady=4)
        self.btn_open.grid(row=0, column=1, padx=(0, px(6)))
        self.btn_del = FlatButton(self.acts, "✕", self._on_del, pal, kind="plain",
                                  size=10, padx=7, pady=2)
        self.btn_del.grid(row=0, column=2)

        # 第二行：进度条 + 状态文字
        body = tk.Frame(grid, bg=pal.surface)
        body.grid(row=1, column=1, sticky="ew", pady=(px(8), 0))
        body.columnconfigure(0, weight=1)

        self.bar = ProgressBar(body, pal, height=7)
        self.bar.grid(row=0, column=0, sticky="ew")

        self.lbl_meta = tk.Label(body, text="", bg=pal.surface, fg=pal.sub,
                                 font=ui_font(9), anchor="w", justify="left")
        self.lbl_meta.grid(row=1, column=0, sticky="ew", pady=(px(6), 0))

    # -- 图标：后缀色块 --
    def _draw_icon(self):
        pal = self.app.pal
        c = self.icon
        c.delete("all")
        s = self._icon_size
        r = s * 0.26
        fill = pal.btn
        c.create_oval(0, 0, 2 * r, 2 * r, fill=fill, outline=fill)
        c.create_oval(s - 2 * r, 0, s, 2 * r, fill=fill, outline=fill)
        c.create_oval(0, s - 2 * r, 2 * r, s, fill=fill, outline=fill)
        c.create_oval(s - 2 * r, s - 2 * r, s, s, fill=fill, outline=fill)
        c.create_rectangle(r, 0, s - r, s, fill=fill, outline=fill)
        c.create_rectangle(0, r, s, s - r, fill=fill, outline=fill)

        color, text = self._ext_style()
        c.create_text(s / 2, s / 2, text=text, fill=color,
                      font=ui_font(7 if len(text) > 3 else 8, True))

    def _ext_style(self):
        ext = self.task.ext
        p = self.app.pal
        if ext in ("ZIP", "RAR", "7Z", "GZ", "XZ", "TAR"):
            return p.accent, ext
        if ext in ("MP4", "MKV", "AVI", "MOV", "FLV", "WEBM"):
            return p.warn, ext
        if ext in ("MP3", "FLAC", "WAV", "M4A", "APE"):
            return ("#8B5CF6" if p.name == "light" else "#A78BFA"), ext
        if ext in ("EXE", "MSI", "APK", "DMG"):
            return p.ok, ext
        if ext in ("PDF", "DOC", "DOCX", "XLS", "PPT", "TXT", "MD"):
            return p.err, ext
        return p.sub, ext

    # -- 同步（每 tick 调一次，只改文本和进度，不动布局） --
    def sync(self, task: Task) -> None:
        pal = self.app.pal
        self.task = task

        name = task.name
        if self.lbl_name.cget("text") != name:
            self.lbl_name.configure(text=name)
            self._draw_icon()

        color = pal.accent
        if task.status == DONE:
            color = pal.ok
        elif task.status == ERROR:
            color = pal.err
        elif task.status in (PAUSED, PAUSING):
            color = pal.sub
        self.bar.set(task.pct, color)

        meta, fg = self._status_text(task)
        self.lbl_meta.configure(text=meta, fg=fg)

        # 按钮：已完成的行只需要「打开」，主按钮让位（否则会出现两个"打开"）
        # 「站点验证页」这种失败重试一万次也没用，主按钮让位给「浏览器下载」
        blocked = task.status == ERROR and getattr(task, "blocked", False)
        if task.status == DONE:
            self.btn_main.grid_remove()
            self.btn_open.grid()
            self.btn_open.set_text("打开")
        elif blocked:
            self.btn_main.grid_remove()
            self.btn_open.grid()
            self.btn_open.set_text("浏览器下载")
        else:
            self.btn_main.grid()
            self.btn_open.grid()
            if task.status in (RUNNING, PROBING, QUEUED, MERGING):
                self.btn_main.set_text("暂停")
                self.btn_main.set_enabled(True)
            elif task.status == PAUSING:
                self.btn_main.set_text("暂停中")
                self.btn_main.set_enabled(False)
            else:                                    # PAUSED / ERROR
                self.btn_main.set_text("继续" if task.status == PAUSED else "重试")
                self.btn_main.set_enabled(True)

        self.btn_open.set_enabled(blocked or (bool(task.path) and os.path.exists(task.path)))

    def _status_text(self, task: Task):
        pal = self.app.pal
        st = task.status
        if st == QUEUED:
            return "排队中，等待空闲下载位…", pal.sub
        if st == PROBING:
            return "正在探测文件大小、是否支持断点…", pal.sub
        if st == MERGING:
            return f"分片已下完，正在合并（{human(task.total)}）…", pal.warn
        if st == PAUSING:
            return "正在安全暂停，把已下载的数据落盘…", pal.sub
        if st == PAUSED:
            done = f"{human(task.done)} / {human(task.total)}" if task.total else human(task.done)
            return f"已暂停 · {done} · 点「继续」从断点接着下", pal.sub
        if st == DONE:
            when = ""
            if task.finished_at:
                when = f" · {time.strftime('%m-%d %H:%M', time.localtime(task.finished_at))}"
            return f"已完成 · {human(task.total)}{when}", pal.ok
        if st == ERROR:
            if getattr(task, "blocked", False):
                return "站点有验证（滑块/人机验证），点右边「浏览器下载」", pal.err
            msg = (task.error or "未知错误").replace("\n", " ")
            if len(msg) > 64:
                msg = msg[:64] + "…"
            return f"失败：{msg}（详情见日志）", pal.err
        # RUNNING
        parts = [f"{human(task.done)} / {human(task.total)}" if task.total else human(task.done),
                 f"{task.pct:.1f}%"]
        if task.speed > 1024:
            parts.append(f"{human(task.speed)}/s")
            eta = task.eta
            if eta:
                parts.append(f"剩 {fmt_eta(eta)}")
        if task.single_stream:
            parts.append("服务端不支持分片，走单流")
        return " · ".join(parts), pal.sub

    # -- 点击 --
    def _on_main(self):
        st = self.task.status
        if st == DONE:
            self._on_open()
        elif st in (PAUSED, ERROR):
            self.app.tm.resume(self.task)
            self.app.refresh()
        else:
            self.app.tm.pause(self.task)
            self.app.refresh()

    def _on_open(self):
        path = self.task.path
        # 被站点验证页挡住的任务：没有文件可开，直接把它丢给浏览器去过验证
        if self.task.status == ERROR and getattr(self.task, "blocked", False):
            try:
                webbrowser.open(self.task.url)
            except Exception as exc:                 # noqa: BLE001
                messagebox.showerror("打不开浏览器", str(exc), parent=self.app.root)
            return
        if path and os.path.exists(path):
            try:
                os.startfile(path)                   # noqa: S606
            except Exception as exc:
                messagebox.showerror("打不开", str(exc), parent=self.app.root)
        else:
            self.app.open_folder()

    def _on_del(self):
        self.app.ask_remove(self.task)


# ---------------------------------------------------------------------------
# 主窗口
# ---------------------------------------------------------------------------

class App:
    def __init__(self, root: tk.Tk, initial_urls: Optional[list[str]] = None,
                 selftest: bool = False, show_settings: bool = False):
        self.root = root
        self.selftest = selftest
        self.store = AppStore()
        self.settings = self.store.settings

        ui_family(root)                               # 探测可用中文字体

        self.pal = PALETTES[self._resolve_theme()]
        self.tm = TaskManager(self.store, on_change=self._on_tasks_changed)
        self.rows: dict[str, TaskRow] = {}
        self._order: list[str] = []
        self._last_clip = ""
        self._mem_text = ""
        self._tick_count = 0
        self._log_cache = None

        self._setup_window()
        self.build()
        self.refresh()

        if initial_urls:
            self.add_urls(initial_urls)

        # 收件箱：一开始先看一眼（可能是宿主刚把我们拉起来的）
        self._inbox_stamp = -1.0
        self._ext_note = ""
        self._ext_note_kind = "ok"
        self._ext_note_until = 0.0
        self._drain_inbox(force=True)

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._tick()
        if show_settings:
            self.root.after(350, self.open_settings)

    # -- 窗口 --
    def _setup_window(self):
        self.root.title("小睦下载器")
        self.root.configure(bg=self.pal.bg)

        wl = int(self.settings.get("window", {}).get("w") or 1000)
        hl = int(self.settings.get("window", {}).get("h") or 690)
        w, h = px(wl), px(hl)
        self.root.minsize(px(780), px(470))

        sw = self.root.winfo_screenwidth()
        sh = self.root.winfo_screenheight()
        x = max(0, (sw - w) // 2)
        y = max(0, (sh - h) // 2 - px(30))
        self.root.geometry(f"{w}x{h}+{x}+{y}")

        icon = GUI_DIR / "app.ico"
        if icon.exists():
            try:
                self.root.iconbitmap(default=str(icon))
            except Exception:
                pass

        # 滚轮只在窗口上绑一次（换肤重建界面时不会重复叠加绑定）
        self.root.bind("<MouseWheel>", self._on_wheel, add="+")

    def _resolve_theme(self) -> str:
        mode = self.settings.get("theme", "auto")
        if mode in ("light", "dark"):
            return mode
        return "light" if system_is_light() else "dark"

    # -- 界面搭建（换肤时会整体重建） --
    def build(self):
        pal = self.pal
        self.root.configure(bg=pal.bg)
        for child in list(self.root.winfo_children()):
            child.destroy()
        self.rows = {}
        self._order = []
        self._log_cache = None

        self._build_header()
        self._build_input()
        self._build_footer()          # 先占底部
        self._build_log_panel()       # 再占底部的上方
        self._build_list()

        # 深色皮肤时把标题栏也刷成深色，否则上面白一条很突兀
        self.root.update_idletasks()
        self._apply_titlebar_theme()

    def _apply_titlebar_theme(self):
        if sys.platform != "win32":
            return
        try:
            import ctypes
            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            dwm = ctypes.windll.dwmapi
            dwm.DwmSetWindowAttribute.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                                  ctypes.c_void_p, ctypes.c_uint]
            value = ctypes.c_int(1 if self.pal.name == "dark" else 0)
            # 20 = DWMWA_USE_IMMERSIVE_DARK_MODE（Win10 2004+），19 是更老的版本号
            for attr in (20, 19):
                if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(value),
                                             ctypes.sizeof(value)) == 0:
                    break
        except Exception:
            pass

    def _build_header(self):
        pal = self.pal
        head = tk.Frame(self.root, bg=pal.bg)
        head.pack(fill="x", padx=px(22), pady=(px(18), px(14)))

        left = tk.Frame(head, bg=pal.bg)
        left.pack(side="left")
        tk.Label(left, text="小睦下载器", bg=pal.bg, fg=pal.text,
                 font=ui_font(16, True)).pack(anchor="w")
        tk.Label(left, text="多线程分片 · 断点续传 · 关掉软件也不丢进度",
                 bg=pal.bg, fg=pal.sub, font=ui_font(9)).pack(anchor="w", pady=(px(3), 0))

        right = tk.Frame(head, bg=pal.bg)
        right.pack(side="right")
        FlatButton(right, "设置", self.open_settings, pal, size=9).pack(side="right")
        FlatButton(right, "◐ 切换外观", self.toggle_theme, pal, size=9).pack(
            side="right", padx=(0, px(8)))

    def _build_input(self):
        pal = self.pal
        card = tk.Frame(self.root, bg=pal.surface, highlightthickness=1,
                        highlightbackground=pal.border, bd=0)
        card.pack(fill="x", padx=px(22), pady=(0, px(16)))

        inner = tk.Frame(card, bg=pal.surface)
        inner.pack(fill="x", padx=px(16), pady=px(14))

        row = tk.Frame(inner, bg=pal.surface)
        row.pack(fill="x")

        self.entry = tk.Entry(
            row, font=ui_font(10), bd=0, relief="flat",
            bg=pal.surface2, fg=pal.text, insertbackground=pal.accent,
            highlightthickness=1, highlightbackground=pal.border,
            highlightcolor=pal.accent,
        )
        self.entry.pack(side="left", fill="x", expand=True, ipady=px(8),
                        padx=(0, px(8)))
        self.entry.bind("<Return>", lambda _e: self.add_from_entry())
        self.entry.bind("<Control-v>", lambda _e: self._paste_event())

        FlatButton(row, "粘贴", self.paste_into_entry, pal, size=9,
                   padx=12, pady=8).pack(side="left", padx=(0, px(8)))
        FlatButton(row, "添加下载", self.add_from_entry, pal, kind="primary",
                   size=9, bold=True, padx=16, pady=8).pack(side="left")

        self._placeholder()

        hint = tk.Frame(inner, bg=pal.surface)
        hint.pack(fill="x", pady=(px(10), 0))
        self.lbl_dir = tk.Label(
            hint, text="", bg=pal.surface, fg=pal.sub, font=ui_font(9),
            cursor="hand2")
        self.lbl_dir.pack(side="left")
        self.lbl_dir.bind("<Button-1>", lambda _e: self.open_settings())
        self._sync_dir_label()

        FlatButton(hint, "打开下载文件夹", self.open_folder, pal, kind="plain",
                   size=9, padx=4, pady=0).pack(side="right")

    def _placeholder(self):
        pal = self.pal

        def show(_e=None):
            if not self.entry.get():
                self.entry.insert(0, "把下载链接粘到这里，回车开始")
                self.entry.configure(fg=pal.sub)
                self._is_placeholder = True

        def hide(_e=None):
            if getattr(self, "_is_placeholder", False):
                self.entry.delete(0, "end")
                self.entry.configure(fg=pal.text)
                self._is_placeholder = False

        self._is_placeholder = False
        self.entry.bind("<FocusIn>", hide, add="+")
        self.entry.bind("<FocusOut>", show, add="+")
        show()

    def _build_list(self):
        pal = self.pal
        wrap = tk.Frame(self.root, bg=pal.bg)
        wrap.pack(fill="both", expand=True, padx=px(22), pady=(0, px(10)))

        # 细滚动条：任务多了以后总得让人知道下面还有东西。
        # 先占一条右侧窄槽（那个空槽本身宽度可设为 0），再让画布吃掉剩下的空间
        self.sb_slot = tk.Frame(wrap, bg=pal.bg, width=0)
        self.sb_slot.pack(side="right", fill="y")

        self.canvas = tk.Canvas(wrap, bg=pal.bg, bd=0, highlightthickness=0)
        self.canvas.pack(side="left", fill="both", expand=True)

        from tkinter import ttk
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")             # 只有 clam 允许自定义滚动条颜色
        except Exception:
            pass
        style.configure(
            "DL.Vertical.TScrollbar",
            gripcount=0, arrowsize=px(9), width=px(8),
            background=("#C3CBD8" if pal.name == "light" else "#454D5A"),
            darkcolor=("#C3CBD8" if pal.name == "light" else "#454D5A"),
            lightcolor=("#C3CBD8" if pal.name == "light" else "#454D5A"),
            troughcolor=pal.bg, bordercolor=pal.bg, arrowcolor=pal.bg,
        )
        style.map("DL.Vertical.TScrollbar",
                  background=[("active", pal.sub)])
        # 去掉上下两个箭头，只留一条干净的滑块
        style.layout("DL.Vertical.TScrollbar", [
            ("Vertical.Scrollbar.trough", {
                "sticky": "ns",
                "children": [("Vertical.Scrollbar.thumb",
                              {"expand": "1", "sticky": "nswe"})],
            }),
        ])
        self.scrollbar = ttk.Scrollbar(
            self.sb_slot, orient="vertical", style="DL.Vertical.TScrollbar",
            command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self._on_scroll_set)

        self.inner = tk.Frame(self.canvas, bg=pal.bg)
        self._inner_id = self.canvas.create_window((0, 0), window=self.inner,
                                                   anchor="nw")

        self.inner.bind("<Configure>", lambda _e: self.canvas.configure(
            scrollregion=self.canvas.bbox("all")))
        self.canvas.bind("<Configure>", lambda e: self.canvas.itemconfigure(
            self._inner_id, width=e.width))

        self.empty = tk.Frame(self.inner, bg=pal.bg)
        tk.Label(self.empty, text="还没有下载任务", bg=pal.bg, fg=pal.text,
                 font=ui_font(12, True)).pack(pady=(px(40), px(4)))
        tk.Label(self.empty,
                 text="粘贴一个直链按回车就开始。\n分片下载 + 断点续传，关掉软件也不丢进度。",
                 bg=pal.bg, fg=pal.sub, font=ui_font(9), justify="center").pack()
        # 这里不 pack，交给 refresh() 按「有没有任务」决定显示与否 ——
        # 否则启动时从磁盘恢复任务后，空状态会叠在列表上面。
        self._empty_shown = False

    def _build_footer(self):
        pal = self.pal
        foot = tk.Frame(self.root, bg=pal.bg)
        foot.pack(side="bottom", fill="x", padx=px(22), pady=(0, px(14)))

        self.lbl_status = tk.Label(foot, text="空闲", bg=pal.bg, fg=pal.sub,
                                   font=ui_font(9))
        self.lbl_status.pack(side="left")

        self.lbl_mem = tk.Label(foot, text="", bg=pal.bg, fg=pal.sub,
                                font=ui_font(9))
        self.lbl_mem.pack(side="right")

        self.btn_log = FlatButton(foot, "日志", self.toggle_log, pal, kind="plain",
                                  size=9, padx=9, pady=2)
        self.btn_log.pack(side="right", padx=(0, px(12)))

        FlatButton(foot, "清空已完成", self.clear_done, pal, kind="plain",
                   size=9, padx=9, pady=2).pack(side="right", padx=(0, px(4)))

    def _build_log_panel(self):
        pal = self.pal
        self.log_frame = tk.Frame(self.root, bg=pal.surface2, highlightthickness=1,
                                  highlightbackground=pal.border, bd=0)
        inner = tk.Frame(self.log_frame, bg=pal.surface2)
        inner.pack(fill="both", expand=True, padx=px(10), pady=px(9))

        self.log_text = tk.Text(
            inner, height=7, bg=pal.surface2, fg=pal.sub, bd=0, relief="flat",
            font=ui_font(9), wrap="word", insertwidth=0, highlightthickness=0,
            spacing1=1, spacing3=1,
        )
        self.log_text.pack(fill="both", expand=True)
        self.log_text.configure(state="disabled")

        if self.settings.get("log_visible"):
            self.log_frame.pack(side="bottom", fill="x", padx=px(22),
                                pady=(0, px(10)))
            self._log_visible = True
            self.btn_log.set_text("收起日志")
        else:
            self._log_visible = False

    # -- 交互 --
    def _on_scroll_set(self, first, last):
        """Tk 每次滚动都会回调这里：按「内容是否超出」决定滚动条显不显示。"""
        first, last = float(first), float(last)
        need = not (first <= 0.0 and last >= 1.0)
        if need:
            if not self.scrollbar.winfo_ismapped():
                self.sb_slot.configure(width=px(8))
                self.scrollbar.pack(fill="y", expand=True)
            self.scrollbar.set(first, last)
        else:
            if self.scrollbar.winfo_ismapped():
                self.scrollbar.pack_forget()
            self.sb_slot.configure(width=0)

    def _on_wheel(self, event):
        if isinstance(event.widget, tk.Text):
            return
        if not hasattr(self, "canvas"):
            return
        first, last = self.canvas.yview()
        if first <= 0.0 and last >= 1.0:
            return                                   # 不用滚的时候别拦事件
        self.canvas.yview_scroll(int(-event.delta / 120), "units")

    def _scroll_top(self):
        """
        新任务在最上面，加完就把列表拉回顶部。

        不然你正翻着下面几条旧任务，新点的那条悄悄加在上面，看着像"没反应"。
        """
        if not hasattr(self, "canvas"):
            return
        try:
            self.canvas.update_idletasks()            # 先让新行量出高度
            self.canvas.yview_moveto(0.0)
        except Exception:
            pass

    def _paste_event(self):
        self.entry.after(10, self._normalize_entry)
        return None

    def _normalize_entry(self):
        """把多行粘贴进来的内容压成一行，便于批量添加。"""
        text = self.entry.get()
        if "\n" in text or "\r" in text:
            self.entry.delete(0, "end")
            self.entry.insert(0, " ".join(text.split()))
            self.entry.configure(fg=self.pal.text)
            self._is_placeholder = False

    def paste_into_entry(self):
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            text = ""
        if not text:
            return
        self.entry.delete(0, "end")
        self.entry.insert(0, " ".join(text.split()))
        self.entry.configure(fg=self.pal.text)
        self._is_placeholder = False
        self.entry.focus_set()

    def add_from_entry(self):
        if getattr(self, "_is_placeholder", False):
            return
        raw = self.entry.get().strip()
        if not raw:
            return
        urls = [u for u in raw.replace("\t", " ").split(" ") if u]
        self.entry.delete(0, "end")
        self._placeholder()
        self.add_urls(urls)

    def add_urls(self, urls: list[str]):
        added, skipped = self.tm.add(urls)
        if skipped and not self.selftest:
            messagebox.showinfo("已跳过", "\n".join(skipped[:6]), parent=self.root)
        if added:
            self.refresh()
            self._scroll_top()

    def ask_remove(self, task: Task):
        parts = Path(str(task.path) + ".parts") if task.path else None
        if parts and parts.exists() and not self.selftest:
            ans = messagebox.askyesnocancel(
                "删除任务",
                f"「{task.name}」还有未完成的分片：\n{parts}\n\n"
                "是 = 连分片一起删掉（进度归零）\n否 = 只删掉这条记录，分片留着",
                parent=self.root)
            if ans is None:
                return
            self.tm.remove(task, delete_parts=bool(ans))
        else:
            self.tm.remove(task)
        self.refresh()

    def clear_done(self):
        for task in list(self.tm.tasks):
            if task.status == DONE:
                self.tm.remove(task)
        self.refresh()

    def open_folder(self):
        d = self.settings.get("out_dir") or str(Path.home() / "Downloads")
        try:
            os.makedirs(d, exist_ok=True)
            os.startfile(d)                          # noqa: S606
        except Exception as exc:
            messagebox.showerror("打不开文件夹", str(exc), parent=self.root)

    def _open_path(self, path):
        try:
            os.makedirs(str(path), exist_ok=True)
            os.startfile(str(path))                  # noqa: S606
        except Exception as exc:
            messagebox.showerror("打不开", str(exc), parent=self.root)

    def _sync_dir_label(self):
        d = self.settings.get("out_dir") or ""
        self.lbl_dir.configure(text=f"保存到  {d}   （点这里改）")

    def toggle_log(self):
        self._log_visible = not getattr(self, "_log_visible", False)
        if self._log_visible:
            self.log_frame.pack(side="bottom", fill="x", padx=px(22),
                                pady=(0, px(10)))
            self.btn_log.set_text("收起日志")
        else:
            self.log_frame.pack_forget()
            self.btn_log.set_text("日志")
        self.settings["log_visible"] = self._log_visible
        self.store.save_settings()

    def toggle_theme(self):
        self.settings["theme"] = "dark" if self.pal.name == "light" else "light"
        self.store.save_settings()
        self.pal = PALETTES[self._resolve_theme()]
        self.build()
        self.refresh()

    # -- 刷新 --
    def _on_tasks_changed(self):
        """引擎线程里也会调到这里 —— 只做「标记」，真正的重绘交给 tick。"""
        pass

    def _display_tasks(self) -> list[Task]:
        """
        界面上从上到下该怎么摆。

        故意**不反转 self.tm.tasks**：那个列表的顺序是引擎的排队顺序
        （tick() 从前往后挑下一个开始的），也是写进 tasks.json 的顺序，
        动了它会变成"后加的反而先下"。界面只负责怎么摆，不碰先下谁。

        排序键带上下标：批量粘贴几条链时 added_at 可能撞在同一毫秒，
        靠原始下标做次级比较，保证"后加的在上"依然成立。
        """
        if not NEWEST_FIRST:
            return list(self.tm.tasks)
        indexed = list(enumerate(self.tm.tasks))
        indexed.sort(key=lambda pair: (pair[1].added_at, pair[0]), reverse=True)
        return [task for _i, task in indexed]

    def _rebuild_rows(self, tasks: list[Task], order: list[str]) -> None:
        """
        行序变了就整批重建。

        为什么不能"改下顺序再 pack 一遍"：pack() 对**已经摆放的**控件再调一次
        并不会改变它原来的先后次序（Tk 记的是第一次 pack 的顺序），
        结果就是"新任务明明排第一，却跑到最后去了"—— 这个坑踩过一次。
        行本身很轻（几个 Label + 一条进度条），而且只有增删任务时才会走到这里，
        整批重建最省心。

        顺带一提：destroy 之后 self.rows 清空，下面的 sync 会给新行补一次数据，
        所以不会出现"重建完进度是 0"。
        """
        for row in self.rows.values():
            row.destroy()
        self.rows.clear()

        by_id = {t.id: t for t in tasks}
        for tid in order:
            task = by_id.get(tid)
            if task is None:
                continue
            row = TaskRow(self.inner, self, task)
            row.pack(fill="x", pady=(0, px(10)), padx=px(2))
            self.rows[tid] = row

        if self._empty_shown:
            self.empty.pack_forget()
            self._empty_shown = False
        self._order = order

    def refresh(self):
        tasks = self._display_tasks()
        order = [t.id for t in tasks]

        if order != self._order:
            self._rebuild_rows(tasks, order)

        if not tasks:
            if not self._empty_shown:
                self.empty.pack(pady=px(30))
                self._empty_shown = True
        elif self._empty_shown:
            self.empty.pack_forget()
            self._empty_shown = False

        for t in tasks:
            row = self.rows.get(t.id)
            if row is not None:
                try:
                    row.sync(t)
                except Exception:
                    pass

        self._update_footer()
        self._update_log()

    def _update_footer(self):
        pal = self.pal
        active = self.tm.active_count()
        total = len(self.tm.tasks)
        note = getattr(self, "_ext_note", "")
        if note and time.time() < getattr(self, "_ext_note_until", 0):
            warn = getattr(self, "_ext_note_kind", "ok") == "warn"
            self.lbl_status.configure(text=note, fg=pal.warn if warn else pal.accent)
            return
        if active:
            speed = self.tm.total_speed()
            self.lbl_status.configure(
                text=f"{active} 个任务进行中 · 总速度 {human(speed)}/s · 共 {total} 条",
                fg=pal.text)
        elif total:
            self.lbl_status.configure(text=f"空闲 · 共 {total} 条任务", fg=pal.sub)
        else:
            self.lbl_status.configure(text="空闲", fg=pal.sub)

    def _update_log(self):
        if not getattr(self, "_log_visible", False):
            return
        # 显示「最近有动作的那个任务」的日志
        target = None
        for t in self.tm.tasks:
            if t.status in ACTIVE_STATUSES:
                target = t
                break
        if target is None:
            shown = self._display_tasks()
            if shown:
                target = shown[0]            # 没在下的就显示最新那条
        text = ""
        if target is not None:
            with target.lock:
                lines = list(target.logs)[-200:]
            text = f"—— {target.name} ——\n" + "\n".join(lines)
        if text == self._log_cache:
            return
        self._log_cache = text
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    # -- 定时心跳 --
    def _tick(self):
        try:
            self._drain_inbox()
            self.tm.tick()
            self._watch_clipboard()
            self.refresh()
            self._tick_count += 1
            if self._tick_count % 8 == 0:
                self._update_memory()
        except Exception:
            pass
        # 没任务时降频：空闲状态下 0.4 秒醒一次。
        # 这个值同时决定了「网页点下载 → 任务出现在列表里」的延迟上限，
        # 再慢就会有"点了没反应"的感觉；再快纯属白烧 CPU。
        delay = 250 if self.tm.active_count() else 400
        self.root.after(delay, self._tick)

    def _watch_clipboard(self):
        if not self.settings.get("watch_clipboard"):
            return
        try:
            text = self.root.clipboard_get()
        except tk.TclError:
            return
        text = (text or "").strip()
        if text == self._last_clip or len(text) > 2000:
            return
        if text.lower().startswith(("http://", "https://")):
            self._last_clip = text
            self.add_urls([text])

    # -- 浏览器接管 --
    def _drain_inbox(self, force: bool = False):
        """
        看收件箱里有没有扩展送来的任务。

        只 stat 一个文件的 mtime，不读内容 —— 空闲时每 400~800ms 一次，代价可以
        忽略。真正的读取只在新任务到来时发生一次（而且是先改名再读，不会读到半行）。
        """
        stamp = ipc.inbox_stamp()
        if not force and stamp == self._inbox_stamp:
            return
        self._inbox_stamp = stamp
        jobs = ipc.drain_jobs()
        if not jobs:
            return
        ipc.host_log(f"ui: 收到 {len(jobs)} 条投递")
        added, skipped = 0, []
        for job in jobs:
            try:
                task, why = self.tm.add_job(job)
            except Exception as exc:                # noqa: BLE001
                # 收件箱已经被取走了，这里再抛就等于把任务弄丢。
                # 单条失败记日志、继续处理下一条，比整批丢掉强。
                ipc.host_log(f"接管任务失败：{type(exc).__name__}: {exc} | "
                             f"{str(job.get('url'))[:120]}")
                continue
            if task is not None:
                added += 1
            elif why:
                skipped.append(why)

        ipc.host_log(f"ui: added={added} skipped={len(skipped)} {skipped[:2]}")
        if added or skipped:
            # 页脚只有一行，太长会把尾巴吃掉。中间省略，保住文件名和后缀。
            if added and skipped:
                self._ext_note = (f"已接管 {added} 个 · {len(skipped)} 个跳过："
                                  f"{_clip(skipped[0], 40)}")
                self._ext_note_kind = "warn"
            elif added:
                self._ext_note = f"已从浏览器接管 {added} 个任务"
                self._ext_note_kind = "ok"
            else:
                self._ext_note = _clip(skipped[0], 56)
                self._ext_note_kind = "warn"
            self._ext_note_until = time.time() + 6
            self.refresh()
            if added:
                self._scroll_top()
            if added and self.settings.get("ext_flash", True):
                self._flash_window()

    def _flash_window(self):
        """任务栏闪一下。不抢焦点 —— 你在看视频/打游戏时被弹窗打断很讨厌。"""
        if sys.platform != "win32":
            return
        try:
            import ctypes
            from ctypes import wintypes

            class FLASHWINFO(ctypes.Structure):
                _fields_ = [("cbSize", wintypes.UINT), ("hwnd", wintypes.HANDLE),
                            ("dwFlags", wintypes.DWORD), ("uCount", wintypes.UINT),
                            ("dwTimeout", wintypes.DWORD)]

            hwnd = ctypes.windll.user32.GetParent(self.root.winfo_id())
            if not hwnd:
                hwnd = self.root.winfo_id()
            info = FLASHWINFO(ctypes.sizeof(FLASHWINFO), hwnd,
                              0x00000003 | 0x0000000C,    # ALL | TIMERNOFG
                              3, 0)
            ctypes.windll.user32.FlashWindowEx(ctypes.byref(info))
        except Exception:
            pass

    def _ext_status_text(self) -> str:
        if ipc.is_registered():
            return "已注册（Edge 里加载扩展后即可生效）"
        return "未注册"

    def _do_register_host(self, label: tk.Label):
        ok, msg = ipc.register()
        if not ok:
            messagebox.showerror("注册失败", msg, parent=self.root)
            return
        label.configure(text="已注册")
        messagebox.showinfo(
            "注册成功",
            "宿主已注册给 Edge。\n\n"
            "如果 Edge 里还没加载扩展：\n"
            "  edge://extensions → 打开「开发人员模式」\n"
            f"  → 「加载解压缩的扩展」→ 选\n  {ipc.EXT_DIR}\n\n"
            f"扩展 ID 应为：{ipc.read_extension_id()}",
            parent=self.root)

    def _update_memory(self):
        mb = _rss_mb()
        text = f"当前占用 {mb:.0f} MB" if mb else ""
        if text and text != self._mem_text:
            self._mem_text = text
            self.lbl_mem.configure(text=text)

    # -- 设置 --
    def open_settings(self):
        pal = self.pal
        win = tk.Toplevel(self.root)
        win.title("设置")
        win.configure(bg=pal.bg)
        win.transient(self.root)
        win.resizable(False, False)
        win.geometry(f"+{self.root.winfo_rootx() + px(200)}"
                     f"+{self.root.winfo_rooty() + px(130)}")

        body = tk.Frame(win, bg=pal.bg)
        body.pack(fill="both", expand=True, padx=px(20), pady=px(18))
        body.columnconfigure(1, weight=1)

        def label(text, row):
            tk.Label(body, text=text, bg=pal.bg, fg=pal.text, font=ui_font(9),
                     anchor="w").grid(row=row, column=0, sticky="w",
                                      pady=px(8), padx=(0, px(14)))

        # 保存目录
        label("保存目录", 0)
        dir_var = tk.StringVar(value=self.settings.get("out_dir", ""))
        dir_box = tk.Entry(body, textvariable=dir_var, font=ui_font(9), bd=0,
                           bg=pal.surface2, fg=pal.text, width=34,
                           highlightthickness=1, highlightbackground=pal.border,
                           insertbackground=pal.accent)
        dir_box.grid(row=0, column=1, sticky="ew", ipady=px(5))

        def browse():
            d = filedialog.askdirectory(parent=win, initialdir=dir_var.get() or None)
            if d:
                dir_var.set(str(Path(d)))

        FlatButton(body, "浏览", browse, pal, size=9, padx=10, pady=4).grid(
            row=0, column=2, padx=(px(8), 0))

        # 线程数 / 并发
        label("每个任务线程数", 1)
        th_var = tk.IntVar(value=int(self.settings.get("threads", 8)))
        tk.Spinbox(body, from_=1, to=32, textvariable=th_var, width=6,
                   font=ui_font(9), bd=0, bg=pal.surface2, fg=pal.text,
                   buttonbackground=pal.btn, highlightthickness=1,
                   highlightbackground=pal.border).grid(row=1, column=1,
                                                        sticky="w", ipady=px(3))
        label("同时下载任务数", 2)
        mc_var = tk.IntVar(value=int(self.settings.get("max_concurrent", 2)))
        tk.Spinbox(body, from_=1, to=6, textvariable=mc_var, width=6,
                   font=ui_font(9), bd=0, bg=pal.surface2, fg=pal.text,
                   buttonbackground=pal.btn, highlightthickness=1,
                   highlightbackground=pal.border).grid(row=2, column=1,
                                                        sticky="w", ipady=px(3))

        # 外观
        label("外观", 3)
        theme_var = tk.StringVar(value=self.settings.get("theme", "auto"))
        theme_row = tk.Frame(body, bg=pal.bg)
        theme_row.grid(row=3, column=1, sticky="w")
        for text, val in (("跟随系统", "auto"), ("浅色", "light"), ("深色", "dark")):
            tk.Radiobutton(
                theme_row, text=text, value=val, variable=theme_var,
                bg=pal.bg, fg=pal.text, selectcolor=pal.surface2,
                activebackground=pal.bg, activeforeground=pal.text,
                font=ui_font(9), bd=0, highlightthickness=0,
            ).pack(side="left", padx=(0, px(14)))

        # 剪贴板
        label("复制链接自动开始", 4)
        clip_var = tk.BooleanVar(value=bool(self.settings.get("watch_clipboard")))
        tk.Checkbutton(
            body, text="监听剪贴板（复制到 http 链接就自动加进列表）",
            variable=clip_var, bg=pal.bg, fg=pal.sub, selectcolor=pal.surface2,
            activebackground=pal.bg, activeforeground=pal.text,
            font=ui_font(9), bd=0, highlightthickness=0,
        ).grid(row=4, column=1, columnspan=2, sticky="w")

        # 浏览器接管
        label("浏览器接管", 5)
        ext_row = tk.Frame(body, bg=pal.bg)
        ext_row.grid(row=5, column=1, columnspan=2, sticky="w")
        registered = ipc.is_registered()
        ext_lbl = tk.Label(ext_row, text=self._ext_status_text(), bg=pal.bg,
                           fg=pal.ok if registered else pal.err, font=ui_font(9))
        ext_lbl.pack(side="left", padx=(0, px(10)))
        FlatButton(ext_row, "注册 / 修复", lambda: self._do_register_host(ext_lbl),
                   pal, size=9, padx=9, pady=3).pack(side="left", padx=(0, px(6)))
        FlatButton(ext_row, "扩展目录",
                   lambda: self._open_path(ipc.EXT_DIR),
                   pal, size=9, padx=9, pady=3).pack(side="left")

        label("接管时提醒", 6)
        flash_var = tk.BooleanVar(value=bool(self.settings.get("ext_flash", True)))
        tk.Checkbutton(
            body, text="任务栏闪烁一下（不抢焦点，不会打断你正在干的事）",
            variable=flash_var, bg=pal.bg, fg=pal.sub, selectcolor=pal.surface2,
            activebackground=pal.bg, activeforeground=pal.text,
            font=ui_font(9), bd=0, highlightthickness=0,
        ).grid(row=6, column=1, columnspan=2, sticky="w")

        tk.Label(
            body,
            text="线程数：单个任务切几片并发下（大文件 8~16 比较合适）\n"
                 "同时任务数：开几个任务一起下，调大更吃内存和带宽\n"
                 "浏览器接管：在 Edge 里加载 extension 目录后，网页下载会直接进这里",
            bg=pal.bg, fg=pal.sub, font=ui_font(8), justify="left",
        ).grid(row=7, column=0, columnspan=3, sticky="w", pady=(px(12), 0))

        def save():
            try:
                self.settings["threads"] = max(1, min(32, int(th_var.get())))
                self.settings["max_concurrent"] = max(1, min(6, int(mc_var.get())))
            except Exception:
                pass
            self.settings["out_dir"] = dir_var.get().strip()
            new_theme = theme_var.get()
            self.settings["watch_clipboard"] = bool(clip_var.get())
            self.settings["ext_flash"] = bool(flash_var.get())
            changed_theme = new_theme != self.settings.get("theme")
            self.settings["theme"] = new_theme
            self.store.save_settings()
            win.destroy()
            self._sync_dir_label()
            if changed_theme:
                self.pal = PALETTES[self._resolve_theme()]
                self.build()
                self.refresh()

        btns = tk.Frame(body, bg=pal.bg)
        btns.grid(row=8, column=0, columnspan=3, sticky="e", pady=(px(18), 0))
        FlatButton(btns, "取消", win.destroy, pal, size=9).pack(side="right")
        FlatButton(btns, "保存", save, pal, kind="primary", size=9,
                   bold=True).pack(side="right", padx=(0, px(8)))

        win.bind("<Escape>", lambda _e: win.destroy())
        win.grab_set()

    # -- 关窗 --
    def on_close(self):
        active = [t for t in self.tm.tasks if t.status in ACTIVE_STATUSES]
        if active and not self.selftest:
            ans = messagebox.askyesnocancel(
                "还有任务在下载",
                f"有 {len(active)} 个任务正在进行。\n\n"
                "是 = 暂停并退出（断点会保留，下次继续）\n"
                "否 = 让它在后台继续跑（窗口最小化）\n"
                "取消 = 什么都不做",
                parent=self.root,
            )
            if ans is None:
                return
            if ans is False:
                self.root.iconify()
                return
        self._save_window()
        self.tm.shutdown()
        self.root.destroy()

    def _save_window(self):
        try:
            k = _SCALE or 1.0
            self.settings["window"] = {
                "w": int(self.root.winfo_width() / k),
                "h": int(self.root.winfo_height() / k),
            }
        except Exception:
            pass
        self.store.save_settings()


# ---------------------------------------------------------------------------
# 进程内存（顺手量一下自己，比任何解释都有说服力）
# ---------------------------------------------------------------------------

def _clip(text: str, limit: int = 56) -> str:
    """页脚一行放不下就中间省略 —— 文件名和扩展名两头都得留着。"""
    if len(text) <= limit:
        return text
    keep = max(4, limit // 2 - 1)
    return text[:keep] + "…" + text[-keep:]


def _rss_mb() -> float:
    """
    读本进程的工作集（Working Set）。纯 ctypes，不依赖 psutil。

    坑：必须显式声明 argtypes/restype。64 位下 HANDLE 是指针宽度，
    不声明的话 ctypes 按 32 位 int 传参，句柄被截断 → 调用静默失败返回 0。
    """
    if sys.platform != "win32":
        return 0.0
    try:
        import ctypes
        from ctypes import wintypes

        class PMC(ctypes.Structure):
            _fields_ = [
                ("cb", wintypes.DWORD),
                ("PageFaultCount", wintypes.DWORD),
                ("PeakWorkingSetSize", ctypes.c_size_t),
                ("WorkingSetSize", ctypes.c_size_t),
                ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPagedPoolUsage", ctypes.c_size_t),
                ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                ("PagefileUsage", ctypes.c_size_t),
                ("PeakPagefileUsage", ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        psapi = ctypes.WinDLL("psapi", use_last_error=True)
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC),
                                               wintypes.DWORD]
        psapi.GetProcessMemoryInfo.restype = wintypes.BOOL

        counters = PMC()
        counters.cb = ctypes.sizeof(PMC)
        ok = psapi.GetProcessMemoryInfo(kernel32.GetCurrentProcess(),
                                        ctypes.byref(counters), counters.cb)
        if not ok:
            return 0.0
        return counters.WorkingSetSize / (1024 * 1024)
    except Exception:
        return 0.0


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def main(argv: Optional[list[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    selftest = "--selftest" in argv
    show_settings = "--settings" in argv
    urls = [a for a in argv if not a.startswith("--")]

    # 单实例：宿主可能在启动间隙又拉起一个，两个界面同时写 tasks.json 会互相覆盖。
    # 已经有窗口在跑时，把这次拖进来的链接投递到收件箱，让那个窗口接手 ——
    # 直接 return 0 会把用户刚拖的链接悄悄丢掉，表现为「拖了没反应」。
    if not selftest and not ipc.acquire_single_instance():
        if urls:
            ipc.append_jobs([{"url": u, "source": "drag"} for u in urls])
            ipc.host_log(f"已有实例在运行，投递 {len(urls)} 条链接到收件箱")
        return 0

    scale = enable_dpi_awareness()
    set_scale(scale)

    root = tk.Tk()
    apply_tk_scaling(root, scale)

    if selftest:
        root.withdraw()

    app = App(root, initial_urls=urls, selftest=selftest,
              show_settings=show_settings)

    if selftest:
        return _run_selftest(root, app)

    ipc.write_instance()
    try:
        root.mainloop()
    finally:
        ipc.clear_instance()
    return 0


def _run_selftest(root: tk.Tk, app: App, timeout: float = 90.0) -> int:
    """
    自检：不开窗口，把真实下载流程走一遍，然后打印每个任务的结果。

    这样测的是「界面 → 管理器 → 引擎」整条链路，而不只是引擎本身。
    """
    deadline = time.time() + timeout
    while time.time() < deadline:
        root.update()
        tasks = app.tm.tasks
        if tasks and all(t.status in (DONE, ERROR, PAUSED) for t in tasks):
            break
        time.sleep(0.05)

    ok = True
    for t in app.tm.tasks:
        size = 0
        if t.path and os.path.exists(t.path):
            size = os.path.getsize(t.path)
        print(f"[selftest] {t.status:7s} size={size} expect={t.total} "
              f"path={t.path} err={t.error}")
        if t.status != DONE or (t.total and size != t.total):
            ok = False
    root.destroy()
    print("[selftest] PASS" if ok else "[selftest] FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:                            # noqa: BLE001
        # pythonw 没有 stderr，异常会凭空消失。落一份文件，出问题时至少有据可查。
        import traceback
        try:
            log = ipc.DATA_DIR / "app.log"
            log.parent.mkdir(parents=True, exist_ok=True)
            log.write_text(traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        raise
