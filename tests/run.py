"""跑全部离线测试：.venv/bin/python -m tests.run

不联网、不花 token：模型响应由脚本提供，工具与接口都是真实执行。
"""

from __future__ import annotations

import sys

from . import test_harness, test_mcp, test_web
from .helpers import Report


def main() -> int:
    total = failed = 0
    for suite in (test_harness, test_mcp, test_web):
        report = Report(suite.__name__)
        print(f"\n[{suite.__name__}]")
        suite.run(report)
        total += len(report.items)
        failed += len(report.failures)

    print(f"\n{total - failed}/{total} 通过")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
