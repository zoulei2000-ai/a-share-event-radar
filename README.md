# 事件驱动雷达 · A股利多新闻监控仪表盘

交易时段每 5 分钟扫描一次财经快讯，找出可能推动个股上涨的突发**利多**新闻，识别受益个股，结合实时行情给出操作建议。利空和中性新闻只在后台用于去重，不显示、不生成信号。

## 云端运行（GitHub Actions + GitHub Pages）

```
GitHub Actions（交易时段每 5 分钟）
  └─ cloud_scan.py：取回 gh-pages 里的数据库 → 扫描 → 导出静态网站
       └─ 发布到 gh-pages 分支 → GitHub Pages 网址
浏览器打开网页：读取云端结果；实时价格由浏览器直接向东方财富拉取
```

- 网址：https://news.miniso.ai （GitHub Pages 自定义域名；DNS 在 Cloudflare：`news` CNAME → `zoulei2000-ai.github.io`，代理关闭/仅 DNS）
- 定时：`.github/workflows/scan.yml`，周一至周五北京时间 9:15–11:30、13:00–15:00 每 5 分钟。
- 手动：仓库 Actions → 「云端扫描」→ Run workflow（默认忽略交易时段）。
- Claude 分析（可选，二选一，仓库 Settings → Secrets and variables → Actions 里新建）：
  - **用 Pro/Max 订阅额度（推荐）**：在终端运行 `claude setup-token` 生成令牌，存为 `CLAUDE_CODE_OAUTH_TOKEN`。云端会安装 Claude Code，用 Sonnet 分析，且**只分析规则判定为「重大利多」的新闻**（每次最多 6 条），节省额度。额度和你平时使用 Claude 共用。
  - **用 API Key（按量付费）**：存为 `ANTHROPIC_API_KEY`，用 claude-opus-5-5，每次最多分析 12 条。
  - 两个都配置时优先用订阅令牌。令牌失效或额度用完时自动退回规则引擎，网页「分析引擎」处会显示原因。
- 微信推送（可选，见下节）：发现新的重大利多后推送到企业微信群和/或个人微信。
- 数据：数据库和缓存在 gh-pages 分支的 `state/` 下，每次只保留最新一份提交，自动删除 30 天前的数据。
- 注意：
  - GitHub 的定时任务高峰期常延迟 5–30 分钟，偶尔跳过；页面会提示“云端定时可能延迟”。
  - 运行环境是海外 IP，东方财富/新浪偶尔可能限流；网页上的价格由你的浏览器直接拉取，不受影响。
  - 公开仓库 60 天没有提交时，GitHub 会自动停用定时任务，到 Actions 页面重新启用即可。
  - 私有仓库使用 GitHub Pages 需要付费账户；公开仓库 Actions 与 Pages 均免费。

## 微信推送

每次扫描发现**新的重大利多**，就把标题、受益股（信号时涨幅 + 建议）、Claude 的建议和风险、原文链接合成一条消息推送出去。

- 同一条新闻只推一次；推送失败时，下次扫描会重试（发现后 60 分钟内）。
- 夜间和周末发布的利多，会在开盘前第一次扫描（9:15）时推送。
- 渠道配置了哪个就推哪个，可以同时配置多个。密钥都存为仓库 Secrets（Settings → Secrets and variables → Actions），也可以在终端用 `gh secret set 名称 --repo zoulei2000-ai/a-share-event-radar` 粘贴保存。

| Secret 名称 | 推送到 | 获取方式 |
|---|---|---|
| `WECOM_WEBHOOK` | 企业微信群（推荐，手机企业微信实时提醒） | 企业微信建群（至少 3 人，可拉同事或家人）→ 群设置 → 消息推送/群机器人 → 添加 → 复制 Webhook 地址 |
| `WXPUSHER_SPT` | 个人微信 | 打开 https://wxpusher.zjiecode.com/docs/ →「极简推送 SPT」，用微信扫页面上的二维码，获得 `SPT_` 开头的令牌，免费 |
| `PUSHPLUS_TOKEN` | 个人微信 | https://www.pushplus.plus 微信登录 → 一对一推送 → 复制 token（按页面提示完成认证） |
| `SERVERCHAN_SENDKEY` | 个人微信 | https://sct.ftqq.com 微信登录 → SendKey（免费版每天条数很少，适合低频） |

> 注意：WxPusher 已提示「微信公众号无法推送」，消息只进它的历史记录，不会在微信里弹提醒，要装 WxPusher APP 才有通知；PushPlus、Server酱 同样依赖公众号，可能有相同限制。

配置后到 Actions →「云端扫描」→ Run workflow，勾选「只发一条微信测试消息」即可验证。任一渠道失败时这次运行会显示红色，日志里有原因（密钥已打码）。

