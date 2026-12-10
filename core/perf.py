"""信号效果的「真实口径」：按实际能买到的价格（买入价）计算当日、次日收益，以及次日相对大盘的超额收益。

- A股：腾讯 5 分钟 K 线，买入时刻对齐到同一根 K 线，对比沪深300（创业板/科创板对比创业板指）
- 港股：腾讯日线，对比恒生指数（盘中买入时用当日收盘近似）
- 美股：暂不统计
数据源失败时跳过，下次再补。
"""
from __future__ import annotations

import logging
import time
from datetime import datetime, timedelta

import requests

from . import market, store

log = logging.getLogger(__name__)
_UA = {"User-Agent": "Mozilla/5.0"}
_last_run = 0.0
INTERVAL_SEC = 30 * 60


def _m5(sym: str) -> list[tuple]:
    r = requests.get("https://ifzq.gtimg.cn/appstock/app/kline/mkline", params={"param": f"{sym},m5,,640"},
                     headers=_UA, timeout=10)
    rows = r.json()["data"][sym]["m5"]
    return [(datetime.strptime(x[0], "%Y%m%d%H%M"), float(x[1]), float(x[2])) for x in rows]


def _hk_day(sym: str) -> list[tuple]:
    r = requests.get("https://web.ifzq.gtimg.cn/appstock/app/hkfqkline/get", params={"param": f"{sym},day,,,20,qfq"},
                     headers=_UA, timeout=10)
    d = r.json()["data"][sym]
    rows = d.get("qfqday") or d.get("day") or []
    return [(x[0], float(x[1]), float(x[2])) for x in rows]


def _a_sym(code: str) -> str:
    return ("sh" if code[0] in "569" else "bj" if code[0] in "48" else "sz") + code


def _a_returns(bars: list[tuple], t: datetime, entry: float | None, now: datetime):
    """返回 (买入参考价, 当日收益%, 次日收益%)，未完成的交易日返回 None。entry 为空时用 K 线价格。"""
    k = next((i for i, x in enumerate(bars) if x[0] > t), None)
    if k is None:
        return None, None, None
    end, o, c = bars[k]
    ref = entry or (o if (t - (end - timedelta(minutes=5))).total_seconds() < 150 else c)
    days = sorted({x[0].date() for x in bars if x[0].date() >= end.date()})

    def close_of(day):
        xs = [x for x in bars if x[0].date() == day]
        done = xs and (xs[-1][0].hour >= 15 or day < now.date())
        return xs[-1][2] if done else None

    c0 = close_of(days[0])
    c1 = close_of(days[1]) if len(days) > 1 else None
    pct = lambda v: round((v / ref - 1) * 100, 2) if v else None
    return ref, pct(c0), pct(c1)


def fill(force: bool = False) -> int:
    """补算已有买入价、但还没有当日/次日收益的信号。每 30 分钟最多跑一次。"""
    global _last_run
    if not force and time.time() - _last_run < INTERVAL_SEC:
        return 0
    _last_run = time.time()
    rows = store.query("SELECT id, code, entry_price, entry_at, pre FROM signals WHERE entry_price IS NOT NULL "
                       "AND (d0 IS NULL OR d1 IS NULL OR x1 IS NULL) "
                       "AND entry_at >= datetime('now', '+8 hours', '-12 days') ORDER BY entry_at LIMIT 150")
    now = market.now().replace(tzinfo=None)
    rows = [r for r in rows if market.mkt_of(r["code"]) in ("A", "HK")]
    if not rows:
        return 0
    cache: dict[str, list] = {}

    def get(key, fn):
        if key not in cache:
            try:
                cache[key] = fn(key)
                time.sleep(0.1)
            except Exception as e:  # noqa: BLE001
                log.warning("行情 K 线获取失败 %s：%s", key, e)
                cache[key] = []
        return cache[key]

    n = 0
    for r in rows:
        t = datetime.strptime(r["entry_at"], "%Y-%m-%d %H:%M:%S")
        d0 = d1 = x1 = None
        if market.mkt_of(r["code"]) == "A":
            idx = "sz399006" if r["code"][:3] in ("300", "301", "688", "689") else "sh000300"
            bars, ib = get(_a_sym(r["code"]), _m5), get(idx, _m5)
            if not bars:
                continue
            _, d0, d1 = _a_returns(bars, t, r["entry_price"], now)
            if d1 is not None and ib:
                _, _, i1 = _a_returns(ib, t, None, now)
                x1 = round(d1 - i1, 2) if i1 is not None else None
        else:
            bars, ib = get("hk" + r["code"], _hk_day), get("hkHSI", _hk_day)
            ds = t.strftime("%Y-%m-%d")
            k = next((i for i, x in enumerate(bars) if x[0] >= ds), None)
            if k is None:
                continue
            ref = r["entry_price"]
            done = lambda i: i < len(bars) and (bars[i][0] < now.strftime("%Y-%m-%d") or now.hour >= 16)
            d0 = round((bars[k][2] / ref - 1) * 100, 2) if done(k) else None
            d1 = round((bars[k + 1][2] / ref - 1) * 100, 2) if done(k + 1) else None
            j = next((i for i, x in enumerate(ib) if x[0] == bars[k][0]), None)
            if d1 is not None and j is not None and j + 1 < len(ib):
                iref = ib[j][1] if r["pre"] else ib[j][2]
                x1 = round(d1 - (ib[j + 1][2] / iref - 1) * 100, 2)
        if d0 is None and d1 is None:
            continue
        store.execute("UPDATE signals SET d0 = COALESCE(?, d0), d1 = COALESCE(?, d1), x1 = COALESCE(?, x1) WHERE id = ?",
                      (d0, d1, x1, r["id"]))
        n += 1
    log.info("信号效果补算 %d 条", n)
    return n


def backfill_entries() -> int:
    """旧信号（加买入价之前产生的）：盘中信号买入价=信号价；盘前信号用开盘后第一根 5 分钟 K 线的开盘价。"""
    rows = store.query("SELECT id, code, created_at, price_at_signal, pct_at_signal FROM signals "
                       "WHERE entry_price IS NULL AND created_at >= datetime('now', '+8 hours', '-12 days')")
    n = 0
    for r in rows:
        t = datetime.strptime(r["created_at"], "%Y-%m-%d %H:%M:%S")
        mk = market.mkt_of(r["code"])
        if mk != "A":
            continue
        intraday = market.market_phase(t) == "交易中"
        if intraday and r["price_at_signal"]:
            store.execute("UPDATE signals SET entry_price=?, entry_pct=?, entry_at=?, pre=0 WHERE id=?",
                          (r["price_at_signal"], r["pct_at_signal"], r["created_at"], r["id"]))
            n += 1
            continue
        try:
            bars = _m5(_a_sym(r["code"]))
        except Exception:  # noqa: BLE001
            continue
        k = next((i for i, x in enumerate(bars) if x[0] > t), None)
        if k is None:
            continue
        day = bars[k][0].date()
        prev = [x for x in bars if x[0].date() < day]
        o = bars[k][1]
        pct = round((o / prev[-1][2] - 1) * 100, 2) if prev else None
        at = (bars[k][0] - timedelta(minutes=5)).strftime("%Y-%m-%d %H:%M:%S")
        store.execute("UPDATE signals SET entry_price=?, entry_pct=?, entry_at=?, pre=1 WHERE id=?",
                      (o, pct, at, r["id"]))
        n += 1
    return n
