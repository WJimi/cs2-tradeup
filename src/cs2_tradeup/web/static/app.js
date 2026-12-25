"use strict";

const $ = (id) => document.getElementById(id);
const esc = (s) =>
  s === null || s === undefined
    ? ""
    : String(s)
        .replace(/&/g, "&amp;")
        .replace(/</g, "&lt;")
        .replace(/>/g, "&gt;")
        .replace(/"/g, "&quot;");

function toast(msg, durationMs = 3800) {
  const el = $("toast");
  if (!el) return;
  el.textContent = msg;
  el.style.display = "block";
  clearTimeout(window._t);
  window._t = setTimeout(() => (el.style.display = "none"), durationMs);
}

async function getJson(url) {
  const r = await fetch(url);
  const d = await r.json();
  if (!r.ok && d.ok !== false) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}

async function postJson(url, body) {
  const r = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body || {}),
  });
  const d = await r.json();
  if (!r.ok && d.ok !== false) throw new Error(d.error || `HTTP ${r.status}`);
  return d;
}

// ==================== 全局状态与主题/密度/时钟 ====================
const VIEW_TITLES = {
  "view-home": "概览首页",
  "view-steam": "SteamID 库存查询",
  "view-inventory": "库存监控",
  "view-workbench": "配方工作台",
  "view-scanner": "机会榜与全库存诊断",
  "view-orders": "采购清单与关注",
};

function rarCls(r) {
  return r ? `rar-txt-${r}` : "";
}
function extCls(e) {
  return e ? `ext-txt-${e}` : "";
}
function fmtSignedYen(val) {
  if (val === null || val === undefined || val === "" || val === "—") return "—";
  const s = String(val).trim();
  if (s.startsWith("-")) return `-¥${s.slice(1)}`;
  if (s.startsWith("+")) return `+¥${s.slice(1)}`;
  return `¥${s}`;
}
function rarityTopColor(r) {
  return ({ "隐秘": "#eb4b46", "保密": "#d32ce6", "受限": "#8847ff", "军规级": "#4069ff", "工业级": "#4d98d9", "消费级": "#6ba6d9", "非凡": "#f59e0b" })[r] || "#e4e4e7";
}
const EXT_HEX_MAP = {
  "崭新出厂": "#347439",
  "略有磨损": "#3e8b48",
  "久经沙场": "#f1ad48",
  "破损不堪": "#b76254",
  "战痕累累": "#99363c",
};
function extractExteriorFromName(name) {
  for (const ex of ["崭新出厂", "略有磨损", "久经沙场", "破损不堪", "战痕累累"]) {
    if (String(name || "").includes(ex)) return ex;
  }
  return "";
}

const EXEC_STAGES = [
  ["FROZEN", "① 配方冻结", "参考价/磨损上限"],
  ["LISTINGS_LOCKED", "② 挂单锁单", "锁定精确单件"],
  ["BUFF_FOLLOWED", "③ 关注同步", "App我的关注结算"],
  ["CRAFTED", "④ 合成记录", "CS2游戏内执行"],
  ["SOLD", "⑤ 售出结盈", "冷却解锁上架"],
];

const NOISE_INDEX_KW = ["探员", "租赁", "音乐盒", "印花", "贴纸", "挂件", "布章", "涂鸦", "通行证", "徽章", "纪念包", "武器箱"];

const state = {
  collections: [],
  // 多层串联面包屑链：[{ label, rarity, slots: [{ dict_key, name, rarity, collection, wear, unit_cost, platform, is_owned }], evalData }]
  stages: [{ label: "L1", slots: [], evalData: null }],
  activeStageIdx: 0,
  checkedSlotIdxs: new Set(),
  lockedTarget: null, // { dict_key, exterior, name }
  ceilingsByLayer: [], // 反向锁槽联动返回的每层磨损上限
  ladderPlan: null,
  ladderAltIdx: 0,
  recentSteamIds: JSON.parse(localStorage.getItem("forge_recent_steam") || "[]"),
  candidates: [],
  selRecipeVersionId: "",
  orders: [],
  selOrderId: null,
  checkedOrderIds: new Set(),
  inventory: [],
  accounts: [],
  bulkNextPage: 1,
};

function tickClock() {
  const n = new Date();
  const p = (x) => String(x).padStart(2, "0");
  const el = $("live-clock");
  if (el) el.textContent = `${String(n.getFullYear()).slice(-2)}-${p(n.getMonth() + 1)}-${p(n.getDate())} ${p(n.getHours())}:${p(n.getMinutes())}:${p(n.getSeconds())}`;
}
tickClock();
setInterval(tickClock, 1000);

function applyUiPrefs() {
  const th = localStorage.getItem("forge_theme_v2") || "light";
  document.body.classList.toggle("theme-dark", th === "dark");
  if ($("btn-toggle-theme")) $("btn-toggle-theme").textContent = th === "dark" ? "☀ 明亮" : "◐ 暗黑";
}
$("btn-toggle-theme").addEventListener("click", () => {
  localStorage.setItem("forge_theme_v2", document.body.classList.contains("theme-dark") ? "light" : "dark");
  applyUiPrefs();
});
$("btn-toggle-sidebar").addEventListener("click", () => $("sidebar").classList.toggle("collapsed"));
applyUiPrefs();

function switchView(viewId) {
  document.querySelectorAll(".nav-item").forEach((b) => b.classList.toggle("active", b.dataset.view === viewId));
  document.querySelectorAll(".view").forEach((s) => s.classList.toggle("active", s.id === viewId));
  if ($("page-title")) $("page-title").textContent = VIEW_TITLES[viewId] || viewId;
  if (viewId === "view-home") loadHomeOverview();
  if (viewId === "view-inventory") loadInventory();
  if (viewId === "view-orders") loadOrders();
  if (viewId === "view-workbench") renderWorkbench();
  if (viewId === "view-scanner" && !state.candidates.length) triggerBackwardScan(true);
}
document.querySelectorAll(".nav-item").forEach((b) => b.addEventListener("click", () => switchView(b.dataset.view)));
document.addEventListener("click", (e) => {
  const goto = e.target.closest("[data-goto]");
  if (goto) switchView(goto.dataset.goto);
  const link = e.target.closest(".item-link");
  if (link) { e.stopPropagation(); openCatalogModal(link.dataset.key); }
  const olink = e.target.closest(".order-link");
  if (olink) { e.stopPropagation(); state.selOrderId = olink.dataset.oid; switchView("view-orders"); }
});

// ==================== 通用 Modal ====================
function openModal(title, html) {
  $("modal-title").textContent = title;
  $("modal-body").innerHTML = html;
  $("modal-mask").classList.add("open");
}
function closeModal() { $("modal-mask").classList.remove("open"); }
$("modal-close").addEventListener("click", closeModal);
$("modal-mask").addEventListener("click", (e) => { if (e.target === $("modal-mask")) closeModal(); });

$("btn-open-help").addEventListener("click", () => {
  openModal(
    "使用说明 · Trade-Up Forge",
    `<div style="line-height:1.8;font-size:12.5px;">
      <p><strong>1. 三栏配方工作台</strong>：左栏放入 10（或隐秘 5）件具体材料，支持逐槽改磨损、删换料与一键补满；中栏自动画出真实概率流线；右栏展示每款产物的精确预测磨损、卖价/秒退净回款与盈亏条。</p>
      <p style="margin-top:6px;"><strong>2. 多级串联（L1 → L2 → L3）</strong>：点击右侧任意产物卡上的 <strong>↳ 作为下一层投入</strong>，系统严格传递该产物的精确预测磨损原值进入下一层，顶部实时汇总串联期望成本与净利。</p>
      <p style="margin-top:6px;"><strong>3. 执行闭环</strong>：在「采购清单与关注」中对锁定配方抓真实 BUFF 单件挂单（完整 16 位磨损）→ 锁定 → 一键 Playwright 关注至 BUFF 手机 App「我的关注」→ 购入核验精确磨损 → 记录产出冷却与结盈。</p>
    </div>`
  );
});

async function openCatalogModal(key) {
  if (!key) return;
  try {
    const s = await getJson(`/api/catalog/item?key=${encodeURIComponent(key)}`);
    const links = Object.entries(s.platform_links || {})
      .map(([p, u]) => `<a class="ext-link" href="${esc(u)}" target="_blank" rel="noopener">${esc(p)} (${esc(s.platform_ids[p] || "")})</a>`)
      .join("");
    const qEntries = Object.entries(s.quotes || {});
    const qTable = qEntries.length
      ? `<table><thead><tr><th>平台</th><th class="r">最低在售</th><th class="r">最高求购</th><th class="r">在售</th><th class="r">求购</th><th class="r">成交</th></tr></thead><tbody>${qEntries
          .map(([p, q]) => `<tr><td class="mono"><strong>${esc(p)}</strong></td><td class="r mono c-ok">${q.lowest_ask ? "¥" + esc(q.lowest_ask) : "—"}</td><td class="r mono">${q.highest_bid ? "¥" + esc(q.highest_bid) : "—"}</td><td class="r mono">${q.on_sale_count ?? "—"}</td><td class="r mono">${q.buy_order_count ?? "—"}</td><td class="r mono">${q.recent_turnover ?? "—"}</td></tr>`)
          .join("")}</tbody></table>`
      : `<span class="muted">暂无实盘报价</span>`;
    openModal(
      `饰品数据 · ${s.full_name}`,
      `<div class="modal-kv">
        <div class="k">品质 / 外观</div><div>${esc(s.rarity)} · ${esc(s.category)} · ${esc(s.exterior)}</div>
        <div class="k">磨损区间</div><div class="mono">${esc(s.float_range)}</div>
        <div class="k">收藏品</div><div>${esc((s.collections || []).join(" 、 ") || "—")}</div>
        <div class="k">平台直达</div><div>${links || "—"}</div>
        <div class="k">四平台报价</div><div>${qTable}</div>
      </div>`
    );
  } catch (err) { toast(err.message); }
}

// ==================== 1. 概览首页 ====================
async function loadHomeOverview() {
  try {
    const d = await getJson("/api/home/overview");
    const c = d.counts || {};
    const pc = d.platform_counts || {};
    const inv = d.inventory || {};
    const s = d.sentiment;

    $("sb-cnt-inv").textContent = inv.total || "";
    $("sb-cnt-ord").textContent = d.orders_count || "";
    $("sb-quote-cov").textContent = `B:${pc.BUFF || 0} · U:${pc.UU || 0} · C5:${pc.C5 || 0} · E:${pc.ECO || 0}`;

    $("hk-cov-val").textContent = `${c.priced_skus || 0} / ${c.skus || 15279}`;
    const covSubEl = $("hk-cov-sub");
    const fr = d.freshness || null;
    let freshHtml = "";
    if (fr) {
      const staleCls = fr.stale_pct > 20 ? "c-bad" : "c-ok";
      freshHtml = ` · <span class="${staleCls}">24h内 ${fr.fresh_24h} / 过期 ${fr.stale_pct}%</span>`;
      if ($("live-clock")) {
        $("live-clock").title = `24h内 ${fr.fresh_24h} 款 · 过期 ${fr.stale_24h} 款 (${fr.stale_pct}%) · 游标 P${fr.sync_cursor_page}/35`;
      }
      if ($("home-fresh-detail")) {
        const errTxt = fr.last_sync_error ? ` · 上次报错: ${fr.last_sync_error}` : "";
        $("home-fresh-detail").textContent =
          `24h内新鲜 ${fr.fresh_24h} 款 · 过期 ${fr.stale_24h} 款 (${fr.stale_pct}%) · 滚动游标 P${fr.sync_cursor_page}/35 · Firepulse 已验 ${fr.firepulse_verified_skus} 款 · 今日配额 ${fr.firepulse_used_today}/${fr.firepulse_daily_limit}${errTxt}`;
      }
    } else if (d.quotes_newest_at) {
      const qMs = Date.parse(d.quotes_newest_at);
      if (!Number.isNaN(qMs)) {
        const ageH = Math.max(0, (Date.now() - qMs) / 3600000);
        const ageTxt = ageH >= 24 ? `报价更新于 ${Math.floor(ageH / 24)} 天前` : `报价更新于 ${Math.max(1, Math.floor(ageH))} 小时前`;
        const staleCls = ageH > 24 ? "c-bad" : "muted";
        freshHtml = ` · <span class="${staleCls}">${ageTxt}</span>`;
        if ($("live-clock")) $("live-clock").title = ageTxt;
      }
    }
    covSubEl.innerHTML = `BUFF ${pc.BUFF || 0} · UU ${pc.UU || 0} · C5 ${pc.C5 || 0} · ECO ${pc.ECO || 0}${freshHtml}`;
    $("hk-inv-val").textContent = `¥${inv.est_value || "0.00"}`;
    $("hk-inv-sub").textContent = `共 ${inv.total || 0} 件 · 可交易 ${inv.eligible || 0} · 保护期 ${inv.cooldown || 0}`;
    $("hk-ord-val").textContent = `${d.orders_count || 0} 单`;
    $("hk-ord-sub").textContent = `未来 7 天解禁 ${d.unlock_next_7d || 0} 件`;

    if (s) {
      const chg = parseFloat(s.main_chg_rate || "0");
      const sign = chg >= 0 ? "+" : "";
      $("hk-sent-val").textContent = s.main_index_value;
      $("hk-sent-val").className = `kpi-val mono ${chg >= 0 ? "c-ok" : "c-bad"}`;
      $("hk-sent-sub").textContent = `${s.main_index_name} (${sign}${s.main_chg_rate}%) · ${s.sentiment_regime}`;
      $("tb-sent-pill").textContent = `${s.main_index_name} ${s.main_index_value} (${sign}${s.main_chg_rate}%)`;
    }
    renderUnlockCalendarInto("home-unlock-row", "home-unlock-sub");
  } catch (_) {}
}

if ($("btn-hk-fp-refresh")) {
  $("btn-hk-fp-refresh").addEventListener("click", async () => {
    const btn = $("btn-hk-fp-refresh");
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = "↻ 复核中…";
    toast("正在通过 Firepulse 四平台实时复核最旧 10 款饰品…", 15000);
    try {
      const res = await postJson("/api/quotes/refresh-firepulse", { max_items: 10 });
      if (res.ok) {
        const divN = (res.divergences || []).length;
        toast(`✔ Firepulse 刷新 ${res.skus_refreshed} 款 / ${res.quotes_saved} 条四平台报价${divN ? `（发现 ${divN} 款偏差≥5%）` : ""}`);
      } else {
        toast(res.error || "Firepulse 复核失败");
      }
      loadHomeOverview();
    } catch (err) {
      toast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = prev;
    }
  });
}

