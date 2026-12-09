"""Roselia 启动入口。

    python main.py                     # 默认读 config/roselia.yaml
    python main.py -c other.yaml       # 指定配置
    python main.py --no-webui          # 不启 WebUI（纯机器人模式）
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from roselia.cli import main

if __name__ == "__main__":
    main(root=ROOT)
