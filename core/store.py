"""SQLite 存储：快讯、信号、扫描记录。"""
from __future__ import annotations

import json
import sqlite3
import threading

from .config import DB_PATH, KEEP_DAYS

_lock = threading.Lock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_conn.row_factory = sqlite3.Row

_conn.executescript("""
CREATE TABLE IF NOT EXISTS news (
    id TEXT PRIMARY KEY, source TEXT, time TEXT, title TEXT, content TEXT, url TEXT,
    secids TEXT, importance REAL, sentiment REAL, label TEXT, event_type TEXT,
    keywords TEXT, themes TEXT, boards TEXT, analysis TEXT, analyzed_by TEXT,
    is_major INTEGER DEFAULT 0, scan_id INTEGER, created_at TEXT, notified INTEGER DEFAULT 0, policy TEXT
);
CREATE INDEX IF NOT EXISTS idx_news_time ON news(time);
CREATE TABLE IF NOT EXISTS signals (
    id INTEGER PRIMARY KEY AUTOINCREMENT, news_id TEXT, code TEXT, market INTEGER, name TEXT,
    direction TEXT, relation TEXT, logic TEXT, confidence REAL, score REAL,
    action TEXT, action_note TEXT, price_at_signal REAL, pct_at_signal REAL, created_at TEXT,
    entry_price REAL, entry_pct REAL, entry_at TEXT, pre INTEGER, d0 REAL, d1 REAL, x1 REAL,
    UNIQUE(news_id, code)
);
CREATE INDEX IF NOT EXISTS idx_sig_time ON signals(created_at);
CREATE TABLE IF NOT EXISTS scans (
    id INTEGER PRIMARY KEY AUTOINCREMENT, started_at TEXT, finished_at TEXT, trigger TEXT,
    fetched INTEGER, new_count INTEGER, major_count INTEGER, signal_count INTEGER,
    mode TEXT, error TEXT
);
""")
# 旧数据库升级：新增「是否已推送」「中央政策级别」列
_cols = {r[1] for r in _conn.execute("PRAGMA table_info(news)")}
if "notified" not in _cols:
    _conn.execute("ALTER TABLE news ADD COLUMN notified INTEGER DEFAULT 0")
if "policy" not in _cols:
    _conn.execute("ALTER TABLE news ADD COLUMN policy TEXT")
# 真实口径：买入价（盘前信号取开盘后第一次扫描的价格）、当日/次日收益、次日相对大盘的超额收益
_scols = {r[1] for r in _conn.execute("PRAGMA table_info(signals)")}
for _c, _t in (("entry_price", "REAL"), ("entry_pct", "REAL"), ("entry_at", "TEXT"), ("pre", "INTEGER"),
               ("d0", "REAL"), ("d1", "REAL"), ("x1", "REAL")):
    if _c not in _scols:
        _conn.execute(f"ALTER TABLE signals ADD COLUMN {_c} {_t}")
_conn.commit()

JSON_COLS = {"secids", "keywords", "themes", "boards", "analysis"}


def _row(r: sqlite3.Row) -> dict:
    d = dict(r)
    for k in JSON_COLS & d.keys():
        try:
            d[k] = json.loads(d[k]) if d[k] else None
        except ValueError:
            pass
    return d


def query(sql: str, args=()) -> list[dict]:
    with _lock:
        return [_row(r) for r in _conn.execute(sql, args).fetchall()]


def execute(sql: str, args=()) -> int:
    with _lock:
        cur = _conn.execute(sql, args)
        _conn.commit()
        return cur.lastrowid


def existing_ids(ids: list[str]) -> set[str]:
    if not ids:
        return set()
    marks = ",".join("?" * len(ids))
    with _lock:
        return {r[0] for r in _conn.execute(f"SELECT id FROM news WHERE id IN ({marks})", ids)}


def recent_titles(limit: int = 400) -> list[str]:
    with _lock:
        return [r[0] for r in _conn.execute("SELECT title FROM news ORDER BY time DESC LIMIT ?", (limit,))]


def recent_ids(limit: int = 300) -> set[str]:
    with _lock:
        return {r[0] for r in _conn.execute("SELECT id FROM news ORDER BY time DESC LIMIT ?", (limit,))}


def insert_news(n: dict) -> None:
    cols = ["id", "source", "time", "title", "content", "url", "secids", "importance", "sentiment",
            "label", "event_type", "keywords", "themes", "boards", "analysis", "analyzed_by",
            "is_major", "scan_id", "created_at", "policy"]
    vals = [json.dumps(n.get(c), ensure_ascii=False) if c in JSON_COLS else n.get(c) for c in cols]
    with _lock:
        _conn.execute(f"INSERT OR IGNORE INTO news ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", vals)
        _conn.commit()


def insert_signal(s: dict) -> None:
    cols = ["news_id", "code", "market", "name", "direction", "relation", "logic", "confidence", "score",
            "action", "action_note", "price_at_signal", "pct_at_signal", "created_at",
            "entry_price", "entry_pct", "entry_at", "pre"]
    with _lock:
        _conn.execute(f"INSERT OR IGNORE INTO signals ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                      [s.get(c) for c in cols])
        _conn.commit()


def prune() -> None:
    """删除 KEEP_DAYS 天前的数据，控制数据库体积（云端每次都要上传下载）。"""
    with _lock:
        _conn.execute("DELETE FROM signals WHERE created_at < datetime('now', '+8 hours', ?)", (f"-{KEEP_DAYS} days",))
        _conn.execute("DELETE FROM news WHERE time < datetime('now', '+8 hours', ?)", (f"-{KEEP_DAYS} days",))
        _conn.execute("DELETE FROM scans WHERE started_at < datetime('now', '+8 hours', ?)", (f"-{KEEP_DAYS} days",))
        _conn.commit()


def count_news() -> int:
    with _lock:
        return _conn.execute("SELECT COUNT(*) FROM news").fetchone()[0]
