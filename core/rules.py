"""规则引擎：无需 API Key 即可工作的新闻重要度 / 多空 / 题材识别。
有 Claude 时作为预筛选；没有时作为主分析器。"""
from __future__ import annotations

import re

# (关键词正则, 权重, 事件类型)。正权重=利好，负权重=利空
POSITIVE = [
    (r"业绩预增|预增|扭亏为盈|扭亏|净利润同比(大幅)?增长|营收同比增长|超预期|创历史新高", 4, "业绩"),
    (r"中标|签订.{0,12}(合同|协议)|签署.{0,12}(合同|协议)|大单|订单|定点", 4, "订单"),
    (r"重大资产重组|借壳|吸收合并|筹划.{0,6}(重组|控制权变更)|控制权变更|易主", 5, "重组并购"),
    (r"收购|并购|增资|战略投资|入股|举牌", 2, "重组并购"),
    (r"回购", 2, "回购增持"),
    (r"增持|员工持股|股权激励", 3, "回购增持"),
    (r"获批|批准上市|获得.{0,10}(注册证|批件|认证)|临床.{0,6}(成功|达到主要终点)|FDA", 3, "产品技术"),
    (r"突破|首发|首款|量产|发布|推出|国产替代|自主可控|新品", 2, "产品技术"),
    (r"涨价|提价|上调.{0,6}价格|价格上涨|供不应求|紧缺|缺货", 3, "涨价"),
    (r"国务院|国常会|中央|政治局|发改委|工信部|证监会|央行|财政部|商务部|国家.{0,6}局", 2, "政策"),
    (r"印发|出台|发布.{0,8}(方案|意见|规划|通知|政策)|支持|鼓励|加快|推动|补贴|专项债|扶持", 2, "政策"),
    (r"降准|降息|LPR下调|下调.{0,4}(存款准备金|利率)", 5, "宏观"),
    (r"战略合作|合作协议|携手|联合开发", 2, "合作"),
    (r"英伟达|OpenAI|华为|特斯拉|苹果|字节|阿里|腾讯|DeepSeek|小米", 1, "产业催化"),
    (r"摘帽|撤销.{0,6}风险警示", 3, "其他"),
]
NEGATIVE = [
    (r"立案|留置|被查|被.{0,6}调查|接受.{0,6}审查|逮捕|失联", -5, "监管风险"),
    (r"终止上市|退市|暂停上市|重整失败", -5, "退市风险"),
    (r"减持|清仓|套现", -3, "股东减持"),
    (r"冻结|违约|逾期|爆雷|债务危机|破产", -4, "债务风险"),
    (r"预亏|首亏|续亏|亏损扩大|净利润同比(大幅)?下(降|滑)|业绩下滑|大幅下降", -4, "业绩"),
    (r"问询函|关注函|监管函|警示函|处罚|罚款|违规|通报批评", -3, "监管风险"),
    (r"解禁", -2, "股东减持"),
    (r"终止.{0,8}(重组|收购|合作|项目|发行)|取消|撤回", -3, "其他"),
    (r"诉讼|仲裁|召回|事故|爆炸|停产|火灾", -3, "经营风险"),
    (r"下调.{0,6}(评级|目标价)|降价|价格(下跌|下调)|跌价", -2, "其他"),
    (r"制裁|实体清单|加征关税|反倾销", -3, "外部冲击"),
]

