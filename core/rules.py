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

# ---------------- 中央政策识别 ----------------
# 一级：党中央、国务院及中央重要会议
CENTRAL_TOP = (r"中共中央|党中央|中央政治局|政治局(常委会)?会议|国务院|国常会|国办|中央经济工作会议|中央财经委员会|"
               r"中央财经委|中央全面深化改革委员会|中央深改委|全国人大常委会|全国人大|全国政协|中央金融工作会议|"
               r"中央城市工作会议|中央农村工作会议|中央军委|两会|政府工作报告")
# 二级：国务院各部委、直属机构及多部门联合发文
MINISTRY = (r"国家发展改革委|国家发改委|发改委|发展改革委|工信部|工业和信息化部|财政部|商务部|科技部|国资委|证监会|"
            r"金融监管总局|国家金融监督管理总局|中国人民银行|人民银行|央行|国家外汇局|外汇局|国家能源局|国家数据局|"
            r"国家网信办|网信办|市场监管总局|生态环境部|住建部|住房城乡建设部|住房和城乡建设部|交通运输部|农业农村部|水利部|"
            r"国家卫健委|卫健委|国家医保局|医保局|教育部|民政部|人社部|人力资源社会保障部|自然资源部|文旅部|文化和旅游部|"
            r"国家药监局|海关总署|税务总局|国家体育总局|国家标准委|国防科工局|民航局|国家铁路局|国家知识产权局|"
            r"国家林草局|国家粮食和物资储备局|应急管理部|国家邮政局|国家广电总局|国家新闻出版署|"
            r"[两二三四五六七八九十]部门|多部门|[两二三四五六七八九十]部委|多部委")
# 机构名前面紧挨着这些词，说明是地方或海外机构（如“上海市国资委”“欧洲央行”“美国财政部”）
POLICY_LOCAL = r"(省|市|区|县|州|上海|北京|天津|重庆|深圳|广州|广东|浙江|江苏|山东|四川|湖北|湖南|河南|河北|福建|安徽|证监局)$"
POLICY_FOREIGN = (r"美国|美联储|美财长|欧洲|欧央行|欧盟|欧元区|日本|日银|英国|英央行|德国|法国|意大利|西班牙|荷兰|瑞士|"
                  r"瑞典|挪威|波兰|俄罗斯|乌克兰|土耳其|巴西|墨西哥|阿根廷|加拿大|澳大利亚|澳洲|新西兰|韩国|印度|印尼|"
                  r"越南|泰国|新加坡|马来西亚|菲律宾|沙特|伊朗|以色列|南非|全球|各国|海外")
# 政策动作：发文、部署、会议精神、具体工具
POLICY_ACT = (r"印发|发布|出台|部署|审议通过|通过了|会议(指出|强调|要求|提出|决定)|召开|意见|通知|方案|规划|行动计划|"
              r"指导意见|管理办法|实施细则|若干措施|政策|措施|支持|鼓励|推动|推进|加快|加大|促进|扩大|提振|补贴|减税|"
              r"降费|贴息|专项债|特别国债|降准|降息|征求意见|试点|标准|决定|公告|关税|出口管制|反制|反倾销|调查")
# 例行事项、监管个案，不算政策事件
POLICY_ROUTINE = (r"公开市场|逆回购|MLF|国库现金|净投放|净回笼|中间价|同意.{0,30}(首次公开发行|注册)|IPO|警示函|"
                  r"行政处罚|处罚决定|立案|罚款|新闻发布会时间|例行吹风会时间|亮相|航展|博览会|展会|论坛|开幕|闭幕|会见|会谈"
                  r"|公诉|被查|落马|双开|开除党籍|严重违纪|违法|受贿|判处|审查调查|总结会|座谈会|培训班|研讨会|任免|任命")
# 支持性政策（规则引擎据此把政策新闻判为利好）与限制性政策
POLICY_SUPPORT = (r"支持|鼓励|推动|推进|加快|加大|促进|扩大|提振|补贴|减税|降费|贴息|专项债|特别国债|降准|降息|扶持|"
                  r"培育|发展|建设|升级|放宽|优化|激励|增加|提高.{0,6}(额度|上限|比例)|稳增长|稳就业|稳楼市|稳股市|增量")
POLICY_RESTRICT = r"整治|整顿|严禁|禁止|严控|严厉打击|收紧|叫停|遏制|限制|处罚|下架"


_POLICY_BOILER = re.compile(CENTRAL_TOP + "|" + MINISTRY + r"|有关负责人|负责人|答记者问|记者问|回应|印发|发布|出台|"
                            r"关于|进一步|有关部门|国家|中国|《|》|：|:|、|，|\s")


def same_policy(a: str, b: str) -> bool:
    """两条快讯是否在说同一份政策：去掉机构名和套话后，有 5 个字以上的共同片段（如“全国社会保障基金”）。"""
    from difflib import SequenceMatcher
    x, y = _POLICY_BOILER.sub("", a), _POLICY_BOILER.sub("", b)
    if not x or not y:
        return False
    m = SequenceMatcher(None, x, y, autojunk=False).find_longest_match(0, len(x), 0, len(y))
    return m.size >= 5


