/* 事件驱动雷达 · 前端
 * 两种模式：
 *  - 本地模式：读取 Flask 接口 api/status、api/dashboard，可手动扫描
 *  - 静态模式（GitHub Pages，window.STATIC_MODE）：读取云端导出的 data/*.json，
 *    行情由浏览器直接向东方财富拉取（JSONP），保证价格实时
 */
const STATIC = !!window.STATIC_MODE;
const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const cls = (v) => (v == null ? "flat" : v > 0 ? "up" : v < 0 ? "down" : "flat");
const pct = (v, sign = true) => (v == null ? "--" : (sign && v > 0 ? "+" : "") + Number(v).toFixed(2) + "%");
const px = (v) => (v == null ? "--" : Number(v).toFixed(2));
const bjNow = () => new Date(Date.now() + 8 * 3600e3); // 用 UTC 方法读取即为北京时间

if (STATIC) document.body.classList.add("static");

// 代码 → 市场：6 位数字 A股，5 位数字 港股，字母 美股（与 core/market.py mkt_of 一致）
const mktOf = (code) => (/^\d{6}$/.test(code) ? "A" : /^\d+$/.test(code) ? "HK" : "US");
const MKT_NAME = { A: "A股", HK: "港股", US: "美股" };
const mktBadge = (code) => { const m = mktOf(code); return m === "A" ? "" : `<span class="mk ${m}">${m === "HK" ? "港" : "美"}</span>`; };

function stockUrl(code, market) {
  const m = mktOf(code);
  if (m === "HK") return `https://quote.eastmoney.com/hk/${code}.html`;
  if (m === "US") return `https://quote.eastmoney.com/us/${code.replace("_", ".")}.html`;
  const pre = /^(92|8|4)/.test(code) ? "bj" : market === 1 ? "sh" : "sz";
  return `https://quote.eastmoney.com/${pre}${code}.html`;
}

const state = { hours: 24, mkt: "all", majorFilter: "all", feedFilter: "all", search: "", data: null, lastScanId: null,
  status: null, openRows: new Set(), seen: new Set(), firstLoad: true, wasScanning: false, live: {} };

function toast(msg) {
  const t = $("#toast");
  t.textContent = msg;
  t.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.remove("show"), 2600);
}

async function getJSON(path, opts) {
  const r = await fetch(path, Object.assign({ cache: "no-store" }, opts));
  if (!r.ok) throw new Error(r.status);
  return r.json();
}
const statusUrl = () => (STATIC ? `data/status.json?t=${Date.now()}` : "api/status");
const dashUrl = (h) => (STATIC ? `data/dashboard_${h}.json?t=${Date.now()}` : `api/dashboard?hours=${h}`);

/* ---------------- 交易时段（浏览器端计算，静态模式用） ---------------- */
// d 为“北京时间伪装成 UTC”的 Date（见 bjNow），用 getUTC* 读取
function byMinutes(m, sessions, pre = "盘前") {
  if (m < sessions[0][0]) return pre;
  for (let k = 0; k < sessions.length; k++) {
    const [a, b] = sessions[k];
    if (m >= a && m <= b) return "交易中";
    if (k + 1 < sessions.length && m > b && m < sessions[k + 1][0]) return "午间休市";
  }
  return "已收盘";
}
function phaseOf(d) {               // A股
  const wd = d.getUTCDay(), m = d.getUTCHours() * 60 + d.getUTCMinutes();
  if (wd === 0 || wd === 6) return "休市";
  if (m >= 555 && m < 570) return "集合竞价";
  return byMinutes(m, [[570, 690], [780, 900]], m < 555 ? "盘前" : "集合竞价");
}
function phaseHK(d) {
  const wd = d.getUTCDay(), m = d.getUTCHours() * 60 + d.getUTCMinutes();
  if (wd === 0 || wd === 6) return "休市";
  return byMinutes(m, [[570, 720], [780, 960]]);
}
function phaseUS() {                 // 用浏览器时区库换算纽约时间（自动处理夏令时）
  const p = Object.fromEntries(new Intl.DateTimeFormat("en-US", { timeZone: "America/New_York", weekday: "short",
    hour: "numeric", minute: "numeric", hourCycle: "h23" }).formatToParts(new Date()).map((x) => [x.type, x.value]));
  if (p.weekday === "Sat" || p.weekday === "Sun") return "休市";
  return byMinutes(Number(p.hour) * 60 + Number(p.minute), [[570, 960]]);
}
const phasesNow = () => ({ A: phaseOf(bjNow()), HK: phaseHK(bjNow()), US: phaseUS() });
const anyTrading = () => Object.values(phasesNow()).some((p) => p === "交易中" || p === "集合竞价");

