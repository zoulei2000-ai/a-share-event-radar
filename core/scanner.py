"""扫描主流程 + 定时调度（交易时段每 5 分钟一次）。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time

from . import llm, market, notify, perf, rules, sources, store
from .config import (ALWAYS_SCAN, LLM_CLI_MAX_ITEMS, LLM_MAX_ITEMS, LLM_MIN_IMPORTANCE, LLM_POLICY_MAX,
                     MAJOR_THRESHOLD)
from .market import universe

log = logging.getLogger(__name__)


# ---------------- 去重 ----------------
def _bigrams(s: str) -> set[str]:
    s = re.sub(r"[\W_]+", "", s)
    return {s[i:i + 2] for i in range(len(s) - 1)}


def _is_dup(bg: set[str], pool: list[set[str]]) -> bool:
    if len(bg) < 4:
        return False
    for other in pool:
        if other and len(bg & other) / len(bg | other) > 0.55:
            return True
    return False


def _policy_candidates(fresh: list[dict]) -> list[dict]:
    """本次要送 Claude 的中央政策新闻：同一份政策的连发快讯（及近 3 小时已分析过的）只取重要度最高的一条。"""
    recent = store.query("SELECT title FROM news WHERE policy IS NOT NULL AND analyzed_by = 'claude' "
                         "AND created_at >= datetime('now', '+8 hours', '-3 hours')")
    seen = [r["title"] for r in recent]
    out = []
    for n in sorted([n for n in fresh if n.get("policy")], key=lambda x: (x["policy"] != "中央", -x["importance"])):
        if any(rules.same_policy(n["title"], t) for t in seen):
            continue
        seen.append(n["title"])
        out.append(n)
    return out[:LLM_POLICY_MAX]


# ---------------- 关联识别 ----------------
def _split_secids(secids: list[str]) -> tuple[list[dict], list[str], bool]:
    """新闻标注的代码 → 直接关联个股（A股/港股/美股）、A股板块、是否只关联其它海外市场。"""
    direct, boards = [], []
    foreign = False
    for sid in secids:
        mkt, _, code = sid.partition(".")
        if mkt in ("0", "1") and re.fullmatch(r"\d{6}", code):
            s = universe.stocks.get(code)
            if s:
                direct.append(s)
        elif market.mkt_of_em(mkt) in ("HK", "US"):
            s = universe.stocks.get(code) or universe.add_foreign(sid)
            if s:
                direct.append(s)
        elif mkt == "90" and code.startswith("BK"):
            boards.append(code)
        else:
            foreign = True
    return direct, boards, foreign and not direct and not boards


def _rule_analysis(n: dict, direct: list[dict], boards: list[dict]) -> dict:
    label = n["label"]
    bene = []
    if label == "利好":
        for s in direct:
            bene.append({"code": s["code"], "name": s["name"], "relation": "直接",
                         "logic": f"新闻主体（{n['event_type']}：{'、'.join(n['keywords'][:3])}）", "confidence": 0.7})
        if n["is_major"]:
            for b in [x for x in boards if x["bk"].startswith("BK")][:2]:
                for s in market.board_leaders(b["bk"], n=3):
                    if len(bene) >= 8:
                        break
                    if any(x["code"] == s["code"] for x in bene):
                        continue
                    bene.append({"code": s["code"], "name": s["name"], "relation": "题材",
                                 "logic": f"「{b['name']}」板块{s['tag']}股，受题材催化", "confidence": 0.4})
    if label == "利好":
        adv = "利好事件，关注竞价是否高开放量；高开过多则不追，等分时回踩" if n["is_major"] else "一般性利好，跟踪观察"
    elif label == "利空":
        adv = "利空事件，相关持仓注意风险，回避"
    else:
        adv = "中性资讯，暂无明确交易方向"
    out = {"summary": (n["content"] or n["title"])[:90], "beneficiaries": bene,
           "advice": adv, "risk": "规则引擎基于关键词判断，可能误判消息性质或已被市场预期"}
    if n.get("policy"):
        out["sectors"] = n.get("themes") or []
    return out


LLM_MKT = {"A股": "A", "港股": "HK", "美股": "US"}


def _validate_llm_stocks(lst: list[dict]) -> list[dict]:
    """核对 Claude 给出的股票：代码/名称必须能在股票池或行情里查到，否则丢弃（防止模型幻觉）。"""
    out, unknown = [], []
    for x in lst or []:
        mk = LLM_MKT.get(x.get("market"))
        s = universe.lookup(x.get("code", ""), mk) or universe.lookup(x.get("name", ""), mk)
        # 代码与名称不符时以名称为准
        if s and x.get("name") and s["name"] != x["name"]:
            s2 = universe.lookup(x["name"], mk)
            s = s2 or s
        if s:
            out.append(dict(x, code=s["code"], name=s["name"]))
        elif mk in ("HK", "US"):  # 股票池外的港美股（如小市值美股）：用行情接口确认存在
            unknown.append((x, market.norm_code(x.get("code", ""), mk), mk))
    if unknown:
        sids = [f"116.{c}" if mk == "HK" else f"{em}.{c}" for _, c, mk in unknown
                for em in ((116,) if mk == "HK" else (105, 106, 107))]
        q = market.quotes(sids)
        for x, c, mk in unknown:
            if c in q and q[c].get("price"):
                s = universe.add_foreign(f"{q[c]['market']}.{c}")
                s["name"] = q[c]["name"] or s["name"]
                out.append(dict(x, code=c, name=s["name"]))
    seen = set()
    return [x for x in out if not (x["code"] in seen or seen.add(x["code"]))]


def _apply_llm(n: dict, a: dict) -> None:
    """把 Claude 的分析结果合并到新闻上。"""
    a["beneficiaries"] = _validate_llm_stocks(a.get("beneficiaries"))
    n["analysis"] = a
    n["analyzed_by"] = "claude"
    n["importance"] = int(a["importance"]) * 20
    n["label"] = a["sentiment"]
    n["sentiment"] = {"利好": 0.8, "利空": -0.8}.get(a["sentiment"], 0.0)
    n["event_type"] = a["event_type"]
    n["is_major"] = int(n["importance"] >= 60)


def _write_signals(news: list[dict], now_s: str) -> int:
    """为重大利多新闻的受益股写入信号，返回条数。
    - 只用 Claude 分析过的新闻（没有配置 Claude 时才用规则引擎），规则引擎的分析只做参考
    - 不给 ST 股、上市头几天的新股发信号
    - 所在市场正在交易：信号价即买入价；还没开盘：买入价留空，开盘后第一次扫描补上（见 fill_entries）"""
    use_rules = not llm.available()
    rows = [(n, b) for n in news if n["is_major"] and n["label"] == "利好"
            and (n["analyzed_by"] == "claude" or use_rules)
            for b in (n.get("analysis") or {}).get("beneficiaries", [])
            if not rules.is_special(b["code"], b.get("name", ""))]
    q = market.quotes([universe.secid(b["code"]) for _, b in rows if universe.secid(b["code"])])
    phases = market.market_phases(market.now())
    for n, s in rows:
        qq = q.get(s["code"], {})
        conf = float(s.get("confidence") or 0.5)
        lim = market.limit_pct(s["code"], s["name"])
        trading = phases.get(market.mkt_of(s["code"])) == "交易中"
        pct = qq.get("pct") if trading else None   # 没开盘时的涨幅是上一交易日的，不能用来判断「已涨多少」
        act, note = rules.advice("利好", s.get("relation", "题材"), conf, n["importance"], pct, lim)
        store.insert_signal({
            "news_id": n["id"], "code": s["code"], "market": universe.stocks.get(s["code"], {}).get("market"),
            "name": s["name"], "direction": "利好", "relation": s.get("relation"), "logic": s.get("logic"),
            "confidence": conf, "score": round(n["importance"] * conf, 1), "action": act, "action_note": note,
            "price_at_signal": qq.get("price"), "pct_at_signal": qq.get("pct"), "created_at": now_s,
            "pre": int(not trading),
            **({"entry_price": qq.get("price"), "entry_pct": qq.get("pct"), "entry_at": now_s}
               if trading and qq.get("price") else {}),
        })
    return len(rows)


def fill_entries() -> int:
    """盘前/休市时发出的信号：所在市场开盘后，用第一次扫描的价格作为买入价（≈开盘价），并按实际高开幅度重新给建议。"""
    rows = store.query("SELECT s.id, s.code, s.market, s.name, s.relation, s.confidence, n.importance "
                       "FROM signals s JOIN news n ON n.id = s.news_id WHERE s.entry_price IS NULL "
                       "AND s.created_at >= datetime('now', '+8 hours', '-4 days')")
    phases = market.market_phases(market.now())
    rows = [r for r in rows if phases.get(market.mkt_of(r["code"])) == "交易中"]
    if not rows:
        return 0
    q = market.quotes([universe.secid(r["code"], r["market"]) for r in rows if universe.secid(r["code"], r["market"])])
    now_s = market.now().strftime("%Y-%m-%d %H:%M:%S")
    k = 0
    for r in rows:
        qq = q.get(r["code"]) or {}
        if not qq.get("price"):
            continue
        act, note = rules.advice("利好", r["relation"] or "题材", r["confidence"] or 0.5, r["importance"] or 0,
                                 qq.get("pct"), market.limit_pct(r["code"], r["name"]))
        store.execute("UPDATE signals SET entry_price=?, entry_pct=?, entry_at=?, action=?, action_note=? WHERE id=?",
                      (qq["price"], qq.get("pct"), now_s, act, note, r["id"]))
        k += 1
    return k


def reanalyze(limit: int = 3) -> dict:
    """把最近由规则引擎处理的中央政策和重大利多交给 Claude 重新分析（用于验证 Claude 通道或补分析）。"""
    universe.ensure()
    # 补标最近 3 天新闻的中央政策（旧数据没有这一列）
    for r in store.query("SELECT id, title, content FROM news WHERE policy IS NULL "
                         "AND time >= datetime('now', '+8 hours', '-3 days')"):
        p = rules.policy_info(r["title"], r["content"] or "")
        if p:
            store.execute("UPDATE news SET policy = ? WHERE id = ?", (p["level"], r["id"]))
    pol = store.query("SELECT * FROM news WHERE policy IS NOT NULL AND analyzed_by = 'rules' "
                      "AND time >= datetime('now', '+8 hours', '-3 days') ORDER BY time DESC")
    pol = _policy_candidates([dict(n, importance=n["importance"] or 0) for n in pol])[:limit]
    major = store.query("SELECT * FROM news WHERE label = '利好' AND is_major = 1 AND analyzed_by = 'rules' "
                        "AND policy IS NULL ORDER BY time DESC LIMIT ?", (max(0, limit - len(pol)),))
    rows = pol + major
    if not rows or not llm.available():
        return {"sent": len(rows), "analyzed": 0, "backend": llm.backend(), "error": "无可分析新闻或 Claude 未配置"}
    payload = []
    for n in rows:
        names = [f"{b['name']}({market.MKT_LABEL.get(market.mkt_of(b['code']))} {b['code']})"
                 for b in (n.get("analysis") or {}).get("beneficiaries", [])]
        tag = f"【{'中央政策' if n['policy'] == '中央' else '部委政策'}】" if n.get("policy") else ""
        payload.append({"id": n["id"], "time": n["time"], "title": n["title"], "content": n["content"],
                        "hints": tag + (("个股：" + "、".join(names)) if names else "")})
    res = llm.analyze_batch(payload)
    done = []
    for n in rows:
        a = res.get(n["id"])
        if not a:
            continue
        _apply_llm(n, a)
        store.execute("UPDATE news SET analysis=?, analyzed_by=?, importance=?, label=?, sentiment=?, "
                      "event_type=?, is_major=? WHERE id=?",
                      (json.dumps(n["analysis"], ensure_ascii=False), "claude", n["importance"], n["label"],
                       n["sentiment"], n["event_type"], n["is_major"], n["id"]))
        store.execute("DELETE FROM signals WHERE news_id=?", (n["id"],))
        done.append(n)
    _write_signals(done, market.now().strftime("%Y-%m-%d %H:%M:%S"))
    return {"sent": len(rows), "analyzed": len(done), "backend": llm.backend(),
            "error": llm.status()["last_error"],
            "results": [{"title": n["title"], "policy": n.get("policy"), "importance": n["importance"],
                         "label": n["label"], "strength": n["analysis"].get("policy_strength"),
                         "sectors": n["analysis"].get("sectors"),
                         "beneficiaries": [(b["name"], b["code"], b["relation"], b.get("confidence"), b["logic"])
                                           for b in n["analysis"]["beneficiaries"]],
                         "advice": n["analysis"].get("advice")} for n in done]}


# ---------------- 一次扫描 ----------------
_scan_lock = threading.Lock()
state = {"scanning": False, "last": None, "always": ALWAYS_SCAN, "last_slot": None, "progress": ""}


def run_scan(trigger: str = "定时") -> dict | None:
    if not _scan_lock.acquire(blocking=False):
        return None
    state["scanning"] = True
    t0 = market.now()
    scan_id = store.execute("INSERT INTO scans (started_at, trigger) VALUES (?, ?)",
                            (t0.strftime("%Y-%m-%d %H:%M:%S"), trigger))
    result = {"id": scan_id, "fetched": 0, "new": 0, "major": 0, "signals": 0, "mode": "rules", "error": ""}
    try:
        state["progress"] = "加载股票池"
        universe.ensure()
        state["progress"] = "抓取快讯"
        first_run = store.count_news() == 0
        raw = sources.fetch_all(stop_ids=store.recent_ids(), first_run=first_run)
        result["fetched"] = len(raw)

        # 新增 + 去重（跨源相似标题）
        known = store.existing_ids([r["id"] for r in raw])
        pool = [_bigrams(t) for t in store.recent_titles()]
        fresh = []
        for r in sorted(raw, key=lambda x: (x["source"] != "东方财富", x["time"])):
            if r["id"] in known or not r["title"]:
                continue
            bg = _bigrams(r["title"])
            if _is_dup(bg, pool):
                continue
            pool.append(bg)
            fresh.append(r)
        result["new"] = len(fresh)

        # 规则分析
        state["progress"] = f"分析 {len(fresh)} 条新快讯"
        for n in fresh:
            direct, bks, foreign_only = _split_secids(n["secids"])
            for s in universe.find_names_in_text(n["title"], n["content"]):
                if all(s["code"] != d["code"] for d in direct):
                    direct.append(s)
            n["_direct"], n["_bks"], n["_foreign"] = direct, bks, foreign_only
        # 新闻里出现但本地还不认识的板块：用行情接口取名字
        unknown = {b for n in fresh for b in n["_bks"] if b not in universe.boards}
        if unknown:
            for bk, x in market.quotes([f"90.{b}" for b in unknown]).items():
                universe.remember_board(bk, x["name"])
        # 关联个股行情：A股市值用于计算 订单/收购金额 占市值比；股票池外的港美股用行情补全名称
        dq = market.quotes([s["secid"] for n in fresh for s in n["_direct"]])
        for s in {s["code"]: s for n in fresh for s in n["_direct"]}.values():
            if s["name"] == s["code"] and (dq.get(s["code"]) or {}).get("name"):
                s["name"] = dq[s["code"]]["name"]
        for n in fresh:
            direct, bks = n["_direct"], n["_bks"]
            mcaps = [dq[s["code"]]["mcap"] for s in direct[:1]
                     if s.get("mkt", "A") == "A" and (dq.get(s["code"]) or {}).get("mcap")]
            mcap_yi = mcaps[0] / 1e8 if mcaps else None
            n.update(rules.analyze(n["title"], n["content"], len(direct), len(bks), n["_foreign"], mcap_yi))
            if not bks:
                for t in n["themes"]:
                    bk = universe.find_board(t)
                    if bk and bk not in bks:
                        bks.append(bk)
            n["_direct"] = direct
            n["boards"] = [{"bk": b, "name": universe.boards.get(b, b)} for b in bks if b in universe.boards]
            # 板块列表暂不可用时，用识别出的题材名兜底展示
            for t in n["themes"]:
                if not any(t in b["name"] or b["name"] in t for b in n["boards"]):
                    n["boards"].append({"bk": "T:" + t, "name": t})
            n["is_major"] = int(n["importance"] >= MAJOR_THRESHOLD and
                                (n["label"] != "中性" or n["importance"] >= MAJOR_THRESHOLD + 15))
            n["analyzed_by"] = "rules"

        # Claude 深度分析（只送重要度较高的若干条，控制成本）
        if llm.available():
            if llm.backend() == "cli":
                # 订阅额度有限：只分析规则判定为「重大利多」的新闻
                pool_ = [n for n in fresh if n["is_major"] and n["label"] == "利好" and not n.get("policy")]
                limit = LLM_CLI_MAX_ITEMS
            else:
                pool_ = [n for n in fresh if n["importance"] >= LLM_MIN_IMPORTANCE and n["label"] != "利空"
                         and not n.get("policy")]
                limit = LLM_MAX_ITEMS
            # 中央政策重点关注：不论规则分数和多空，都交给 Claude 分析受益行业与公司
            cands = _policy_candidates(fresh) + sorted(pool_, key=lambda x: -x["importance"])[:limit]
            if cands:
                state["progress"] = f"Claude 分析 {len(cands)} 条"
                payload = [{"id": n["id"], "time": n["time"], "title": n["title"], "content": n["content"],
                            "hints": "；".join(filter(None, [
                                f"【{'中央政策' if n['policy'] == '中央' else '部委政策'}】" if n.get("policy") else "",
                                "个股：" + "、".join(f"{s['name']}({market.MKT_LABEL.get(s.get('mkt', 'A'))} {s['code']})"
                                                    for s in n["_direct"]) if n["_direct"] else "",
                                "板块：" + "、".join(b["name"] for b in n["boards"]) if n["boards"] else "",
                            ]))} for n in cands]
                res = llm.analyze_batch(payload)
                if res:
                    result["mode"] = "claude-" + (llm.backend() or "")
                for n in cands:
                    if res.get(n["id"]):
                        _apply_llm(n, res[n["id"]])
                if llm.status()["last_error"]:
                    result["error"] = "Claude：" + llm.status()["last_error"]

        state["progress"] = "生成信号"
        for n in fresh:
            if n["analyzed_by"] == "rules":
                n["analysis"] = _rule_analysis(n, n["_direct"], n["boards"])

        now_s = market.now().strftime("%Y-%m-%d %H:%M:%S")
        result["signals"] += _write_signals(fresh, now_s)
        try:  # 盘前信号开盘后补买入价；收盘后补算当日/次日收益（失败不影响扫描）
            fill_entries()
            perf.fill()
        except Exception as e:  # noqa: BLE001
            log.warning("信号买入价/效果补算失败：%s", e)

        for n in fresh:
            n["scan_id"] = scan_id
            n["created_at"] = now_s
            store.insert_news(n)
        result["major"] = sum(1 for n in fresh if n["is_major"] and n["label"] == "利好")
        store.prune()

        # 微信推送：新的重大利多（失败不影响扫描结果；首次建库时抓到的历史新闻不推）
        try:
            if first_run:
                store.execute("UPDATE news SET notified = 1 WHERE notified = 0")
            state["progress"] = "微信推送"
            pushed = notify.notify_new() if not first_run else {"sent": 0}
            if pushed["sent"]:
                result["pushed"] = pushed
                bad = [f"{r['channel']} {r['msg']}" for r in pushed["results"] if not r["ok"]]
                if bad:
                    result["error"] = "；".join(filter(None, [result["error"], "推送失败：" + "；".join(bad)]))
        except Exception as e:
            log.exception("推送失败")
            result["error"] = "；".join(filter(None, [result["error"], f"推送失败：{type(e).__name__}"]))
    except Exception as e:  # 记录错误但不让调度线程退出
        log.exception("扫描失败")
        result["error"] = str(e)
    finally:
        t1 = market.now()
        store.execute("UPDATE scans SET finished_at=?, fetched=?, new_count=?, major_count=?, signal_count=?, "
                      "mode=?, error=? WHERE id=?",
                      (t1.strftime("%Y-%m-%d %H:%M:%S"), result["fetched"], result["new"], result["major"],
                       result["signals"], result["mode"], result["error"], scan_id))
        result.update(started_at=t0.strftime("%H:%M:%S"), finished_at=t1.strftime("%Y-%m-%d %H:%M:%S"),
                      seconds=round((t1 - t0).total_seconds(), 1), trigger=trigger)
        state.update(scanning=False, last=result, progress="")
        _scan_lock.release()
        log.info("扫描完成 %s", result)
    return result


def trigger_async(trigger: str = "手动") -> bool:
    if state["scanning"]:
        return False
    threading.Thread(target=run_scan, args=(trigger,), daemon=True).start()
    return True


# ---------------- 调度 ----------------
def _loop():
    universe.ensure()
    run_scan("启动")
    state["last_slot"] = market.slot_of(market.now())
    while True:
        time.sleep(10)
        t = market.now()
        slot = market.slot_of(t)
        if slot == state["last_slot"]:
            continue
        active = state["always"] or market.in_session(t)
        if active:
            state["last_slot"] = slot
            run_scan("定时")


def start_scheduler():
    threading.Thread(target=_loop, daemon=True, name="scheduler").start()
