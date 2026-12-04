"""行情与基础数据：A股股票池、概念/行业板块、实时报价、交易时段判断。数据来自东方财富公开接口。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta

import requests

from .config import DATA_DIR, HTTP_HEADERS, SCAN_INTERVAL_MIN, SESSIONS, TZ

log = logging.getLogger(__name__)

CLIST = "https://push2.eastmoney.com/api/qt/clist/get"
ULIST = "https://push2.eastmoney.com/api/qt/ulist.np/get"
A_SHARE_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"


def now() -> datetime:
    return datetime.now(TZ)


_session = requests.Session()
_session.headers.update(HTTP_HEADERS)


def _get(url: str, params: dict, timeout: int = 10, retries: int = 3) -> dict:
    for i in range(retries):
        try:
            r = _session.get(url, params=params, timeout=timeout)
            return r.json().get("data") or {}
        except (requests.RequestException, ValueError):
            if i == retries - 1:
                raise
            time.sleep(0.8 * (i + 1))
    return {}


def _clist_all(fs: str, fields: str, fid: str = "f12", max_pages: int = 80) -> list[dict]:
    rows: list[dict] = []
    for pn in range(1, max_pages + 1):
        d = _get(CLIST, {"pn": pn, "pz": 100, "po": 0, "np": 1, "fltt": 2, "invt": 2,
                         "fid": fid, "fs": fs, "fields": fields})
        diff = d.get("diff") or []
        rows.extend(diff)
        if len(rows) >= (d.get("total") or 0) or not diff:
            break
        time.sleep(0.4)
    return rows


def _norm_name(name: str) -> str:
    name = name.replace(" ", "").replace("　", "")
    # 全角字母转半角
    name = "".join(chr(ord(c) - 0xFEE0) if "！" <= c <= "～" else c for c in name)
    return name


SINA_LIST = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHQNodeData"


def _fetch_stock_list() -> list:
    """A股股票池：优先新浪（分页限速），失败再用东方财富。"""
    rows, seen = [], set()
    try:
        for page in range(1, 90):
            r = _session.get(SINA_LIST, params={"page": page, "num": 100, "sort": "symbol", "asc": 1,
                                                "node": "hs_a"}, timeout=10)
            lst = r.json() or []
            for x in lst:
                code = x["code"]
                if code in seen:
                    continue
                seen.add(code)
                rows.append([code, 1 if x["symbol"].startswith("sh") else 0, x["name"],
                             round(float(x.get("mktcap") or 0) / 1e4, 2)])
            if len(lst) < 100:
                break
            time.sleep(0.25)
        if len(rows) > 3000:
            return rows
    except Exception as e:
        log.warning("新浪股票池失败，改用东方财富：%s", e)
    return [[x["f12"], x["f13"], x["f14"]] for x in _clist_all(A_SHARE_FS, "f12,f13,f14")]


def _fetch_board_list() -> list:
    rows = _clist_all("m:90+t:3", "f12,f14") + _clist_all("m:90+t:2", "f12,f14")
    return [[b["f12"], b["f14"]] for b in rows]


class Universe:
    """A股股票池 + 板块列表，每天缓存一次到 data/。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.stocks: dict[str, dict] = {}     # code -> {code, market, name, secid}
        self.by_name: dict[str, str] = {}     # 规范化名称 -> code
        self.boards: dict[str, str] = {}      # BKxxxx -> 板块名
        self.board_by_name: dict[str, str] = {}
        self.loaded_date = ""
        self._boards_try = 0.0

    def ensure(self) -> None:
        today = now().strftime("%Y-%m-%d")
        need_boards = not self.boards and time.time() - self._boards_try > 900
        if self.loaded_date == today and not need_boards:
            return
        with self.lock:
            if self.loaded_date != today:
                self._load_stocks(today)
            if not self.boards and time.time() - self._boards_try > 900:
                self._load_boards(today)

    def _cached(self, name: str, today: str, fetch):
        cache = DATA_DIR / name
        if cache.exists():
            try:
                data = json.loads(cache.read_text("utf-8"))
                if data.get("date") == today:
                    return data["rows"]
            except ValueError:
                pass
        try:
            rows = fetch()
            if rows:
                cache.write_text(json.dumps({"date": today, "rows": rows}, ensure_ascii=False), "utf-8")
                return rows
        except Exception as e:
            log.warning("%s 更新失败：%s", name, e)
        if cache.exists():  # 用旧缓存兜底
            try:
                return json.loads(cache.read_text("utf-8"))["rows"]
            except (ValueError, KeyError):
                pass
        return None

    def _load_stocks(self, today: str) -> None:
        rows = self._cached("stocks.json", today, _fetch_stock_list)
        if not rows:
            return
        self.stocks, self.by_name = {}, {}
        for row in rows:
            code, mkt, name = row[:3]
            self.stocks[code] = {"code": code, "market": mkt, "name": name, "secid": f"{mkt}.{code}",
                                 "mcap_yi": row[3] if len(row) > 3 else None}
            self.by_name[_norm_name(name)] = code
        self.loaded_date = today
        log.info("股票池：%d 只", len(self.stocks))

    def _load_boards(self, today: str) -> None:
        self._boards_try = time.time()
        rows = self._cached("boards.json", today, _fetch_board_list)
        if rows:
            self.boards = {bk: name for bk, name in rows}
            self.board_by_name = {name: bk for bk, name in rows}
            log.info("板块：%d 个", len(self.boards))

    def remember_board(self, bk: str, name: str) -> None:
        if bk not in self.boards:
            self.boards[bk] = name
            self.board_by_name.setdefault(name, bk)

    # ---- 查询 ----
    def lookup(self, code_or_name: str) -> dict | None:
        s = (code_or_name or "").strip()
        m = re.search(r"\d{6}", s)
        if m and m.group(0) in self.stocks:
            return self.stocks[m.group(0)]
        code = self.by_name.get(_norm_name(s))
        return self.stocks.get(code) if code else None

    def find_names_in_text(self, title: str, content: str) -> list[dict]:
        """在标题中识别个股名称。为降低误报：名称≥4字，或名称后紧跟冒号（公告体）。"""
        hits = []
        text = _norm_name(title)
        body = _norm_name(content[:120])
        for name, code in self.by_name.items():
            if len(name) < 3:
                continue
            if (name + "：") in text or (name + ":") in text or (name + "：") in body[:len(name) + 2]:
                hits.append(self.stocks[code])
            elif len(name) >= 4 and not name[0].isascii() and name in text:
                hits.append(self.stocks[code])
        return hits

    def find_board(self, keyword: str) -> str | None:
        if keyword in self.board_by_name:
            return self.board_by_name[keyword]
        cands = [(len(n), bk) for n, bk in self.board_by_name.items() if keyword in n and "昨日" not in n]
        return min(cands)[1] if cands else None