$("btn-refresh-sentiment").addEventListener("click", async () => {
  toast("正在刷新枪械大盘情绪...");
  const res = await postJson("/api/sentiment/refresh", {});
  toast(res.ok ? `✔ 大盘已更新：${res.main_index_name} ${res.main_index_value}` : (res.error || "刷新失败"));
  loadHomeOverview();
});

$("btn-sync-bulk").addEventListener("click", async () => {
  const btn = $("btn-sync-bulk");
  if (btn.disabled) return;
  const startPage = state.bulkNextPage;
  const endPage = startPage + 4;
  btn.disabled = true;
  const prevText = btn.textContent;
  btn.textContent = `↻ 同步 ${startPage}-${endPage}…`;
  toast(`正在拉取 CSQAQ 第 ${startPage}~${endPage} 页（BUFF + 悠悠）…`, 15000);
  try {
    const res = await postJson("/api/quotes/sync-bulk", { start_page: startPage, pages: 5 });
    if (res.ok) {
      state.bulkNextPage = ((startPage + 4) % 35) + 1;
      const pc = res.platform_table_counts || {};
      const ts = res.quoted_at ? new Date(res.quoted_at).toLocaleTimeString("zh-CN", { hour12: false }) : "刚刚";
      const covEl = $("sb-quote-cov");
      if (covEl) {
        covEl.textContent = `B:${pc.BUFF || 0} U:${pc.UU || 0} C5:${pc.C5 || 0} E:${pc.ECO || 0} (${ts})`;
      }
      toast(
        `✔ 第 ${startPage}~${endPage} 页同步完成（${res.pages_fetched || 0} 页 · 更新 ${res.skus_updated || 0} 款 · 写入 ${res.quotes_saved || 0} 条 · BUFF+UU ${ts}；C5/ECO 需按需补拉）`,
        7000
      );
      await loadHomeOverview();
    } else {
      toast(`✖ 同步失败：${res.error || "未知错误"}`, 6500);
    }
  } catch (err) {
    toast(`✖ 同步请求异常：${err.message || err}`, 6500);
  } finally {
    btn.disabled = false;
    btn.textContent = prevText;
  }
});

// ==================== 2. 三栏式 10/5 合 1 配方工作台（左槽 → 中流线 → 右产出 + L1→L2→L3 链） ====================
function curStage() { return state.stages[state.activeStageIdx] || state.stages[0]; }

async function initCollections() {
  const res = await getJson("/api/collections");
  state.collections = res.collections || [];
  const sel = $("wb-quick-coll");
  if (sel) {
    sel.innerHTML = `<option value="">全部收藏品 (91)</option>` + state.collections
      .map((c) => `<option value="${esc(c.collection)}">${esc(c.collection)}</option>`)
      .join("");
  }
}

async function loadDemoVertigo() {
  const st = curStage();
  st.slots = Array.from({ length: 10 }, () => ({
    dict_key: "FN57|普通|坠落危险",
    name: "FN57 | 坠落危险",
    rarity: "保密",
    collection: "2021 殒命大厦收藏品",
    wear: "0.20",
    unit_cost: "",
    platform: "BUFF",
    is_owned: false,
  }));
  st.label = "L1 · 殒命大厦";
  await evaluateActiveStage();
}

$("btn-wb-demo-vertigo").addEventListener("click", loadDemoVertigo);
$("btn-wb-clear").addEventListener("click", () => {
  const st = curStage();
  st.slots = [];
  st.evalData = null;
  if (state.stages.length === 1) {
    state.lockedTarget = null;
    state.ceilingsByLayer = [];
    const pill = $("lad-lock-pill");
    if (pill) pill.style.display = "none";
  }
  renderWorkbench();
});

// ==================== 2b. 智能目标配链与反向锁槽联动（算法全在后台，前端只给白话决策） ====================
function syncLadExtColor() {
  const sel = $("lad-target-ext");
  if (!sel) return;
  sel.style.color = EXT_HEX_MAP[sel.value] || "";
  sel.style.fontWeight = sel.value ? "600" : "";
}
if ($("lad-target-ext")) {
  $("lad-target-ext").addEventListener("change", syncLadExtColor);
  syncLadExtColor();
}

let _ladSearchTimer = null;
if ($("lad-target-input")) {
  $("lad-target-input").addEventListener("input", () => {
    clearTimeout(_ladSearchTimer);
    const q = $("lad-target-input").value.trim();
    if (q.length < 1) return;
    _ladSearchTimer = setTimeout(async () => {
      try {
        const res = await getJson(`/api/catalog/search?q=${encodeURIComponent(q)}`);
        const dl = $("lad-target-list");
        if (dl) {
          dl.innerHTML = (res.items || [])
            .map((it) => `<option value="${esc(it.label)}" data-dk="${esc(it.dict_key)}">${esc(it.rarity)} · ${esc(it.collection)}</option>`)
            .join("");
        }
      } catch (_) {}
    }, 180);
  });
}

function renderLadderResult() {
  const box = $("lad-result-box");
  const plan = state.ladderPlan;
  if (!box || !plan || !plan.ok) {
    if (box) box.style.display = "none";
    return;
  }
  const alt = (plan.alternatives && plan.alternatives[state.ladderAltIdx]) || null;
  const activeCost = alt ? alt.total_cost : plan.summary.total_cost;
  const activePayout = alt ? alt.expected_payout : plan.summary.expected_payout;
  const activeProfit = alt ? alt.expected_profit : plan.summary.expected_profit;
  const activeBe = alt ? alt.breakeven_pct : plan.summary.breakeven_pct;
  const activeExt = alt ? alt.target_exterior : plan.target_exterior;
  const activeWear = alt ? alt.target_predicted_wear : plan.target_predicted_wear;
  const pNum = parseFloat(activeProfit || "0");

  const pillCls = plan.decision_action === "EXECUTE" ? "ok" : plan.decision_action === "CAUTION" ? "warn" : "pass";
  const pillTxt = plan.decision_action === "EXECUTE" ? "可考虑执行" : plan.decision_action === "CAUTION" ? "谨慎小仓" : "暂不建议强合";
  const lc = plan.lower_check;
  const lcHtml = lc ? `<span class="lad-pill ${lc.skip_buy ? "buy" : "warn"}" title="${esc(lc.mode_reason)}">${esc(lc.mode_badge)}</span>` : "";

  const altsHtml = (plan.alternatives || []).length > 1
    ? `<div class="lad-alts"><span class="muted" style="font-size:11px;">切换目标外观对比：</span>${plan.alternatives.map((a, idx) => {
        const cls = idx === state.ladderAltIdx ? "lad-alt-btn active" : "lad-alt-btn";
        return `<button class="${cls}" data-aidx="${idx}"><span class="${extCls(a.target_exterior)}">${esc(a.target_exterior)}</span> · 净利 ${fmtSignedYen(a.expected_profit)}（成本 ¥${esc(a.total_cost)}）</button>`;
      }).join("")}</div>`
    : "";

  const notesHtml = "";
  box.style.display = "flex";
  box.innerHTML = `
    <div class="lad-head-row">
      <div class="lad-verdict">
        <span class="lad-pill ${pillCls}">${pillTxt}</span>
        <span>${esc(plan.decision_headline)}</span>
        ${lcHtml}
      </div>
      <button class="primary-btn sm" id="btn-lad-apply">一键载入此方案 →</button>
    </div>
    <div class="lad-kpi-row mono">
      <span>目标：<strong><span class="${rarCls(plan.target_rarity || "")}">${esc(plan.target_name)}</span> <span class="${extCls(activeExt)}">(${esc(activeExt)})</span></strong> · 磨损 ${esc(activeWear)}</span>
      <span>总成本：<strong>¥${esc(activeCost)}</strong></span>
      <span>期望回款：<strong>¥${esc(activePayout)}</strong></span>
      <span>期望净利：<strong class="${pNum >= 0 ? "c-ok" : "c-bad"}">${fmtSignedYen(activeProfit)}</strong></span>
      <span>保本率：<strong>${esc(activeBe)}</strong></span>
      <span>峰值备金：<strong>¥${esc(plan.summary.peak_cash)}</strong>${plan.summary.extra_cooldown_days ? `（含 +${plan.summary.extra_cooldown_days} 天冷却）` : "（无额外低层冷却）"}</span>
    </div>
    ${altsHtml}`;

  box.querySelectorAll(".lad-alt-btn").forEach((b) => b.addEventListener("click", () => {
    state.ladderAltIdx = Number(b.dataset.aidx);
    renderLadderResult();
  }));
  const applyBtn = $("btn-lad-apply");
  if (applyBtn) {
    applyBtn.addEventListener("click", applyLadderToWorkbench);
  }
}

async function applyLadderToWorkbench() {
  const plan = state.ladderPlan;
  if (!plan || !plan.ok) return;
  const alt = (plan.alternatives && plan.alternatives[state.ladderAltIdx]) || null;
  const coreSlots = (alt ? alt.slots : plan.best_slots) || [];
  const targetExt = alt ? alt.target_exterior : plan.target_exterior;
  const lc = plan.lower_check;
  const builtStages = [];

  if (lc && !lc.skip_buy && plan.stages && plan.stages.length > 1) {
    const l1 = plan.stages[0];
    builtStages.push({
      label: `L1 · 建议自合`,
      slots: (l1.slots || []).map((sl) => ({
        dict_key: sl.dict_key, name: sl.name, rarity: sl.rarity, collection: sl.collection,
        wear: sl.wear, unit_cost: sl.unit_cost, platform: sl.platform, is_owned: sl.is_owned,
      })),
      evalData: null,
    });
    builtStages.push({
      label: `L2 · 目标合成`,
      slots: coreSlots.map((sl, idx) => ({
        dict_key: sl.dict_key, name: sl.name, rarity: sl.rarity, collection: sl.collection,
        wear: sl.wear, unit_cost: sl.unit_cost, platform: sl.platform, is_owned: sl.is_owned,
        wear_cap_safe: sl.wear_cap_safe, wear_status: sl.wear_status, hint_text: sl.hint_text,
        is_carried: idx === 0,
      })),
      evalData: null,
    });
  } else {
    builtStages.push({
      label: lc && lc.skip_buy ? `L1 · 建议直购` : `L1 · ${targetExt}`,
      slots: coreSlots.map((sl) => ({
        dict_key: sl.dict_key, name: sl.name, rarity: sl.rarity, collection: sl.collection,
        wear: sl.wear, unit_cost: sl.unit_cost, platform: sl.platform, is_owned: sl.is_owned,
        wear_cap_safe: sl.wear_cap_safe, wear_status: sl.wear_status, hint_text: sl.hint_text,
      })),
      evalData: null,
    });
  }

  state.stages = builtStages;
  state.activeStageIdx = builtStages.length - 1;
  state.checkedSlotIdxs.clear();
  state.lockedTarget = { dict_key: plan.target_dict_key, exterior: targetExt, name: plan.target_name };
  await evaluateActiveStage();
  await refreshReverseCeilings(false);
  toast(`✔ 已载入「${plan.target_name} (${targetExt})」推荐配料，槽位已标注安全磨损上限`);
}

async function refreshReverseCeilings(showToast = false) {
  const lt = state.lockedTarget;
  const pill = $("lad-lock-pill");
  if (!lt || !state.stages.some((sg) => sg.slots.length > 0)) {
    state.ceilingsByLayer = [];
    if (pill) pill.style.display = "none";
    renderWorkbench();
    return;
  }
  const layersSlots = state.stages.map((sg) => sg.slots.map((sl) => ({
    dict_key: sl.dict_key, wear: sl.wear, is_owned: sl.is_owned, is_carried: !!sl.is_carried,
  })));
  try {
    const res = await postJson("/api/workbench/reverse-ceilings", {
      layers_slots: layersSlots,
      target_outcome_dict_key: lt.dict_key,
      target_exterior: lt.exterior,
    });
    if (!res.ok) {
      if (showToast) toast(res.error || "反推失败");
      return;
    }
    state.ceilingsByLayer = res.layer_ceilings || [];
    if (pill) {
      pill.style.display = "inline-block";
      pill.textContent = `已锁「${res.target_name} (${res.target_exterior})」· ${res.meets_target ? "当前达标" : "需压磨"} (${res.current_final_wear})`;
      pill.className = `mono ${res.meets_target ? "c-ok" : "c-warn"}`;
    }
    renderWorkbench();
    if (showToast) toast(res.summary_text || "已更新各槽位安全磨损上限");
  } catch (err) {
    if (showToast) toast(err.message);
  }
}

if ($("btn-lad-generate")) {
  $("btn-lad-generate").addEventListener("click", async () => {
    const btn = $("btn-lad-generate");
    const inp = $("lad-target-input").value.trim();
    if (!inp) { toast("请先输入目标饰品（例如：M4A1 消音版 | 紧迫危机 或 水栽竹）"); return; }
    // 从 datalist 中优先匹配精确 dict_key
    let targetDk = "";
    const dl = $("lad-target-list");
    if (dl) {
      const opt = Array.from(dl.options).find((o) => o.value === inp);
      if (opt && opt.dataset.dk) targetDk = opt.dataset.dk;
    }
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = "计算中…";
    try {
      const res = await postJson("/api/workbench/auto-ladder", {
        target_dict_key: targetDk,
        target_query: targetDk ? "" : inp,
        target_exterior: $("lad-target-ext").value,
        include_inventory: true,
      });
      if (!res.ok) {
        toast(res.error || "未找到可行方案");
        state.ladderPlan = null;
        renderLadderResult();
        return;
      }
      state.ladderPlan = res;
      state.ladderAltIdx = 0;
      renderLadderResult();
      toast(`✔ 已生成「${res.target_name}」方案建议`);
    } catch (err) {
      toast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = prev;
    }
  });
}

// 预算 + 行情驱动多层阶梯链推荐
document.querySelectorAll(".btn-budget-chip").forEach((b) => {
  b.addEventListener("click", () => {
    if ($("lad-budget-input")) $("lad-budget-input").value = b.dataset.b;
  });
});

