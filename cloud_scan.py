"""云端入口（GitHub Actions 调用）：扫描一次 → 导出静态网站。

用法：
    DATA_DIR=site/state python cloud_scan.py --out site          # 定时：仅交易时段内才扫描
    DATA_DIR=site/state python cloud_scan.py --out site --force  # 手动：任何时间都扫描
    DATA_DIR=site/state python cloud_scan.py --notify-test       # 只发一条微信测试消息
    DATA_DIR=site/state python cloud_scan.py --out site --loop   # 定时：常驻到本时段收盘，每 5 分钟扫描并发布

为什么要 --loop：GitHub 的定时任务高峰期常延迟几十分钟甚至跳过，不能靠它每 5 分钟触发一次。
改为每个交易时段触发一次（多设几个备用时间点），由本进程自己每 5 分钟扫描、自己推送到 gh-pages。
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import timedelta
from urllib.parse import urlparse
from pathlib import Path

from core import market, notify, scanner
from core.config import BASE_DIR, SCAN_INTERVAL_MIN, SESSIONS, SITE_URL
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


def deploy(out: Path) -> bool:
    """把导出的网站（含 state/ 数据库）作为一个全新提交强制推送到 gh-pages，只保留最新一份。"""
    repo, token = os.environ.get("GITHUB_REPOSITORY"), os.environ.get("GITHUB_TOKEN")
    if not repo or not token:
        log.warning("缺少 GITHUB_REPOSITORY / GITHUB_TOKEN，跳过发布")
        return False
    host = urlparse(SITE_URL).hostname
    if host and not host.endswith("github.io"):
        (out / "CNAME").write_text(host + "\n")
    shutil.rmtree(out / ".git", ignore_errors=True)
    steps = [["init", "-q", "-b", "gh-pages"],
             ["config", "user.name", "github-actions[bot]"],
             ["config", "user.email", "41898282+github-actions[bot]@users.noreply.github.com"],
             ["add", "-A"], ["commit", "-q", "-m", "扫描结果"],
             ["push", "-q", "-f", f"https://x-access-token:{token}@github.com/{repo}.git", "gh-pages"]]
    try:
        for a in steps:
            subprocess.run(["git", "-C", str(out), *a], check=True, capture_output=True, text=True, timeout=120)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as e:
        err = (getattr(e, "stderr", "") or str(e)).replace(token, "***")
        log.error("发布到 gh-pages 失败：%s", err[:300])
        return False
    finally:
        shutil.rmtree(out / ".git", ignore_errors=True)
    log.info("已发布到 gh-pages")
    return True


def current_session(t):
    """返回当前（或今天稍后）交易时段的 (开始, 结束)；今天已全部收盘返回 None。"""
    for (sh, sm), (eh, em) in SESSIONS:
        start = t.replace(hour=sh, minute=sm, second=0, microsecond=0)
        end = t.replace(hour=eh, minute=em, second=0, microsecond=0)
        if t <= end + timedelta(minutes=1):
            return start, end
    return None


def run_loop(out: Path) -> None:
    """常驻到本交易时段结束：每 5 分钟（对齐整 5 分）扫描 → 导出 → 发布。"""
    t = market.now()
    sess = current_session(t)
    if not sess or not market.is_trading_day(t):
        log.info("北京时间 %s 今天没有待开始的交易时段，退出", t.strftime("%Y-%m-%d %H:%M"))
        return
    start, end = sess
    if start - t > timedelta(minutes=30):
        log.info("距离开盘还早（%s），退出，等下一个定时触发", start.strftime("%H:%M"))
        return
    if t < start:
        log.info("等待到 %s 开始扫描", start.strftime("%H:%M"))
        time.sleep((start - t).total_seconds())
    log.info("常驻扫描到 %s", end.strftime("%H:%M"))
    last_deploy = None
    while True:
        t = market.now()
        if not market.is_trading_day(t):
            log.info("今天休市，退出")
            break
        res = scanner.run_scan("云端定时")
        log.info("扫描结果：%s", res)
        export_site(out)
        nxt = t.replace(second=0, microsecond=0) + timedelta(minutes=SCAN_INTERVAL_MIN - t.minute % SCAN_INTERVAL_MIN)
        final = nxt > end
        # GitHub Pages 每小时构建次数有软限制：有新快讯、距上次发布满 10 分钟或本时段最后一次时才发布
        if (res or {}).get("new") or final or last_deploy is None or t - last_deploy >= timedelta(minutes=10):
            if deploy(out):
                last_deploy = t
        if final:
            break
        time.sleep(max(5.0, (nxt - market.now()).total_seconds()))
    log.info("本时段扫描结束")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="site")
    ap.add_argument("--force", action="store_true", help="忽略交易时段限制")
    ap.add_argument("--reanalyze", type=int, default=0, help="扫描后把最近 N 条规则判定的重大利多交给 Claude 重新分析")
    ap.add_argument("--loop", action="store_true", help="常驻到本交易时段收盘，每 5 分钟扫描并发布到 gh-pages")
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

    if args.loop:
        run_loop(Path(args.out))
        set_output("scanned", "false")   # 循环模式自己发布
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
