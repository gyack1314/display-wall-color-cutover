"""隔离模式（python3 -I）下的测试入口。

``-I`` 会忽略当前目录与 PYTHONPATH，discover 无法导入根目录模块；
由本脚本显式把仓库根目录加入 sys.path 后再加载 tests/ 下的用例。
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

if __name__ == "__main__":
    suite = unittest.TestLoader().discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    sys.exit(1 if result.failures or result.errors else 0)
