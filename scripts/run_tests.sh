#!/usr/bin/env bash
# 运行全部规则与 HTTP 冒烟测试。用法: bash scripts/run_tests.sh
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT}"
python3 -m unittest discover -s tests -v "$@"