def policy_info(title: str, content: str = "") -> dict | None:
    """识别中央政策新闻。返回 {"level": "中央"/"部委", "issuer": 机构, "support": 是否支持性} 或 None。
    只看标题（快讯标题即核心），正文只用于补充判断是否支持性。"""
    if re.search(POLICY_ROUTINE, title):
        return None
    found = None
    for level, pat in (("中央", CENTRAL_TOP), ("部委", MINISTRY)):
        for m in re.finditer(pat, title):
            before = title[max(0, m.start() - 6):m.start()]
            # 地方机构看紧挨着的前缀；海外看机构名之前的整段标题（如“巴西财长：……而央行……”）
            if re.search(POLICY_LOCAL, before) or (re.search(POLICY_FOREIGN, title[:m.start()])
                                                    and "中国" not in title[:m.start()]):
                continue
            found = (level, m.group(0))
            break
        if found:
            break
    if not found or not re.search(POLICY_ACT, title + content[:80]):
        return None
    text = title + " " + content[:200]
    support = bool(re.search(POLICY_SUPPORT, text)) and not re.search(POLICY_RESTRICT, title)
    return {"level": found[0], "issuer": found[1], "support": support}


# 澄清公告（常见于连板之后，传闻落空通常利空）
CLARIFY = r"(没有|并无|不存在|否认|辟谣|暂无|不涉及|未涉及|不属实).{0,24}(计划|事项|业务|合作|传闻|重组|收购|订单)"
IRRELEVANT = r"美股|美元指数|纳斯达克|道指|标普|欧洲|欧央行|美联储|日本央行|日银|英国央行|日经|韩国综合|评级从|目标价从"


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
    policy = policy_info(title, content)
    if policy:
        # 中央政策：一级（党中央/国务院/中央会议）+40，部委 +20；支持性政策再加分并计入利好
        importance += 40 if policy["level"] == "中央" else 20
        if policy["support"]:
            importance += 15 if policy["level"] == "中央" else 10
            pos += 3
            pos_types["政策"] = pos_types.get("政策", 0) + 6
            pos_words.insert(0, policy["issuer"])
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
        "policy": policy["level"] if policy else None,
    }


CHASE_PCT = 5.0   # 复盘（2026-12-08~10）：买入时已涨 ≥5% 的信号次日平均跑输大盘 4.5%，一律勿追


def advice(direction: str, relation: str, confidence: float, importance: float,
           pct: float | None, limit: float | None) -> tuple[str, str]:
    """根据事件强度、关联度和当前涨幅给出操作建议。返回 (等级, 说明)。
    limit 为 A股涨跌停幅度；港股、美股无涨跌幅限制时传 None。pct 为空表示还没开盘（盘前信号）。"""
    if direction == "利空":
        return "回避", "利空事件，持仓者注意减仓或设好止损，不宜抄底"
    pct = pct if pct is not None else 0.0
    if limit is not None and pct >= limit - 0.3:
        return "勿追", "已涨停，不追高；关注封板强度与次日溢价，开板放量需警惕"
    if pct >= CHASE_PCT:
        return "勿追", f"已涨 {pct:.1f}%，消息大概率已被定价（历史上这类信号次日多跑输大盘），等待回踩再评估"
    score = importance * confidence
    if relation == "直接" and score >= 45:
        return "重点关注", f"公司直接受益且事件强度高；开盘高开 ≥{CHASE_PCT:.0f}% 不追，回踩、量能配合时轻仓试错，跌破买入价 5% 止损"
    if score >= 30:
        return "关注", "受益逻辑成立，观察板块联动与成交量放大后再确认"
    return "跟踪", "关联度或事件强度一般，列入观察池跟踪"


def is_special(code: str, name: str) -> bool:
    """ST 股、上市头几天的新股（名称以 N/C 开头）：波动大、和消息关系弱，不生成信号。"""
    if not (code.isdigit() and len(code) == 6):
        return False
    n = (name or "").strip().upper()
    return "ST" in n or n[:1] in ("N", "C")


# ---------------- 上涨确定性 ----------------
# 2026-12-10 按复盘调整：产业链受益股次日跑赢大盘最多，直接受益股常常已高开、兑现
REL_WEIGHT = {"产业链": 1.0, "直接": 0.9, "题材": 0.7}


def certainty(relation: str, confidence: float | None, importance: float | None, analyzed_by: str | None,
              pct: float | None, limit: float | None, event_type: str | None = None,
              strength: str | None = None, name: str = "", code: str = "") -> tuple[int, str]:
    """受益股「上涨确定性」评分（0-100）与档位（高/中/低）。是相对排序用的打分，不是统计意义上的概率；
    网页按档位统计「次日跑赢大盘」的比例，用来检验这个打分是否靠谱。
    - 把握度：Claude 给出的 confidence；规则引擎给的是固定值，可信度打 85 折
    - 关联方式：产业链 > 直接 > 题材
    - 事件重要度：越重大越确定
    - 事件类型：重组并购常一字/高开后兑现，打 75 折；方向性政策多只有 1 天行情，打 85 折
    - 已涨幅度（买入时）：涨得越多，剩余空间越小；已涨 ≥5% 最多给「低」档
    - ST 股、新股：打 5 折且最多给「低」档
    pct 为空表示还没开盘：先按 0 估计，开盘后按实际涨幅重算。
    """
    conf = max(0.0, min(1.0, float(confidence if confidence is not None else 0.5)))
    score = conf * 100 * REL_WEIGHT.get(relation or "", 0.7)
    score *= 0.6 + 0.4 * max(0.0, min(100.0, float(importance or 0))) / 100
    if analyzed_by != "claude":
        score *= 0.85
    if event_type == "重组并购":
        score *= 0.75
    if strength == "方向性":
        score *= 0.85
    p = pct or 0.0
    if limit and p >= limit - 0.3:
        score *= 0.3
    elif p >= CHASE_PCT:
        score *= 0.5
    elif p >= 3:
        score *= 0.75
    special = bool(code) and is_special(code, name)
    if special:
        score *= 0.5
    if p >= CHASE_PCT or special:
        score = min(score, 39)
    score = int(round(max(0.0, min(100.0, score))))
    return score, ("高" if score >= 60 else "中" if score >= 40 else "低")
