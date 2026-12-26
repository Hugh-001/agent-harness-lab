"""AGENTS.md 初稿生成：扫描工作目录，给出一份可直接编辑的骨架。

刻意不调用模型：草稿是确定性的，离线、免费、可测试。
模型能做的事（总结架构、提炼约定）留给用户自己补，或者后续版本的 `/init --deep`。
"""

from __future__ import annotations

import json
from pathlib import Path

# 依赖与运行产物不进入目录树
SKIP_NAMES = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        "dist",
        ".next",
        ".mypy_cache",
        ".ruff_cache",
        "traces",
        "sessions",
    }
)

MAX_TREE_ENTRIES = 24


class AgentsMdExists(RuntimeError):
    """AGENTS.md 已存在且没有要求覆盖。"""


def draft_agents_md(workspace: str | Path) -> str:
    """生成 AGENTS.md 初稿。

    只读工作目录里的文件名与少量配置，不遍历全仓、不联网。
    """
    root = Path(workspace).expanduser().resolve()
    commands = _detect_commands(root)
    configs = _config_files(root)

    lines = [
        "# AGENTS.md",
        "",
        "> 由 agent-harness 的 /init 生成，只是初稿：请按实际约定补充、删改。",
        "",
        "## 项目概览",
        "",
        _overview(root),
        "",
        "## 常用命令",
        "",
    ]
    if commands:
        lines += [f"- {label}：`{command}`" for label, command in commands]
    else:
        lines.append("- （未识别到常见构建/测试命令，请补充）")
    lines += ["", "## 目录结构", "", "```", _tree(root), "```"]
    if configs:
        lines += ["", "## 关键配置"]
        lines += [f"- `{item}`" for item in configs]
    lines += [
        "",
        "## 约定",
        "",
        "- 改动代码后先跑上面的测试命令，再给出结论。",
        "- 优先复用已有模块，不要新增重复实现。",
        "- （补充这个仓库特有的约定：错误处理、日志、提交格式……）",
        "",
    ]
    return "\n".join(lines)


def write_agents_md(workspace: str | Path, overwrite: bool = False) -> Path:
    """把初稿写到 `<workspace>/AGENTS.md`。

    overwrite=False 时已存在就抛 AgentsMdExists，由调用方决定是否确认覆盖。
    """
    root = Path(workspace).expanduser().resolve()
    path = root / "AGENTS.md"
    if path.exists() and not overwrite:
        raise AgentsMdExists(str(path))
    path.write_text(draft_agents_md(root), encoding="utf-8")
    return path


def _read_text(path: Path, limit: int = 200_000) -> str:
    try:
        if path.stat().st_size > limit:
            return ""
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _overview(root: Path) -> str:
    """从 README 的第一段正文里取一句简介，取不到就用目录名占位。"""
    readme = next(
        (root / name for name in ("README.md", "readme.md", "README.rst") if (root / name).is_file()),
        None,
    )
    if readme is not None:
        for line in _read_text(readme).splitlines():
            text = line.strip()
            if not text or text.startswith(("#", "!", "[", ">", "|", "-", "*", "=", "`", "<")):
                continue
            if len(text) >= 12:
                return text[:200]
    return f"`{root.name}`（/init 未能从 README 提取简介，请补充一句话说明这个项目做什么）。"


def _tree(root: Path) -> str:
    names: list[str] = []
    try:
        entries = sorted(root.iterdir(), key=lambda item: (item.is_file(), item.name.lower()))
    except OSError:
        return "（无法读取目录）"
    for entry in entries:
        if entry.name in SKIP_NAMES or entry.name.startswith("."):
            continue
        if len(names) >= MAX_TREE_ENTRIES:
            names.append("…")
            break
        names.append(entry.name + ("/" if entry.is_dir() else ""))
    return "\n".join(names) or "（空目录）"


def _detect_commands(root: Path) -> list[tuple[str, str]]:
    """按项目类型猜一组命令，顺序固定，重复的只留第一次出现。"""
    found: list[tuple[str, str]] = []

    def add(label: str, command: str) -> None:
        if all(command != existing for _, existing in found):
            found.append((label, command))

    # Node
    package = root / "package.json"
    if package.is_file():
        manager = "pnpm" if (root / "pnpm-lock.yaml").exists() else (
            "yarn" if (root / "yarn.lock").exists() else "npm"
        )
        install = {"npm": "npm install", "pnpm": "pnpm install", "yarn": "yarn"}[manager]
        add("安装依赖", install)
        try:
            scripts = (json.loads(_read_text(package) or "{}").get("scripts") or {})
        except json.JSONDecodeError:
            scripts = {}
        for key, label in (
            ("test", "运行测试"),
            ("dev", "本地开发"),
            ("build", "构建"),
            ("lint", "代码检查"),
            ("format", "格式化"),
        ):
            if key in scripts:
                add(label, f"{manager} run {key}" if manager != "yarn" else f"yarn {key}")

    # Python
    if (root / "requirements.txt").is_file():
        add("安装依赖", "pip install -r requirements.txt")
    elif (root / "pyproject.toml").is_file():
        add("安装依赖", "pip install -e .")
    if (root / "tests").is_dir() or "pytest" in _read_text(root / "pyproject.toml").lower():
        add("运行测试", "python -m pytest")
    if (root / "cli.py").is_file():
        add("命令行入口", "python cli.py")

    # Go / Rust / Make
    if (root / "go.mod").is_file():
        add("运行测试", "go test ./...")
        add("构建", "go build ./...")
    if (root / "Cargo.toml").is_file():
        add("运行测试", "cargo test")
        add("构建", "cargo build")
    if (root / "Makefile").is_file():
        add("Makefile", "make")

    return found


def _config_files(root: Path) -> list[str]:
    candidates = [
        "pyproject.toml",
        "requirements.txt",
        "package.json",
        "go.mod",
        "Cargo.toml",
        "Makefile",
        "docker-compose.yml",
        ".env.example",
        "mcp.json",
    ]
    return [name for name in candidates if (root / name).exists()]


__all__ = ["AgentsMdExists", "draft_agents_md", "write_agents_md"]