function nextCloudScan(d) {
  // 云端导出的接下来几天的扫描窗口 [开始, 结束]（北京时间），每 5 分钟一次
  const wins = (state.status && state.status.windows) || [];
  const t = new Date(d.getTime());
  t.setUTCSeconds(0, 0);
  t.setUTCMinutes(t.getUTCMinutes() + (5 - (t.getUTCMinutes() % 5)));
  for (const [a, b] of wins) {
    const A = new Date(a.replace(" ", "T") + "Z"), B = new Date(b.replace(" ", "T") + "Z");
    if (B < t) continue;
    return t > A ? t : A;
  }
  return null;
}
const fmtBj = (t) => t.toISOString().replace("T", " ").slice(0, 19);

/* ---------------- 浏览器直连行情（JSONP） ---------------- */
let jsonpSeq = 0;
function jsonp(url, timeout = 8000) {
  return new Promise((resolve, reject) => {
    const cb = `__q${Date.now()}_${jsonpSeq++}`;
    const s = document.createElement("script");
    const timer = setTimeout(() => { cleanup(); reject(new Error("timeout")); }, timeout);
    function cleanup() { clearTimeout(timer); delete window[cb]; s.remove(); }
    window[cb] = (data) => { cleanup(); resolve(data); };
    s.onerror = () => { cleanup(); reject(new Error("load")); };
    s.src = url + (url.includes("?") ? "&" : "?") + "cb=" + cb;
    document.head.appendChild(s);
  });
}
async function fetchLive(secids) {
  const out = {};
  const ids = [...new Set(secids.filter(Boolean))];
  for (let i = 0; i < ids.length; i += 80) {
    try {
      const d = await jsonp("https://push2.eastmoney.com/api/qt/ulist.np/get?fltt=2&fields=f2,f3,f12,f13,f14&secids=" +
        ids.slice(i, i + 80).join(","));
      for (const x of (d.data && d.data.diff) || []) {
        if (typeof x.f2 === "number") out[x.f13 + "." + x.f12] = { price: x.f2, pct: x.f3 };
      }
    } catch (e) { /* 拉取失败就沿用云端快照 */ }
  }
  return out;
}

// 与 core/rules.py advice() 一致的利多建议逻辑（limit 为空 = 港美股无涨跌幅限制；p 为空 = 还没开盘）
const CHASE_PCT = 5;
function advice(rel, conf, imp, p, limit) {
  p = p ?? 0;
  if (limit != null && p >= limit - 0.3) return ["勿追", "已涨停，不追高；关注封板强度与次日溢价，开板放量需警惕"];
  if (p >= CHASE_PCT) return ["勿追", `已涨 ${p.toFixed(1)}%，消息大概率已被定价（历史上这类信号次日多跑输大盘），等待回踩再评估`];
  const score = imp * conf;
  if (rel === "直接" && score >= 45) return ["重点关注", "公司直接受益且事件强度高；开盘高开 ≥5% 不追，回踩、量能配合时轻仓试错，跌破买入价 5% 止损"];
  if (score >= 30) return ["关注", "受益逻辑成立，观察板块联动与成交量放大后再确认"];
  return ["跟踪", "关联度或事件强度一般，列入观察池跟踪"];
}

