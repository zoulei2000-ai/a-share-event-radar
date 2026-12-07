"""行情与基础数据：A股/港股/美股股票池、概念/行业板块、实时报价、交易时段判断。数据来自东方财富、新浪公开接口。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from datetime import datetime, timedelta

import requests

from .config import (DATA_DIR, DAY_WINDOWS, HK_SESSIONS, HTTP_HEADERS, SCAN_INTERVAL_MIN, SESSIONS, TZ,
                     US_PREOPEN_MIN, US_SESSION, US_TOP_N, US_TZ)

log = logging.getLogger(__name__)

CLIST = "https://push2.eastmoney.com/api/qt/clist/get"
ULIST = "https://push2.eastmoney.com/api/qt/ulist.np/get"
A_SHARE_FS = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23,m:0+t:81+s:2048"
HK_FS = "m:116+t:3,m:116+t:4"          # 港股主板 + 创业板
US_FS = "m:105,m:106,m:107"            # 纳斯达克、纽交所、美交所
US_MKTS = {105: "NASDAQ", 106: "NYSE", 107: "AMEX"}
MKT_LABEL = {"A": "A股", "HK": "港股", "US": "美股"}


def mkt_of(code: str) -> str:
    """按代码判断市场：6 位数字=A股，5 位数字=港股，其余（字母）=美股。"""
    code = str(code or "")
    if code.isdigit():
        return "A" if len(code) == 6 else "HK"
    return "US"


def mkt_of_em(m) -> str | None:
    """东方财富市场编号 → 市场。"""
    m = int(m) if str(m).isdigit() else -1
    return "A" if m in (0, 1) else "HK" if m == 116 else "US" if m in US_MKTS else None


def norm_code(code: str, mkt: str | None = None) -> str:
    """规范化代码：港股补齐 5 位，美股大写并去掉 .O/.N/.US 等后缀（BRK.B → BRK_B）。"""
    c = str(code or "").strip().upper()
    c = re.sub(r"^(SH|SZ|BJ|HK)(?=\d)", "", c)
    c = re.sub(r"\.(SH|SZ|BJ|SS)$", "", c)
    if re.fullmatch(r"\d{1,5}(\.HK)?", c) and (mkt in (None, "HK")) and not re.fullmatch(r"\d{6}", c):
        return c.replace(".HK", "").zfill(5)
    if mkt == "US" or re.fullmatch(r"[A-Z][A-Z0-9.\-_]{0,7}", c):
        c = re.sub(r"\.(O|N|A|OQ|US|NQ)$", "", c)
        return c.replace(".", "_").replace("-", "_")
    return c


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


def _clist_all(fs: str, fields: str, fid: str = "f12", max_pages: int = 80, po: int = 0,
               partial_ok: bool = False) -> list[dict]:
    """翻页取东方财富列表。partial_ok：中途被限流时先歇一会再试，仍失败就返回已取到的部分。"""
    rows: list[dict] = []
    for pn in range(1, max_pages + 1):
        params = {"pn": pn, "pz": 100, "po": po, "np": 1, "fltt": 2, "invt": 2, "fid": fid, "fs": fs, "fields": fields}
        try:
            d = _get(CLIST, params)
        except Exception:
            if not partial_ok or not rows:
                raise
            time.sleep(5)
            try:
                d = _get(CLIST, params)
            except Exception as e:
                log.warning("东方财富列表第 %d 页失败，先用已取到的 %d 条：%s", pn, len(rows), str(e)[:80])
                break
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


def _mcap_yi(v) -> float | None:
    return round(v / 1e8, 2) if isinstance(v, (int, float)) and v > 0 else None


def _fetch_hk_list() -> list:
    """港股股票池：优先东方财富，失败用新浪。行：[代码, 116, 名称, 市值(亿港元)]"""
    try:
        rows = _clist_all(HK_FS, "f12,f13,f14,f20", fid="f20", po=1, max_pages=40, partial_ok=True)
        if len(rows) > 2000:
            return [[x["f12"], 116, x["f14"], _mcap_yi(x.get("f20"))] for x in rows]
        log.warning("东方财富港股列表不全（%d 只），改用新浪", len(rows))
    except Exception as e:
        log.warning("东方财富港股列表失败，改用新浪：%s", e)
    out, seen = [], set()
    url = "https://vip.stock.finance.sina.com.cn/quotes_service/api/json_v2.php/Market_Center.getHKStockData"
    for page in range(1, 80):   # 新浪每页最多 60 条，翻到空页为止
        lst = _session.get(url, params={"page": page, "num": 60, "sort": "symbol", "asc": 1,
                                        "node": "qbgg_hk"}, timeout=15).json() or []
        new = [x for x in lst if x["symbol"] not in seen]
        if not new:
            break
        seen.update(x["symbol"] for x in new)
        out += [[x["symbol"], 116, x["name"], None] for x in new]
        time.sleep(0.25)
    return out


def _fetch_us_list() -> list:
    """美股股票池（市值前 US_TOP_N 只）：优先东方财富，失败用新浪。行：[代码, 105/106/107, 中文名, 市值(亿美元)]"""
    try:
        rows = _clist_all(US_FS, "f12,f13,f14,f20", fid="f20", po=1, max_pages=(US_TOP_N + 99) // 100,
                          partial_ok=True)
        if len(rows) >= US_TOP_N * 0.8:
            return [[x["f12"], x["f13"], x["f14"], _mcap_yi(x.get("f20"))] for x in rows[:US_TOP_N]]
    except Exception as e:
        log.warning("东方财富美股列表失败，改用新浪：%s", e)
    out = []
    url = "https://stock.finance.sina.com.cn/usstock/api/jsonp.php/cb/US_CategoryService.getList"
    em = {v: k for k, v in US_MKTS.items()}
    for page in range(1, (US_TOP_N + 59) // 60 + 1):
        text = _session.get(url, params={"page": page, "num": 60, "sort": "mktcap", "asc": 0,
                                         "market": "", "id": ""}, timeout=25).text
        data = json.loads(text[text.index("(") + 1:text.rindex(")")]).get("data") or []
        out += [[x["symbol"].replace(".", "_"), em.get(x.get("market"), 105), x.get("cname") or x["symbol"],
                 _mcap_yi(float(x.get("mktcap") or 0))] for x in data]
        if len(data) < 60:
            break
        time.sleep(0.25)
    return out[:US_TOP_N]


def _fetch_board_list() -> list:
    rows = _clist_all("m:90+t:3", "f12,f14") + _clist_all("m:90+t:2", "f12,f14")
    return [[b["f12"], b["f14"]] for b in rows]


class Universe:
    """A股/港股/美股股票池 + A股板块列表，每天缓存一次到 data/。
    stocks 以代码为键：A股 6 位数字、港股 5 位数字、美股字母代码，互不冲突。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.stocks: dict[str, dict] = {}     # code -> {code, market, name, secid, mkt, mcap_yi}
        self.by_name: dict[str, str] = {}     # 规范化名称 -> code（同名时 A股优先，其次港股、美股）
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
        stocks, by_name, aliases = {}, {}, {"US": [], "HK": []}
        counts = {}
        for fname, fetch, mkt in (("stocks.json", None, "A"), ("hk.json", _fetch_hk_list, "HK"),
                                  ("us.json", _fetch_us_list, "US")):
            lst = rows if mkt == "A" else (self._cached(fname, today, fetch) or [])
            counts[mkt] = len(lst)
            for row in lst:
                code, em, name = row[:3]
                if mkt == "HK":  # 新浪港股名是全角（小米集团－Ｗ），转半角
                    name = "".join(chr(ord(c) - 0xFEE0) if "！" <= c <= "～" else c for c in name)
                stocks[code] = {"code": code, "market": em, "name": name, "secid": f"{em}.{code}", "mkt": mkt,
                                "mcap_yi": row[3] if len(row) > 3 else None}
                nn = _norm_name(name)
                by_name.setdefault(nn, code)
                # 别名：港股名常带 -W/-SW/-S 后缀；美股中文名常带「公司」「集团」等后缀
                if mkt == "HK":
                    aliases["HK"].append((re.sub(r"-[A-Z]{1,2}$", "", nn), code))
                elif mkt == "US":
                    aliases["US"].append((re.sub(r"(有限公司|控股公司|集团公司|公司|集团)$", "", nn), code))
        # 正式名称优先，其次美股别名（微软 → MSFT），最后港股别名（美团 → 03690）
        for mkt in ("US", "HK"):
            for alias, code in aliases[mkt]:
                if len(alias) >= 2:
                    by_name.setdefault(alias, code)
        self.stocks, self.by_name = stocks, by_name
        self.loaded_date = today
        log.info("股票池：A股 %d、港股 %d、美股 %d", counts["A"], counts["HK"], counts["US"])

    def add_foreign(self, secid: str) -> dict | None:
        """新闻标注了股票池外的港股/美股时临时登记（名称稍后由行情补全）。"""
        em, _, code = secid.partition(".")
        mkt = mkt_of_em(em)
        if not mkt or not code:
            return None
        if code not in self.stocks:
            self.stocks[code] = {"code": code, "market": int(em), "name": code, "secid": secid, "mkt": mkt,
                                 "mcap_yi": None}
        return self.stocks[code]

    def secid(self, code: str, market=None) -> str | None:
        s = self.stocks.get(code)
        if s:
            return s["secid"]
        return f"{market}.{code}" if market not in (None, "") else None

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
    def lookup(self, code_or_name: str, mkt: str | None = None) -> dict | None:
        """按代码或名称查股票；mkt 可选 A/HK/US（提示代码属于哪个市场）。"""
        s = (code_or_name or "").strip()
        m = re.search(r"\d{6}", s)
        if m and m.group(0) in self.stocks and mkt in (None, "A"):
            return self.stocks[m.group(0)]
        c = norm_code(s, mkt)
        if c in self.stocks and (mkt is None or self.stocks[c]["mkt"] == mkt):
            return self.stocks[c]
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
        return list({h["code"]: h for h in hits}.values())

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


