# -*- coding: utf-8 -*-
"""
store.py —— 设置和任务列表的落盘。

放在 %APPDATA%\\XiaomuDL\\ 而不是程序目录，理由有两个：
  1) 程序目录在 D:\\Downloads 下，容易被清理工具一起扫掉；
  2) 以后做 exe 时程序可能装在 Program Files，那里普通用户没写权限。

写入用「临时文件 + 原子替换」，避免断电时留下半截 json 把配置读崩。
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path
from typing import Any

APP_NAME = "XiaomuDL"


def data_dir() -> Path:
    # 自检/多套配置时可以指到别处，避免污染真实配置
    override = os.environ.get("XIAOMU_DL_DATA")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / APP_NAME
    return Path.home() / ".config" / APP_NAME


DEFAULT_SETTINGS: dict[str, Any] = {
    "out_dir": str(Path.home() / "Downloads"),
    "threads": 8,              # 每个任务的并发分片线程数
    "max_concurrent": 2,       # 同时下载几个任务（内存和带宽的主要闸门）
    "theme": "auto",           # auto / light / dark
    "watch_clipboard": False,  # 剪贴板里的链接自动加进列表
    "ext_flash": True,         # 浏览器接管到新任务时，任务栏闪一下
    "close_action": "ask",     # ask / minimize / exit
    "window": {"w": 980, "h": 660},
    "log_visible": False,
}


class AppStore:
    def __init__(self, base: Path | None = None):
        self.dir = base or data_dir()
        self.dir.mkdir(parents=True, exist_ok=True)
        self.settings_path = self.dir / "settings.json"
        self.tasks_path = self.dir / "tasks.json"
        self.settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self.tasks: list[dict[str, Any]] = []
        self.load()

    # -- 读 --
    def load(self) -> None:
        data = _read_json(self.settings_path)
        if isinstance(data, dict):
            merged = dict(DEFAULT_SETTINGS)
            merged.update({k: v for k, v in data.items() if k in DEFAULT_SETTINGS})
            self.settings = merged
        tasks = _read_json(self.tasks_path)
        if isinstance(tasks, list):
            self.tasks = [t for t in tasks if isinstance(t, dict) and t.get("url")]

    # -- 写 --
    def save_settings(self) -> None:
        _write_json(self.settings_path, self.settings)

    def save_tasks(self) -> None:
        _write_json(self.tasks_path, self.tasks)

    def touch(self) -> None:
        """两件事一起存，界面上的改动调这一个就够。"""
        self.save_settings()
        self.save_tasks()


def _read_json(path: Path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _write_json(path: Path, payload) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=1)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        # 存配置失败不该把界面搞崩，静默降级
        try:
            tmp.unlink(missing_ok=True)
        except Exception:
            pass


def now() -> float:
    return time.time()