// 与 core/rules.py certainty() 一致：上涨确定性评分（相对排序用，不是统计概率）
const REL_W = { 产业链: 1.0, 直接: 0.9, 题材: 0.7 };
const isSpecial = (code, name) => /^\d{6}$/.test(code || "") && (/ST/i.test(name || "") || /^[NC]/i.test((name || "").trim()));
function certainty(rel, conf, imp, by, p, limit, event, strength, name, code) {
  conf = Math.max(0, Math.min(1, conf ?? 0.5));
  let sc = conf * 100 * (REL_W[rel] ?? 0.7);
  sc *= 0.6 + (0.4 * Math.max(0, Math.min(100, imp || 0))) / 100;
  if (by !== "claude") sc *= 0.85;
  if (event === "重组并购") sc *= 0.75;
  if (strength === "方向性") sc *= 0.85;
  p = p || 0;
  if (limit && p >= limit - 0.3) sc *= 0.3;
  else if (p >= CHASE_PCT) sc *= 0.5;
  else if (p >= 3) sc *= 0.75;
  const special = !!code && isSpecial(code, name);
  if (special) sc *= 0.5;
  if (p >= CHASE_PCT || special) sc = Math.min(sc, 39);
  sc = Math.round(Math.max(0, Math.min(100, sc)));
  return [sc, sc >= 60 ? "高" : sc >= 40 ? "中" : "低"];
}
const CERT_TIP = "上涨确定性：综合 Claude 把握度、关联方式（产业链>直接>题材）、事件重要度和类型、买入时已涨幅度的打分（0-100），" +
  "用于相对比较，不是统计概率；顶部「高确定性跑赢率」统计该档信号次日跑赢大盘的比例";
const certBadge = (sc, lv) => (sc == null ? "" : `<span class="cert ${lv === "高" ? "hi" : lv === "中" ? "mid" : "lo"}" title="${CERT_TIP}">确定性${lv} ${sc}</span>`);

async function refreshLive() {
  const d = state.data, s = state.status;
  if (!STATIC || !d) return;
  const ids = [...d.ranking.map((r) => r.secid), ...(s ? s.indices.map((i) => i.secid) : [])];
  d.news.forEach((n) => n.signals.forEach((x) => ids.push(x.secid)));
  const live = await fetchLive(ids);
  if (!Object.keys(live).length) return;
  for (const r of d.ranking) {
    const lv = live[r.secid];
    if (!lv) continue;
    r.live = lv;
    r.since_pct = r.first_price ? (lv.price / r.first_price - 1) * 100 : null;
    const p = r.opened ? lv.pct : null;   // 还没开盘时，行情里的涨幅是上一交易日的
    [r.action, r.note] = advice(r.rel, r.conf, r.avg_imp, p, r.limit);
    if (r.cert_args) [r.cert, r.level] = certainty(...r.cert_args, p, r.limit, ...(r.cert_tail || []));
  }
  d.news.forEach((n) => n.signals.forEach((x) => {
    if (!live[x.secid]) return;
    x.live = live[x.secid];
    [x.cert, x.level] = certainty(x.relation, x.confidence, x.news_imp, x.news_by,
      x.entry_price != null ? x.live.pct : null, x.limit, x.news_event, x.news_strength, x.name, x.code);
  }));
  if (s) s.indices.forEach((i) => { if (live[i.secid]) Object.assign(i, live[i.secid]); });
  const perf = d.ranking.map((r) => r.since_pct).filter((v) => v != null);
  if (perf.length) {
    d.kpi.avg_since = perf.reduce((a, b) => a + b, 0) / perf.length;
  }
  renderAll();
  if (s) renderIndices(s.indices);
}

/* ---------------- 状态 ---------------- */
function refreshPhases() {
  const phases = phasesNow();
  $("#phase").innerHTML = ["A", "HK", "US"].map((k) => {
    const p = phases[k];
    return `<span class="pill${p === "交易中" ? " live" : p === "集合竞价" ? " auction" : ""}">${MKT_NAME[k]} ${p}</span>`;
  }).join("");
}

function renderIndices(list) {
  $("#indices").innerHTML = list.map((i) => `
    <div class="idx"><span class="n">${esc(i.name)}</span>
      <span class="v ${cls(i.pct)}">${px(i.price)}</span>
      <span class="p ${cls(i.pct)}">${pct(i.pct)}</span></div>`).join("");
}