function renderBudgetChains(data) {
  const box = $("lad-result-box");
  if (!box || !data || !data.ok) {
    if (box) box.style.display = "none";
    return;
  }
  const chains = data.chains || [];
  box.style.display = "flex";
  box.innerHTML = `
    <div class="lad-head-row">
      <div class="lad-verdict">
        <span class="lad-pill buy">预算 ¥${esc(data.budget_cny)}</span>
        ${data.fee_mode === "zero" ? `<span class="lad-pill warn">0%费率模拟</span>` : ""}
        <span>已筛选 ${esc(data.total_candidates_checked)} 条方案（含 ${esc(data.multi_layer_count)} 条多层阶梯、${esc(data.cross_pool_count || 0)} 条跨2池），推荐 Top ${chains.length}：</span>
      </div>
    </div>
    <div class="bud-chain-list">
      ${chains.map((ch, idx) => {
        const pNum = parseFloat(ch.expected_profit || "0");
        const tagCls = ch.decision_tag === "可考虑执行" ? "ok" : (ch.decision_tag === "谨慎小仓" || ch.decision_tag === "待刷新复核") ? "warn" : "pass";
        const pathCls = ch.chain_depth >= 2 ? "buy" : (String(ch.chain_id || "").startsWith("X2|") ? "buy" : "pass");
        return `<div class="bud-chain-row">
          <div class="bud-chain-main">
            <div class="bud-chain-title">
              <span class="lad-pill ${pathCls}">${esc(ch.path_badge)}</span>
              <span class="lad-pill ${tagCls}">${esc(ch.decision_tag)}</span>
              <span>${esc(ch.chain_title)}</span>
            </div>
            <div class="bud-chain-sub mono">
              峰值 ¥${esc(ch.peak_cash)} · 净利 <strong class="${pNum >= 0 ? "c-ok" : "c-bad"}">${fmtSignedYen(ch.expected_profit)}</strong> · ROI ${esc(ch.roi_pct)} · 保本 ${esc(ch.breakeven_pct)} · ${esc(ch.cooldown_days)} 天冷却
            </div>
            <div class="bud-chain-sub">${esc(ch.summary_reason)}</div>
          </div>
          <div class="row-gap" style="gap:6px;flex-shrink:0;">
            <button class="ghost-btn sm btn-fp-verify-chain" data-cidx="${idx}" title="通过 Firepulse 实时拉取本链全部材料与产物的四平台报价">↻ 实时核价</button>
            <button class="primary-btn sm btn-load-chain" data-cidx="${idx}">载入整条链 →</button>
          </div>
        </div>`;
      }).join("")}
    </div>`;
  box.querySelectorAll(".btn-fp-verify-chain").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const ch = chains[Number(btn.dataset.cidx)];
      if (!ch) return;
      const skuSet = new Set();
      (ch.stages || []).forEach((st) => {
        (st.slots || []).forEach((sl) => { if (sl.sku_id) skuSet.add(sl.sku_id); });
        (st.outcomes || []).forEach((o) => { if (o.sku_id) skuSet.add(o.sku_id); });
      });
      const skus = Array.from(skuSet).slice(0, 15);
      if (!skus.length) { toast("本链暂无可核验 SKU"); return; }
      btn.disabled = true;
      btn.textContent = "核价中…";
      toast(`正在用 Firepulse 四平台实时复核本链 ${skus.length} 款饰品…`, 18000);
      try {
        const r = await postJson("/api/quotes/refresh-firepulse", { sku_ids: skus, max_items: 15 });
        if (r.ok) {
          const divN = (r.divergences || []).length;
          toast(`✔ 已刷新 ${r.skus_refreshed} 款 / ${r.quotes_saved} 条报价${divN ? ` · ${divN} 款偏差≥5%，正在重算…` : "，正在重算…"}`);
          if ($("btn-lad-budget-go")) $("btn-lad-budget-go").click();
        } else {
          toast(r.error || "核价失败");
        }
      } finally {
        btn.disabled = false;
        btn.textContent = "↻ 实时核价";
      }
    });
  });
  box.querySelectorAll(".btn-load-chain").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const ch = chains[Number(btn.dataset.cidx)];
      if (!ch || !ch.stages || !ch.stages.length) return;
      state.stages = ch.stages.map((st, sIdx) => ({
        label: st.label || `L${sIdx + 1}`,
        slots: (st.slots || []).map((sl) => ({
          dict_key: sl.dict_key, name: sl.name, rarity: sl.rarity, collection: sl.collection,
          wear: sl.wear, unit_cost: sl.unit_cost, platform: sl.platform,
          is_owned: !!sl.is_owned, is_carried: !!sl.is_carried,
        })),
        evalData: null,
      }));
      state.activeStageIdx = state.stages.length - 1;
      state.checkedSlotIdxs.clear();
      state.lockedTarget = null;
      state.ceilingsByLayer = [];
      const pill = $("lad-lock-pill");
      if (pill) pill.style.display = "none";
      // 同步计算所有层的产物与自动去向，确保切回 L1 不会出现空白
      for (let sIdx = 0; sIdx < state.stages.length; sIdx++) {
        state.activeStageIdx = sIdx;
        await evaluateActiveStage();
      }
      state.activeStageIdx = state.stages.length - 1;
      renderWorkbench();
      toast(`✔ 已载入「${ch.chain_title}」（${state.stages.length} 层路径）`);
    });
  });
}

if ($("btn-lad-budget-go")) {
  $("btn-lad-budget-go").addEventListener("click", async () => {
    const btn = $("btn-lad-budget-go");
    const budget = parseFloat($("lad-budget-input").value || "0");
    if (!budget || budget <= 0) { toast("请输入大于 0 的预算金额"); return; }
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = "筛选中…";
    try {
      const res = await postJson("/api/workbench/budget-ladders", {
        budget_cny: budget,
        risk_mode: $("lad-risk-mode") ? $("lad-risk-mode").value : "balanced",
        max_results: 5,
        include_inventory: true,
        buff_only: !!$("lad-buff-only")?.checked,
        fee_mode: $("lad-zero-fee")?.checked ? "zero" : "real",
      });
      if (!res.ok) { toast(res.error || "未找到预算内可行方案"); return; }
      renderBudgetChains(res);
      toast(`✔ 已按预算 ¥${res.budget_cny} 筛出 ${res.chains.length} 条推荐链`);
    } catch (err) {
      toast(err.message);
    } finally {
      btn.disabled = false;
      btn.textContent = prev;
    }
  });
}

async function evaluateActiveStage() {
  const st = curStage();
  if (!st.slots.length) {
    st.evalData = null;
    renderWorkbench();
    return;
  }
  try {
    const res = await postJson("/api/workbench/evaluate", {
      slots: st.slots.map((x) => ({
        dict_key: x.dict_key,
        wear: x.wear,
        unit_cost: x.unit_cost,
        platform: x.platform,
        is_owned: x.is_owned,
      })),
      budget_cny: Number($("lad-budget-input")?.value) || null,
      buff_only: !!$("lad-buff-only")?.checked,
    });
    if (!res.ok) {
      toast(res.error || "配方校验未通过");
      st.evalData = null;
      renderWorkbench();
      return;
    }
    st.evalData = res;
    // 回填最新实盘报价与平台
    (res.slots || []).forEach((sv, i) => {
      if (st.slots[i]) {
        st.slots[i].unit_cost = sv.unit_cost || st.slots[i].unit_cost;
        st.slots[i].platform = sv.platform || st.slots[i].platform;
        st.slots[i].wear = sv.wear || st.slots[i].wear;
      }
    });
    if (res.recipe_version_id) state.selRecipeVersionId = res.recipe_version_id;
    renderWorkbench();
  } catch (err) {
    toast(err.message);
  }
}

function syncQuickRarityAndCap() {
  const st = curStage();
  if (!st.slots.length) return;
  const r = st.slots[0].rarity;
  if (r && $("wb-quick-rarity")) $("wb-quick-rarity").value = r;
  const cap = r === "隐秘" ? 5 : 10;
  if (st.slots.length > cap) st.slots = st.slots.slice(0, cap);
}

