"""微信推送：把新出现的「重大利多」推送到企业微信群机器人和/或个人微信。

配置哪个渠道就推哪个（环境变量 / GitHub 仓库 Secrets，可同时配置多个）：
- WECOM_WEBHOOK        企业微信群机器人：完整 Webhook 地址，或只填 key=后面的那串
- WXPUSHER_SPT         个人微信 · WxPusher 极简推送（SPT_ 开头）
- PUSHPLUS_TOKEN       个人微信 · PushPlus
- SERVERCHAN_SENDKEY   个人微信 · Server酱（SCT 开头为 Turbo 版，sctp 开头为 Server酱³）
"""
from __future__ import annotations

import logging
import os
import re
from datetime import timedelta

import requests

from . import store
from .config import NOTIFY_ENABLED, NOTIFY_MAX_AGE_MIN, NOTIFY_MIN_IMPORTANCE, NOTIFY_QUIET, SITE_URL
from .market import MKT_LABEL, limit_pct, mkt_of, now
from .rules import certainty

log = logging.getLogger(__name__)

WECOM_MAX_BYTES = 4000      # 企业微信 markdown 上限 4096 字节，留余量
TIMEOUT = 15
_last = {"time": "", "results": []}


def _env(name: str) -> str:
    return (os.environ.get(name) or "").strip()


def channels() -> list[str]:
    names = {"WECOM_WEBHOOK": "企业微信", "WXPUSHER_SPT": "WxPusher",
             "PUSHPLUS_TOKEN": "PushPlus", "SERVERCHAN_SENDKEY": "Server酱"}
    return [label for env, label in names.items() if _env(env)]


def status() -> dict:
    return {"enabled": NOTIFY_ENABLED and bool(channels()), "channels": channels(), "last": _last}


# ---------------- 消息内容 ----------------
def _fmt_pct(p, wecom: bool) -> str:
    if p is None:
        return ""
    s = f"{p:+.2f}%"
    if wecom:  # 企业微信只有 3 种颜色：warning=橙红（涨）、info=绿（跌）、comment=灰
        return f'<font color="{"warning" if p > 0 else "info" if p < 0 else "comment"}">{s}</font>'
    return s


def _block(n: dict, wecom: bool) -> str:
    a = n.get("analysis") or {}
    sigs = {s["code"]: s for s in store.query(
        "SELECT code, name, relation, confidence, action, pct_at_signal, entry_price, entry_pct "
        "FROM signals WHERE news_id = ?", (n["id"],))}
    by = "Claude 分析" if n.get("analyzed_by") == "claude" else "规则引擎"
    head = f"{n['policy']}政策" if n.get("policy") else "重大利多"
    lines = [f"### {head} · {n.get('event_type') or '事件'}",
             f"**{n['title']}**",
             f"> {str(n.get('time', ''))[5:16]} {n.get('source', '')} · 重要度 {int(n.get('importance') or 0)} · {by}"]
    summary = (a.get("summary") or "").strip()
    if summary and summary not in n["title"]:
        lines.append(summary)
    if n.get("policy"):
        bits = []
        if a.get("policy_strength") and a["policy_strength"] != "非政策":
            short = "（短线 1 日）" if a["policy_strength"] == "方向性" else ""
            bits.append(f"力度：**{a['policy_strength']}**{short}")
        if a.get("sectors"):
            bits.append("受益行业：" + "、".join(a["sectors"][:5]))
        if bits:
            lines.append(" · ".join(bits))
    bene = (a.get("beneficiaries") or [])[:8 if n.get("policy") else 5]
    if bene:
        pre = any(x.get("entry_price") is None for x in sigs.values())
        lines.append("**受益股**（买入时涨幅 → 建议 · 上涨确定性 0-100）"
                     + ("\n盘前消息：开盘高开 ≥5% 的不追" if pre and sigs else ""))
        for b in bene:
            s = sigs.get(b["code"], {})
            p = s.get("entry_pct") if s.get("entry_price") is not None else None
            pct = _fmt_pct(p, wecom) if p is not None else ("待开盘" if s else "")
            act = s.get("action") or ""
            mk = mkt_of(b["code"])
            tag = "" if mk == "A" else MKT_LABEL[mk] + " "
            cert = ""
            if s:
                sc, lv = certainty(s["relation"], s["confidence"], n.get("importance"), n.get("analyzed_by"),
                                   p, limit_pct(b["code"], b["name"]), n.get("event_type"),
                                   a.get("policy_strength"), b["name"], b["code"])
                cert = f" · 确定性{lv} {sc}"
            lines.append(f"- {b['name']} {tag}{b['code']}（{b.get('relation', '')}）{pct}"
                         + (f" → **{act}**" if act else "") + cert)
    if a.get("advice"):
        lines.append(f"**建议**：{a['advice']}")
    if a.get("risk"):
        lines.append(f"**风险**：{a['risk']}")
    if n.get("url"):
        lines.append(f"[查看原文]({n['url']})")
    return "\n".join(lines)


def _footer() -> str:
    return f"[打开仪表盘]({SITE_URL}) · 仅供研究参考，不构成投资建议"


