# -*- coding: utf-8 -*-
"""
ipc.py —— 浏览器扩展 ↔ 下载器界面之间的「信箱」。

设计取舍（这三条是为了不出玄学 bug）：

1. **数据只走文件，不走套接字。**
   扩展把任务写成一行 JSON 追加到 inbox.jsonl，界面每 400ms 看一眼这个文件的
   修改时间。没有端口、没有命名管道、没有握手 —— 也就不存在「端口被占」「连接
   断了」「谁先启动」这些问题。你这台机器的动态端口范围被改过（1024–15000），
   搞 TCP 监听纯属自找麻烦；断线重连这类坑能绕就绕。

2. **「界面在不在跑」靠 pid 判断，不靠探测端口。**
   interface 启动时写 instance.json（pid + 启动时间），正常退出时删掉。
   宿主读它、用 OpenProcess 确认进程真的还活着 —— 崩溃留下的僵尸文件不会
   骗人。（还记得吗：这台机器上连本机未监听端口都不会秒回 RST，探测要等满超时。）

3. **启动界面时用 DETACHED_PROCESS。**
   宿主进程是被 Edge 拉起来的，寿命只有一次消息那么长；如果界面继承它的
   stdio 句柄，Edge 收回管道时界面会跟着抽风。必须彻底断开。

收件箱的写入用「O_APPEND 单次写完一行」，多进程并发追加不会互相截断；
读取用「先改名再读」，保证界面拿到的永远是完整的一份。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

# 原生消息宿主的名字。扩展里的 chrome.runtime.sendNativeMessage 用的就是它，
# 注册表键名、清单文件名也必须一模一样。
HOST_NAME = "cn.xiaomu.downloader"
HOST_VERSION = 1

APP_TITLE = "小睦下载器"


def data_dir() -> Path:
    """和 store.data_dir() 保持一致（含测试用的环境变量覆盖）。"""
    override = os.environ.get("XIAOMU_DL_DATA")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "XiaomuDL"
    return Path.home() / ".config" / "XiaomuDL"


DATA_DIR = data_dir()
INBOX = DATA_DIR / "inbox.jsonl"
INSTANCE = DATA_DIR / "instance.json"
LAUNCH_LOCK = DATA_DIR / "launch.lock"
HOST_LOG = DATA_DIR / "host.log"
NATIVE_DIR = DATA_DIR / "native"
MANIFEST_PATH = NATIVE_DIR / f"{HOST_NAME}.json"
REG_KEY = rf"Software\Microsoft\Edge\NativeMessagingHosts\{HOST_NAME}"

GUI_DIR = Path(__file__).resolve().parent
APP_PY = GUI_DIR / "app.py"
HOST_PY = GUI_DIR / "host.py"
HOST_BAT = GUI_DIR / "host_launcher.bat"
EXT_DIR = GUI_DIR.parent / "extension"


# ---------------------------------------------------------------------------
# 收件箱
# ---------------------------------------------------------------------------

def ensure_dir() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass


def append_jobs(jobs: list[dict]) -> int:
    """把任务追加进收件箱。返回写入条数。"""
    if not jobs:
        return 0
    ensure_dir()
    lines = []
    for job in jobs:
        job = dict(job)
        job.setdefault("ts", time.time())
        try:
            lines.append(json.dumps(job, ensure_ascii=False))
        except Exception:
            continue
    if not lines:
        return 0
    payload = ("\n".join(lines) + "\n").encode("utf-8")
    # O_APPEND + 一次 write：多个宿主进程同时写也不会互相覆盖
    fd = os.open(str(INBOX), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
    try:
        os.write(fd, payload)
    finally:
        os.close(fd)
    return len(lines)


def drain_jobs() -> list[dict]:
    """
    取走收件箱里的全部任务。

    先 os.replace 成临时文件再读：这期间宿主照样可以往新的 inbox.jsonl 追加，
    不会丢，也不会读到半行。
    """
    ensure_dir()
    if not INBOX.exists():
        return []
    tmp = INBOX.with_name(f"inbox.{os.getpid()}.{int(time.time() * 1000)}.tmp")
    try:
        os.replace(str(INBOX), str(tmp))
    except OSError:
        return []

    jobs: list[dict] = []
    try:
        with open(tmp, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except Exception:
                    continue
                if isinstance(item, dict) and item.get("url"):
                    jobs.append(item)
    except Exception:
        pass
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass
    return jobs


def inbox_stamp() -> float:
    """收件箱的修改时间；不存在返回 0。界面靠它判断「有没有新东西」。"""
    try:
        return INBOX.stat().st_mtime
    except OSError:
        return 0.0


# ---------------------------------------------------------------------------
# 实例存活
# ---------------------------------------------------------------------------

def pid_alive(pid: int) -> bool:
    if not pid or pid <= 0:
        return False
    if sys.platform != "win32":
        try:
            os.kill(pid, 0)
            return True
        except Exception:
            return False
    try:
        import ctypes
        from ctypes import wintypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k32.OpenProcess.restype = wintypes.HANDLE
        k32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        k32.GetExitCodeProcess.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]

        handle = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not k32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == STILL_ACTIVE
        finally:
            k32.CloseHandle(handle)
    except Exception:
        return False


def write_instance() -> None:
    ensure_dir()
    payload = {"pid": os.getpid(), "started": time.time(), "title": APP_TITLE}
    tmp = INSTANCE.with_suffix(".tmp")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f)
        os.replace(str(tmp), str(INSTANCE))
    except Exception:
        pass


_MUTEX = None
MUTEX_NAME = "Local\\XiaomuDL-SingleInstance"


def acquire_single_instance() -> bool:
    """
    进程级单实例锁（内核 mutex，不是文件锁）。

    为什么需要：宿主可能在我们刚启动、还没写 instance.json 的那 1 秒内又拉起一个。
    两个界面同时跑的话，两边都会往 tasks.json 写 —— 后写的把先写的覆盖掉，
    任务就莫名少了几条。用 mutex 让内核帮我们裁决，比"检查文件再写"稳得多。
    """
    global _MUTEX
    if sys.platform != "win32":
        return True
    try:
        import ctypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = ctypes.c_void_p
        handle = kernel32.CreateMutexW(None, False, MUTEX_NAME)
        err = ctypes.get_last_error()
        if not handle:
            return True                     # 建不出来就别拦着人家启动
        if err == 183:                      # ERROR_ALREADY_EXISTS
            return False
        _MUTEX = handle                     # 拿住句柄，进程退出时自动释放
        return True
    except Exception:
        return True


def clear_instance() -> None:
    """只删自己写的那份 —— 别把另一个实例的记录误删了。"""
    try:
        with open(INSTANCE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if int(data.get("pid") or 0) != os.getpid():
            return
    except Exception:
        return
    try:
        INSTANCE.unlink()
    except OSError:
        pass


def running_pid() -> int:
    """界面正在跑就返回它的 pid，否则 0。"""
    try:
        with open(INSTANCE, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return 0
    pid = int(data.get("pid") or 0)
    return pid if pid_alive(pid) else 0


# ---------------------------------------------------------------------------
# 拉起界面
# ---------------------------------------------------------------------------

def _candidates() -> list[str]:
    """python 解释器候选，按「越可能可用」排序。"""
    out: list[str] = []

    def add(p: str | Path) -> None:
        s = str(p)
        if s and s not in out:
            out.append(s)

    exe = Path(sys.executable)
    if exe.name.lower().startswith("python"):
        add(exe.with_name("pythonw.exe") if exe.name.lower() == "python.exe" else exe)
        add(exe)

    local = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
    for p in (
        r"C:\Python314\pythonw.exe", r"C:\Python313\pythonw.exe",
        r"C:\Python312\pythonw.exe", r"C:\Python311\pythonw.exe",
        r"D:\Python3.13.15\pythonw.exe",
        local / "Programs/Python/Python313/pythonw.exe",
        local / "Programs/Python/Python312/pythonw.exe",
        local / "Programs/Python/Python311/pythonw.exe",
        local / "Programs/Python/Python310/pythonw.exe",
    ):
        add(p)

    for d in (os.environ.get("PATH") or "").split(os.pathsep):
        if not d:
            continue
        for name in ("pythonw.exe", "python.exe"):
            p = Path(d) / name
            if p.exists():
                add(p)
    return out


def _has_tkinter(exe: str) -> bool:
    """
    这个解释器能不能开窗口？

    踩过的坑：PATH 里排第一的 pythonw 可能是某个精简版 / 虚拟环境（我这边就中招了：
    工作区自带的 3.13 没装 tkinter），宿主用它拉界面 → 界面 import tkinter 失败 →
    进程静默退出，用户看到的就是「点了下载，什么也没发生」。
    所以拉之前必须验一下，别信 PATH 的顺序。
    """
    try:
        r = subprocess.run(
            [exe, "-c", "import tkinter"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, timeout=10,
            creationflags=0x08000000 if sys.platform == "win32" else 0,
        )
        return r.returncode == 0
    except Exception:
        return False


def find_pythonw() -> Optional[str]:
    """
    找一个真的能跑界面的解释器。结果缓存到 pythonw.txt —— 探测要起子进程，
    每次点下载都探一遍太浪费。
    """
    try:
        cached = (DATA_DIR / "pythonw.txt").read_text(encoding="utf-8").strip()
        if cached and Path(cached).exists():
            return cached
    except Exception:
        pass

    for exe in _candidates():
        if not Path(exe).exists():
            continue
        if _has_tkinter(exe):
            try:
                ensure_dir()
                (DATA_DIR / "pythonw.txt").write_text(exe, encoding="utf-8")
            except Exception:
                pass
            return exe
    return None


def launch_app(force: bool = False) -> tuple[bool, str]:
    """
    拉起界面。返回 (是否启动/已在运行, 说明)。

    用 launch.lock 挡一下「连点两次下载 → 起两个窗口」的竞态：
    锁文件 8 秒内有效，期间别的宿主进程看到就只需要等，不用再起一个。
    """
    pid = running_pid()
    if pid and not force:
        return True, f"界面已在运行（pid {pid}）"

    ensure_dir()
    now = time.time()
    try:
        if not force and LAUNCH_LOCK.exists() and now - LAUNCH_LOCK.stat().st_mtime < 8:
            return True, "界面正在启动中"
    except OSError:
        pass

    if not APP_PY.exists():
        return False, f"找不到界面程序：{APP_PY}"

    exe = find_pythonw()
    if not exe:
        host_log("找不到带 tkinter 的 Python，无法拉起界面")
        return False, "找不到带 tkinter 的 Python（请装一个完整版 Python 3.10+）"

    try:
        LAUNCH_LOCK.write_text(str(now), encoding="utf-8")
    except Exception:
        pass

    flags = 0
    if sys.platform == "win32":
        # DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP —— 不继承宿主的控制台和句柄
        flags = 0x00000008 | 0x00000200

    # 先说一个真踩到的坑：Windows 的「作业对象」(job object) 会连着杀子孙进程。
    # Edge 把宿主放在一个作业里，宿主一退出，界面可能跟着一起没（表现就是
    # 「点了下载，任务没出现，也没有任何报错」）。CREATE_BREAKAWAY_FROM_JOB
    # 能申请脱离，但不是所有作业都允许（不允许时 CreateProcess 直接返回
    # ERROR_ACCESS_DENIED），所以必须准备退回方案。
    attempts = [flags | 0x01000000, flags] if flags else [0]
    proc = None
    last_err = ""
    for fl in attempts:
        try:
            proc = subprocess.Popen(
                [exe, str(APP_PY)],
                cwd=str(APP_PY.parent.parent),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=fl,
                close_fds=True,
            )
            break
        except OSError as exc:
            last_err = str(exc)
            continue
    if proc is None:
        host_log(f"启动界面失败：{last_err}")
        return False, f"启动界面失败：{last_err}"

    # 起来没起来不能靠猜 —— 界面启动时会写 instance.json，用它确认
    deadline = time.time() + 5.0
    while time.time() < deadline:
        if running_pid():
            return True, "已拉起界面"
        if proc.poll() is not None:
            host_log(f"界面启动后立即退出，退出码 {proc.returncode}")
            return False, f"界面启动后立即退出（退出码 {proc.returncode}）"
        time.sleep(0.15)

    host_log("界面启动超时（5 秒内没写 instance.json）")
    return False, "界面启动超时"


# ---------------------------------------------------------------------------
# 原生消息宿主的注册（写清单 + 注册表）
# ---------------------------------------------------------------------------

def extension_id_from_key(key_b64: str) -> str:
    """
    扩展 ID 不是随便编的：它是清单里 "key"（公钥 DER 的 base64）的 SHA-256
    前 16 字节，每个十六进制位映射到 'a'..'p'。

    这么做的意义：扩展 ID 由公钥决定，跟它被解压到哪个目录无关。写死一个 ID
    就能把 allowed_origins 填好，不用等你加载完再回头改配置。
    """
    import base64
    import hashlib

    der = base64.b64decode(key_b64)
    digest = hashlib.sha256(der).hexdigest()[:32]
    return "".join(chr(ord("a") + int(ch, 16)) for ch in digest)


def read_extension_id() -> str:
    """从 extension/manifest.json 的 key 算出扩展 ID；读不到返回空串。"""
    try:
        with open(EXT_DIR / "manifest.json", "r", encoding="utf-8") as f:
            manifest = json.load(f)
        key = manifest.get("key") or ""
        return extension_id_from_key(key) if key else ""
    except Exception:
        return ""


def write_manifest(extension_id: str) -> Path:
    ensure_dir()
    NATIVE_DIR.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "name": HOST_NAME,
        "description": "小睦下载器 原生消息宿主",
        "path": str(HOST_BAT),
        "type": "stdio",
    }
    if extension_id:
        manifest["allowed_origins"] = [f"chrome-extension://{extension_id}/"]
    with open(MANIFEST_PATH, "w", encoding="utf-8") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return MANIFEST_PATH


def register(extension_id: str = "") -> tuple[bool, str]:
    """写清单 + 注册表键。成功返回 (True, 说明)。"""
    if sys.platform != "win32":
        return False, "只支持 Windows"
    if not HOST_BAT.exists():
        return False, f"缺少启动器：{HOST_BAT}"
    extension_id = extension_id or read_extension_id()
    if not extension_id:
        return False, "扩展清单里没有 key，无法确定扩展 ID"

    try:
        path = write_manifest(extension_id)
    except Exception as exc:                        # noqa: BLE001
        return False, f"写清单失败：{exc}"

    try:
        import winreg
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            winreg.SetValueEx(key, "", 0, winreg.REG_SZ, str(path))
    except Exception as exc:                        # noqa: BLE001
        return False, f"写注册表失败：{exc}"
    return True, f"已注册 → {path}"


def is_registered() -> bool:
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            value, _ = winreg.QueryValueEx(key, "")
        return Path(str(value)) == MANIFEST_PATH and MANIFEST_PATH.exists()
    except Exception:
        return False


def unregister() -> None:
    if sys.platform != "win32":
        return
    try:
        import winreg
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, REG_KEY)
    except Exception:
        pass
    try:
        MANIFEST_PATH.unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# 宿主日志（宿主没有控制台，出错只能落盘）
# ---------------------------------------------------------------------------

def host_log(msg: str, limit: int = 200_000) -> None:
    try:
        ensure_dir()
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S')}  {msg}\n"
        with open(HOST_LOG, "a", encoding="utf-8") as f:
            f.write(line)
        if HOST_LOG.stat().st_size > limit:
            text = HOST_LOG.read_text(encoding="utf-8", errors="replace")[-limit // 2:]
            HOST_LOG.write_text(text, encoding="utf-8")
    except Exception:
        pass
