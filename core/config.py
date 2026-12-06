"""全局配置。全部可用环境变量覆盖。"""
from __future__ import annotations

import os
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("DATA_DIR") or BASE_DIR / "data")
DATA_DIR.mkdir(parents=True, exist_ok=True)
DB_PATH = DATA_DIR / "monitor.db"

TZ = ZoneInfo("Asia/Shanghai")

PORT = int(os.environ.get("PORT", "8765"))
SCAN_INTERVAL_MIN = int(os.environ.get("SCAN_INTERVAL_MIN", "5"))   # 扫描间隔（分钟）
# 交易时段（含 9:15 集合竞价，捕捉隔夜消息）
SESSIONS = [((9, 15), (11, 30)), ((13, 0), (15, 0))]

# 非交易时段是否也自动扫描（演示/调试用，页面上可切换）
ALWAYS_SCAN = os.environ.get("ALWAYS_SCAN", "0") == "1"

# 规则引擎：重要度达到此值视为「重大事件」
MAJOR_THRESHOLD = int(os.environ.get("MAJOR_THRESHOLD", "55"))
# 送入 Claude 深度分析的最低重要度与每次扫描最多条数（控制成本）
LLM_MIN_IMPORTANCE = int(os.environ.get("LLM_MIN_IMPORTANCE", "35"))
LLM_MAX_ITEMS = int(os.environ.get("LLM_MAX_ITEMS", "12"))
LLM_MODEL = os.environ.get("LLM_MODEL", "claude-opus-5-5")
LLM_EFFORT = os.environ.get("LLM_EFFORT", "medium")
# Claude Code（订阅）通道：模型与超时；只在规则判定为「重大利多」时调用，节省额度
LLM_CLI_MODEL = os.environ.get("LLM_CLI_MODEL", "sonnet")
LLM_CLI_TIMEOUT = int(os.environ.get("LLM_CLI_TIMEOUT", "240"))
LLM_CLI_MAX_ITEMS = int(os.environ.get("LLM_CLI_MAX_ITEMS", "6"))
# 数据保留天数
KEEP_DAYS = int(os.environ.get("KEEP_DAYS", "30"))
# 设为 0 可强制只用规则引擎
LLM_ENABLED = os.environ.get("LLM_ENABLED", "1") == "1"

# 微信推送（渠道密钥见 core/notify.py）：只推最近 N 分钟内新出现的重大利多
NOTIFY_ENABLED = os.environ.get("NOTIFY_ENABLED", "1") == "1"
NOTIFY_MAX_AGE_MIN = int(os.environ.get("NOTIFY_MAX_AGE_MIN", "60"))
NOTIFY_MIN_IMPORTANCE = int(os.environ.get("NOTIFY_MIN_IMPORTANCE", "0"))   # 0=所有重大利多都推
SITE_URL = os.environ.get("SITE_URL", "https://news.miniso.ai")

HTTP_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/120.0 Safari/537.36",
    "Referer": "https://finance.eastmoney.com/",
}