# 港美股指数在新浪的代码（东方财富 100.NDX 实为纳斯达克综合指数，对应新浪 gb_ixic）
SINA_INDEX = {"100.HSI": "hkHSI", "124.HSTECH": "hkHSTECH", "100.NDX": "gb_ixic", "100.SPX": "gb_$inx"}
SINA_INDEX_BACK = {"IXIC": "NDX", "$INX": "SPX"}


def _sina_sym(secid: str) -> str:
    if secid in SINA_INDEX:
        return SINA_INDEX[secid]
    mkt, _, code = secid.partition(".")
    if mkt == "116":
        return "hk" + code
    if mkt_of_em(mkt) == "US":
        return "gb_" + code.lower()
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
        out.update(_parse_sina_foreign(text))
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


def _parse_sina_foreign(text: str) -> dict[str, dict]:
    """新浪港股（hkXXXXX，延时）与美股（gb_xxx）报价。"""
    out = {}
    for m in re.finditer(r'hq_str_hk([0-9A-Z]+)="([^"]*)"', text):
        f = m.group(2).split(",")
        try:
            prev, price = float(f[3]), float(f[6]) or float(f[3])
            ts = datetime.strptime(f[17] + " " + f[18][:5], "%Y/%m/%d %H:%M").replace(tzinfo=TZ).timestamp()
        except (ValueError, IndexError):
            continue
        code = m.group(1)
        out[code] = {"code": code, "market": 116, "name": f[1], "price": price,
                     "pct": round((price / prev - 1) * 100, 2) if prev else None, "chg": round(price - prev, 3),
                     "amount": float(f[11] or 0), "turnover": None, "high": float(f[4]), "low": float(f[5]),
                     "open": float(f[2]), "prev_close": prev, "mcap": None, "ts": int(ts)}
    for m in re.finditer(r'hq_str_gb_([a-z0-9_$.]+)="([^"]*)"', text):
        f = m.group(2).split(",")
        try:
            price, pct, chg = float(f[1]), float(f[2]), float(f[4])
            ts = datetime.strptime(f[3], "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ).timestamp()
        except (ValueError, IndexError):
            continue
        code = m.group(1).upper()
        code = SINA_INDEX_BACK.get(code, code)
        st = universe.stocks.get(code) or {}
        out[code] = {"code": code, "market": st.get("market") or 105, "name": f[0], "price": price, "pct": pct,
                     "chg": chg, "amount": None, "turnover": None, "high": float(f[6] or 0), "low": float(f[7] or 0),
                     "open": float(f[5] or 0), "prev_close": round(price - chg, 4), "mcap": float(f[12] or 0) or None,
                     "ts": int(ts)}
    return out


def quotes(secids: list[str]) -> dict[str, dict]:
    """批量实时报价，返回 {code: {...}}。东方财富优先（含板块），失败的个股用新浪补齐。"""
    secids = [s for s in dict.fromkeys(secids) if s]
    out: dict[str, dict] = {}
    if secids and time.time() > _em_down_until:
        out = _quotes_em(secids)
    missing = [s for s in secids if not s.startswith("90.") and s.partition(".")[2] not in out
               and (s.partition(".")[0] not in ("100", "124") or s in SINA_INDEX)]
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


def limit_pct(code: str, name: str = "") -> float | None:
    """A股涨跌停幅度；港股、美股无涨跌幅限制返回 None。"""
    if mkt_of(code) != "A":
        return None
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
        q = quotes(["1.000001", "0.399001", "0.399006", "1.000688"] + list(SINA_INDEX))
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


def _at(d, hm) -> datetime:
    return datetime(d.year, d.month, d.day, hm[0], hm[1], tzinfo=TZ)


def us_session_bj(us_date) -> tuple[datetime, datetime] | None:
    """某个美国交易日（纽约日期）的开收盘时间，换算成北京时间；周末返回 None（不含美国节假日）。"""
    if us_date.weekday() >= 5:
        return None
    o, c = US_SESSION
    op = datetime(us_date.year, us_date.month, us_date.day, o[0], o[1], tzinfo=US_TZ).astimezone(TZ)
    cl = datetime(us_date.year, us_date.month, us_date.day, c[0], c[1], tzinfo=US_TZ).astimezone(TZ)
    return op, cl


def scan_windows(dt: datetime, days: int = 1) -> list[tuple[datetime, datetime, str]]:
    """dt 前一天到之后 days 天内的自动扫描窗口（北京时间），按开始时间排序。
    白天：工作日 8:30–12:00、13:00–16:00（A股盘前 + A股 + 港股）；夜间：美股时段（开盘前 15 分钟起）。"""
    out = []
    base = dt.astimezone(TZ).date()
    for k in range(-1, days + 1):
        d = base + timedelta(days=k)
        if d.weekday() < 5:
            out += [(_at(d, a), _at(d, b), "日盘") for a, b in DAY_WINDOWS]
        us = us_session_bj(d)
        if us:
            out.append((us[0] - timedelta(minutes=US_PREOPEN_MIN), us[1], "美股"))
    return sorted(out)


def current_window(dt: datetime, grace_min: int = 1):
    """dt 所在的扫描窗口 (开始, 结束, 名称)；不在任何窗口返回 None。"""
    for a, b, name in scan_windows(dt):
        if a <= dt <= b + timedelta(minutes=grace_min):
            return a, b, name
    return None


def in_session(dt: datetime) -> bool:
    """是否处于自动扫描窗口（A股/港股白天时段或美股夜间时段）。"""
    return current_window(dt, grace_min=0) is not None


def _phase_by(m: int, sessions, pre: str = "盘前") -> str:
    if m < _minutes(sessions[0][0]):
        return pre
    for k, (a, b) in enumerate(sessions):
        if _minutes(a) <= m <= _minutes(b):
            return "交易中"
        if k + 1 < len(sessions) and _minutes(b) < m < _minutes(sessions[k + 1][0]):
            return "午间休市"
    return "已收盘"


def market_phases(dt: datetime) -> dict[str, str]:
    """三个市场各自的状态。港美股不含节假日判断。"""
    m = dt.hour * 60 + dt.minute
    hk = "休市" if dt.weekday() >= 5 else _phase_by(m, HK_SESSIONS)
    ny = dt.astimezone(US_TZ)
    us = "休市" if ny.weekday() >= 5 else _phase_by(ny.hour * 60 + ny.minute, [US_SESSION])
    return {"A": market_phase(dt), "HK": hk, "US": us}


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
        if in_session(t):
            return t
        t += timedelta(minutes=SCAN_INTERVAL_MIN)
    return None