function renderWorkbench() {
  syncQuickRarityAndCap();
  const st = curStage();
  const ev = st.evalData;
  const curRar = st.slots.length ? st.slots[0].rarity : $("wb-quick-rarity").value;
  const needN = curRar === "隐秘" ? 5 : 10;

  // 1. 面包屑阶梯链 (L1 → L2 → L3)
  $("wb-chain-crumbs").innerHTML = state.stages
    .map((sg, idx) => `<button class="crumb-btn ${idx === state.activeStageIdx ? "active" : ""}" data-sidx="${idx}">${esc(sg.label)} (${sg.slots.length})</button>`)
    .join(`<span class="crumb-sep">→</span>`);
  $("wb-chain-crumbs").querySelectorAll(".crumb-btn").forEach((b) => {
    b.addEventListener("click", () => {
      state.activeStageIdx = Number(b.dataset.sidx);
      state.checkedSlotIdxs.clear();
      if (!curStage().evalData && curStage().slots.length > 0) {
        evaluateActiveStage();
      } else {
        renderWorkbench();
      }
    });
  });

  const chainReady = state.stages.filter((x) => x.evalData && x.evalData.ready);
  if (chainReady.length > 1) {
    const sumCost = chainReady.reduce((a, x) => a + parseFloat(x.evalData.summary.total_cost || 0), 0);
    const sumEv = chainReady.reduce((a, x) => a + parseFloat(x.evalData.summary.expected_profit || 0), 0);
    $("wb-chain-stats").textContent = `${chainReady.length} 层串联 · 累计成本 ¥${sumCost.toFixed(2)} · 期望净利 ${sumEv >= 0 ? "+" : ""}¥${sumEv.toFixed(2)}`;
  } else {
    $("wb-chain-stats").textContent = "";
  }

  // 2. KPI 汇总行
  $("wk-count").textContent = `${st.slots.length} / ${needN}`;
  $("wb-slot-count").textContent = `(${st.slots.length}/${needN})`;
  if (ev && ev.ready && ev.summary) {
    const sm = ev.summary;
    const pNum = sm.expected_profit !== null ? parseFloat(sm.expected_profit) : null;
    $("wk-cost").textContent = `¥${sm.total_cost}`;
    $("wk-payout").textContent = sm.expected_payout ? `¥${sm.expected_payout}` : "待定";
    $("wk-profit").textContent = sm.expected_profit ? fmtSignedYen(sm.expected_profit) : "待定";
    $("wk-profit").className = `wk-v mono ${pNum === null ? "" : pNum >= 0 ? "c-ok" : "c-bad"}`;
    $("wk-roi").textContent = `${sm.roi_pct || "—"} / ${sm.multiple || "—"}`;
    $("wk-be").textContent = `${sm.breakeven_pct || "—"} / ${sm.head_pct || "—"}`;
    $("btn-wb-adopt").disabled = false;
  } else {
    ["wk-cost", "wk-payout", "wk-profit", "wk-roi", "wk-be"].forEach((id) => {
      $(id).textContent = "—";
      $(id).className = "wk-v mono";
    });
    $("btn-wb-adopt").disabled = true;
  }

  // 3. 左栏：10 / 5 格投入槽（多选清空，跨收藏品间添加不明显虚线分隔）
  const slotHtml = [];
  let prevColl = "";
  for (let i = 0; i < needN; i++) {
    const s = st.slots[i];
    if (!s) {
      slotHtml.push(`<div class="slot-row empty" data-empty="1">
        <span></span>
        <span class="slot-no mono">${i + 1}</span>
        <span class="slot-sub">点击选材放入此槽位…</span>
        <span></span><span></span>
      </div>`);
    } else {
      if (prevColl && s.collection && s.collection !== prevColl) {
        slotHtml.push(`<div class="coll-divider"></div>`);
      }
      prevColl = s.collection || prevColl;
      const exName = extractExteriorFromName(s.name);
      const curCeils = (state.ceilingsByLayer && state.ceilingsByLayer[state.activeStageIdx]) || [];
      const ceilInfo = curCeils[i] || (s.wear_cap_safe ? { wear_cap_safe: s.wear_cap_safe, status: s.wear_status || "OK", hint_text: s.hint_text || "" } : null);
      let capBadge = "";
      if (ceilInfo) {
        const cls = String(ceilInfo.status || "OK").toLowerCase();
        if (cls === "impossible") {
          capBadge = `<span class="wear-cap-tag impossible" title="${esc(ceilInfo.hint_text)}">单槽难达标</span>`;
        } else if (ceilInfo.wear_cap_safe) {
          const prefix = cls === "over" ? "超标 ≤" : cls === "tight" ? "压线 ≤" : "安全 ≤";
          capBadge = `<span class="wear-cap-tag ${cls}" title="${esc(ceilInfo.hint_text)}">${prefix}${esc(ceilInfo.wear_cap_safe)}</span>`;
        }
      }
      slotHtml.push(`<div class="slot-row rar-${esc(s.rarity)}">
        <div class="slot-top">
          <div class="slot-left-grp">
            <input type="checkbox" class="slot-chk" data-cidx="${i}" ${state.checkedSlotIdxs.has(i) ? "checked" : ""} />
            <span class="slot-no mono">${i + 1}</span>
            <span class="slot-name" title="${esc(s.name)}"><span class="${rarCls(s.rarity)}">${esc(s.name.split("(")[0].trim())}</span> ${exName ? `<span class="${extCls(exName)}" style="font-size:11px;">(${esc(exName)})</span>` : ""}</span>
            <span class="muted mono" style="font-size:11px;white-space:nowrap;">· 磨损</span>
            <input class="slot-wear-in mono" data-widx="${i}" value="${esc(s.wear || "0.20")}" title="精确磨损（修改回车重算并联动上限）" />
          </div>
          <span class="r mono" style="font-size:12px;font-weight:600;white-space:nowrap;">${s.unit_cost ? "¥" + esc(s.unit_cost) : "—"}</span>
        </div>
        <div class="slot-bot">
          <span class="slot-sub"><span class="${rarCls(s.rarity)}">${esc(s.rarity)}</span> · ${esc(s.collection)}${capBadge}</span>
          <span class="muted" style="font-size:10.5px;white-space:nowrap;">${s.is_carried ? "承接上层产物" : s.is_owned ? "自有库存" : esc(s.platform || "")}</span>
        </div>
      </div>`);
    }
  }
  // 若从上层「执行续合 →」推进而来，将同层未选中的其他产物排在 11、12... 位，按收藏品虚线分隔
  const siblings = st.siblingOutcomes || [];
  if (siblings.length) {
    slotHtml.push(`<div class="slot-sib-head">上层其余可能产物（非本轮投入）</div>`);
    let prevSibColl = "";
    siblings.forEach((sib, sIdx) => {
      if (prevSibColl && sib.collection && sib.collection !== prevSibColl) {
        slotHtml.push(`<div class="coll-divider"></div>`);
      }
      prevSibColl = sib.collection || prevSibColl;
      const sibExt = sib.exterior && sib.exterior !== "—" ? sib.exterior : extractExteriorFromName(sib.name);
      slotHtml.push(`<div class="slot-row sibling rar-${esc(sib.rarity)}">
        <div class="slot-top">
          <div class="slot-left-grp">
            <span class="slot-no mono">${needN + sIdx + 1}</span>
            <span class="slot-name"><span class="${rarCls(sib.rarity)}">${esc(sib.name.split("(")[0].trim())}</span> ${sibExt ? `<span class="${extCls(sibExt)}" style="font-size:11px;">(${esc(sibExt)})</span>` : ""}</span>
            <span class="muted mono" style="font-size:11px;white-space:nowrap;">· 磨损 ${esc(String(sib.wear || "").slice(0, 10))}</span>
          </div>
          <span class="r mono muted" style="font-size:11px;white-space:nowrap;">净卖 ${sib.net_payout ? "¥" + esc(sib.net_payout) : "待价"} · ${esc(sib.probability_pct || "")}</span>
        </div>
        <div class="slot-bot">
          <span class="slot-sub"><span class="${rarCls(sib.rarity)}">${esc(sib.rarity)}</span> · ${esc(sib.collection)}</span>
          ${sib.branch_decision && sib.branch_decision.reuse_slots ? `<button class="ghost-btn sm btn-swap-sibling" data-sidx="${sIdx}">换入槽 1 →</button>` : `<span class="muted" style="font-size:10.5px;">备选观察</span>`}
        </div>
      </div>`);
    });
  }
  $("wb-slots-list").innerHTML = slotHtml.join("");

  $("wb-slots-list").querySelectorAll(".btn-swap-sibling").forEach((btn) => {
    btn.addEventListener("click", () => {
      const sib = siblings[Number(btn.dataset.sidx)];
      if (!sib || !sib.branch_decision || !sib.branch_decision.reuse_slots) return;
      const curPicked = st.slots[0] && st.slots[0].is_carried ? st.slots[0] : null;
      const newSibs = siblings.filter((_, idx) => idx !== Number(btn.dataset.sidx));
      if (curPicked) {
        newSibs.unshift({
          dict_key: curPicked.dict_key, name: curPicked.name, rarity: curPicked.rarity,
          collection: curPicked.collection, exterior: extractExteriorFromName(curPicked.name),
          wear: curPicked.wear, net_payout: null, probability_pct: "原选",
          branch_decision: { reuse_slots: st.slots.slice() },
        });
      }
      const nextSlots = sib.branch_decision.reuse_slots.map((sl) => ({
        dict_key: sl.dict_key, name: sl.name, rarity: sl.rarity, collection: sl.collection,
        wear: sl.wear, unit_cost: sl.unit_cost, platform: sl.platform,
        is_owned: !!sl.is_owned, is_carried: !!sl.is_carried,
      }));
      nextSlots.sort((a, b) => (a.is_carried ? 0 : 1) - (b.is_carried ? 0 : 1));
      st.slots = nextSlots;
      st.siblingOutcomes = newSibs;
      st.evalData = null;
      state.checkedSlotIdxs.clear();
      toast(`✔ 已将「${sib.name.split("(")[0].trim()}」换入槽 1`);
      evaluateActiveStage();
    });
  });

  $("wb-slots-list").querySelectorAll(".slot-row.empty").forEach((el) => el.addEventListener("click", openMaterialPickerModal));
  $("wb-slots-list").querySelectorAll(".slot-chk").forEach((chk) => chk.addEventListener("change", () => {
    const idx = Number(chk.dataset.cidx);
    chk.checked ? state.checkedSlotIdxs.add(idx) : state.checkedSlotIdxs.delete(idx);
  }));
  $("wb-slots-list").querySelectorAll(".slot-wear-in").forEach((inp) => inp.addEventListener("change", () => {
    const idx = Number(inp.dataset.widx);
    if (st.slots[idx]) {
      st.slots[idx].wear = inp.value.trim();
      st.slots[idx].is_carried = false;
      evaluateActiveStage().then(() => {
        if (state.lockedTarget) refreshReverseCeilings();
      });
    }
  }));

  // 4. 右栏：产出与盈亏分布（按当前净卖报价降序排列；不给整卡染绿，仅给盈利概率数字标绿）
  const outs = (ev && ev.outcomes) || [];
  $("wb-out-count").textContent = `${outs.length} 种`;
  if (!outs.length) {
    $("wb-outcomes-list").innerHTML = `<div class="empty-cell">${ev && ev.message ? esc(ev.message) : "放入 10（或隐秘 5）件材料后自动计算精确概率与磨损"}</div>`;
  } else {
    const outParts = [];
    outs.forEach((o, i) => {
      const liqParts = [];
      if (o.sanity_note) liqParts.push(o.sanity_note);
      else if (o.buy_order_count < 3) liqParts.push(`低求购(${o.buy_order_count})`);
      const liqTxt = liqParts.length ? `<span class="tag-liq-bad">${esc(liqParts.join(" · "))}</span>` : "";
      const depthTxt = (o.on_sale_count || o.buy_order_count) ? ` · 在售${o.on_sale_count || 0}/求购${o.buy_order_count || 0}` : "";
      const bd = o.branch_decision || null;
      let bdHtml = "";
      let reuseBtn = "";
      if (bd) {
        const bdCls = bd.action === "SELL" ? "ok" : bd.action === "REUSE" ? "buy" : "pass";
        bdHtml = `<span class="lad-pill ${bdCls}" style="font-size:10px;padding:1px 6px;" title="${esc(bd.reason || "")}">${esc(bd.badge)}</span>`;
        if (bd.action === "REUSE" && bd.reuse_slots && bd.reuse_slots.length) {
          reuseBtn = `<button class="primary-btn sm btn-exec-reuse" data-oidx="${i}" title="${esc(bd.reason || "")}">执行续合 →</button>`;
        }
      }
      outParts.push(`<div class="out-card rar-${esc(o.rarity)} ${o.above_cost ? "profit" : ""}">
        <div class="out-top">
          <span class="out-name item-link" data-key="${esc(o.sku_id || o.dict_key)}"><span class="${rarCls(o.rarity)}">${esc(o.name.split("(")[0].trim())}</span> <span class="${extCls(o.exterior)}" style="font-size:11px;">(${esc(o.exterior)})</span> <span class="out-wear-inline mono">· 磨损 ${esc(o.wear.slice(0, 10))}</span></span>
          <div class="out-right mono">
            <span class="out-price-inline">净卖 <strong class="${o.above_cost ? "c-ok" : ""}">${o.net_payout ? "¥" + esc(o.net_payout) : "待价"}</strong> · 秒退 ${o.instant_bid_net ? "¥" + esc(o.instant_bid_net) : "—"} ${liqTxt}</span>
            <span class="out-prob ${o.above_cost ? "win" : ""}">${esc(o.probability_pct)}</span>
          </div>
        </div>
        <div class="out-actions">
          <span class="muted" style="font-size:10.5px;"><span class="${rarCls(o.rarity)}">${esc(o.rarity)}</span> · ${esc(o.collection)}${esc(depthTxt)} ${bdHtml} ${bd && bd.reason ? `<span class="muted" style="margin-left:4px;">${esc(bd.reason)}</span>` : ""}</span>
          <div class="row-gap">
            ${o.exterior && o.exterior !== "—" ? `<button class="ghost-btn sm btn-lock-ext" data-oidx="${i}" title="反向算出每个槽位需要买到多少磨损以内">锁目标上限</button>` : ""}
            ${reuseBtn || (o.can_chain_next ? `<button class="ghost-btn sm btn-chain-next" data-oidx="${i}">↳ 续合</button>` : `<span class="muted" style="font-size:10.5px;">终态产物</span>`)}
          </div>
        </div>
      </div>`);
    });
    $("wb-outcomes-list").innerHTML = outParts.join("");
    $("wb-outcomes-list").querySelectorAll(".btn-lock-ext").forEach((b) => {
      b.addEventListener("click", async () => {
        const out = outs[Number(b.dataset.oidx)];
        if (!out) return;
        // 优先锁定更高一档外观（若当前不是崭新），否则锁定当前外观防掉档
        const targetExt = out.exterior === "略有磨损" ? "崭新出厂" : out.exterior === "久经沙场" ? "略有磨损" : out.exterior;
        state.lockedTarget = { dict_key: out.dict_key, exterior: targetExt, name: out.name.split("(")[0].trim() };
        await refreshReverseCeilings(true);
      });
    });
    $("wb-outcomes-list").querySelectorAll(".btn-exec-reuse").forEach((b) => {
      b.addEventListener("click", () => {
        const selIdx = Number(b.dataset.oidx);
        const out = outs[selIdx];
        if (!out || !out.branch_decision || !out.branch_decision.reuse_slots) return;
        const rawReuse = out.branch_decision.reuse_slots.map((sl) => ({
          dict_key: sl.dict_key, name: sl.name, rarity: sl.rarity, collection: sl.collection,
          wear: sl.wear, unit_cost: sl.unit_cost, platform: sl.platform,
          is_owned: !!sl.is_owned, is_carried: !!sl.is_carried,
        }));
        // 确保复用件严格排在槽位 1
        rawReuse.sort((a, b) => (a.is_carried ? 0 : 1) - (b.is_carried ? 0 : 1));
        const otherOuts = outs.filter((_, idx) => idx !== selIdx);
        const nextStage = {
          label: `L${state.stages.length + 1} · 续合复用`,
          slots: rawReuse,
          siblingOutcomes: otherOuts,
          evalData: null,
        };
        state.stages = state.stages.slice(0, state.activeStageIdx + 1).concat([nextStage]);
        state.activeStageIdx = state.stages.length - 1;
        state.checkedSlotIdxs.clear();
        const ol = $("wb-outcomes-list");
        if (ol) {
          ol.classList.remove("anim-advance");
          void ol.offsetWidth;
          ol.classList.add("anim-advance");
        }
        toast(`✔ 已将「${out.name.split("(")[0].trim()}」置入槽 1 并推进至下一层`);
        evaluateActiveStage().then(() => {
          const activeCrumb = document.querySelector("#wb-chain-crumbs .crumb-btn.active");
          if (activeCrumb) {
            activeCrumb.classList.remove("anim-advance");
            void activeCrumb.offsetWidth;
            activeCrumb.classList.add("anim-advance");
          }
        });
      });
    });
    $("wb-outcomes-list").querySelectorAll(".btn-chain-next").forEach((b) => {
      b.addEventListener("click", () => {
        const out = outs[Number(b.dataset.oidx)];
        const nextStage = {
          label: `L${state.stages.length + 1} · ${out.rarity}`,
          slots: [{
            dict_key: out.dict_key,
            name: out.name,
            rarity: out.rarity,
            collection: out.collection,
            wear: out.wear,
            unit_cost: "",
            platform: "BUFF",
            is_owned: true,
            is_carried: true,
          }],
          evalData: null,
        };
        state.stages = state.stages.slice(0, state.activeStageIdx + 1).concat([nextStage]);
        state.activeStageIdx = state.stages.length - 1;
        state.checkedSlotIdxs.clear();
        toast(`已将「${out.name}」(精确磨损 ${out.wear.slice(0, 10)}) 传入 ${nextStage.label}`);
        evaluateActiveStage();
      });
    });
  }
  const wbAn = $("wb-analysis-details");
  if (wbAn && wbAn.open && state.selRecipeVersionId) {
    loadAnalysisInto("wb-an-body", "wb-an-badge", state.selRecipeVersionId);
  }
}

$("wb-slot-check-all").addEventListener("change", (e) => {
  state.checkedSlotIdxs.clear();
  if (e.target.checked) curStage().slots.forEach((_, i) => state.checkedSlotIdxs.add(i));
  renderWorkbench();
});
$("btn-wb-del-selected").addEventListener("click", () => {
  const st = curStage();
  if (!state.checkedSlotIdxs.size) { toast("请先勾选要清空的投入槽位"); return; }
  st.slots = st.slots.filter((_, i) => !state.checkedSlotIdxs.has(i));
  state.checkedSlotIdxs.clear();
  $("wb-slot-check-all").checked = false;
  evaluateActiveStage();
});

async function openMaterialPickerModal() {
  const st = curStage();
  const rar = st.slots.length ? st.slots[0].rarity : $("wb-quick-rarity").value;
  const coll = $("wb-quick-coll").value;
  const q = $("wb-mat-search").value.trim();
  const res = await getJson(`/api/workbench/materials?rarity=${encodeURIComponent(rar)}&collection=${encodeURIComponent(coll)}&q=${encodeURIComponent(q)}&limit=60`);
  const list = res.materials || [];
  openModal(
    `选择投入材料 · ${rar}${coll ? " · " + coll : ""}`,
    `<div style="max-height:420px;overflow-y:auto;"><table><thead><tr><th>饰品</th><th>收藏品</th><th class="r">区间</th><th class="r">底价</th><th class="r">加入</th></tr></thead><tbody>${list
      .map((m, i) => {
        const isOk = m.eligible !== false;
        return `<tr class="${isOk ? "" : "row-ineligible"}">
          <td>${esc(m.name)}${isOk ? "" : ` <span class="muted" style="font-size:10px;">(${esc(m.ineligible_reason || "不可汰换")})</span>`}</td>
          <td class="muted">${esc(m.collection)}</td>
          <td class="r mono">[${esc(m.min_float)},${esc(m.max_float)}]</td>
          <td class="r mono ${isOk ? "c-ok" : "muted"}">${m.price ? "¥" + esc(m.price) + " " + esc(m.platform) : "—"}</td>
          <td class="r">${isOk ? `<button class="primary-btn sm btn-pick-mat" data-i="${i}" data-n="1">+1</button> <button class="ghost-btn sm btn-pick-mat" data-i="${i}" data-n="5">+5</button>` : `<span class="muted">不可选</span>`}</td>
        </tr>`;
      })
      .join("")}</tbody></table></div>`
  );
  $("modal-body").querySelectorAll(".btn-pick-mat").forEach((b) => b.addEventListener("click", () => {
    const m = list[Number(b.dataset.i)];
    const cnt = Number(b.dataset.n || 1);
    const cap = m.rarity === "隐秘" ? 5 : 10;
    for (let k = 0; k < cnt && st.slots.length < cap; k++) {
      st.slots.push({
        dict_key: m.dict_key, name: m.name, rarity: m.rarity, collection: m.collection,
        wear: ((parseFloat(m.min_float) + parseFloat(m.max_float)) / 2).toFixed(4),
        unit_cost: m.price || "", platform: m.platform || "BUFF", is_owned: false,
      });
    }
    closeModal();
    evaluateActiveStage();
  }));
}
$("btn-wb-search-mat").addEventListener("click", openMaterialPickerModal);

