"""云端入口（GitHub Actions 调用）：扫描一次 → 导出静态网站。

用法：
    DATA_DIR=site/state python cloud_scan.py --out site          # 定时：仅交易时段内才扫描
    DATA_DIR=site/state python cloud_scan.py --out site --force  # 手动：任何时间都扫描
    DATA_DIR=site/state python cloud_scan.py --notify-test       # 只发一条微信测试消息
    DATA_DIR=site/state python cloud_scan.py --out site --loop   # 定时：常驻到本时段收盘，每 5 分钟扫描并发布

为什么要 --loop：GitHub 的定时任务很不可靠（本仓库甚至一次都没触发过），不能靠它每 5 分钟触发一次。
改为常驻运行：本进程自己在扫描窗口内每 5 分钟扫描、推送到 gh-pages，窗口之间等待；
单次运行满 5 小时 20 分退出，工作流最后一步自动启动下一个运行接力（定时任务只作备用）。
"""
from __future__ import annotations

import argparse
import hashlib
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

from core import market, notify, perf, scanner
from core.config import BASE_DIR, SCAN_INTERVAL_MIN, SITE_URL
from core.dashboard import build_dashboard, build_status

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("cloud")


def in_cloud_window(t) -> bool:
    """单次扫描模式：处于扫描窗口（允许 15 分钟延迟）。"""
    return market.current_window(t, grace_min=15) is not None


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
    # 版本号 = 前端文件内容摘要：改版后浏览器不会继续用缓存里的旧 JS/CSS
    ver = hashlib.md5(b"".join((BASE_DIR / "static" / f).read_bytes() for f in ("app.js", "style.css"))).hexdigest()[:8]
    html = html.replace('href="static/style.css"', f'href="static/style.css?v={ver}"')
    html = html.replace('<script src="static/app.js">',
                        f'<script>window.STATIC_MODE = true;</script>\n<script src="static/app.js?v={ver}">')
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


# GitHub Actions 单个任务最长 6 小时：运行满这个时长就退出，由工作流最后一步启动下一个运行接力
MAX_LOOP = timedelta(hours=5, minutes=20)


def run_loop(out: Path) -> None:
    """常驻运行 MAX_LOOP：扫描窗口内（白天 A股/港股、夜间美股）每 5 分钟（对齐整 5 分）扫描 → 导出 → 发布；
    窗口之间（午休、收盘后、周末）就等待，到下一个窗口自动继续。到时退出，由工作流接力启动下一个运行。"""
    deadline = market.now() + MAX_LOOP
    log.info("常驻运行到 %s", deadline.strftime("%m-%d %H:%M"))
    last_deploy = None
    while market.now() < deadline:
        t = market.now()
        win = market.current_window(t, grace_min=0)
        if not win:
            nxt = next((w for w in market.scan_windows(t, days=3) if w[0] > t), None)
            wake = min(nxt[0], deadline) if nxt else deadline
            log.info("不在扫描窗口，等待到 %s%s", wake.strftime("%m-%d %H:%M"),
                     f"（{nxt[2]}窗口开始）" if nxt and wake == nxt[0] else "（交给下一个运行）")
            time.sleep(max(5.0, (wake - market.now()).total_seconds()))
            continue
        res = scanner.run_scan("云端定时")
        log.info("扫描结果：%s", res)
        export_site(out)
        nxt = t.replace(second=0, microsecond=0) + timedelta(minutes=SCAN_INTERVAL_MIN - t.minute % SCAN_INTERVAL_MIN)
        final = nxt > win[1] or nxt >= deadline
        # GitHub Pages 每小时构建次数有软限制：有新快讯、距上次发布满 10 分钟、窗口最后一次或本运行最后一次才发布
        if (res or {}).get("new") or final or last_deploy is None or t - last_deploy >= timedelta(minutes=10):
            if deploy(out):
                last_deploy = t
        if nxt >= deadline:
            break
        time.sleep(max(5.0, (nxt - market.now()).total_seconds()))
    log.info("本次常驻运行结束")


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

    try:  # 旧信号补买入价，并补算当日/次日收益（真实口径统计用）
        log.info("信号补买入价 %d 条", perf.backfill_entries())
        perf.fill(force=True)
    except Exception as e:  # noqa: BLE001
        log.warning("信号效果补算失败：%s", e)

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
