"""新闻源：东方财富 7x24 快讯（带关联个股/板块）、新浪财经 7x24 直播。"""
from __future__ import annotations

import json
import logging
import re
import time

import requests

from .config import HTTP_HEADERS

log = logging.getLogger(__name__)

EM_URL = "https://np-weblist.eastmoney.com/comm/web/getFastNewsList"
SINA_URL = "https://zhibo.sina.com.cn/api/zhibo/feed"


def _title_from_text(text: str) -> tuple[str, str]:
    """新浪快讯没有标题：取【】内文字，否则取首句。"""
    text = re.sub(r"<[^>]+>", "", text or "").strip()
    m = re.match(r"^【([^】]{4,80})】(.*)$", text, re.S)
    if m:
        return m.group(1).strip(), text
    first = re.split(r"[。！？\n]", text, maxsplit=1)[0]
    return first[:60], text


def fetch_eastmoney(pages: int = 2, page_size: int = 50, stop_ids: set | None = None) -> list[dict]:
    out, sort_end = [], ""
    for _ in range(pages):
        params = {
            "client": "web", "biz": "web_724", "fastColumn": "102",
            "sortEnd": sort_end, "pageSize": page_size, "req_trace": str(int(time.time() * 1000)),
        }
        r = requests.get(EM_URL, params=params, headers=HTTP_HEADERS, timeout=10)
        data = r.json().get("data") or {}
        hit_seen = False
        for n in data.get("fastNewsList", []):
            nid = "em_" + n["code"]
            if stop_ids and nid in stop_ids:
                hit_seen = True
            out.append({
                "id": nid,
                "source": "东方财富",
                "time": n["showTime"],
                "title": (n.get("title") or "").strip(),
                "content": re.sub(r"^【[^】]*】", "", (n.get("summary") or "")).strip(),
                "url": f"https://finance.eastmoney.com/a/{n['code']}.html",
                "secids": n.get("stockList") or [],
            })
        sort_end = data.get("sortEnd") or ""
        if hit_seen or not sort_end:
            break
    return out


def _sina_symbol_to_secid(sym: str) -> str | None:
    m = re.match(r"^(sh|sz|bj)(\d{6})$", sym or "")
    if not m:
        return None
    return ("1." if m.group(1) == "sh" else "0.") + m.group(2)


def fetch_sina(pages: int = 1, page_size: int = 60) -> list[dict]:
    out = []
    for p in range(1, pages + 1):
        params = {"page": p, "page_size": page_size, "zhibo_id": 152, "tag_id": 0, "dire": "f", "dpc": 1}
        r = requests.get(SINA_URL, params=params, headers=HTTP_HEADERS, timeout=10)
        lst = (((r.json().get("result") or {}).get("data") or {}).get("feed") or {}).get("list") or []
        for x in lst:
            # 过滤纯行情播报（如“XX合约日内跌3%”）
            if x.get("creator", "").startswith("data_auto"):
                continue
            title, content = _title_from_text(x.get("rich_text", ""))
            secids, url = [], ""
            try:
                ext = json.loads(x.get("ext") or "{}")
                url = ext.get("docurl", "")
                for s in ext.get("stocks") or []:
                    sid = _sina_symbol_to_secid(s.get("symbol", ""))
                    if sid:
                        secids.append(sid)
            except (ValueError, TypeError):
                pass
            out.append({
                "id": f"sina_{x['id']}",
                "source": "新浪财经",
                "time": x.get("create_time", ""),
                "title": title,
                "content": content,
                "url": url,
                "secids": secids,
            })
    return out


def fetch_all(stop_ids: set | None = None, first_run: bool = False) -> list[dict]:
    items: list[dict] = []
    for name, fn in (("eastmoney", lambda: fetch_eastmoney(pages=2 if first_run else 4, stop_ids=stop_ids)),
                     ("sina", lambda: fetch_sina())):
        try:
            items.extend(fn())
        except Exception as e:  # 单个源失败不影响整体
            log.warning("新闻源 %s 抓取失败: %s", name, e)
    return items
