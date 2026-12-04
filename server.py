"""事件驱动策略 · A股利多新闻监控仪表盘 —— 本地 Web 服务入口。

运行：python3 server.py    然后打开 http://127.0.0.1:8765
（云端运行见 cloud_scan.py 和 .github/workflows/scan.yml）
"""
from __future__ import annotations

import logging

from flask import Flask, jsonify, request, send_from_directory

from core import scanner, store
from core.config import BASE_DIR, PORT
from core.dashboard import build_dashboard, build_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("werkzeug").setLevel(logging.WARNING)

app = Flask(__name__, static_folder=str(BASE_DIR / "static"), static_url_path="/static")


@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")


@app.get("/api/status")
def api_status():
    return jsonify(build_status())


@app.get("/api/dashboard")
def api_dashboard():
    return jsonify(build_dashboard(int(request.args.get("hours", 24))))


@app.post("/api/scan")
def api_scan():
    ok = scanner.trigger_async("手动")
    return jsonify({"ok": ok, "msg": "已开始扫描" if ok else "正在扫描中"})


@app.post("/api/settings")
def api_settings():
    body = request.get_json(silent=True) or {}
    if "always" in body:
        scanner.state["always"] = bool(body["always"])
    return jsonify({"always": scanner.state["always"]})


@app.get("/api/scans")
def api_scans():
    return jsonify(store.query("SELECT * FROM scans ORDER BY id DESC LIMIT 50"))


if __name__ == "__main__":
    scanner.start_scheduler()
    print(f"\n  A股利多事件监控已启动 → http://127.0.0.1:{PORT}\n")
    app.run(host="127.0.0.1", port=PORT, threaded=True, use_reloader=False)