async function refreshStatus() {
  let s;
  try { s = await getJSON(statusUrl()); } catch { return; }
  const prevIdx = state.status && state.status.indices;
  state.status = s;
  if (STATIC && prevIdx) s.indices = prevIdx; // 保留浏览器拉到的实时指数
  $("#interval").textContent = s.interval_min;
  const phases = STATIC || !s.phases ? phasesNow() : s.phases;
  const phase = phases.A;
  $("#phase").innerHTML = ["A", "HK", "US"].map((k) => {
    const p = phases[k];
    return `<span class="pill${p === "交易中" ? " live" : p === "集合竞价" ? " auction" : ""}">${MKT_NAME[k]} ${p}</span>`;
  }).join("");
  renderIndices(s.indices);
  $("#always").checked = s.always;
  $("#cloudTag").innerHTML = STATIC ? '<span class="cloudtag">云端 · GitHub Actions</span>' : "";

  const eng = $("#engine");
  if (s.llm.enabled) { eng.textContent = "Claude · " + s.llm.model; eng.className = "engine ai"; }
  else { eng.textContent = "规则引擎（未配置 Claude）"; eng.className = "engine"; }
  eng.title = s.llm.last_error || "";

  const dot = $("#scanDot"), txt = $("#scanText");
  $("#scanBtn").disabled = s.scanning;
  if (s.scanning) {
    dot.className = "dot busy";
    txt.textContent = "扫描中… " + (s.progress || "");
  } else if (s.last_scan) {
    const l = s.last_scan;
    dot.className = "dot " + (l.error ? "err" : "ok");
    let when = l.started_at;
    if (STATIC && l.finished_at) {
      const ago = Math.round((bjNow() - new Date(l.finished_at.replace(" ", "T") + "Z")) / 60000);
      when = `${l.finished_at.slice(5, 16)}（${ago < 1 ? "刚刚" : ago < 120 ? ago + " 分钟前" : Math.round(ago / 60) + " 小时前"}）`;
      if (anyTrading() && ago > 30) when += ' <span class="stale">云端定时可能延迟</span>';
    }
    txt.innerHTML = `${STATIC ? "云端" : "上次"}扫描 <b>${when}</b> · 新增 <b>${l.new}</b> 条 · 重大利多 <b>${l.major}</b> · 信号 <b>${l.signals}</b>` +
      (l.error ? ` <span class="up" title="${esc(l.error)}">⚠ ${esc(l.error.slice(0, 40))}</span>` : "");
    if (state.lastScanId !== l.id) {
      const first = state.lastScanId === null;
      state.lastScanId = l.id;
      if (!first && l.major > 0) toast(`发现 ${l.major} 条重大利多，${l.signals} 个个股信号`);
      if (!first || state.wasScanning) refreshDashboard();
    }
  }
  state.wasScanning = s.scanning;
  updateCountdown();
}

function updateCountdown() {
  const s = state.status;
  if (!s) return;
  const now = bjNow();
  $("#clock").textContent = now.toISOString().slice(11, 19);
  const next = STATIC ? nextCloudScan(now) : s.next_scan ? new Date(s.next_scan.replace(" ", "T") + "Z") : null;
  if (!next) { $("#countdown").textContent = "--"; return; }
  const diff = Math.max(0, (next - now) / 1000);
  const ns = fmtBj(next), sameDay = ns.slice(0, 10) === fmtBj(now).slice(0, 10);
  if (diff > 3600 || !sameDay) {
    $("#countdown").textContent = (sameDay ? "" : ns.slice(5, 10) + " ") + ns.slice(11, 16);
  } else {
    const m = Math.floor(diff / 60), sec = Math.floor(diff % 60);
    $("#countdown").textContent = `${String(m).padStart(2, "0")}:${String(sec).padStart(2, "0")}`;
  }
}
setInterval(updateCountdown, 1000);

/* ---------------- 仪表盘 ---------------- */
async function refreshDashboard() {
  let d;
  try { d = await getJSON(dashUrl(state.hours)); } catch { return; }
  state.data = d;
  renderAll();
  d.news.forEach((n) => state.seen.add(n.id));
  state.firstLoad = false;
  refreshLive();
}

// 市场筛选：新闻看涉及的市场，个股看代码
const inMkt = (n) => state.mkt === "all" || (n.mkts || ["A"]).includes(state.mkt);
const stockInMkt = (code) => state.mkt === "all" || mktOf(code) === state.mkt;

function renderAll() {
  const d = state.data;
  if (!d) return;
  renderKpis(d.kpi);
  renderMajor();
  renderRank(d.ranking);
  renderBoards(d.boards);
  renderFeed();
}

// 真实口径：按买入价算次日收益并减去同期大盘，统计「次日跑赢大盘」的比例（按买入时的确定性档位分组）
const certRate = (cs, lv) => (cs && cs[lv] && cs[lv].n ? cs[lv].beat + "%" : "--");
const certSub = (cs) => (!cs ? "" : ["高", "中", "低"].filter((l) => cs[l] && cs[l].n)
  .map((l) => `${l} ${cs[l].beat}%·${cs[l].n}`).join("  ") || "暂无样本");

