# -*- coding: utf-8 -*-
"""
register_host.py —— 把原生消息宿主注册给 Edge（只写当前用户，不需要管理员）。

做的事就两件，都可以手动做完：
  1. 生成 %APPDATA%\\XiaomuDL\\native\\cn.xiaomu.downloader.json
     内容是「宿主启动器在哪、允许哪个扩展调用」。
  2. 在 HKCU\\Software\\Microsoft\\Edge\\NativeMessagingHosts\\ 下建同名键，
     默认值指向上面那个 json 文件。

    python register_host.py            # 注册（或修复）
    python register_host.py --status   # 看现在的状态
    python register_host.py --remove   # 注销
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import ipc  # noqa: E402


def main(argv: list[str]) -> int:
    if "--remove" in argv or "-r" in argv:
        ipc.unregister()
        print("[注销] 已删除注册表键与宿主清单。扩展会显示「宿主未注册」。")
        return 0

    ext_id = ipc.read_extension_id()

    if "--status" in argv or "-s" in argv:
        print(f"扩展目录   : {ipc.EXT_DIR}")
        print(f"扩展 ID    : {ext_id or '（读不到 extension/manifest.json 的 key）'}")
        print(f"宿主启动器 : {ipc.HOST_BAT}  {'存在' if ipc.HOST_BAT.exists() else '缺失'}")
        print(f"宿主清单   : {ipc.MANIFEST_PATH}")
        print(f"注册状态   : {'已注册' if ipc.is_registered() else '未注册'}")
        pid = ipc.running_pid()
        print(f"界面进程   : {f'运行中（pid {pid}）' if pid else '未运行'}")
        return 0

    ok, msg = ipc.register(ext_id)
    print(("[成功] " if ok else "[失败] ") + msg)
    if ok:
        print(f"扩展 ID    : {ext_id}")
        print(f"宿主清单   : {ipc.MANIFEST_PATH}")
        print("")
        print("接下来：Edge → edge://extensions → 打开「开发人员模式」→")
        print(f"「加载解压缩的扩展」→ 选 {ipc.EXT_DIR}")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