$("btn-wb-fill-cheapest").addEventListener("click", async () => {
  const btn = $("btn-wb-fill-cheapest");
  if (btn.disabled) return;
  const st = curStage();
  const rar = st.slots.length ? st.slots[0].rarity : $("wb-quick-rarity").value;
  const coll = st.slots.length ? st.slots[0].collection : $("wb-quick-coll").value;
  const cap = rar === "隐秘" ? 5 : 10;
  if (st.slots.length >= cap) { toast("槽位已满"); return; }
  btn.disabled = true;
  const prevTxt = btn.textContent;
  btn.textContent = "补满中…";
  try {
    const res = await getJson(`/api/workbench/materials?rarity=${encodeURIComponent(rar)}&collection=${encodeURIComponent(coll)}&limit=5`);
    const best = (res.materials || []).find((m) => m.price);
    if (!best) { toast("未找到有价同品质材料"); return; }
    while (st.slots.length < cap) {
      st.slots.push({
        dict_key: best.dict_key, name: best.name, rarity: best.rarity, collection: best.collection,
        wear: ((parseFloat(best.min_float) + parseFloat(best.max_float)) / 2).toFixed(4),
        unit_cost: best.price, platform: best.platform || "BUFF", is_owned: false,
      });
    }
    await evaluateActiveStage();
  } finally {
    btn.disabled = false;
    btn.textContent = prevTxt;
  }
});

$("btn-wb-from-inv").addEventListener("click", async () => {
  const st = curStage();
  const targetRar = st.slots.length ? st.slots[0].rarity : $("wb-quick-rarity").value;
  const d = await getJson("/api/inventory");
  const allElig = (d.items || []).filter((x) => x.eligible && x.sku_id && x.rarity);
  const matching = allElig.filter((x) => x.rarity === targetRar);
  const showList = matching.length ? matching : allElig;
  if (!showList.length) { toast("当前无满足汰换资格的库存单件"); return; }
  const cap = targetRar === "隐秘" ? 5 : 10;
  const rem = Math.max(0, cap - st.slots.length);
  openModal(
    `智能匹配库存 · 当前目标品质 ${targetRar}（可再补 ${rem} 件）`,
    `<div style="margin-bottom:8px;display:flex;justify-content:space-between;align-items:center;">
      <span class="muted">${matching.length ? `已自动筛出同品质（${targetRar}）可入炉库存 ${matching.length} 件` : `库存中暂无 ${targetRar}，已展示全部 ${allElig.length} 件可入炉单件（勾选首件将自动切换品质）`}</span>
      <button class="primary-btn sm" id="btn-inv-batch-add">批量放入已勾选单件</button>
    </div>
    <div style="max-height:400px;overflow-y:auto;"><table><thead><tr><th style="width:32px;"><input type="checkbox" id="inv-pick-all" /></th><th>饰品</th><th>品质/收藏品</th><th class="r">精确磨损</th><th class="r">成本</th></tr></thead><tbody>${showList
      .map((x, i) => `<tr><td><input type="checkbox" class="inv-pick-chk" data-i="${i}" /></td><td>${esc(x.name.split("(")[0].trim())} <span class="${extCls(x.exterior)}" style="font-size:10.5px;">(${esc(x.exterior)})</span></td><td><span class="${rarCls(x.rarity)}">${esc(x.rarity)}</span> · <span class="muted">${esc(x.collection)}</span></td><td class="r mono">${esc(x.wear)}</td><td class="r mono">${x.acquired_cost ? "¥" + esc(x.acquired_cost) : "—"}</td></tr>`)
      .join("")}</tbody></table></div>`
  );
  $("inv-pick-all").addEventListener("change", (e) => {
    $("modal-body").querySelectorAll(".inv-pick-chk").forEach((c) => { c.checked = e.target.checked; });
  });
  $("btn-inv-batch-add").addEventListener("click", () => {
    const picked = Array.from($("modal-body").querySelectorAll(".inv-pick-chk:checked")).map((c) => showList[Number(c.dataset.i)]);
    if (!picked.length) { toast("请至少勾选 1 件库存单件"); return; }
    if (!st.slots.length) {
      $("wb-quick-rarity").value = picked[0].rarity;
    }
    const maxCap = (st.slots.length ? st.slots[0].rarity : picked[0].rarity) === "隐秘" ? 5 : 10;
    let added = 0;
    for (const it of picked) {
      if (st.slots.length >= maxCap) break;
      st.slots.push({
        dict_key: it.dict_key || it.sku_id.split("|").slice(0, 3).join("|"),
        name: it.name,
        rarity: it.rarity,
        collection: it.collection,
        wear: it.wear || "0.20",
        unit_cost: it.acquired_cost || "",
        platform: "BUFF",
        is_owned: true,
      });
      added++;
    }
    closeModal();
    toast(`✔ 已批量放入 ${added} 件自有库存单件`);
    evaluateActiveStage();
  });
});

$("btn-wb-adopt").addEventListener("click", async () => {
  const ev = curStage().evalData;
  if (!ev || !ev.recipe_version_id) return;
  try {
    const res = await postJson("/api/orders/adopt", { recipe_version_id: ev.recipe_version_id });
    toast(`✔ 已采纳至采购清单 (${res.order_id})`);
    switchView("view-orders");
  } catch (err) { toast(err.message); }
});

// ==================== 3. 机会榜与全库存诊断（与工作台共享统一多层/跨2池引擎） ====================
let lastInvDiagnostics = [];

function buildScannerPayload(direction = "batch_backward") {
  const maxC = Number($("bs-max-colls")?.value || 2);
  const maxL = Number($("bs-max-layers")?.value || 4);
  const bRaw = ($("bs-budget-max")?.value || "").trim();
  const buffOnly = !!$("bs-buff-only")?.checked;
  const sortBy = $("bs-sort-by")?.value || "score";
  const feeMode = $("lad-zero-fee")?.checked ? "zero" : "real";
  return {
    direction,
    target_query: ($("bs-target-input")?.value || "").trim(),
    target_exterior: $("bs-target-ext")?.value || "",
    include_cross_collection: maxC >= 2,
    max_collections: maxC,
    max_layers: maxL,
    buff_only: buffOnly,
    fee_mode: feeMode,
    sort_by: sortBy,
    budget_max: bRaw && Number(bRaw) > 0 ? Number(bRaw) : null,
    top_k: 25,
  };
}

async function runScan(payload, silent = false) {
  if (!silent) {
    toast(payload.direction === "batch_forward" ? "正在三态诊断全部个人库存…" : "正在按统一清算口径扫描 1~4 层机会…");
  }
  try {
    const res = await postJson("/api/planner/search", payload);
    if (!res.ok) {
      if (!silent) toast(res.error || "扫描失败");
      return;
    }
    state.candidates = res.candidates || [];
    $("sb-cnt-cand").textContent = state.candidates.length || "";
    if ($("cand-mode-note")) $("cand-mode-note").textContent = res.label || "";
    renderCandidatesTable();
    if (payload.direction === "batch_forward") {
      lastInvDiagnostics = res.asset_diagnostics || [];
      renderInvDiagnostics(lastInvDiagnostics, res.label);
    }
    if (!silent) toast(`✔ ${res.label}`);
  } catch (err) {
    if (!silent) toast(err.message);
  }
}

function triggerBackwardScan(silent = false) {
  return runScan(buildScannerPayload("batch_backward"), silent);
}

function renderCandidatesTable() {
  const tb = $("cand-tbody");
  if (!tb) return;
  if (!state.candidates.length) {
    tb.innerHTML = `<tr><td colspan="8" class="empty-cell">暂无匹配方案，可适当调高预算上限或切换筛选条件后点击「⚡ 扫描机会榜」</td></tr>`;
    return;
  }
  const budgetMaxRaw = ($("bs-budget-max")?.value || "").trim();
  const budgetMax = budgetMaxRaw ? Number(budgetMaxRaw) : null;
  const rowsWithIdx = state.candidates
    .map((c, idx) => ({ c, idx }))
    .filter(({ c }) => {
      if (budgetMax === null || !Number.isFinite(budgetMax) || budgetMax <= 0) return true;
      const peakNum = parseFloat(String(c.peak_cash || c.cost || "").replace(/[^\d.]/g, ""));
      return !Number.isFinite(peakNum) || peakNum <= budgetMax;
    });
  if (!rowsWithIdx.length) {
    tb.innerHTML = `<tr><td colspan="8" class="empty-cell">当前预算上限 ¥${esc(budgetMaxRaw)} 下无匹配方案，请点击「⚡ 扫描机会榜」重新规划</td></tr>`;
    return;
  }
  tb.innerHTML = rowsWithIdx.map(({ c, idx }) => {
    const profNum = parseFloat(String(c.expected_profit || "0"));
    const profCls = profNum >= 0 ? "c-ok" : "c-bad";
    const roiNum = c.roi ? parseFloat(c.roi) : null;
    const roiCls = roiNum === null ? "muted" : roiNum >= 0 ? "c-ok" : "c-bad";
    const dTag = c.decision_tag || "可考虑执行";
    const tagCls = dTag === "可考虑执行" || dTag === "优先入炉" ? "ok" : (dTag === "谨慎小仓" || dTag === "待刷新复核") ? "warn" : "pass";
    const pathCls = (c.chain_depth >= 2 || String(c.chain_id || "").startsWith("X2|")) ? "buy" : "pass";
    const liqTag = c.liq_flag === "低求购" ? `<span class="tag-liq-bad">低求购</span>` : "";
    const hops = Array.isArray(c.rar_hops) && c.rar_hops.length >= 2
      ? c.rar_hops.map((r) => `<span class="${rarCls(r)}">${esc(r)}</span>`).join(" → ")
      : (c.from_rarity && c.to_rarity
          ? `<span class="${rarCls(c.from_rarity)}">${esc(c.from_rarity)}</span> → <span class="${rarCls(c.to_rarity)}">${esc(c.to_rarity)}</span>`
          : esc(c.layer_title || "—"));
    const peakStr = c.peak_cash || c.cost;
    const cdDays = c.cooldown_days || 7;
    return `<tr data-cidx="${idx}">
      <td style="white-space:nowrap;">
        <span class="lad-pill ${pathCls}">${esc(c.path_badge || "1 层直合")}</span>
        <div style="margin-top:4px;"><span class="lad-pill ${tagCls}">${esc(dTag)}</span></div>
      </td>
      <td class="td-wrap">
        <div><strong>${esc(c.recipe_tag || "")}</strong>${liqTag}</div>
        ${c.summary_reason ? `<div class="muted" style="font-size:11px;margin-top:2px;">${esc(c.summary_reason)}</div>` : ""}
      </td>
      <td style="white-space:nowrap;">${hops}</td>
      <td class="r mono">
        <div>${peakStr ? "¥" + esc(peakStr) : "—"}</div>
        <div class="muted" style="font-size:10.5px;">${cdDays}d 冷却</div>
      </td>
      <td class="r mono ${profCls}"><strong>${fmtSignedYen(c.expected_profit)}</strong></td>
      <td class="r mono">${esc(c.breakeven || "—")}</td>
      <td class="r mono ${roiCls}">${esc(c.roi || "—")}</td>
      <td class="r" style="white-space:nowrap;">
        <button class="ghost-btn sm btn-scan-fp-row" data-cidx="${idx}" title="用 Firepulse 实时拉取本方案全部材料与产物四平台报价">↻ 核价</button>
        <button class="primary-btn sm btn-load-wb" data-cidx="${idx}">送入工作台 →</button>
        <button class="ghost-btn sm btn-adopt-c" data-rvid="${esc(c.recipe_version_id)}">采纳</button>
      </td>
    </tr>`;
  }).join("");

  tb.querySelectorAll(".btn-load-wb").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation();
    loadCandidateIntoWorkbench(state.candidates[Number(b.dataset.cidx)]);
  }));
  tb.querySelectorAll("tr[data-cidx]").forEach((tr) => tr.addEventListener("click", () => {
    loadCandidateIntoWorkbench(state.candidates[Number(tr.dataset.cidx)]);
  }));
  tb.querySelectorAll(".btn-scan-fp-row").forEach((b) => b.addEventListener("click", async (e) => {
    e.stopPropagation();
    const cand = state.candidates[Number(b.dataset.cidx)];
    const skus = (cand?.sku_ids || []).slice(0, 15);
    if (!skus.length) { toast("本方案暂无可核验 SKU"); return; }
    b.disabled = true;
    b.textContent = "核价中…";
    toast(`正在通过 Firepulse 四平台实时复核本方案 ${skus.length} 款饰品…`, 15000);
    try {
      const r = await postJson("/api/quotes/refresh-firepulse", { sku_ids: skus, max_items: 15 });
      if (r.ok) {
        const divN = (r.divergences || []).length;
        toast(`✔ 已刷新 ${r.skus_refreshed} 款 / ${r.quotes_saved} 条报价${divN ? `（${divN} 款偏差≥5%）` : ""}，正在重算榜单…`);
        await triggerBackwardScan(true);
        loadHomeOverview();
      } else {
        toast(r.error || "核价失败");
      }
    } finally {
      b.disabled = false;
      b.textContent = "↻ 核价";
    }
  }));
  tb.querySelectorAll(".btn-adopt-c").forEach((b) => b.addEventListener("click", async (e) => {
    e.stopPropagation();
    const res = await postJson("/api/orders/adopt", { recipe_version_id: b.dataset.rvid });
    toast(`✔ 已采纳起点配方 (${res.order_id})`);
    loadHomeOverview();
  }));
}