universe = Universe()

# ---------------- 行情 ----------------
_board_cache: dict[str, tuple[float, list[dict]]] = {}


_em_down_until = 0.0  # 东方财富接口被限流时暂停使用 5 分钟


def _quotes_em(secids: list[str]) -> dict[str, dict]:
    global _em_down_until
    out: dict[str, dict] = {}
    for i in range(0, len(secids), 80):
        try:
            d = _get(ULIST, {"fltt": 2, "secids": ",".join(secids[i:i + 80]),
                             "fields": "f2,f3,f4,f6,f8,f12,f13,f14,f15,f16,f17,f18,f20,f124"},
                     timeout=6, retries=1)
        except Exception as e:
            _em_down_until = time.time() + 300
            log.warning("东方财富行情不可用，5 分钟内改用新浪：%s", str(e)[:120])
            break
        for q in d.get("diff") or []:
            def num(k):
                v = q.get(k)
                return v if isinstance(v, (int, float)) else None
            out[q["f12"]] = {
                "code": q["f12"], "market": q["f13"], "name": q["f14"],
                "price": num("f2"), "pct": num("f3"), "chg": num("f4"), "amount": num("f6"),
                "turnover": num("f8"), "high": num("f15"), "low": num("f16"), "open": num("f17"),
                "prev_close": num("f18"), "mcap": num("f20"), "ts": q.get("f124"),
            }
    return out


def _sina_sym(secid: str) -> str:
    mkt, _, code = secid.partition(".")
    if mkt == "1":
        return "sh" + code
    return ("bj" if code.startswith(("92", "8", "4")) and len(code) == 6 and not code.startswith("399") else "sz") + code


