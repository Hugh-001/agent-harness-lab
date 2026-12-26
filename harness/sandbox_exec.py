"""沙箱子进程入口：先挂 landlock 再 exec 真正的命令。

单独起一个解释器而不是用 preexec_fn：fork 之后只允许 async-signal-safe 调用，
在里面用 ctypes 打系统调用属于踩线；独立进程最干净，代价是一次 python 启动。
"""

from __future__ import annotations

import importlib.util
import os
import sys

sys.dont_write_bytecode = True


def _load_sandbox_module():
    """按文件加载 sandbox.py，避免 import harness 包（会把 openai 一起拖进来）。"""
    here = os.path.dirname(os.path.abspath(__file__))
    spec = importlib.util.spec_from_file_location("harness_sandbox", os.path.join(here, "sandbox.py"))
    if spec is None or spec.loader is None:
        raise SystemExit("无法加载 sandbox 模块")
    module = importlib.util.module_from_spec(spec)
    # dataclass 会按 cls.__module__ 去 sys.modules 里找模块，不注册就会 AttributeError
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def main(argv: list[str]) -> None:
    writable: list[str] = []
    command: list[str] = []
    rest = list(argv)

    while rest:
        item = rest.pop(0)
        if item == "--writable":
            if not rest:
                raise SystemExit("--writable 缺少路径")
            writable.append(rest.pop(0))
        elif item == "--":
            command = rest
            break
        else:
            raise SystemExit(f"未知参数：{item}")

    if not command:
        raise SystemExit("缺少要执行的命令")

    _load_sandbox_module().apply_landlock(writable)
    # 换掉自己，不让 python 这层留在进程树里
    os.execvp(command[0], command)


if __name__ == "__main__":
    main(sys.argv[1:])