function renderKpis(k) {
  const items = [
    ["利多快讯", k.news, "条", ""],
    ["重大利多", k.major, "条", "up"],
    ["个股信号", k.signals, "个", "up"],
    ["受益个股", k.stocks, "只", ""],
    ["信号后平均涨幅", pct(k.avg_since), "现价 vs 买入价", cls(k.avg_since)],
    ["次日跑赢大盘", k.acc && k.acc.n ? k.acc.beat + "%" : "--",
      k.acc && k.acc.n ? `近${k.acc.days}天 ${k.acc.n} 个 · 平均超额 ${pct(k.acc.avg)}` : "按买入价、扣除大盘", ""],
    ["高确定性跑赢率", certRate(k.cert_stats, "高"), certSub(k.cert_stats), ""],
    ["扫描次数", k.scans, STATIC ? "云端" : "", ""],
  ];
  $("#kpis").innerHTML = items.map(([n, v, d, c]) => `
    <div class="kpi"><div class="k">${n}</div><div class="v ${c}">${v ?? "--"}</div><div class="d">${d}</div></div>`).join("");
}

function stockChip(s) {
  const lv = s.live || {};
  // 信号后收益按真实买入价（盘前信号=开盘后价格）；还没开盘时显示「待开盘」
  const since = s.entry_price && lv.price ? (lv.price / s.entry_price - 1) * 100 : null;
  const waiting = s.news_id && s.entry_price == null;
  return `<a class="stock" href="${stockUrl(s.code, s.market)}" target="_blank" title="${esc(s.action_note || "")}">
    <div class="top"><span class="nm">${esc(s.name)}</span>${mktBadge(s.code)}<span class="cd">${esc(s.code)}</span>
      <span class="px ${cls(lv.pct)}">${px(lv.price)} ${pct(lv.pct)}</span></div>
    <div class="row2">${s.action ? `<span class="act ${esc(s.action)}">${esc(s.action)}</span>` : ""}${certBadge(s.cert, s.level)}
      <span class="tag">${esc(s.relation || "")}</span>
      ${since != null ? `<span class="${cls(since)}" title="现价 vs 买入价">信号后 ${pct(since)}</span>` : ""}
      ${waiting ? `<span class="tag" title="盘前消息：开盘高开 ≥5% 不追">待开盘</span>` : ""}</div>
    ${s.logic ? `<div class="lg">${esc(s.logic)}</div>` : ""}
  </a>`;
}

