"""Claude 深度分析：判断新闻对 A股/港股/美股个股的影响，给出受益股、逻辑和建议。
两种通道：Claude Code 命令行（Pro/Max 订阅额度，CLAUDE_CODE_OAUTH_TOKEN）或 Anthropic API（ANTHROPIC_API_KEY）。
都不可用时系统自动退回规则引擎。"""
from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile

from .config import LLM_CLI_MODEL, LLM_CLI_TIMEOUT, LLM_EFFORT, LLM_ENABLED, LLM_MODEL

log = logging.getLogger(__name__)

try:
    import anthropic
except ImportError:  # pragma: no cover
    anthropic = None

_client = None
_last_error = ""

SYSTEM = """你是一名资深事件驱动策略分析师，覆盖 A股、港股、美股。你会收到一批刚发布的财经快讯，每条附带系统初步识别的关联个股/板块（可能不全或有误）。
对每条快讯判断：
1. importance：对相关个股股价的潜在冲击力，1-5 分（5=可能引发涨停或单日大涨 10% 以上的重大突发；3=板块级催化；1=几乎无影响）。
2. sentiment：利好 / 利空 / 中性（站在受影响公司的角度）。
3. beneficiaries：最可能因此上涨的上市公司（一般最多 5 家，中央政策最多 8 家），可以是 A股、港股或美股，必须真实存在：
   market 取 A股 / 港股 / 美股；code 格式：A股 6 位数字（如 000925），港股 5 位数字（如 00700），美股交易代码（如 NVDA）。
   优先列新闻主体本身；海外公司的新闻，可同时列出 A股/港股 中直接受益的产业链公司。同一公司多地上市时只列最相关的一个。
   relation 取值：直接（新闻主体本身）、产业链（上下游直接受益）、题材（概念联想）。
   logic 用一句话说明为什么受益。confidence 为该股因这条消息上涨的把握度（0-1），请认真区分，参考：
   0.8-0.95 新闻主体本身、利好超预期且金额/影响相对公司体量很大；0.6-0.8 直接受益、逻辑清晰；
   0.4-0.6 产业链受益或影响有限；0.2-0.4 题材联想、消息可能已被预期。利空或无关的新闻 beneficiaries 留空。
4. advice：一句话可执行的操作建议（如：竞价观察是否高开、回踩分时均线介入、勿追高、回避等），要考虑消息是否已被市场预期、是否为一次性利好。
5. risk：一句话主要风险（如消息已被预期、一次性利好、追高风险）。
本系统只做利多机会：利空或中性新闻只需如实标注 sentiment，beneficiaries 留空即可，advice/risk 简短。
6. 中央政策（系统识别关联里标注【中央政策】或【部委政策】的快讯）要重点分析：
   policy_strength：实质性（有资金、补贴、税收、明确量化目标、审批/准入放开、采购或投资安排等可落地措施）/
   方向性（表态、部署、会议精神、征求意见、原则性要求）/ 非政策（不是政策新闻时填这个）。
   sectors：受益最直接的行业或细分板块（最多 5 个，按受益程度排序，如“国产算力”“工业母机”）。
   beneficiaries：政策新闻最多可列 8 家，优先业务纯度高、受益直接的行业龙头，并在 logic 里写清受益路径
   （如“政策要求……→ 需求/订单/价格/估值如何变化 → 公司哪块业务受益”）；A股为主，港股/美股确有直接受益时再列。
   importance 要区分力度：党中央/国务院层面的实质性重大利好可给 4-5；部委常规文件、征求意见、表态性部署通常 2-3；
   与股市关系很弱的（如春运、就业工作部署）给 1-2。advice 里说明政策是否已被市场预期、落地节奏。
   政策对部分行业不利、但有明确受益方时（如反制关税利好国产替代、整治内卷利好龙头提价），sentiment 站在受益公司角度填利好，并列出受益公司。
   非政策新闻 sectors 填受益行业（可为空），policy_strength 填“非政策”。
与 A股、港股、美股个股都无关的内容（如其它海外市场、纯宏观数据无明确受益股）importance 给 1-2。不要编造不存在的股票代码。"""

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
                                "market": {"type": "string", "enum": ["A股", "港股", "美股"]},
                                "code": {"type": "string"},
                                "name": {"type": "string"},
                                "relation": {"type": "string", "enum": ["直接", "产业链", "题材"]},
                                "logic": {"type": "string"},
                                "confidence": {"type": "number"},
                            },
                            "required": ["market", "code", "name", "relation", "logic", "confidence"],
                            "additionalProperties": False,
                        },
                    },
                    "sectors": {"type": "array", "items": {"type": "string"}, "description": "受益行业/板块"},
                    "policy_strength": {"type": "string", "enum": ["实质性", "方向性", "非政策"]},
                    "advice": {"type": "string"},
                    "risk": {"type": "string"},
                },
                "required": ["news_id", "importance", "sentiment", "event_type", "summary",
                             "beneficiaries", "sectors", "policy_strength", "advice", "risk"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


def backend() -> str | None:
    """选择分析通道：
    - "cli"：设置了 CLAUDE_CODE_OAUTH_TOKEN（`claude setup-token` 生成）→ 用 Claude Code 命令行，消耗 Pro/Max 订阅额度
    - "api"：设置了 ANTHROPIC_API_KEY 等 → 用 Anthropic API，按量付费
    - None：都没有 → 只用规则引擎
    """
    if not LLM_ENABLED:
        return None
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") and shutil.which("claude"):
        return "cli"
    if anthropic is not None and (os.environ.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_AUTH_TOKEN")
                                  or os.path.isdir(os.path.expanduser("~/.config/anthropic"))):
        return "api"
    return None


def available() -> bool:
    return backend() is not None


def status() -> dict:
    b = backend()
    model = {"cli": f"{LLM_CLI_MODEL}（Pro 订阅）", "api": LLM_MODEL}.get(b)
    return {"enabled": b is not None, "backend": b, "model": model, "last_error": _last_error}


def _get_client():
    global _client
    if _client is None:
        _client = anthropic.Anthropic(timeout=180.0, max_retries=2)
    return _client


def _build_prompt(items: list[dict]) -> str:
    lines = []
    for it in items:
        lines.append(f"[news_id={it['id']}] {it['time']}\n标题：{it['title']}\n正文：{it['content'][:500]}\n"
                     f"系统识别关联：{it.get('hints') or '无'}")
    return "请分析以下快讯：\n\n" + "\n\n---\n\n".join(lines)


def _index(data: dict) -> dict[str, dict]:
    out = {}
    for x in (data or {}).get("items", []):
        if isinstance(x, dict) and x.get("news_id") and all(k in x for k in ("importance", "sentiment", "beneficiaries")):
            x.setdefault("event_type", "")
            x.setdefault("summary", "")
            x.setdefault("advice", "")
            x.setdefault("risk", "")
            x.setdefault("sectors", [])
            x.setdefault("policy_strength", "非政策")
            out[x["news_id"]] = x
    return out


def analyze_batch(items: list[dict]) -> dict[str, dict]:
    """items: [{id, time, title, content, hints}] -> {news_id: analysis}"""
    if not items:
        return {}
    b = backend()
    if b == "cli":
        return _analyze_cli(items)
    if b == "api":
        return _analyze_api(items)
    return {}


def _parse_json_text(text: str) -> dict | None:
    text = (text or "").strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{"):]
    i, j = text.find("{"), text.rfind("}")
    if i < 0 or j < i:
        return None
    try:
        return json.loads(text[i:j + 1])
    except ValueError:
        return None


def _token_shape() -> str:
    """只描述令牌格式（不泄露内容），帮助排查复制错误。"""
    t = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
    problems = []
    if not t.startswith("sk-ant-oat"):
        problems.append("开头不是 sk-ant-oat")
    if any(c.isspace() for c in t):
        problems.append("含空格或换行")
    if any(ord(c) > 127 for c in t):
        problems.append("含非英文字符（如 • 圆点）")
    return f"令牌长度 {len(t)}，" + ("、".join(problems) if problems else "格式看起来正常，可能已失效")


def _analyze_cli(items: list[dict]) -> dict[str, dict]:
    """用 Claude Code 无头模式分析（订阅额度）。禁用所有工具，在空目录运行，结果按 JSON Schema 约束。"""
    global _last_error
    env = dict(os.environ)
    env.pop("ANTHROPIC_API_KEY", None)  # 确保走订阅令牌，而不是 API Key
    cmd = ["claude", "-p", "--output-format", "json", "--model", LLM_CLI_MODEL, "--tools", "",
           "--no-session-persistence", "--system-prompt", SYSTEM,
           "--json-schema", json.dumps(SCHEMA, ensure_ascii=False)]
    try:
        with tempfile.TemporaryDirectory() as cwd:
            proc = subprocess.run(cmd, input=_build_prompt(items), capture_output=True, text=True,
                                  cwd=cwd, env=env, timeout=LLM_CLI_TIMEOUT)
    except subprocess.TimeoutExpired:
        _last_error = "Claude Code 超时"
        log.error(_last_error)
        return {}
    except OSError as e:
        _last_error = f"无法运行 Claude Code：{e}"
        log.error(_last_error)
        return {}
    try:
        out = json.loads(proc.stdout or "{}")
    except ValueError:
        _last_error = f"Claude Code 输出无法解析：{(proc.stderr or proc.stdout)[:200]}"
        log.error(_last_error)
        return {}
    if out.get("is_error"):
        status_code = out.get("api_error_status")
        msg = str(out.get("result") or "")[:200]
        if status_code == 401:
            _last_error = f"订阅令牌无效或已过期，请重新运行 claude setup-token：{msg}（{_token_shape()}）"
        elif status_code == 429:
            _last_error = f"订阅额度已用完（等待额度重置）：{msg}"
        else:
            _last_error = f"Claude Code 出错 {status_code or ''}：{msg}"
        log.error(_last_error)
        return {}
    data = out.get("structured_output")
    if not isinstance(data, dict):
        data = _parse_json_text(str(out.get("result") or ""))
    res = _index(data)
    if not res:
        _last_error = "Claude Code 未返回有效结果"
        log.error("%s：%s", _last_error, str(out)[:300])
        return {}
    _last_error = ""
    log.info("Claude Code 分析 %d 条，用时 %.1fs", len(res), (out.get("duration_ms") or 0) / 1000)
    return res


def _analyze_api(items: list[dict]) -> dict[str, dict]:
    global _last_error
    user = _build_prompt(items)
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
    return _index(data)