async function loadStagesBundleIntoWorkbench(stages, title, peakCashStr = "") {
  if (!Array.isArray(stages) || !stages.length) return;
  const peakNum = parseFloat(String(peakCashStr || "0").replace(/[^\d.]/g, ""));
  if (Number.isFinite(peakNum) && peakNum > 0 && $("lad-budget-input")) {
    const curB = parseFloat($("lad-budget-input").value || "0");
    if (!curB || peakNum > curB) $("lad-budget-input").value = Math.ceil(peakNum);
  }
  state.stages = stages.map((st, sIdx) => ({
    label: st.label || `L${sIdx + 1}`,
    slots: (st.slots || []).map((sl) => ({
      dict_key: sl.dict_key,
      name: sl.name,
      rarity: sl.rarity,
      collection: sl.collection,
      wear: sl.wear,
      unit_cost: sl.unit_cost,
      platform: sl.platform,
      is_owned: !!sl.is_owned,
      is_carried: !!sl.is_carried,
    })),
    evalData: null,
  }));
  state.checkedSlotIdxs.clear();
  state.lockedTarget = null;
  state.ceilingsByLayer = [];
  const pill = $("lad-lock-pill");
  if (pill) pill.style.display = "none";
  switchView("view-workbench");
  for (let sIdx = 0; sIdx < state.stages.length; sIdx++) {
    state.activeStageIdx = sIdx;
    await evaluateActiveStage();
  }
  state.activeStageIdx = state.stages.length - 1;
  renderWorkbench();
  toast(`✔ 已送入配方工作台：「${title}」（${state.stages.length} 层路径）`);
}

async function loadCandidateIntoWorkbench(cand) {
  if (!cand) return;
  state.selRecipeVersionId = cand.recipe_version_id || "";
  if (Array.isArray(cand.stages) && cand.stages.length) {
    await loadStagesBundleIntoWorkbench(cand.stages, cand.recipe_tag || cand.layer_title || "所选方案", cand.peak_cash || cand.cost);
    return;
  }
  const slots = [];
  for (const m of cand.materials || []) {
    const dk = m.dict_key || (m.sku_id ? m.sku_id.split("|").slice(0, 3).join("|") : "");
    for (let k = 0; k < Number(m.count || 1); k++) {
      slots.push({
        dict_key: dk, name: m.name, rarity: cand.from_rarity || cand.rarity || "保密",
        collection: m.collection || "", wear: m.wear || "0.20",
        unit_cost: m.quote_price || "", platform: "BUFF", is_owned: false,
      });
    }
  }
  state.stages = [{ label: `L1 · ${cand.from_rarity || ""}`, slots, evalData: null }];
  state.activeStageIdx = 0;
  switchView("view-workbench");
  await evaluateActiveStage();
}

function renderInvDiagnostics(rows, label) {
  $("inv-diag-panel").style.display = "block";
  $("inv-diag-sub").textContent = label || "";
  $("inv-diag-tbody").innerHTML = rows.length
    ? rows.map((x, dIdx) => {
        const exN = extractExteriorFromName(x.name);
        const baseN = String(x.name || "").split("(")[0].trim();
        const actCls = x.action === "CRAFT" ? "c-ok" : x.action === "HOLD" ? "c-accent" : "c-warn";
        const canLoad = Array.isArray(x.stages) && x.stages.length > 0;
        return `<tr data-didx="${dIdx}">
          <td>${esc(baseN)} ${exN ? `<span class="${extCls(exN)}" style="font-size:11px;">(${esc(exN)})</span>` : ""}</td>
          <td class="${rarCls(x.rarity)}">${esc(x.rarity)}</td>
          <td class="r mono">${esc(String(x.wear).slice(0, 10))}</td>
          <td class="r mono">${x.direct_sell_net ? "¥" + esc(x.direct_sell_net) : "—"}</td>
          <td class="r mono">${x.craft_sub_value ? "¥" + esc(x.craft_sub_value) : "—"}</td>
          <td class="r mono ${String(x.value_delta || "").startsWith("+") ? "c-ok" : "c-bad"}">${x.value_delta ? fmtSignedYen(x.value_delta) : "—"}</td>
          <td class="${actCls}"><strong>${esc(x.action_zh)}</strong></td>
          <td class="td-wrap">
            <div style="display:flex;justify-content:space-between;align-items:center;gap:6px;flex-wrap:wrap;">
              <span class="muted">${esc(x.best_tag)}</span>
              ${canLoad ? `<button class="ghost-btn sm btn-diag-to-wb" data-didx="${dIdx}">送入工作台 →</button>` : ""}
            </div>
          </td>
        </tr>`;
      }).join("")
    : `<tr><td colspan="8" class="empty-cell">当前暂无已解锁可汰换库存单件</td></tr>`;

  $("inv-diag-tbody").querySelectorAll(".btn-diag-to-wb").forEach((b) => b.addEventListener("click", (e) => {
    e.stopPropagation();
    const item = rows[Number(b.dataset.didx)];
    if (item && item.stages && item.stages.length) {
      loadStagesBundleIntoWorkbench(item.stages, `${item.name} · 库存消耗`, item.topup_cash || "");
    }
  }));
}
$("btn-close-inv-diag").addEventListener("click", () => ($("inv-diag-panel").style.display = "none"));
if ($("bs-budget-max")) {
  $("bs-budget-max").addEventListener("change", () => triggerBackwardScan(false));
}
if ($("bs-max-layers")) $("bs-max-layers").addEventListener("change", () => triggerBackwardScan(false));
if ($("bs-max-colls")) $("bs-max-colls").addEventListener("change", () => triggerBackwardScan(false));
if ($("bs-sort-by")) $("bs-sort-by").addEventListener("change", () => triggerBackwardScan(false));
if ($("bs-buff-only")) $("bs-buff-only").addEventListener("change", () => triggerBackwardScan(false));
$("btn-run-backward").addEventListener("click", () => triggerBackwardScan(false));
$("btn-run-forward").addEventListener("click", () => runScan(buildScannerPayload("batch_forward"), false));
if ($("btn-scan-fp-top")) {
  $("btn-scan-fp-top").addEventListener("click", async () => {
    const btn = $("btn-scan-fp-top");
    const skuSet = new Set();
    state.candidates.slice(0, 3).forEach((c) => (c.sku_ids || []).forEach((s) => skuSet.add(s)));
    const skus = Array.from(skuSet).slice(0, 15);
    if (!skus.length) { toast("请先扫描机会榜"); return; }
    btn.disabled = true;
    const prev = btn.textContent;
    btn.textContent = "↻ 核验中…";
    toast(`正在通过 Firepulse 四平台实时复核榜首 ${skus.length} 款饰品…`, 18000);
    try {
      const r = await postJson("/api/quotes/refresh-firepulse", { sku_ids: skus, max_items: 15 });
      if (r.ok) {
        const divN = (r.divergences || []).length;
        toast(`✔ 已复核 ${r.skus_refreshed} 款${divN ? `（${divN} 款偏差≥5%）` : ""}，正在刷新机会榜…`);
        await triggerBackwardScan(true);
        loadHomeOverview();
      } else {
        toast(r.error || "核验失败");
      }
    } finally {
      btn.disabled = false;
      btn.textContent = prev;
    }
  });
}

// ==================== 4. SteamID 查库存（蒸馏自 CS2OP /inventory St4ck 卡片网格） ====================
function renderRecentSteamBar() {
  const bar = $("steam-recent-bar");
  if (!bar) return;
  if (!state.recentSteamIds.length) { bar.style.display = "none"; return; }
  bar.style.display = "flex";
  bar.innerHTML = `<span>最近查询:</span>` + state.recentSteamIds.map((sid) => `<button class="ghost-btn sm btn-rs" data-sid="${esc(sid)}">${esc(sid)}</button>`).join("");
  bar.querySelectorAll(".btn-rs").forEach((b) => b.addEventListener("click", () => {
    $("steam-id-input").value = b.dataset.sid;
    $("btn-steam-lookup").click();
  }));
}
renderRecentSteamBar();

$("btn-steam-go-buff").addEventListener("click", () => switchView("view-inventory"));
$("btn-steam-lookup").addEventListener("click", async () => {
  const raw = $("steam-id-input").value.trim();
  const basis = $("steam-basis-sel").value;
  if (!raw) { toast("请输入 SteamID64 或主页链接"); return; }
  toast("正在查询 Steam 官方公开库存（含 10 分钟缓存防限流）...");
  try {
    const res = await postJson("/api/inventory/steam-lookup", { steam_input: raw, basis });
    if (!res.ok) {
      $("steam-kpi-grid").style.display = "none";
      $("steam-grid-wrap").innerHTML = `<div class="empty-cell" style="grid-column:1/-1;color:var(--warn);">${esc(res.error || "查询失败")}<div style="margin-top:8px;"><button class="ghost-btn sm" data-goto="view-inventory">切到已登录 BUFF 个人库存（不受 Steam 限流影响）</button></div></div>`;
      toast(res.error || "查询失败");
      return;
    }
    state.recentSteamIds = [res.steamid64, ...state.recentSteamIds.filter((x) => x !== res.steamid64)].slice(0, 6);
    localStorage.setItem("forge_recent_steam", JSON.stringify(state.recentSteamIds));
    renderRecentSteamBar();

    const kpi = $("steam-kpi-grid");
    kpi.style.display = "grid";
    kpi.innerHTML = `
      <div class="skpi-box"><div class="skpi-k">总件数 (${esc(res.steamid64)})</div><div class="skpi-v mono">${res.total_items}</div><div class="skpi-s mono">${esc(res.basis)} ¥${esc(res.total_value)} · 共 ${res.total_unique} 种</div></div>
      <div class="skpi-box"><div class="skpi-k">黄盾/CD 或不可交易</div><div class="skpi-v mono c-warn">${res.locked_or_untradable_count}</div><div class="skpi-s">公开接口不含本人隐藏保护期</div></div>
      <div class="skpi-box"><div class="skpi-k">公开可交易</div><div class="skpi-v mono c-ok">${res.tradable_count}</div><div class="skpi-s">${res.from_cache ? "命中本地 10 分钟缓存" : "Steam 实时拉取"}</div></div>
    `;

    $("steam-grid-wrap").innerHTML = (res.items || []).map((it, i) => {
      const ex = extractExteriorFromName(it.name);
      return `<div class="st-card" style="border-top-color:${rarityTopColor(it.rarity)};">
        <div class="st-card-img">
          ${it.icon_url ? `<img src="${esc(it.icon_url)}" loading="lazy" alt="" />` : `<span class="muted">CS2</span>`}
          ${it.count > 1 ? `<span class="st-qty mono">×${it.count}</span>` : ""}
        </div>
        <div class="st-name item-link" data-key="${esc(it.sku_id || it.name)}" title="${esc(it.name)}">${esc(it.name.split("(")[0].trim())}</div>
        <div class="st-meta">
          <span class="${extCls(ex)}">${esc(ex || "—")}</span>
          <span class="${rarCls(it.rarity)}">${esc(it.rarity || "")}</span>
        </div>
        <div class="st-meta">
          <span class="st-price mono">¥${esc(it.subtotal)}</span>
          ${it.eligible_for_tradeup ? `<button class="ghost-btn sm btn-steam-wb" data-i="${i}">+入炉</button>` : `<span class="muted" style="font-size:10px;">不可入炉</span>`}
        </div>
      </div>`;
    }).join("") || `<div class="empty-cell" style="grid-column:1/-1;">公开库存为空</div>`;

    $("steam-grid-wrap").querySelectorAll(".btn-steam-wb").forEach((b) => b.addEventListener("click", () => {
      const it = res.items[Number(b.dataset.i)];
      curStage().slots.push({
        dict_key: it.dict_key, name: it.name, rarity: it.rarity, collection: it.collection,
        wear: "0.20", unit_cost: it.unit_price || "", platform: res.basis, is_owned: false,
      });
      switchView("view-workbench");
      evaluateActiveStage();
    }));
  } catch (err) { toast(err.message); }
});

// ==================== 5. 库存监控（个人库存 + 7 天解禁日历 + 大商快照表） ====================
async function renderUnlockCalendarInto(rowId, subId) {
  const row = $(rowId);
  if (!row) return;
  try {
    const d = await getJson("/api/intel/unlock-calendar?days=8");
    if (subId && $(subId)) $(subId).textContent = `未来 8 天解禁共 ${d.total_upcoming || 0} 件`;
    row.innerHTML = (d.days || []).map((b) => `<div class="ud-cell ${b.count > 0 ? "has-lock" : ""}"><div>${esc(b.label)}</div><div class="mono">${b.count > 0 ? b.count + "件" : "—"}</div></div>`).join("");
  } catch (_) {}
}

