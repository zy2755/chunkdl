# -*- coding: utf-8 -*-
"""
theme.py —— 配色、字体、DPI 三件事，界面其余部分只认这里的名字。

为什么单独放一个文件：
  1) 浅色/深色两套皮肤要能整体切换，颜色散落在各个控件里就没法换肤了；
  2) 微软雅黑的字体名在不同系统上可能叫 "Microsoft YaHei UI" 或 "Microsoft YaHei"，
     需要运行时探测一次，不能写死；
  3) 高分屏（你的笔记本大概是 150% 缩放）不做 DPI 感知的话，整个窗口会被
     系统拉伸成糊的 —— 这一步必须在 Tk 初始化之前做。
"""

from __future__ import annotations

import ctypes
import sys
from dataclasses import dataclass


# ---------------------------------------------------------------------------
# 配色
# ---------------------------------------------------------------------------
# 每个色值都有用途上的理由，不是随手挑的：
#   bg/surface 之间只差一点点亮度 —— 卡片才能"浮"起来又不显得脏
#   accent 用蓝而不是绿 —— 绿色留给"已完成"，避免语义打架
#   track 比 border 更浅 —— 进度条的槽要退到背景里，不能抢戏

@dataclass(frozen=True)
class Palette:
    name: str
    bg: str            # 窗口底色
    surface: str       # 卡片
    surface2: str      # 卡片内的次级区块（输入框、日志）
    border: str        # 描边
    text: str          # 主文字
    sub: str           # 次要文字
    accent: str        # 主色
    accent_hover: str
    track: str         # 进度条槽
    ok: str
    warn: str
    err: str
    btn: str           # 按钮底
    btn_hover: str


LIGHT = Palette(
    name="light",
    bg="#F3F5F8", surface="#FFFFFF", surface2="#F7F9FB",
    border="#E2E6EC", text="#16181D", sub="#6E7681",
    accent="#2F6FEB", accent_hover="#255CC7", track="#E8ECF2",
    ok="#12A150", warn="#C77700", err="#D93B3B",
    btn="#EEF1F6", btn_hover="#E2E7EF",
)

DARK = Palette(
    name="dark",
    bg="#14161A", surface="#1C2026", surface2="#232830",
    border="#2E343D", text="#E8ECF2", sub="#98A1AD",
    accent="#4C8DFF", accent_hover="#6DA3FF", track="#2A3038",
    ok="#39D08A", warn="#F0B429", err="#F07166",
    btn="#262C35", btn_hover="#303845",
)

PALETTES = {"light": LIGHT, "dark": DARK}


def system_is_light() -> bool:
    """
    读注册表判断系统是浅色还是深色（Windows 10/11）。

    注意一个真实踩过的坑：**浏览器/系统主题是两套口径**。
    系统这里读的是 AppsUseLightTheme，跟 Edge 自己设的"整体外观"无关。
    默认跟随系统，用户手动切过之后以用户的选择为准。
    """
    if sys.platform != "win32":
        return True
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize",
        )
        with key:
            val, _ = winreg.QueryValueEx(key, "AppsUseLightTheme")
        return bool(val)
    except Exception:
        return True


# ---------------------------------------------------------------------------
# 字体
# ---------------------------------------------------------------------------

_UI_FAMILY_CACHE: list[str] = []


def ui_family(root=None) -> str:
    """挑一个系统上真实存在的无衬线中文字体。"""
    if _UI_FAMILY_CACHE:
        return _UI_FAMILY_CACHE[0]
    candidates = ["Microsoft YaHei UI", "Microsoft YaHei", "PingFang SC", "Segoe UI"]
    available: set[str] = set()
    if root is not None:
        try:
            import tkinter.font as tkfont
            available = set(tkfont.families(root))
        except Exception:
            available = set()
    for name in candidates:
        if not available or name in available:
            _UI_FAMILY_CACHE.append(name)
            return name
    _UI_FAMILY_CACHE.append("TkDefaultFont")
    return _UI_FAMILY_CACHE[0]


def font(size: int = 10, bold: bool = False, family: str | None = None):
    fam = family or (_UI_FAMILY_CACHE[0] if _UI_FAMILY_CACHE else "Microsoft YaHei UI")
    return (fam, size, "bold") if bold else (fam, size)


# ---------------------------------------------------------------------------
# DPI
# ---------------------------------------------------------------------------

def enable_dpi_awareness() -> float:
    """
    打开 DPI 感知，并返回系统缩放比（1.0 / 1.5 / 2.0 …）。

    必须在 `tkinter.Tk()` **之前**调用：
      · 不调用 → 窗口被系统按位图拉伸，字发虚；
      · Tk 9 自带感知，Tk 8.6 需要手动设 tk scaling。
    """
    scale = 1.0
    if sys.platform != "win32":
        return scale
    try:
        # 1 = PROCESS_SYSTEM_DPI_AWARE（只按主屏缩放，够用且最稳）
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    try:
        hdc = ctypes.windll.user32.GetDC(0)
        dpi = ctypes.windll.gdi32.GetDeviceCaps(hdc, 88)  # LOGPIXELSX
        ctypes.windll.user32.ReleaseDC(0, hdc)
        if dpi:
            scale = dpi / 96.0
    except Exception:
        pass
    return scale


def apply_tk_scaling(root, scale: float) -> None:
    """Tk 8.6 需要手动告诉它一个"点"等于多少像素；Tk 9 已经自己处理了。"""
    try:
        tk_version = float(root.tk.call("info", "patchlevel").split(".")[0])
    except Exception:
        tk_version = 8.6
    if tk_version >= 9:
        return
    try:
        root.tk.call("tk", "scaling", (96.0 * scale) / 72.0)
    except Exception:
        pass
