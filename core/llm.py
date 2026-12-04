"""Claude 深度分析：判断新闻对 A 股个股的影响，给出受益股、逻辑和建议。
需要 ANTHROPIC_API_KEY（或 `ant auth login`）。不可用时系统自动退回规则引擎。"""
from __future__ import annotations

import json
import logging
import os

from .config import LLM_EFFORT, LLM_ENABLED, LLM_MODEL

log = logging.getLogger(__name__)

try:
    import anthropic
except ImportError:  # pragma: no cover
    anthropic = None

_client = None
_last_error = ""

SYSTEM = """你是一名资深 A 股事件驱动策略分析师。你会收到一批刚发布的财经快讯，每条附带系统初步识别的关联个股/板块（可能不全或有误）。
对每条快讯判断：
1. importance：对 A 股个股股价的潜在冲击力，1-5 分（5=可能引发涨停/跌停级别的重大突发；3=板块级催化；1=几乎无影响）。
2. sentiment：利好 / 利空 / 中性（站在受影响 A 股公司的角度）。
3. beneficiaries：最可能因此上涨的 A 股公司（最多 5 家），必须是真实存在的沪深北 A 股，给出 6 位代码和简称。
   relation 取值：直接（新闻主体本身）、产业链（上下游直接受益）、题材（概念联想）。
   logic 用一句话说明为什么受益；confidence 为 0-1 的把握度。利空或无关的新闻 beneficiaries 留空。
4. advice：一句话可执行的操作建议（如：竞价观察是否高开、回踩分时均线介入、勿追高、回避等），要考虑消息是否已被市场预期、是否为一次性利好。
5. risk：一句话主要风险（如消息已被预期、一次性利好、追高风险）。
本系统只做利多机会：利空或中性新闻只需如实标注 sentiment，beneficiaries 留空即可，advice/risk 简短。
只分析对 A 股有意义的内容；海外市场个股新闻若无 A 股映射，importance 给 1。不要编造不存在的股票代码。"""

SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "news_id": {"type": "string"},
                    "importance": {"type": "integer", "description": "1-5"},
                    "sentiment": {"type": "string", "enum": ["利好", "利空", "中性"]},
                    "event_type": {"type": "string", "description": "如 业绩/订单/重组并购/政策/涨价/产品技术/监管风险"},
                    "summary": {"type": "string", "description": "一句话概括事件核心"},
                    "beneficiaries": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "code": {"type": "string"},
                                "name": {"type": "string"},
                                "relation": {"type": "string", "enum": ["直接", "产业链", "题材"]},
                                "logic": {"type": "string"},
                                "confidence": {"type": "number"},
                            },
                            "required": ["code", "name", "relation", "logic", "confidence"],
                            "additionalProperties": False,
                        },
                    },
                    "advice": {"type": "string"},
                    "risk": {"type": "string"},
                },
                "required": ["news_id", "importance", "sentiment", "event_type", "summary",
                             "beneficiaries", "advice", "risk"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


def _has_credentials() -> bool:
    if os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN"):
        return True
    return os.path.isdir(os.path.expanduser("~/.config/anthropic"))


def available() -> bool:
    return bool(LLM_ENABLED and anthropic is not None and _has_credentials())


def status() -> dict:
    return {"enabled": available(), "model": LLM_MODEL if available() else None, "last_error": _last_error}


def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=180.0, max_retries=2)
    return _client


def analyze_batch(items: list[dict]) -> dict[str, dict]:
    """items: [{id, time, title, content, hints}] -> {news_id: analysis}"""
    global _last_error
    if not items or not available():
        return {}
    lines = []
    for it in items:
        lines.append(f"[news_id={it['id']}] {it['time']}\n标题：{it['title']}\n正文：{it['content'][:500]}\n"
                     f"系统识别关联：{it.get('hints') or '无'}")
    user = "请分析以下快讯：\n\n" + "\n\n---\n\n".join(lines)
    try:
        client = _get_client()
    except Exception as e:  # 如代理依赖缺失等
        _last_error = f"客户端初始化失败：{e}"
        log.error(_last_error)
        return {}
    try:
        resp = client.beta.messages.create(
            model=LLM_MODEL,
            max_tokens=16000,
            system=SYSTEM,
            messages=[{"role": "user", "content": user}],
            output_config={"effort": LLM_EFFORT,
                           "format": {"type": "json_schema", "schema": SCHEMA}},
            betas=["server-side-fallback-2026-07-01"],
            # 安全分类器拒答时由服务端自动改用备选模型重试
            extra_body={"fallbacks": "default"},
        )
    except anthropic.AuthenticationError as e:
        _last_error = f"认证失败：{e.message}"
        log.error(_last_error)
        return {}
    except anthropic.RateLimitError as e:
        _last_error = f"限流：{e.message}"
        log.warning(_last_error)
        return {}
    except anthropic.APIStatusError as e:
        _last_error = f"API 错误 {e.status_code}：{e.message}"
        log.error(_last_error)
        return {}
    except anthropic.APIConnectionError as e:
        _last_error = f"网络错误：{e}"
        log.error(_last_error)
        return {}

    if resp.stop_reason == "refusal":
        _last_error = "模型拒绝了本批请求"
        return {}
    if resp.stop_reason == "max_tokens":
        log.warning("Claude 输出被截断，本批放弃")
        _last_error = "输出被截断"
        return {}
    text = next((b.text for b in resp.content if b.type == "text"), "")
    try:
        data = json.loads(text)
    except ValueError:
        _last_error = "返回 JSON 解析失败"
        return {}
    _last_error = ""
    return {x["news_id"]: x for x in data.get("items", [])}