def _title(news: list[dict], prefix: str = "") -> str:
    t = re.sub(r"\s+", " ", news[0]["title"])
    if any(n.get("policy") == "中央" for n in news):
        prefix += "【中央政策】"
    head = f"{prefix}重大利多" + (f"{len(news)}条" if len(news) > 1 else "")
    return f"{head}：{t}"[:60]


def _pack_wecom(blocks: list[str], header: str) -> list[str]:
    """企业微信单条最多 4096 字节：按条打包，单条过长则截断。"""
    footer = _footer()
    msgs, cur = [], header
    for b in blocks:
        b = b.encode("utf-8")[:WECOM_MAX_BYTES - len(header.encode()) - len(footer.encode()) - 10] \
            .decode("utf-8", "ignore")
        cand = f"{cur}\n\n{b}" if cur else b
        if len((cand + "\n\n" + footer).encode("utf-8")) > WECOM_MAX_BYTES and cur and cur != header:
            msgs.append(cur + "\n\n" + footer)
            cur = f"{header}\n\n{b}" if header else b
        else:
            cur = cand
    msgs.append(cur + "\n\n" + footer)
    return msgs


# ---------------- 各渠道发送 ----------------
def _mask(text: str, *secrets: str) -> str:
    for s in secrets:
        if s:
            text = text.replace(s, "***")
    return text


def _post(url: str, secret: str, **kw) -> dict:
    try:
        r = requests.post(url, timeout=TIMEOUT, **kw)
        try:
            return r.json()
        except ValueError:
            return {"_error": f"HTTP {r.status_code}：{_mask(r.text[:120], secret)}"}
    except requests.RequestException as e:  # 错误信息里可能带 URL（含密钥），先打码
        return {"_error": f"网络错误：{_mask(str(e), secret)[:160]}"}


def _wecom_shape(raw: str, key: str) -> str:
    """只描述 Webhook 的格式（不泄露内容），帮助排查复制错误。正常 key 是 36 位 UUID。"""
    parts = [f"填写内容长度 {len(raw)}",
             "含 key=" if "key=" in raw else "不含 key=",
             f"key 长度 {len(key)}"]
    if re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", key):
        parts.append("key 格式正常（可能机器人已被删除或不是这个群的地址）")
    else:
        parts.append("key 不是 36 位 xxxxxxxx-xxxx-… 格式")
        if raw.startswith("http") and "qyapi.weixin.qq.com" not in raw:
            parts.append("地址不是 qyapi.weixin.qq.com 开头")
        if any(c.isspace() for c in raw) or any(ord(c) > 127 for c in raw):
            parts.append("含空格/换行或中文字符")
    return "，".join(parts)


def _send_wecom(title: str, blocks: list[str], header: str) -> tuple[bool, str]:
    v = _env("WECOM_WEBHOOK")
    key = v.split("key=", 1)[1].split("&")[0] if "key=" in v else v
    url = f"https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key={key}"
    for content in _pack_wecom(blocks, header):
        d = _post(url, key, json={"msgtype": "markdown", "markdown": {"content": content}})
        if d.get("errcode") != 0:
            msg = d.get("_error") or f"errcode {d.get('errcode')}：{str(d.get('errmsg'))[:40]}"
            return False, f"{msg}（{_wecom_shape(v, key)}）"
    return True, "ok"


def _send_wxpusher(title: str, md: str) -> tuple[bool, str]:
    spt = _env("WXPUSHER_SPT")
    d = _post("https://wxpusher.zjiecode.com/api/send/message/simple-push", spt,
              json={"spt": spt, "content": md, "summary": title[:90], "contentType": 3})
    ok = d.get("code") == 1000 or d.get("success") is True
    return ok, "ok" if ok else (d.get("_error") or f"code {d.get('code')}：{d.get('msg')}")


def _send_pushplus(title: str, md: str) -> tuple[bool, str]:
    token = _env("PUSHPLUS_TOKEN")
    d = _post("https://www.pushplus.plus/send", token,
              json={"token": token, "title": title, "content": md, "template": "markdown"})
    ok = d.get("code") == 200
    return ok, "ok" if ok else (d.get("_error") or f"code {d.get('code')}：{d.get('msg')}")


def _send_serverchan(title: str, md: str) -> tuple[bool, str]:
    key = _env("SERVERCHAN_SENDKEY")
    m = re.match(r"^sctp(\d+)t", key)
    url = (f"https://{m.group(1)}.push.ft07.com/send/{key}.send" if m
           else f"https://sctapi.ftqq.com/{key}.send")
    d = _post(url, key, data={"title": title[:32], "desp": md})
    ok = d.get("code") == 0
    return ok, "ok" if ok else (d.get("_error") or f"code {d.get('code')}：{d.get('message') or d.get('info')}")