async function loadInventory() {
  renderUnlockCalendarInto("unlock-days-row", "unlock-cal-sub");
  const acc = $("inv-account-filter").value;
  const data = await getJson(`/api/inventory?account=${encodeURIComponent(acc)}`);
  state.inventory = data.items || [];
  state.accounts = data.accounts || [];
  $("inv-account-filter").innerHTML = `<option value="">全部账号 (${state.accounts.length})</option>` + state.accounts.map((a) => `<option value="${esc(a)}">${esc(a)}</option>`).join("");
  if (state.accounts.includes(acc)) $("inv-account-filter").value = acc;

  $("inv-tbody").innerHTML = state.inventory.map((it) => {
    const stCls = it.status_zh === "可交易" ? "c-ok" : it.status_zh === "保护期中" ? "c-warn" : it.status_zh === "不可交易" ? "c-bad" : it.status_zh === "已绑定采购单" ? "c-accent" : "muted";
    const exName = it.exterior || extractExteriorFromName(it.name);
    return `<tr>
      <td class="mono">${esc(it.account_id)}</td>
      <td><span class="item-link" data-key="${esc(it.sku_id || it.name)}">${esc(it.name.split("(")[0].trim())}</span> ${exName ? `<span class="${extCls(exName)}" style="font-size:11px;">(${esc(exName)})</span>` : ""} ${it.rarity ? `<span class="${rarCls(it.rarity)}" style="font-size:10.5px;">${esc(it.rarity)}</span>` : ""}</td>
      <td class="r mono">${esc(it.wear)}</td>
      <td class="r"><input class="inline-cost-input mono" data-aid="${esc(it.asset_id)}" data-acc="${esc(it.account_id)}" value="${esc(it.acquired_cost ?? "")}" placeholder="最低价" /></td>
      <td class="mono muted">${esc(it.observed_at)}</td>
      <td>${it.order_id ? `<span class="order-link mono" data-oid="${esc(it.order_id)}">${esc(it.order_id)}</span>` : "—"}</td>
      <td class="${stCls}">${esc(it.status_zh)}</td>
      <td class="mono muted">${esc(it.limit)}</td>
    </tr>`;
  }).join("");

  $("inv-tbody").querySelectorAll(".inline-cost-input").forEach((inp) => inp.addEventListener("change", async () => {
    const r = await postJson("/api/inventory/update-cost", { asset_id: inp.dataset.aid, account_id: inp.dataset.acc, cost: inp.value.trim() });
    if (r.ok) toast(`✔ 已更新 #${inp.dataset.aid.slice(-6)} 到货价 ¥${r.cost || "空"}`);
  }));
}
$("inv-account-filter").addEventListener("change", loadInventory);
$("inv-mode-personal").addEventListener("click", () => {
  $("inv-mode-personal").classList.add("active"); $("inv-mode-whale").classList.remove("active");
  $("inv-personal-wrap").style.display = "block"; $("inv-whale-wrap").style.display = "none";
});
$("inv-mode-whale").addEventListener("click", async () => {
  $("inv-mode-whale").classList.add("active"); $("inv-mode-personal").classList.remove("active");
  $("inv-personal-wrap").style.display = "none"; $("inv-whale-wrap").style.display = "block";
  const d = await getJson("/api/inventory/whale");
  $("whale-tbody").innerHTML = (d.items || []).length
    ? d.items.map((x) => `<tr><td>${esc(x.whale_label || x.whale_id)}</td><td>${esc(x.full_name)}</td><td class="r mono">${esc(x.paint_wear_decimal || "—")}</td><td class="r mono">${x.estimated_unit_price ? "¥" + esc(x.estimated_unit_price) : "—"}</td><td>${esc(x.change_type)}</td><td class="mono muted">${esc((x.observed_at || "").slice(0, 16))}</td></tr>`).join("")
    : `<tr><td colspan="6" class="empty-cell">大商快照契约已就绪（POST /api/inventory/whale/import）</td></tr>`;
});
$("btn-buff-login").addEventListener("click", async () => {
  const r = await postJson("/api/inventory/buff/login", {});
  toast(r.message || r.error || "已启动 BUFF 中文登录窗口");
});
$("btn-buff-sync").addEventListener("click", async () => {
  toast("正在同步 BUFF 个人库存...");
  const r = await postJson("/api/inventory/buff/sync", { account_id: "buff_personal" });
  toast(r.ok ? `✔ 已同步 ${r.items_fetched} 件 BUFF 真实库存` : (r.error || "同步失败"));
  if (r.ok) { loadInventory(); loadHomeOverview(); }
});
$("btn-import-json").addEventListener("click", () => {
  openModal("导入库存 JSON", `<textarea id="json-imp-box" style="width:100%;height:140px;font-family:var(--mono);padding:8px;"></textarea><button class="primary-btn" id="btn-json-imp-go" style="margin-top:8px;">导入</button>`);
  $("btn-json-imp-go").addEventListener("click", async () => {
    const r = await postJson("/api/inventory/import-json", JSON.parse($("json-imp-box").value || "{}"));
    toast(r.ok ? "✔ 导入成功" : (r.error || "失败"));
    closeModal(); loadInventory();
  });
});
$("btn-add-inv").addEventListener("click", () => toast("请通过「同步 BUFF 个人库存」或「导入 JSON」录入真实单件"));

// ==================== 6. 可折叠决策分析（已合并进工作台与采购清单） ====================
function syncTargetExtColor() {
  const sel = $("bs-target-ext");
  if (!sel) return;
  sel.style.color = EXT_HEX_MAP[sel.value] || "";
  sel.style.fontWeight = sel.value ? "600" : "";
}
if ($("bs-target-ext")) {
  $("bs-target-ext").addEventListener("change", syncTargetExtColor);
  syncTargetExtColor();
}

async function loadAnalysisInto(bodyId, badgeId, rvid, autoEnriched = false) {
  const body = $(bodyId);
  const badge = $(badgeId);
  if (!body) return;
  if (!rvid) {
    if (badge) badge.textContent = "未选中配方";
    body.innerHTML = `<div class="empty-cell">请先填满一组 10/5 件配方或选中一条采购单。</div>`;
    return;
  }
  if (badge) badge.textContent = autoEnriched ? "补拉完成，计算中…" : "计算中…";
  try {
    const d = await getJson(`/api/planner/recipe-analysis?recipe_version_id=${encodeURIComponent(rvid)}`);
    if (!d.ok) {
      if (badge) badge.textContent = "暂无数据";
      body.innerHTML = `<div class="empty-cell">${esc(d.error || "暂无可分析数据")}</div>`;
      return;
    }
    const s = d.sourcing || {};
    const missingAny = (s.rows || s.comparison || []).some((x) => (x.label === "C5" || x.label === "ECO" || x.plan === "C5" || x.plan === "ECO") && (!x.total_cost || x.total_cost === "—"));
    if (missingAny && !autoEnriched) {
      if (badge) badge.textContent = "自动补位 C5/ECO 报价中…";
      body.innerHTML = `<div class="empty-cell">检测到 C5/ECO 报价缺失，正在自动按需补位后展示…</div>`;
      try {
        await postJson("/api/quotes/enrich-c5-eco", { recipe_version_id: rvid, max_items: 12 });
      } catch (_) {
        // 补位失败不阻塞主分析渲染，仍继续展示已有 BUFF/UU 数据
      }
      return loadAnalysisInto(bodyId, badgeId, rvid, true);
    }
    const w = d.wear_chain || {};
    const st = d.stress || {};
    if (badge) badge.textContent = `${d.recipe_version_id} · 回撤临界 ${st.breakeven_drawdown_pct || "—"}`;
    const fmtMoney = (v) => (v === null || v === undefined || v === "" || v === "—" ? "—" : "¥" + esc(v));
    const srcRows = (s.rows || s.comparison || []).map((x) => {
      const pStr = String(x.expected_profit ?? "—");
      const pCls = pStr === "—" ? "muted" : pStr.startsWith("-") ? "c-bad" : "c-ok";
      const lbl = x.label || x.plan || "";
      const det = x.allocation || x.detail || "";
      return `<tr><td><strong>${esc(lbl)}</strong></td><td class="r mono">${fmtMoney(x.total_cost)}</td><td class="r mono">${fmtMoney(x.cash_cost)}</td><td class="r mono ${pCls}">${fmtMoney(x.expected_profit)}</td><td class="muted td-wrap">${esc(det)}</td></tr>`;
    }).join("") || `<tr><td colspan="5" class="empty-cell">暂无跨平台采购对比数据</td></tr>`;
    const bidRows = (w.bids || []).map((b) => `<tr><td>${esc(b.label)} (${esc(b.platform)})</td><td class="r mono">${esc(String(b.exact_wear).slice(0, 8))}</td><td class="r mono">¥${esc(b.current_price)}</td><td class="r mono">¥${esc(b.max_acceptable_bid)}</td><td class="r mono">${esc(b.final_wear)} (${esc(b.final_exterior)})</td><td class="${b.decision === "优先" ? "c-ok" : b.decision === "备选" ? "c-warn" : "c-bad"}">${esc(b.decision)}</td></tr>`).join("") || `<tr><td colspan="6" class="empty-cell">暂无磨损反推数据</td></tr>`;
    const scRows = (st.scenarios || []).map((sc) => `<tr><td>${esc(sc.name)}</td><td class="r mono">¥${esc(sc.payout)}</td><td class="r mono ${String(sc.profit).startsWith("+") ? "c-ok" : "c-bad"}">¥${esc(sc.profit)}</td><td class="r mono">${esc(sc.lockup_days)} 天</td><td class="r mono">${esc(sc.annual_roi)}</td></tr>`).join("");
    body.innerHTML = `
      <div class="an-sub-head">
        <div><strong>${esc(d.recipe_title || d.recipe_version_id)}</strong> <span class="mono muted" style="margin-left:6px;">${s.expected_payout ? `期望净回款 ¥${esc(s.expected_payout)} · 较最优单平台省 ¥${esc(s.savings_vs_best_single || "0.00")}` : ""}</span></div>
        <button class="ghost-btn sm btn-inline-enrich" data-rvid="${esc(rvid)}" data-body="${esc(bodyId)}" data-badge="${esc(badgeId)}">↻ 重新补拉 C5/ECO</button>
      </div>
      <div>
        <div class="an-sec-title">四平台单平台 vs 跨平台最优混合采购</div>
        <div class="an-table-box table-wrap"><table><thead><tr><th>方案</th><th class="r">总成本</th><th class="r">现金支出</th><th class="r">期望净利</th><th>说明</th></tr></thead><tbody>${srcRows}</tbody></table></div>
      </div>
      <div>
        <div class="an-sec-title">目标外观卡线磨损上限（基于基准磨损公式） ${w.critical_wear ? `<span class="mono muted">（待选件需 &lt; ${esc(w.critical_wear)}）</span>` : ""}</div>
        <div class="muted" style="font-size:11.5px;margin-bottom:5px;">基准公式：产物磨损 = 产物区间下限 + (全部投入平均归一化磨损) × 产物磨损跨度${w.explanation ? ` · ${esc(w.explanation)}` : ""}</div>
        <div class="an-table-box table-wrap"><table><thead><tr><th>对照档位</th><th class="r">投入磨损</th><th class="r">当前参考价</th><th class="r">盈亏平衡上限</th><th class="r">对应产物磨损</th><th>建议</th></tr></thead><tbody>${bidRows}</tbody></table></div>
      </div>
      <div>
        <div class="an-sec-title">5 情景压力测试与回撤临界点 <span class="mono muted">（锁仓 ${esc(st.expected_lockup_days || "—")} 天 · 盈亏平衡回撤 ${esc(st.breakeven_drawdown_pct || "—")}）</span></div>
        <div class="an-table-box table-wrap"><table><thead><tr><th>情景</th><th class="r">期望净回款</th><th class="r">期望净利</th><th class="r">锁仓天数</th><th class="r">年化周转率</th></tr></thead><tbody>${scRows}</tbody></table></div>
      </div>`;
    body.querySelectorAll(".btn-inline-enrich").forEach((btn) => btn.addEventListener("click", async () => {
      btn.disabled = true;
      btn.textContent = "补拉中…";
      toast("正在按需补拉本配方 C5/ECO 报价…", 10000);
      try {
        const r = await postJson("/api/quotes/enrich-c5-eco", { recipe_version_id: btn.dataset.rvid, max_items: 12 });
        toast(r.ok ? `✔ C5 更新 ${r.c5_updated} · ECO 更新 ${r.eco_updated}` : (r.error || "失败"));
        await loadAnalysisInto(btn.dataset.body, btn.dataset.badge, btn.dataset.rvid);
      } finally {
        btn.disabled = false;
      }
    }));
  } catch (err) {
    if (badge) badge.textContent = "加载失败";
    body.innerHTML = `<div class="empty-cell">${esc(err.message)}</div>`;
  }
}

if ($("wb-analysis-details")) {
  $("wb-analysis-details").addEventListener("toggle", (e) => {
    if (e.target.open) loadAnalysisInto("wb-an-body", "wb-an-badge", state.selRecipeVersionId);
  });
}
if ($("ord-analysis-details")) {
  $("ord-analysis-details").addEventListener("toggle", (e) => {
    if (e.target.open) {
      const o = state.orders.find((x) => x.order_id === state.selOrderId);
      loadAnalysisInto("ord-an-body", "ord-an-badge", o ? o.recipe_version_id : "");
    }
  });
}

// ==================== 7. 采购清单与 5 阶段闭环执行控制台 ====================
async function loadOrders() {
  const d = await getJson("/api/orders");
  state.orders = d.orders || [];
  $("sb-cnt-ord").textContent = state.orders.length || "";
  if (!state.selOrderId && state.orders.length) state.selOrderId = state.orders[0].order_id;
  if (state.selOrderId && !state.orders.some((o) => o.order_id === state.selOrderId)) state.selOrderId = state.orders[0]?.order_id || null;

  $("ord-tbody").innerHTML = state.orders.length
    ? state.orders.map((o) => `<tr class="${o.order_id === state.selOrderId ? "active" : ""}" data-oid="${esc(o.order_id)}">
      <td><input type="checkbox" class="ord-chk" data-oid="${esc(o.order_id)}" ${state.checkedOrderIds.has(o.order_id) ? "checked" : ""} /></td>
      <td class="mono">${esc(o.recipe_ts)}</td><td>${esc(o.rarity)}</td><td class="mono">${esc(o.pairing)}</td>
      <td class="r mono">¥${esc(o.cost || "—")}</td><td class="r mono">${esc(o.multiple || "—")}</td>
      <td class="r mono">${esc(o.breakeven || "—")}</td><td class="r mono">${esc(o.roi || "—")}</td>
      <td class="mono">${o.bound_count}/${o.total_required_slots || 10} · ${esc(o.status)}</td>
      <td class="r"><button class="ghost-btn sm btn-ord-open" data-oid="${esc(o.order_id)}">管理</button></td>
    </tr>`).join("")
    : `<tr><td colspan="10" class="empty-cell">尚未采纳任何配方 — 去「配方工作台」或「机会榜」采纳一份配方</td></tr>`;

  $("ord-tbody").querySelectorAll(".ord-chk").forEach((c) => c.addEventListener("click", (e) => {
    e.stopPropagation();
    c.checked ? state.checkedOrderIds.add(c.dataset.oid) : state.checkedOrderIds.delete(c.dataset.oid);
  }));
  $("ord-tbody").querySelectorAll("tr[data-oid]").forEach((tr) => tr.addEventListener("click", () => {
    state.selOrderId = tr.dataset.oid;
    renderSelectedOrder();
  }));
  renderSelectedOrder();
}
$("ord-check-all").addEventListener("change", (e) => {
  state.checkedOrderIds.clear();
  if (e.target.checked) state.orders.forEach((o) => state.checkedOrderIds.add(o.order_id));
  loadOrders();
});
$("btn-batch-del-orders").addEventListener("click", async () => {
  const ids = Array.from(state.checkedOrderIds);
  if (!ids.length) { toast("请先勾选要删除的采购单"); return; }
  await postJson("/api/orders/batch-delete", { order_ids: ids });
  state.checkedOrderIds.clear(); $("ord-check-all").checked = false;
  toast(`✔ 已删除 ${ids.length} 条采购单`);
  loadOrders(); loadHomeOverview();
});

