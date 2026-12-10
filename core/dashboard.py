"""仪表盘数据：本地网站（Flask API）和云端静态导出共用。只保留利多新闻与利多信号。"""
from __future__ import annotations

from datetime import timedelta

from . import llm, market, rules, scanner, store
from .config import MAJOR_THRESHOLD, SCAN_INTERVAL_MIN
from .market import universe

INDICES = (("000001", "1.000001", "上证指数"), ("399006", "0.399006", "创业板指"),
           ("HSI", "100.HSI", "恒生指数"), ("HSTECH", "124.HSTECH", "恒生科技"),
           ("NDX", "100.NDX", "纳斯达克"), ("SPX", "100.SPX", "标普500"))


def build_status(cloud: bool = False) -> dict:
    t = market.now()
    always = scanner.state["always"] and not cloud
    nxt = market.next_scan_time(t, always)
    snap = market.index_snapshot() or {}
    last = scanner.state["last"]
    if last is None:  # 云端每次都是新进程，从数据库取最近一次扫描
        rows = store.query("SELECT * FROM scans WHERE finished_at IS NOT NULL ORDER BY id DESC LIMIT 1")
        if rows:
            r = rows[0]
            last = {"id": r["id"], "started_at": (r["started_at"] or "")[11:], "trigger": r["trigger"],
                    "seconds": 0, "new": r["new_count"], "major": r["major_count"],
                    "signals": r["signal_count"], "error": r["error"] or "", "mode": r["mode"],
                    "finished_at": r["finished_at"]}
    return {
        "now": t.strftime("%Y-%m-%d %H:%M:%S"),
        "phase": market.market_phase(t),
        "phases": market.market_phases(t),
        # 接下来 3 天的自动扫描窗口（网页据此显示下次扫描时间）
        "windows": [[a.strftime("%Y-%m-%d %H:%M:%S"), b.strftime("%Y-%m-%d %H:%M:%S"), name]
                    for a, b, name in market.scan_windows(t, days=3) if b >= t],
        "always": always,
        "interval_min": SCAN_INTERVAL_MIN,
        "next_scan": nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else None,
        "scanning": scanner.state["scanning"],
        "progress": scanner.state["progress"],
        "last_scan": last,
        "llm": llm.status(),
        "indices": [{"code": c, "secid": sid, "name": n, "price": (snap.get(c) or {}).get("price"),
                     "pct": (snap.get(c) or {}).get("pct")} for c, sid, n in INDICES],
        "cloud": cloud,
    }