# 题材关键词 -> 东方财富板块名称（用于给没有标注板块的新闻找相关板块）
THEMES = {
    "人形机器人": r"人形机器人|机器人|具身智能",
    "低空经济": r"低空经济|eVTOL|飞行汽车|无人机",
    "算力": r"算力|智算|数据中心|AIDC|液冷",
    "人工智能": r"人工智能|大模型|AI|AIGC|智能体",
    "半导体": r"半导体|芯片|晶圆|光刻|刻蚀|封测",
    "存储芯片": r"存储|DRAM|HBM|NAND",
    "CPO": r"CPO|光模块|光通信|硅光",
    "光伏": r"光伏|硅料|硅片|组件|逆变器",
    "储能": r"储能",
    "固态电池": r"固态电池",
    "锂电池": r"锂电|碳酸锂|电池",
    "稀土永磁": r"稀土|永磁",
    "黄金": r"黄金|金价",
    "创新药": r"创新药|新药|生物药|ADC|GLP-1|医保",
    "军工": r"军工|国防|军贸|导弹|航母",
    "商业航天": r"商业航天|卫星|火箭|星链|航天",
    "量子": r"量子",
    "核电": r"核电|核聚变|可控核聚变",
    "数据要素": r"数据要素|数据交易|数据资产",
    "华为": r"华为|鸿蒙|昇腾|麒麟",
    "无人驾驶": r"自动驾驶|智能驾驶|无人驾驶|FSD|Robotaxi",
    "新能源车": r"新能源车|新能源汽车|电动车",
    "脑机接口": r"脑机接口",
    "房地产": r"房地产|楼市|住房|房贷|保障房|城中村",
    "证券": r"券商|证券公司|资本市场改革",
    "银行": r"银行",
    "白酒": r"白酒",
    "煤炭": r"煤炭|煤价|焦煤",
    "有色金属": r"铜价|铝价|有色金属|锡|钴|镍",
    "电网设备": r"电网|特高压|电力设备",
    "游戏": r"游戏|版号",
    "消费电子": r"消费电子|手机|苹果|折叠屏|AI眼镜|智能眼镜",
    "工业母机": r"工业母机|数控机床",
    "跨境支付": r"跨境支付|人民币国际化|数字人民币",
    "养老": r"养老|银发",
    "旅游": r"旅游|免签|入境游",
    "化工": r"化工|化纤|化肥|农药",
    "猪肉": r"生猪|猪肉|猪价",
    "石油": r"原油|石油|油价|OPEC",
    "航运": r"航运|集运|运价",
}

# 澄清公告（常见于连板之后，传闻落空通常利空）
CLARIFY = r"(没有|并无|不存在|否认|辟谣|暂无|不涉及|未涉及|不属实).{0,24}(计划|事项|业务|合作|传闻|重组|收购|订单)"
POLICY_SOURCES = r"国务院|国常会|政治局|发改委|工信部|证监会|央行|人民银行|财政部|商务部|国资委"
IRRELEVANT = r"美股|美元指数|纳斯达克|道指|标普|欧洲|日经|韩国综合|评级从|目标价从"


# 港股、美股无涨跌停：当日涨幅超过此值视为「已大涨，勿追」
NO_LIMIT_CHASE = 8.0

NEGATION = re.compile(r"(没有|并无|无|不存在|否认|辟谣|暂无|不涉及|尚未|未|不会|不再)[^，。；]{0,16}$")


def _scan(text: str, table):
    score, types, words = 0, {}, []
    for pat, w, typ in table:
        m = None
        for mm in re.finditer(pat, text):
            if not NEGATION.search(text[max(0, mm.start() - 20):mm.start()]):
                m = mm
                break
        if m:
            score += w
            types[typ] = types.get(typ, 0) + abs(w)
            words.append(m.group(0))
    return score, types, words


def parse_amount_yi(text: str) -> float | None:
    """提取新闻中最大的金额（单位：亿元）。"""
    best = None
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*(亿|万)(?:元|美元)?", text):
        v = float(m.group(1)) / (1 if m.group(2) == "亿" else 10000)
        if "美元" in text[m.end() - 2:m.end() + 1]:
            v *= 7
        best = v if best is None else max(best, v)
    return best


def analyze(title: str, content: str, n_direct: int, n_boards: int, foreign_only: bool,
            mcap_yi: float | None = None) -> dict:
    """返回 importance(0-100) / sentiment(-1~1) / label / event_type / keywords / themes。"""
    text = f"{title} {content[:300]}"
    clarify = re.search(CLARIFY, title)
    # 澄清/辟谣类：只看标题，正文多为复述传闻
    pos, pos_types, pos_words = _scan(title if clarify else text, POSITIVE)
    neg, neg_types, neg_words = _scan(text, NEGATIVE)
    if clarify:
        pos, pos_types, pos_words = 0, {}, []
        neg -= 4
        neg_types["澄清辟谣"] = neg_types.get("澄清辟谣", 0) + 8
        neg_words.insert(0, clarify.group(0)[:8])
    # 标题命中的关键词更重要
    title_pos, _, _ = _scan(title, POSITIVE)
    title_neg, _, _ = _scan(title, NEGATIVE)

    raw = pos + abs(neg) + 0.5 * (title_pos + abs(title_neg))
    importance = min(60.0, raw * 5)
    if n_direct:
        importance += 15
    if n_boards:
        importance += 8
    if re.search(POLICY_SOURCES, text):
        importance += 10
    amount = parse_amount_yi(title) or parse_amount_yi(content[:200])
    amount_ratio = None
    if amount and mcap_yi:
        # 订单/收购金额占市值比例：事件驱动里最有效的强度因子之一
        amount_ratio = amount / mcap_yi
        importance += 20 if amount_ratio >= 0.2 else 12 if amount_ratio >= 0.05 else 5 if amount_ratio >= 0.01 else 0
    elif amount and amount >= 1:
        importance += 5
    if foreign_only or (re.search(IRRELEVANT, title) and not n_direct):
        importance *= 0.4
    importance = round(max(0.0, min(100.0, importance)))

    net = pos + 1.3 * neg  # 利空对股价冲击通常更强
    sentiment = max(-1.0, min(1.0, net / 8))
    label = "利好" if net >= 2 else ("利空" if net <= -2 else "中性")

    types = dict(pos_types)
    for k, v in neg_types.items():
        types[k] = types.get(k, 0) + v
    event_type = max(types, key=types.get) if types else "资讯"

    themes = [t for t, pat in THEMES.items() if re.search(pat, title)]
    return {
        "importance": importance,
        "sentiment": round(sentiment, 2),
        "label": label,
        "event_type": event_type,
        "keywords": list(dict.fromkeys(pos_words + neg_words))[:8],
        "themes": themes[:4],
        "amount_yi": round(amount, 2) if amount else None,
        "amount_ratio": round(amount_ratio, 4) if amount_ratio else None,
    }