async function renderSelectedOrder() {
  const o = state.orders.find((x) => x.order_id === state.selOrderId);
  if (!o) { $("ord-exec-panel").style.display = "none"; $("ord-detail-grid").style.display = "none"; return; }
  $("ord-exec-panel").style.display = "block";
  $("ord-detail-grid").style.display = "flex";
  $("ord-mat-ts").textContent = `${o.recipe_ts} · ${o.bound_count}/${o.total_required_slots || 10}`;

  $("ord-mat-tbody").innerHTML = (o.exact_slots || []).map((sl) => `<tr>
    <td class="mono">#${sl.slot_no}</td><td>${esc(sl.name)}</td><td class="r mono muted">≤${esc(sl.target_wear)}</td>
    <td class="r mono ${sl.exact_wear ? "c-ok" : "c-warn"}">${esc(sl.exact_wear || "待绑定")}</td>
    <td>${sl.bound_asset_id ? `<button class="ghost-btn sm btn-ub" data-aid="${esc(sl.bound_asset_id)}">解绑 #${esc(sl.bound_asset_id.slice(-5))}</button>` : `<span class="muted">待购入</span>`}</td>
  </tr>`).join("");
  $("ord-mat-tbody").querySelectorAll(".btn-ub").forEach((b) => b.addEventListener("click", async () => {
    await postJson("/api/orders/unbind-asset", { order_id: o.order_id, asset_id: b.dataset.aid });
    loadOrders();
  }));
  $("ord-out-tbody").innerHTML = (o.outcomes || []).map((ot) => `<tr><td>${esc(ot.name)}</td><td class="r mono">${esc(ot.wear)}</td><td class="r mono">${esc(ot.probability_pct)}</td><td class="r mono">${ot.net_payout ? "¥" + esc(ot.net_payout) : "—"}</td><td class="mono c-accent td-wrap">${esc(ot.rec_summary || "—")}</td></tr>`).join("");
  const ordAn = $("ord-analysis-details");
  if (ordAn && ordAn.open) {
    loadAnalysisInto("ord-an-body", "ord-an-badge", o.recipe_version_id || "");
  }

  const ex = await getJson(`/api/orders/execution?order_id=${encodeURIComponent(o.order_id)}`);
  const st = ex.execution || { stage: "FROZEN" };
  const curIdx = Math.max(0, EXEC_STAGES.findIndex((s) => s[0] === st.stage));
  $("exec-stage-badge").textContent = st.stage;
  $("exec-pipeline-bar").innerHTML = EXEC_STAGES.map(([code, t, sub], i) => `<div class="ep-step ${i < curIdx ? "done" : i === curIdx ? "curr" : ""}"><span>${esc(t)}</span><span class="ep-sub">${esc(code === "CRAFTED" && st.actual_outcome_name ? st.actual_outcome_name : sub)}</span></div>`).join("");
  const locked = ex.locked_listings || [];
  $("exec-locked-tbody").innerHTML = locked.length
    ? locked.map((r) => `<tr><td class="mono">#${r.slot_no}</td><td>${esc(r.sku_id)}</td><td class="r mono c-ok">${esc(r.exact_wear)}</td><td class="mono muted">${esc((r.sell_order_id || "").slice(0, 16))}</td><td class="r mono">¥${esc(r.listing_price)}</td><td class="${r.watch_status === "FOLLOWED" ? "c-ok" : r.watch_status === "FAILED" ? "c-bad" : "c-warn"}">${esc(r.watch_status)}</td><td class="r"><button class="ghost-btn sm btn-ul" data-slot="${r.slot_no}">解锁</button></td></tr>`).join("")
    : `<tr><td colspan="7" class="empty-cell">尚未锁定单件 — 点「扫 BUFF 实时挂单锁单」抓取精确 16 位磨损挂单</td></tr>`;
  $("exec-locked-tbody").querySelectorAll(".btn-ul").forEach((b) => b.addEventListener("click", async () => {
    await postJson("/api/orders/unlock-listing", { order_id: o.order_id, slot_no: Number(b.dataset.slot) });
    renderSelectedOrder();
  }));
}

$("btn-auto-bind-slots").addEventListener("click", async () => {
  if (!state.selOrderId) return;
  const r = await postJson("/api/orders/auto-bind", { order_id: state.selOrderId });
  toast(r.ok ? `✔ 已自动配齐 ${r.bound || 0} 件库存精确磨损单件` : (r.error || "配齐失败"));
  loadOrders();
});

async function openBuffScanModal(o, sl) {
  const maxDefault = sl.target_wear && sl.target_wear !== "—" ? sl.target_wear : "";
  openModal(
    `BUFF 筛选并锁定单件 · ${sl.name}`,
    `<div style="display:flex;gap:6px;flex-wrap:wrap;align-items:center;margin-bottom:10px;">
      <label class="muted" style="font-size:11px;">磨损下限</label>
      <input id="bf-min-wear" class="input-ctl mono" placeholder="如 0.07" style="width:86px;" />
      <label class="muted" style="font-size:11px;">磨损上限</label>
      <input id="bf-max-wear" class="input-ctl mono" value="${esc(maxDefault)}" placeholder="如 0.09" style="width:86px;" />
      <label class="muted" style="font-size:11px;">排序</label>
      <select id="bf-sort-by" class="input-ctl">
        <option value="paintwear.asc" selected>磨损从低到高</option>
        <option value="price.asc">价格从低到高</option>
        <option value="price.desc">价格从高到低</option>
        <option value="paintwear.desc">磨损从高到低</option>
        <option value="created.desc">最新上架</option>
        <option value="default">默认</option>
      </select>
      <button class="primary-btn sm" id="bf-do-scan">筛选挂单</button>
    </div>
    <div id="bf-scan-results" class="muted" style="font-size:12px;">调整磨损区间与排序后点击「筛选挂单」（会直接传给 BUFF 官方接口过滤）。</div>`
  );
  const runBuffQuery = async () => {
    const box = $("bf-scan-results");
    if (!box) return;
    box.textContent = "正在通过 Playwright 读取 BUFF 挂单…";
    const res = await postJson("/api/orders/fetch-buff-listings", {
      sku_id: sl.sku_id,
      min_wear: $("bf-min-wear").value.trim(),
      max_wear: $("bf-max-wear").value.trim(),
      sort_by: $("bf-sort-by").value,
      limit: 18,
    });
    if (!res.ok) { box.innerHTML = `<span class="c-bad">${esc(res.error || "抓取失败")}</span>`; return; }
    const items = res.listings || [];
    if (!items.length) { box.textContent = "该磨损区间内暂无符合条件的在售单件，可放宽上限重试。"; return; }
    box.innerHTML = `<div class="muted" style="margin-bottom:6px;font-size:11px;">匹配在售共 ${res.total_on_sale} 件，显示前 ${items.length} 件（全精度原始磨损）：</div>
      <table><thead><tr><th>全精度磨损</th><th class="r">挂单价</th><th>模板</th><th>状态</th><th class="r">锁定</th></tr></thead>
      <tbody>${items.map((it, i) => `<tr><td class="mono c-ok">${esc(it.exact_wear)}</td><td class="r mono">¥${esc(it.price)}</td><td class="mono">${esc(it.paint_seed ?? "—")}</td><td>${it.bookmarked ? `<span class="c-ok">已关注</span>` : "未关注"}</td><td class="r"><button class="primary-btn sm btn-lk" data-i="${i}">锁定</button></td></tr>`).join("")}</tbody></table>`;
    box.querySelectorAll(".btn-lk").forEach((b) => b.addEventListener("click", async () => {
      const it = items[Number(b.dataset.i)];
      await postJson("/api/orders/lock-listing", {
        order_id: o.order_id, slot_no: sl.slot_no, sku_id: sl.sku_id, dict_key: sl.dict_key,
        goods_id: it.goods_id, sell_order_id: it.sell_order_id, asset_id: it.asset_id,
        seller_user_id: it.seller_user_id, exact_wear: it.exact_wear, paint_seed: it.paint_seed,
        listing_price: it.price, bookmarked: it.bookmarked, target_wear_max: $("bf-max-wear").value.trim() || sl.target_wear,
      });
      toast(`✔ 已锁定槽位 #${sl.slot_no} (${it.exact_wear})`);
      renderSelectedOrder();
    }));
  };
  $("bf-do-scan").addEventListener("click", runBuffQuery);
  runBuffQuery();
}

$("btn-scan-buff-for-order").addEventListener("click", () => {
  const o = state.orders.find((x) => x.order_id === state.selOrderId);
  if (!o) return;
  const sl = (o.exact_slots || []).find((s) => !s.bound_asset_id) || (o.exact_slots || [])[0];
  if (!sl) return;
  openBuffScanModal(o, sl);
});

$("btn-exec-follow-all").addEventListener("click", async () => {
  if (!state.selOrderId) return;
  toast("正在打开 BUFF 定位锁定单件并点击心形关注…", 10000);
  const r = await postJson("/api/orders/follow-locked", { order_id: state.selOrderId });
  if (r.ok && r.followed_count > 0) {
    toast(`✔ 已确认关注 ${r.followed_count} 件，请打开 BUFF App「我的关注」结算`, 6500);
  } else {
    const firstErr = (r.results || []).find((x) => !x.ok)?.error;
    toast(`⚠ ${r.error || firstErr || "未成功关注任何单件，请检查筛选区间或登录态"}`, 7000);
  }
  renderSelectedOrder();
});
$("btn-exec-open-buff").addEventListener("click", async () => {
  const r = await postJson("/api/orders/open-buff-page", { url: "https://buff.163.com/market/steam_inventory?game=csgo" });
  toast(r.message || r.error || "已打开");
});
$("btn-exec-cooldown-review").addEventListener("click", async () => {
  openModal(
    "冷却结束复盘 · 读库存判定「续合」还是「抛出」",
    `<div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:8px;">
      <span class="muted" style="font-size:11.5px;">读取当前已解锁可交易库存，对照最新四平台行情给出处理建议</span>
      <button class="ghost-btn sm" id="cd-sync-buff">↻ 先同步 BUFF 库存</button>
    </div>
    <div id="cd-review-body" class="muted" style="font-size:12px;">正在分析已解锁库存…</div>`
  );
  const runReview = async () => {
    const body = $("cd-review-body");
    if (!body) return;
    body.textContent = "正在对照四平台行情评估每件已解锁材料…";
    const res = await postJson("/api/planner/search", { direction: "batch_forward", top_k: 20 });
    const rows = res.asset_diagnostics || [];
    if (!res.ok || !rows.length) {
      body.innerHTML = `<div class="empty-cell">${esc(res.error || "当前暂无已解锁可汰换库存单件")}</div>`;
      return;
    }
    body.innerHTML = `<div class="table-wrap"><table>
      <thead><tr><th>库存单件</th><th class="r">精确磨损</th><th class="r">直卖净收</th><th class="r">续合替代值</th><th class="r">差值</th><th>建议</th></tr></thead>
      <tbody>${rows.map((x) => {
        const baseN = String(x.name || "").split("(")[0].trim();
        const exN = extractExteriorFromName(x.name);
        const isCraft = x.action === "CRAFT";
        return `<tr>
          <td><span class="${rarCls(x.rarity)}">${esc(baseN)}</span> ${exN ? `<span class="${extCls(exN)}" style="font-size:11px;">(${esc(exN)})</span>` : ""}</td>
          <td class="r mono">${esc(String(x.wear).slice(0, 10))}</td>
          <td class="r mono">${x.direct_sell_net ? "¥" + esc(x.direct_sell_net) : "—"} <span class="muted">${esc(x.sell_platform || "")}</span></td>
          <td class="r mono">${x.craft_sub_value ? "¥" + esc(x.craft_sub_value) : "—"}</td>
          <td class="r mono ${String(x.value_delta || "").startsWith("+") ? "c-ok" : "c-bad"}">${x.value_delta ? fmtSignedYen(x.value_delta) : "—"}</td>
          <td class="${isCraft ? "c-ok" : "c-warn"}"><strong>${isCraft ? "建议续合" : "建议抛出"}</strong></td>
        </tr>`;
      }).join("")}</tbody></table></div>`;
  };
  $("cd-sync-buff").addEventListener("click", async () => {
    const b = $("cd-sync-buff");
    b.disabled = true; b.textContent = "同步中…";
    try {
      const sr = await postJson("/api/inventory/buff/sync", {});
      toast(sr.ok ? `✔ 已同步最新库存（${sr.count || 0} 件）` : (sr.error || "同步失败"));
      await runReview();
    } finally { b.disabled = false; b.textContent = "↻ 先同步 BUFF 库存"; }
  });
  runReview();
});
$("btn-exec-mark-sold").addEventListener("click", () => {
  if (!state.selOrderId) return;
  openModal("登记售出结盈", `<div style="display:flex;flex-direction:column;gap:8px;"><input id="ms-net" class="input-ctl mono" placeholder="实收净回款(¥)" /><input id="ms-note" class="input-ctl" placeholder="备注" /><button class="primary-btn" id="ms-go">确认结盈</button></div>`);
  $("ms-go").addEventListener("click", async () => {
    await postJson("/api/orders/mark-sold", { order_id: state.selOrderId, actual_sell_net: $("ms-net").value.trim(), notes: $("ms-note").value.trim() });
    closeModal(); toast("✔ 已完成闭环归档"); renderSelectedOrder();
  });
});

// ==================== Boot ====================
(async function boot() {
  await initCollections();
  await loadHomeOverview();
  renderWorkbench();
  triggerBackwardScan(true);
})();