def build_dashboard(hours: int) -> dict:
    hours = max(1, min(int(hours), 24 * 7))
    since = (market.now() - timedelta(hours=hours)).strftime("%Y-%m-%d %H:%M:%S")
    universe.ensure()

    news = store.query("SELECT id, source, time, title, content, url, secids, importance, label, event_type, keywords, "
                       "themes, boards, analysis, analyzed_by, is_major, policy FROM news "
                       "WHERE time >= ? AND label = '利好' ORDER BY time DESC LIMIT 400", (since,))
    sigs = store.query("SELECT s.*, n.title AS news_title, n.time AS news_time, n.importance AS news_imp, "
                       "n.analyzed_by AS news_by FROM signals s "
                       "JOIN news n ON n.id = s.news_id WHERE n.time >= ? AND s.direction = '利好' "
                       "ORDER BY n.time DESC", (since,))

    for s in sigs:
        s["secid"] = universe.secid(s["code"], s["market"])
        s["mkt"] = market.mkt_of(s["code"])
    secids = [s["secid"] for s in sigs if s["secid"]]
    board_count: dict[str, dict] = {}
    for n in news:
        for b in n.get("boards") or []:
            e = board_count.setdefault(b["bk"], {"bk": b["bk"], "name": b["name"], "count": 0, "major": 0})
            e["count"] += 1
            e["major"] += n["is_major"]
    q = market.quotes(secids + [f"90.{bk}" for bk in board_count if bk.startswith("BK")])

    def live(code):
        x = q.get(code) or {}
        return {"price": x.get("price"), "pct": x.get("pct")}

    by_news: dict[str, list] = {}
    for s in sigs:
        s["live"] = live(s["code"])
        s["limit"] = market.limit_pct(s["code"], s["name"])
        # 上涨确定性：发出信号时（用于历史检验）与按现价（用于展示）
        args = (s["relation"], s["confidence"], s["news_imp"], s["news_by"])
        s["cert0"], s["level0"] = rules.certainty(*args, s["pct_at_signal"], s["limit"])
        s["cert"], s["level"] = rules.certainty(*args, s["live"]["pct"], s["limit"])
        lp, fp = s["live"]["price"], s["price_at_signal"]
        s["since_pct"] = round((lp / fp - 1) * 100, 2) if lp and fp else None
        by_news.setdefault(s["news_id"], []).append(s)
    for n in news:
        n["signals"] = by_news.get(n["id"], [])
        # 新闻涉及的市场（网页按市场筛选用）：标注的个股 + 受益股；都没有时视为 A股
        mk = {market.mkt_of_em(x.partition(".")[0]) for x in (n.pop("secids", None) or [])}
        mk |= {s["mkt"] for s in n["signals"]}
        n["mkts"] = sorted(m for m in mk if m) or ["A"]

    # 受益股排行（按股票聚合）
    agg: dict[str, dict] = {}
    for s in sorted(sigs, key=lambda x: x["created_at"]):
        e = agg.get(s["code"])
        if e is None:
            e = agg[s["code"]] = {"code": s["code"], "name": s["name"], "market": s["market"], "mkt": s["mkt"],
                                  "secid": s["secid"], "count": 0, "score": 0.0, "best": s,
                                  "first_price": s["price_at_signal"], "first_time": s["news_time"],
                                  "relations": set(), "logics": [], "news": []}
        e["count"] += 1
        e["score"] += s["score"] or 0
        if s["cert"] > e["best"]["cert"]:
            e["best"] = s
        e["relations"].add(s["relation"] or "")
        if s["logic"] and s["logic"] not in e["logics"]:
            e["logics"].append(s["logic"])
        e["news"].append(s["news_title"])
        e["last_time"] = s["news_time"]
    ranking = []
    for e in agg.values():
        lv = live(e["code"])
        fp = e["first_price"]
        e["since_pct"] = round((lv["price"] / fp - 1) * 100, 2) if lv["price"] and fp else None
        e["live"] = lv
        e["relations"] = sorted(r for r in e["relations"] if r)
        rel = "直接" if "直接" in e["relations"] else (e["relations"][0] if e["relations"] else "题材")
        conf = 0.7 if rel == "直接" else 0.45
        e["rel"], e["conf"] = rel, conf
        # 确定性取该股各条信号中最高的一条（按现价）
        b = e.pop("best")
        e["cert_args"] = [b["relation"], b["confidence"], b["news_imp"], b["news_by"]]
        e["cert"], e["level"] = b["cert"], b["level"]
        e["avg_imp"] = round(min(100, e["score"] / max(1, e["count"]) / conf), 1)
        e["limit"] = market.limit_pct(e["code"], e["name"])
        e["action"], e["note"] = rules.advice("利好", rel, conf, e["avg_imp"], lv["pct"], e["limit"])
        e["news"] = e["news"][-3:][::-1]
        ranking.append(e)
    # 按信号后收益从高到低排（没有行情的排最后），同收益时确定性高的在前
    ranking.sort(key=lambda x: (x["since_pct"] is None, -(x["since_pct"] or 0), -(x["cert"] or 0)))

    boards = []
    for b in board_count.values():
        b["pct"] = (q.get(b["bk"]) or {}).get("pct") if b["bk"].startswith("BK") else None
        boards.append(b)
    boards.sort(key=lambda x: (-x["major"], -x["count"]))

    perf = [e["since_pct"] for e in ranking if e["since_pct"] is not None]
    # 按「发出信号时的确定性档位」统计信号后实际上涨占比，检验打分是否靠谱
    cert_stats = {}
    for lv in ("高", "中", "低"):
        xs = [s["since_pct"] for s in sigs if s["level0"] == lv and s["since_pct"] is not None]
        cert_stats[lv] = {"n": len(xs), "up_rate": round(sum(1 for x in xs if x > 0) / len(xs) * 100) if xs else None,
                          "avg": round(sum(xs) / len(xs), 2) if xs else None}
    kpi = {
        "news": len(news),
        "major": sum(n["is_major"] for n in news),
        "signals": len(sigs),
        "stocks": len(ranking),
        "avg_since": round(sum(perf) / len(perf), 2) if perf else None,
        "win_rate": round(sum(1 for p in perf if p > 0) / len(perf) * 100) if perf else None,
        "cert_stats": cert_stats,
        "scans": store.query("SELECT COUNT(*) AS c FROM scans WHERE started_at >= ?", (since,))[0]["c"],
    }
    return {"hours": hours, "kpi": kpi, "news": news, "ranking": ranking[:60], "boards": boards[:24],
            "major_threshold": MAJOR_THRESHOLD, "generated_at": market.now().strftime("%Y-%m-%d %H:%M:%S")}