function renderMajor() {
  const d = state.data;
  // 「中央政策」筛选：显示所有经 Claude 分析过的政策新闻（不论是否达到重大）
  let list = state.majorFilter === "policy"
    ? d.news.filter((n) => n.policy && (n.is_major || n.analyzed_by === "claude") && inMkt(n))
    : d.news.filter((n) => n.is_major && inMkt(n));
  if (state.majorFilter === "direct") list = list.filter((n) => n.signals.some((s) => s.relation === "直接"));
  if (state.majorFilter === "claude") list = list.filter((n) => n.analyzed_by === "claude");
  if (!list.length) {
    $("#majorList").innerHTML = `<div class="empty">当前时间窗口内${state.mkt === "all" ? "" : MKT_NAME[state.mkt]}暂无重大利多事件<br>交易时段每 5 分钟自动扫描</div>`;
    return;
  }
  $("#majorList").innerHTML = list.map((n) => {
    const a = n.analysis || {};
    const fresh = !state.firstLoad && !state.seen.has(n.id) ? " fresh" : "";
    const ai = n.analyzed_by === "claude";
    // 没有个股信号（如未达重大的政策新闻）时，直接展示分析里的受益股（无信号价）
    const chips = n.signals.length ? n.signals : (a.beneficiaries || []).map((b) => {
      const limit = mktOf(b.code) === "A" ? (/^(300|301|688|689)/.test(b.code) ? 20 : 10) : null;
      const [cert, level] = certainty(b.relation, b.confidence, n.importance, n.analyzed_by, null, limit,
        n.event_type, a.policy_strength, b.name, b.code);
      return { code: b.code, name: b.name, relation: b.relation, logic: b.logic, action: "", live: {}, cert, level };
    });
    const pol = n.policy ? `<div class="policy"><span class="ptag ${n.policy === "中央" ? "top" : ""}">${esc(n.policy)}政策</span>
      ${a.policy_strength && a.policy_strength !== "非政策" ? `<span class="pstr">力度 <b>${esc(a.policy_strength)}</b></span>` : ""}
      ${a.policy_strength === "方向性" ? `<span class="tag" title="复盘：方向性政策多只有 1 天行情，次日常回落">短线 1 日</span>` : ""}
      ${(a.sectors || []).length ? `<span class="psec">受益行业 ${(a.sectors || []).slice(0, 5).map((x) => `<span class="tag">${esc(x)}</span>`).join("")}</span>` : ""}
    </div>` : "";
    const kws = (n.keywords || []).slice(0, 4).map((k) => `<span class="tag">${esc(k)}</span>`).join("");
    return `<article class="card pos${fresh}">
      <div class="meta">
        <span class="num">${esc(n.time.slice(5, 16))}</span>
        <span class="tag pos">利多</span>
        ${n.policy ? `<span class="ptag ${n.policy === "中央" ? "top" : ""}">${esc(n.policy)}政策</span>` : ""}
        <span class="tag">${esc(n.event_type)}</span>
        <span class="imp" title="重要度 ${n.importance}/100"><span class="bar"><i style="width:${n.importance}%"></i></span><span class="num">${Math.round(n.importance)}</span></span>
        ${ai ? `<span class="tag ai">Claude 分析</span>` : `<span class="tag">规则引擎</span>`}
        ${kws}
        <span style="margin-left:auto">${esc(n.source)}</span>
      </div>
      <div class="title"><a href="${esc(n.url)}" target="_blank">${esc(n.title)}</a></div>
      <div class="summary">${esc(a.summary || n.content.slice(0, 120))}</div>
      ${pol}
      ${chips.length ? `<div class="stocks">${chips.map(stockChip).join("")}</div>` : ""}
      ${a.advice ? `<div class="advice"><b>建议</b>${esc(a.advice)}</div>` : ""}
      ${a.risk ? `<div class="risk"><b>风险</b>${esc(a.risk)}</div>` : ""}
    </article>`;
  }).join("");
}

function renderRank(rows) {
  if (!rows.length) {
    $("#rankBody").innerHTML = `<tr><td colspan="6" class="empty">暂无利多信号</td></tr>`;
    return;
  }
  // 按信号后收益从高到低（随实时价格变化，所以在前端再排一次；没有行情的排最后）
  rows = rows.filter((r) => stockInMkt(r.code))
    .sort((a, b) => (b.since_pct ?? -Infinity) - (a.since_pct ?? -Infinity) || (b.cert ?? 0) - (a.cert ?? 0));
  if (!rows.length) {
    $("#rankBody").innerHTML = `<tr><td colspan="6" class="empty">该市场暂无利多信号</td></tr>`;
    return;
  }
  $("#rankBody").innerHTML = rows.slice(0, 30).map((r) => {
    const open = state.openRows.has(r.code);
    return `<tr class="row" data-code="${esc(r.code)}">
      <td><span class="nm">${esc(r.name)}</span>${mktBadge(r.code)}${r.count > 1 ? `<span class="cnt">×${r.count}</span>` : ""}<span class="cd">${esc(r.code)} · ${esc(r.relations.join("/"))}</span></td>
      <td class="r num">${px(r.live.price)}</td>
      <td class="r num ${cls(r.live.pct)}">${pct(r.live.pct)}</td>
      <td class="r num ${cls(r.since_pct)}">${pct(r.since_pct)}</td>
      <td><span class="act ${esc(r.action)}" title="${esc(r.note)}">${esc(r.action)}</span></td>
      <td class="r">${r.cert == null ? "--" : `<span class="cert ${r.level === "高" ? "hi" : r.level === "中" ? "mid" : "lo"}" title="${CERT_TIP}">${r.level} ${r.cert}</span>`}</td>
    </tr>
    ${open ? `<tr class="detail"><td colspan="6">
      <div><b>建议：</b>${esc(r.note)}</div>
      <div style="margin-top:4px"><b>逻辑：</b>${r.logics.map(esc).join("；")}</div>
      <ul>${r.news.map((t) => `<li>${esc(t)}</li>`).join("")}</ul>
      <a class="up" href="${stockUrl(r.code, r.market)}" target="_blank">查看行情 →</a>
    </td></tr>` : ""}`;
  }).join("");
}

