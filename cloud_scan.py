"""云端入口（GitHub Actions 调用）：扫描一次 → 导出静态网站。

用法：
    DATA_DIR=site/state python cloud_scan.py --out site          # 定时：仅交易时段内才扫描
    DATA_DIR=site/state python cloud_scan.py --out site --force  # 手动：任何时间都扫描
    DATA_DIR=site/state python cloud_scan.py --notify-test       # 只发一条微信测试消息
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import sys
from pathlib import Path

from core import market, notify, scanner
from core.config import BASE_DIR
from core.dashboard import build_dashboard, build_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("cloud")


def in_cloud_window(t) -> bool:
    """GitHub 定时任务常有延迟，窗口比交易时段略宽：交易日 9:10–11:45、12:55–15:20。"""
    m = t.hour * 60 + t.minute
    in_time = (9 * 60 + 10 <= m <= 11 * 60 + 45) or (12 * 60 + 55 <= m <= 15 * 60 + 20)
    return in_time and market.is_trading_day(t)


def set_output(key: str, value: str) -> None:
    path = os.environ.get("GITHUB_OUTPUT")
    if path:
        with open(path, "a") as f:
            f.write(f"{key}={value}\n")


def export_site(out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    (out / "data").mkdir(exist_ok=True)
    shutil.copytree(BASE_DIR / "static", out / "static", dirs_exist_ok=True)
    html = (BASE_DIR / "static" / "index.html").read_text("utf-8")
    html = html.replace('<script src="static/app.js">',
                        '<script>window.STATIC_MODE = true;</script>\n<script src="static/app.js">')
    (out / "index.html").write_text(html, "utf-8")
    (out / ".nojekyll").write_text("")

    def dump(name, obj):
        (out / "data" / name).write_text(json.dumps(obj, ensure_ascii=False, default=str), "utf-8")

    dump("status.json", build_status(cloud=True))
    for h in (24, 72, 168):
        dump(f"dashboard_{h}.json", build_dashboard(h))
    log.info("静态网站已导出到 %s", out)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site")
    ap.add_argument("--force", action="store_true", help="忽略交易时段限制")
    ap.add_argument("--reanalyze", type=int, default=0, help="扫描后把最近 N 条规则判定的重大利多交给 Claude 重新分析")
    ap.add_argument("--notify-test", action="store_true", help="向已配置的微信渠道发一条测试消息")
    args = ap.parse_args()

    if args.notify_test:
        chans = notify.channels()
        if not chans:
            log.error("没有配置任何推送渠道（WECOM_WEBHOOK / WXPUSHER_SPT / PUSHPLUS_TOKEN / SERVERCHAN_SENDKEY）")
            sys.exit(1)
        log.info("测试推送渠道：%s", "、".join(chans))
        results = notify.send_test()
        for r in results:
            log.info("%s：%s", r["channel"], "成功" if r["ok"] else "失败 " + r["msg"])
        set_output("scanned", "false")
        if not all(r["ok"] for r in results):
            sys.exit(1)
        return

    t = market.now()
    if not args.force and not in_cloud_window(t):
        log.info("北京时间 %s 不在交易时段，跳过本次扫描", t.strftime("%Y-%m-%d %H:%M"))
        set_output("scanned", "false")
        return
    res = scanner.run_scan("云端手动" if args.force else "云端定时")
    log.info("扫描结果：%s", res)
    if args.reanalyze:
        r = scanner.reanalyze(args.reanalyze)
        log.info("Claude 重新分析：%s", json.dumps(r, ensure_ascii=False))
    export_site(Path(args.out))
    set_output("scanned", "true")


if __name__ == "__main__":
    main()
