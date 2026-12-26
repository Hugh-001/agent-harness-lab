"""bash 沙箱：用 landlock 限制子进程只能在工作目录（和 /tmp）里写。

为什么不是 mount namespace：普通用户的 user namespace 里不能把父命名空间的挂载
bind 到新位置，构造"只读根"会直接 EINVAL（本机 WSL2 实测），bwrap 同样受这个限制。
landlock 是内核 LSM，不需要 root、不需要 namespace，直接按路径放行/拒绝。

只限制"写"：读和执行的权限不动，否则通用 agent 连 ls、python 都跑不了。
需要 root 才能做的事（改 /usr、写 /etc）连带被挡住。
"""

from __future__ import annotations

import ctypes
import os
import struct
import sys
from dataclasses import dataclass
from pathlib import Path

SYS_landlock_create_ruleset = 444
SYS_landlock_add_rule = 445
SYS_landlock_restrict_self = 446

LANDLOCK_CREATE_RULESET_VERSION = 1
LANDLOCK_RULE_PATH_BENEATH = 1
PR_SET_NO_NEW_PRIVS = 38

ACCESS_FS_WRITE_FILE = 1 << 1
ACCESS_FS_REMOVE_DIR = 1 << 4
ACCESS_FS_REMOVE_FILE = 1 << 5
ACCESS_FS_MAKE_CHAR = 1 << 6
ACCESS_FS_MAKE_DIR = 1 << 7
ACCESS_FS_MAKE_REG = 1 << 8
ACCESS_FS_MAKE_SOCK = 1 << 9
ACCESS_FS_MAKE_FIFO = 1 << 10
ACCESS_FS_MAKE_BLOCK = 1 << 11
ACCESS_FS_MAKE_SYM = 1 << 12
ACCESS_FS_TRUNCATE = 1 << 14  # ABI 3+

EXEC_SCRIPT = Path(__file__).with_name("sandbox_exec.py")

# 工作目录之外额外允许写的地方：临时文件和几个设备节点。
# 不加 /dev/shm 的话 redis、chromium 之类会直接起不来。
EXTRA_WRITABLE = ("/tmp", "/dev/shm", "/dev/null")

_ABI: int | None = None


def landlock_abi() -> int:
    """返回内核支持的 landlock ABI 版本，0 表示不可用。结果缓存。"""
    global _ABI
    if _ABI is None:
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            result = libc.syscall(
                SYS_landlock_create_ruleset,
                None,
                ctypes.c_size_t(0),
                ctypes.c_uint32(LANDLOCK_CREATE_RULESET_VERSION),
            )
            _ABI = int(result) if result > 0 else 0
        except Exception:
            _ABI = 0
    return _ABI


def available() -> bool:
    return landlock_abi() > 0


def _handled_mask(abi: int) -> int:
    mask = (
        ACCESS_FS_WRITE_FILE
        | ACCESS_FS_REMOVE_DIR
        | ACCESS_FS_REMOVE_FILE
        | ACCESS_FS_MAKE_CHAR
        | ACCESS_FS_MAKE_DIR
        | ACCESS_FS_MAKE_REG
        | ACCESS_FS_MAKE_SOCK
        | ACCESS_FS_MAKE_FIFO
        | ACCESS_FS_MAKE_BLOCK
        | ACCESS_FS_MAKE_SYM
    )
    if abi >= 3:
        mask |= ACCESS_FS_TRUNCATE
    return mask


def _allowed_for(path: str, abi: int) -> int:
    """目录给全套写权限；普通文件只能给文件级的写权限。

    landlock 会校验 allowed_acccess 是否适用于该对象类型，
    给文件塞 MAKE_DIR 之类会直接 EINVAL。
    """
    if os.path.isdir(path):
        return _handled_mask(abi)
    allowed = ACCESS_FS_WRITE_FILE
    if abi >= 3:
        allowed |= ACCESS_FS_TRUNCATE
    return allowed


def apply_landlock(writable: list[str]) -> None:
    """在**当前进程**上挂 landlock 规则，之后 exec 的命令继承这些限制。

    调用方必须是即将 exec 的进程（见 sandbox_exec.py）——规则一旦挂上就撤不掉。
    """
    abi = landlock_abi()
    if abi <= 0:
        raise RuntimeError("当前内核不支持 landlock")

    libc = ctypes.CDLL(None, use_errno=True)
    handled = _handled_mask(abi)

    # struct landlock_ruleset_attr 只用到第一个字段，传 8 字节即可向后兼容
    attr = struct.pack("Q", handled)
    ruleset_fd = libc.syscall(
        SYS_landlock_create_ruleset, attr, ctypes.c_size_t(len(attr)), ctypes.c_uint32(0)
    )
    if ruleset_fd < 0:
        raise OSError(ctypes.get_errno(), "landlock_create_ruleset 失败")

    for path in writable:
        try:
            # O_PATH 只取句柄，不需要读权限
            handle = os.open(path, os.O_PATH | os.O_CLOEXEC)
        except OSError:
            # 路径不存在（比如没有 /dev/shm）就跳过，不让它挡住其余规则
            continue
        try:
            # struct landlock_path_beneath_attr 是 packed 的：8 字节 + 4 字节
            rule = struct.pack("=Qi", _allowed_for(path, abi), handle)
            if libc.syscall(SYS_landlock_add_rule, ruleset_fd, LANDLOCK_RULE_PATH_BENEATH, rule, 0) != 0:
                raise OSError(ctypes.get_errno(), f"landlock_add_rule 失败：{path}")
        finally:
            os.close(handle)

    if libc.prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0:
        raise OSError(ctypes.get_errno(), "设置 NO_NEW_PRIVS 失败")
    if libc.syscall(SYS_landlock_restrict_self, ruleset_fd, 0) != 0:
        raise OSError(ctypes.get_errno(), "landlock_restrict_self 失败")
    os.close(ruleset_fd)


@dataclass(frozen=True)
class SandboxConfig:
    """AGENT_SANDBOX：on 必须有沙箱、auto 能用就用、off 明确不隔离。"""

    mode: str = "auto"

    @classmethod
    def from_env(cls) -> "SandboxConfig":
        mode = os.environ.get("AGENT_SANDBOX", "auto").strip().lower()
        return cls(mode=mode if mode in {"on", "auto", "off"} else "auto")

    def wrap(self, command: str, workspace: Path) -> tuple[list[str], str | None]:
        """返回 (argv, 提示语)。

        提示语只在"本该隔离却没隔离"时给出，成功隔离时保持输出干净。
        """
        shell = ["/bin/sh", "-c", command]
        if self.mode == "off":
            return shell, None

        if not available():
            if self.mode == "on":
                raise RuntimeError(
                    "沙箱不可用（内核不支持 landlock 或 Python 过旧），"
                    "已按 AGENT_SANDBOX=on 拒绝执行；改用 AGENT_SANDBOX=auto 可放行"
                )
            return shell, "提示：沙箱不可用，本次命令直接以当前账户权限执行。"

        argv = [sys.executable, str(EXEC_SCRIPT), "--writable", str(workspace)]
        for path in EXTRA_WRITABLE:
            argv += ["--writable", path]
        argv += ["--", *shell]
        return argv, None