def _quotes_sina(secids: list[str]) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for i in range(0, len(secids), 150):
        chunk = secids[i:i + 150]
        try:
            r = _session.get("https://hq.sinajs.cn/list=" + ",".join(_sina_sym(x) for x in chunk),
                             headers={"Referer": "https://finance.sina.com.cn"}, timeout=8)
            text = r.content.decode("gbk", errors="ignore")
        except Exception as e:
            log.warning("新浪行情失败：%s", e)
            continue
        for m in re.finditer(r'hq_str_(sh|sz|bj)(\d{6})="([^"]*)"', text):
            f = m.group(3).split(",")
            if len(f) < 32:
                continue
            try:
                price, prev = float(f[3]), float(f[2])
                if price == 0:  # 停牌/未开盘
                    price = prev
                ts = datetime.strptime(f[30] + " " + f[31], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()
            except ValueError:
                continue
            code = m.group(2)
            st = universe.stocks.get(code) or {}
            out[code] = {
                "code": code, "market": 1 if m.group(1) == "sh" else 0, "name": f[0],
                "price": price, "pct": round((price / prev - 1) * 100, 2) if prev else None,
                "chg": round(price - prev, 3), "amount": float(f[9] or 0), "turnover": None,
                "high": float(f[4]), "low": float(f[5]), "open": float(f[1]), "prev_close": prev,
                "mcap": (st.get("mcap_yi") or 0) * 1e8 or None, "ts": int(ts),
            }
    return out


def quotes(secids: list[str]) -> dict[str, dict]:
    """批量实时报价，返回 {code: {...}}。东方财富优先（含板块），失败的个股用新浪补齐。"""
    secids = [s for s in dict.fromkeys(secids) if s]
    out: dict[str, dict] = {}
    if secids and time.time() > _em_down_until:
        out = _quotes_em(secids)
    missing = [s for s in secids if not s.startswith("90.") and s.partition(".")[2] not in out]
    if missing:
        out.update(_quotes_sina(missing))
    return out


def board_leaders(bk: str, n: int = 5) -> list[dict]:
    """板块成分股：取当日涨幅前列 + 市值最大者（龙头），5 分钟缓存。"""
    hit = _board_cache.get(bk)
    if hit and time.time() - hit[0] < 300:
        return hit[1]
    res: list[dict] = []
    try:
        base = {"pn": 1, "pz": n, "np": 1, "fltt": 2, "invt": 2, "fs": f"b:{bk}+f:!50",
                "fields": "f2,f3,f12,f13,f14,f20"}
        top_gain = _get(CLIST, dict(base, po=1, fid="f3")).get("diff") or []
        top_cap = _get(CLIST, dict(base, po=1, fid="f20", pz=2)).get("diff") or []
        seen = set()
        for row, tag in [(r, "领涨") for r in top_gain] + [(r, "龙头") for r in top_cap]:
            if row["f12"] in seen or "ST" in row["f14"]:
                continue
            seen.add(row["f12"])
            res.append({"code": row["f12"], "market": row["f13"], "name": row["f14"], "tag": tag})
    except Exception as e:
        log.warning("板块 %s 成分获取失败：%s", bk, e)
    _board_cache[bk] = (time.time(), res)
    return res


def limit_pct(code: str, name: str = "") -> float:
    if "ST" in name:
        return 5.0
    if code.startswith(("300", "301", "688", "689")):
        return 20.0
    if code.startswith(("8", "92", "43")):
        return 30.0
    return 10.0


# ---------------- 交易时段 ----------------
_index_cache: dict = {"t": 0.0, "q": None}


def index_snapshot() -> dict | None:
    if time.time() - _index_cache["t"] < 30:
        return _index_cache["q"]
    try:
        q = quotes(["1.000001", "0.399001", "0.399006", "1.000688"])
        _index_cache.update(t=time.time(), q=q)
    except Exception:
        pass
    return _index_cache["q"]


def is_trading_day(dt: datetime) -> bool:
    if dt.weekday() >= 5:
        return False
    # 9:26 之后用上证指数最新行情时间判断是否节假日休市
    if dt.hour * 60 + dt.minute >= 9 * 60 + 26:
        snap = index_snapshot() or {}
        ts = (snap.get("000001") or {}).get("ts")
        if ts:
            return datetime.fromtimestamp(ts, TZ).date() == dt.date()
    return True


def _minutes(hm: tuple[int, int]) -> int:
    return hm[0] * 60 + hm[1]


def in_session(dt: datetime) -> bool:
    m = dt.hour * 60 + dt.minute
    return any(_minutes(a) <= m <= _minutes(b) for a, b in SESSIONS)


def market_phase(dt: datetime) -> str:
    if not is_trading_day(dt):
        return "休市"
    m = dt.hour * 60 + dt.minute
    if m < 9 * 60 + 15:
        return "盘前"
    if m < 9 * 60 + 30:
        return "集合竞价"
    if m <= 11 * 60 + 30:
        return "交易中"
    if m < 13 * 60:
        return "午间休市"
    if m <= 15 * 60:
        return "交易中"
    return "已收盘"


def slot_of(dt: datetime) -> str:
    """把时间归到 N 分钟槽位，同一槽位只扫描一次。"""
    floored = dt.replace(second=0, microsecond=0, minute=dt.minute - dt.minute % SCAN_INTERVAL_MIN)
    return floored.strftime("%Y-%m-%d %H:%M")


def next_scan_time(dt: datetime, always: bool) -> datetime | None:
    t = dt.replace(second=0, microsecond=0)
    t += timedelta(minutes=SCAN_INTERVAL_MIN - t.minute % SCAN_INTERVAL_MIN)
    if always:
        return t
    for _ in range(14 * 24 * 60 // SCAN_INTERVAL_MIN):
        if t.weekday() < 5 and in_session(t):
            return t
        t += timedelta(minutes=SCAN_INTERVAL_MIN)
    return None
