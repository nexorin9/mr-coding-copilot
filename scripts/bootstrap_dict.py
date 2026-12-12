#!/usr/bin/env python3
"""一次性抓取国家医保版 ICD 字典的包装入口。

等价于::

    python -m mr_coding_copilot.bootstrap_dict

供信息科在没有装好包环境的路径下直接 ``python scripts/bootstrap_dict.py``
使用；模块内的退出码语义原样透传：
0 成功 / 2 配置错误 / 3 字典不可用 / 4 字典格式错误。
"""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

# 未 pip install -e 时也能跑：把 src/ 塞进 sys.path（src-layout）
_SRC = Path(__file__).resolve().parent.parent / "src"
if str(_SRC) not in sys.path:
    sys.path.insert(0, str(_SRC))

if __name__ == "__main__":
    # 模块自身以 ``raise SystemExit(main())`` 收尾，SystemExit 原样冒泡
    runpy.run_module("mr_coding_copilot.bootstrap_dict", run_name="__main__")