def send(news: list[dict], prefix: str = "") -> list[dict]:
    """把一组新闻作为一条消息推送到所有已配置渠道。返回每个渠道的结果。"""
    if not news:
        return []
    title = _title(news, prefix)
    blocks = [_block(n, False) for n in news]
    md = "\n\n---\n\n".join(blocks) + "\n\n---\n\n" + _footer()
    if prefix:
        md = f"**{prefix.strip('【】 ')}**\n\n" + md
    results = []
    jobs = []
    if _env("WECOM_WEBHOOK"):
        header = f"**{prefix.strip('【】 ')}**" if prefix else ""
        jobs.append(("企业微信", lambda: _send_wecom(title, [_block(n, True) for n in news], header)))
    if _env("WXPUSHER_SPT"):
        jobs.append(("WxPusher", lambda: _send_wxpusher(title, md)))
    if _env("PUSHPLUS_TOKEN"):
        jobs.append(("PushPlus", lambda: _send_pushplus(title, md)))
    if _env("SERVERCHAN_SENDKEY"):
        jobs.append(("Server酱", lambda: _send_serverchan(title, md)))
    for name, fn in jobs:
        try:
            ok, msg = fn()
        except Exception as e:  # 单个渠道出错不影响其它渠道
            ok, msg = False, f"{type(e).__name__}"
        results.append({"channel": name, "ok": ok, "msg": msg})
        (log.info if ok else log.error)("推送 %s：%s %s", name, "成功" if ok else "失败", "" if ok else msg)
    _last.update(time=now().strftime("%Y-%m-%d %H:%M:%S"), results=results)
    return results


# ---------------- 扫描后调用 ----------------
def _quiet_bounds(t):
    """返回 (是否处于免打扰, 最近一次免打扰的开始, 结束)。NOTIFY_QUIET 形如 22:00-08:30，可跨午夜；留空表示不免打扰。"""
    m = re.fullmatch(r"\s*(\d{1,2}):(\d{2})\s*-\s*(\d{1,2}):(\d{2})\s*", NOTIFY_QUIET or "")
    if not m:
        return False, None, None
    a = t.replace(hour=int(m.group(1)), minute=int(m.group(2)), second=0, microsecond=0)
    b = t.replace(hour=int(m.group(3)), minute=int(m.group(4)), second=0, microsecond=0)
    if b <= a:
        b += timedelta(days=1)        # 跨午夜
    if t < a:
        a, b = a - timedelta(days=1), b - timedelta(days=1)
    return a <= t < b, a, b


def pending() -> list[dict]:
    """待推送：本系统 NOTIFY_MAX_AGE_MIN 分钟内新发现、尚未推送的重大利多（推送失败时下次扫描会重试）。
    按「发现时间」而不是新闻时间判断，夜间/周末发布的利多会在开盘前第一次扫描时推送；新闻本身超过 3 天则不推。
    免打扰期间发现的重大利多，在免打扰结束后的第一次扫描时一起推送。"""
    t = now()
    found_after = t - timedelta(minutes=NOTIFY_MAX_AGE_MIN)
    quiet, qa, qb = _quiet_bounds(t)
    if qa and not quiet and t - qb < timedelta(hours=3):   # 免打扰刚结束：补推这段时间发现的
        found_after = min(found_after, qa)
    news_after = (t - timedelta(days=3)).strftime("%Y-%m-%d %H:%M:%S")
    return store.query("SELECT * FROM news WHERE is_major = 1 AND label = '利好' AND notified = 0 "
                       "AND importance >= ? AND created_at >= ? AND time >= ? "
                       "ORDER BY (policy = '中央') DESC, importance DESC, time DESC LIMIT 8",
                       (NOTIFY_MIN_IMPORTANCE, found_after.strftime("%Y-%m-%d %H:%M:%S"), news_after))


def notify_new() -> dict:
    """推送新的重大利多；任一渠道成功即标记为已推送。免打扰时段内先攒着。"""
    if not NOTIFY_ENABLED or not channels():
        return {"sent": 0, "results": []}
    quiet, _, qb = _quiet_bounds(now())
    if quiet:
        return {"sent": 0, "results": [], "quiet": True}
    news = pending()
    if not news:
        return {"sent": 0, "results": []}
    night = qb and [n for n in news if (n.get("created_at") or "") < qb.strftime("%Y-%m-%d %H:%M:%S")]
    results = send(news, prefix="【夜间汇总】" if night else "")
    if any(r["ok"] for r in results):
        marks = ",".join("?" * len(news))
        store.execute(f"UPDATE news SET notified = 1 WHERE id IN ({marks})", [n["id"] for n in news])
    return {"sent": len(news), "results": results}


def send_test() -> list[dict]:
    """测试推送：取最近一条重大利多（没有就用最新一条利好），加【测试】前缀，不改变推送记录。"""
    rows = (store.query("SELECT * FROM news WHERE is_major = 1 AND label = '利好' ORDER BY time DESC LIMIT 1")
            or store.query("SELECT * FROM news WHERE label = '利好' ORDER BY time DESC LIMIT 1"))
    if not rows:
        rows = [{"id": "test", "title": "推送测试：暂无利多新闻，此消息仅用于确认推送通道可用",
                 "time": now().strftime("%Y-%m-%d %H:%M:%S"), "source": "事件驱动雷达",
                 "importance": 0, "analysis": {}}]
    return send(rows, prefix="【测试】")