function renderBoards(bs) {
  $("#boards").innerHTML = bs.length ? bs.map((b) => `
    <span class="board ${b.major ? "hot" : ""}" title="相关利多快讯 ${b.count} 条，重大 ${b.major} 条">
      ${esc(b.name)} ${b.pct != null ? `<span class="${cls(b.pct)} num">${pct(b.pct)}</span>` : ""}<span class="c">${b.count}</span></span>`).join("")
    : `<div class="empty">暂无</div>`;
}

function renderFeed() {
  const d = state.data;
  const q = state.search.trim();
  let list = d.news.filter(inMkt);
  if (state.feedFilter === "major") list = list.filter((n) => n.is_major);
  if (state.feedFilter === "policy") list = list.filter((n) => n.policy);
  if (q) list = list.filter((n) => (n.title + n.content + (n.boards || []).map((b) => b.name).join("") +
    n.signals.map((s) => s.name + s.code).join("")).includes(q));
  $("#feed").innerHTML = list.length ? list.map((n) => {
    const tags = [
      ...n.signals.slice(0, 3).map((s) => `<span class="tag pos">${esc(s.name)}${mktBadge(s.code)}</span>`),
      ...(n.boards || []).slice(0, 2).map((b) => `<span class="tag">${esc(b.name)}</span>`),
      n.event_type !== "资讯" ? `<span class="tag">${esc(n.event_type)}</span>` : "",
    ].join("");
    const ptag = n.policy ? `<span class="ptag ${n.policy === "中央" ? "top" : ""}">${esc(n.policy)}</span>` : "";
    return `<div class="fi ${n.is_major ? "major" : ""}" data-id="${esc(n.id)}">
      <span class="tm">${esc(n.time.slice(11, 16))}</span>
      <span class="ld pos"></span>
      <span class="sc ${n.importance >= d.major_threshold ? "hi" : ""}" title="重要度">${Math.round(n.importance)}</span>
      <div class="tt"><div class="h">${ptag}${esc(n.title)}</div>
        <div class="x">${esc(n.content)} ${n.url ? `<a class="up" href="${esc(n.url)}" target="_blank">原文 →</a>` : ""}</div></div>
      <div class="tags">${tags}</div>
    </div>`;
  }).join("") : `<div class="empty">没有匹配的利多快讯</div>`;
}

/* ---------------- 交互 ---------------- */
function bindSeg(sel, key, after) {
  $(sel).addEventListener("click", (e) => {
    const b = e.target.closest("button");
    if (!b) return;
    $(sel).querySelectorAll("button").forEach((x) => x.classList.toggle("on", x === b));
    state[key] = b.dataset.h ? Number(b.dataset.h) : b.dataset.f;
    after();
  });
}
bindSeg("#windowSeg", "hours", refreshDashboard);
bindSeg("#mktSeg", "mkt", renderAll);
bindSeg("#majorFilter", "majorFilter", () => state.data && renderMajor());
bindSeg("#feedFilter", "feedFilter", () => state.data && renderFeed());
$("#search").addEventListener("input", (e) => { state.search = e.target.value; state.data && renderFeed(); });
$("#feed").addEventListener("click", (e) => {
  if (e.target.closest("a")) return;
  const fi = e.target.closest(".fi");
  if (fi) fi.classList.toggle("open");
});
$("#rankBody").addEventListener("click", (e) => {
  if (e.target.closest("a")) return;
  const tr = e.target.closest("tr.row");
  if (!tr) return;
  const c = tr.dataset.code;
  state.openRows.has(c) ? state.openRows.delete(c) : state.openRows.add(c);
  renderRank(state.data.ranking);
});
$("#scanBtn").addEventListener("click", async () => {
  const r = await getJSON("api/scan", { method: "POST" });
  toast(r.msg);
  refreshStatus();
});
$("#always").addEventListener("change", async (e) => {
  await getJSON("api/settings", { method: "POST", headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ always: e.target.checked }) });
  toast(e.target.checked ? "已开启：非交易时段也每 5 分钟扫描" : "已关闭：仅交易时段自动扫描");
  refreshStatus();
});

refreshStatus();
refreshDashboard();
setInterval(refreshStatus, STATIC ? 60000 : 3000);
setInterval(refreshDashboard, STATIC ? 120000 : 30000);
if (STATIC) setInterval(() => { if (anyTrading()) refreshLive(); }, 30000);
setInterval(() => { if (state.status) refreshPhases(); }, 30000);