可调参数：`NOTIFY_ENABLED`（0=关闭推送）、`NOTIFY_MIN_IMPORTANCE`（只推重要度不低于此值的，默认 0 即全部重大利多）、`NOTIFY_MAX_AGE_MIN`（默认 60）。

## 本地运行

```bash
./run.sh
```

浏览器打开 http://127.0.0.1:8765

启用 Claude 深度分析（可选，不设置时使用规则引擎）：

```bash
export ANTHROPIC_API_KEY=sk-ant-...
./run.sh
```

## 工作流程

1. **抓取**：东方财富 7×24 快讯（自带关联个股/板块代码）+ 新浪财经 7×24，跨源相似标题去重。
2. **识别关联**：新闻标注的个股 → 标题中的公司名（如“众合科技：…”）→ 东方财富板块 → 题材关键词。
3. **打分**（规则引擎，`core/rules.py`）：
   - 利好词典：业绩预增、中标/合同、重组并购、回购增持、获批、涨价、政策、降准降息等
   - 利空词典：立案/留置、退市、减持、冻结、预亏、问询函、解禁、制裁等
   - 否定识别（“没有…重组计划”不算利好）、**澄清公告识别**（连板后澄清通常利空）
   - **金额 / 市值比**：订单或收购金额占公司市值比例越高，重要度越高
   - 政策部委来源、海外无关新闻降权
4. **Claude 深度分析**（`core/llm.py`，可选）：把重要度较高的快讯（每次最多 12 条）交给 `claude-opus-5-5`，按 JSON Schema 返回重要度、利好/利空、受益股（直接/产业链/题材 + 逻辑 + 把握度）、操作建议和风险。模型给出的股票代码会和本地 A 股股票池核对，查不到的会丢弃，防止编造。已开启服务端 refusal fallback。
5. **信号与建议**：仅对重大事件生成个股信号，记录信号时价格；结合当前涨幅给出建议：
   - `重点关注`：直接受益且事件强度高，回踩轻仓试错，跌破信号价 5% 止损
   - `关注` / `跟踪`：逻辑成立，等量能确认 / 列入观察池
   - `勿追`：已涨停或大涨，消息可能已被定价
6. **只做利多**：利空/中性新闻不显示、不送 Claude、不生成信号。
7. **效果跟踪**：仪表盘显示每只信号股「信号后涨幅」和整体胜率，用来检验策略。

## 调度

- 自动扫描时段：周一至周五 9:15–11:30、13:00–15:00（含集合竞价，捕捉隔夜消息）
- 节假日：9:26 后用上证指数行情日期判断是否休市
- 页面上可开启「非交易时段也扫描」，或随时点「立即扫描」

## 配置（环境变量）

| 变量 | 默认 | 说明 |
|---|---|---|
| `PORT` | 8765 | 端口 |
| `SCAN_INTERVAL_MIN` | 5 | 扫描间隔（分钟） |
| `MAJOR_THRESHOLD` | 55 | 规则引擎重大事件阈值（0–100） |
| `LLM_MIN_IMPORTANCE` | 35 | 送 Claude 分析的最低规则分 |
| `LLM_MAX_ITEMS` | 12 | 每次扫描最多送 Claude 的条数（控制成本） |
| `LLM_MODEL` | claude-opus-5-5 | 模型 |
| `LLM_EFFORT` | medium | 思考深度 low/medium/high |
| `LLM_CLI_MODEL` | sonnet | 订阅通道（Claude Code）使用的模型 |
| `LLM_CLI_MAX_ITEMS` | 6 | 订阅通道每次最多分析条数 |
| `LLM_ENABLED` | 1 | 设为 0 只用规则引擎 |
| `ALWAYS_SCAN` | 0 | 设为 1 全天扫描 |

## 文件结构

```
server.py          本地 Flask 服务 + API
cloud_scan.py      云端入口：扫描一次 + 导出静态网站
.github/workflows/ GitHub Actions 定时任务
core/dashboard.py  仪表盘数据（本地与云端共用，只保留利多）
core/sources.py    新闻源
core/market.py     股票池、行情（东方财富优先，被限流时自动切换新浪）、交易时段
core/rules.py      规则引擎 + 操作建议
core/llm.py        Claude 分析
core/notify.py     微信推送（企业微信群机器人 / WxPusher / PushPlus / Server酱）
core/scanner.py    扫描流程 + 定时调度
core/store.py      SQLite（data/monitor.db）
static/            仪表盘前端
```

## 已知限制

- 东方财富接口在短时间大量请求后会临时限流。行情会自动切到新浪；但板块列表、板块涨跌幅和板块龙头股要等东方财富恢复后才有，期间「热点题材」显示规则识别出的题材名。
- 规则引擎基于关键词，会有误判；配置 Claude 后准确度明显更高。

> 本系统生成的信号仅供研究参考，不构成投资建议。股市有风险，投资需谨慎。
