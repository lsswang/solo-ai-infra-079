"""确保从仓库根目录运行 pytest 时可以导入 fishguard 包(无需安装)。"""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
