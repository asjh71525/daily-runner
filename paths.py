"""執行期路徑解析（支援原始碼與 PyInstaller 打包後的 .exe）"""
from __future__ import annotations

import sys
from pathlib import Path


def get_root() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


ROOT = get_root()
