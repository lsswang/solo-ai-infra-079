#!/usr/bin/env bash
# 一键跑完整交付验收: pytest 全量单测 + 三道硬关脚本。
set -euo pipefail
cd "$(dirname "$0")/.."

echo "########## 1/2  pytest 全量测试 ##########"
python3 -m pytest tests/ -q

echo
echo "########## 2/2  三道硬关验收脚本 ##########"
python3 scripts/verify_gates.py "$@"
