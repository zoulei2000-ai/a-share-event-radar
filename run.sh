#!/bin/bash
# 启动 A股事件驱动监控仪表盘：http://127.0.0.1:8765
cd "$(dirname "$0")"
python3 -m pip install -q -r requirements.txt 2>/dev/null
exec python3 -W ignore server.py