def advice(direction: str, relation: str, confidence: float, importance: float,
           pct: float | None, limit: float | None) -> tuple[str, str]:
    """根据事件强度、关联度和当前涨幅给出操作建议。返回 (等级, 说明)。
    limit 为 A股涨跌停幅度；港股、美股无涨跌幅限制时传 None。"""
    if direction == "利空":
        return "回避", "利空事件，持仓者注意减仓或设好止损，不宜抄底"
    pct = pct if pct is not None else 0.0
    if limit is None:
        if pct >= NO_LIMIT_CHASE:
            return "勿追", f"已大涨 {pct:.1f}%（港美股无涨跌幅限制，波动更大），消息可能已被定价，等待回落再评估"
    elif pct >= limit - 0.3:
        return "勿追", "已涨停，不追高；关注封板强度与次日溢价，开板放量需警惕"
    elif pct >= limit * 0.6:
        return "勿追", f"已大涨 {pct:.1f}%，消息可能已被定价，等待回踩再评估"
    score = importance * confidence
    if relation == "直接" and score >= 45:
        return "重点关注", "公司直接受益且事件强度高，可在分时回踩、量能配合时轻仓试错，跌破信号价 5% 止损"
    if score >= 30:
        return "关注", "受益逻辑成立，观察板块联动与成交量放大后再确认"
    return "跟踪", "关联度或事件强度一般，列入观察池跟踪"


# ---------------- 上涨确定性 ----------------
REL_WEIGHT = {"直接": 1.0, "产业链": 0.85, "题材": 0.65}


def certainty(relation: str, confidence: float | None, importance: float | None, analyzed_by: str | None,
              pct: float | None, limit: float | None) -> tuple[int, str]:
    """受益股「上涨确定性」评分（0-100）与档位（高/中/低）。是相对排序用的打分，不是统计意义上的概率；
    网页按档位统计历史上涨占比，用来检验这个打分是否靠谱。
    - 把握度：Claude 给出的 confidence；规则引擎给的是固定值，可信度打 85 折
    - 关联方式：直接 > 产业链 > 题材
    - 事件重要度：越重大越确定
    - 已涨幅度：涨得越多，剩余空间越小（涨停/大涨后大幅下调）
    """
    conf = max(0.0, min(1.0, float(confidence if confidence is not None else 0.5)))
    score = conf * 100 * REL_WEIGHT.get(relation or "", 0.65)
    score *= 0.6 + 0.4 * max(0.0, min(100.0, float(importance or 0))) / 100
    if analyzed_by != "claude":
        score *= 0.85
    p = pct or 0.0
    if limit:
        ratio = p / limit
        score *= 0.4 if ratio >= 0.97 else 0.6 if ratio >= 0.6 else 0.85 if ratio >= 0.3 else 1.0
    else:  # 港美股无涨跌幅限制
        score *= 0.6 if p >= NO_LIMIT_CHASE else 0.85 if p >= NO_LIMIT_CHASE / 2 else 1.0
    score = int(round(max(0.0, min(100.0, score))))
    return score, ("高" if score >= 60 else "中" if score >= 40 else "低")
