let chart, payload, chartRange = "all", runsExpanded = false;
const RUN_PREVIEW = 5;
const fmt = (n, d = 2) => Number(n).toLocaleString("en-US", { minimumFractionDigits: d, maximumFractionDigits: d });
const ts = ms => ms ? new Date(ms).toLocaleString("zh-CN", { hour12: false }) : "–";
const b64d = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
const esc = s => String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
const hex = buf => [...new Uint8Array(buf)].map(b => b.toString(16).padStart(2, "0")).join("");
const displayCcy = c => (c === "UST" ? "USDT" : c);

function enrichDaily(rows) {
  // Prefer published net/gross/fee; else estimate 15% platform fee from 实领
  return (rows || []).map(r => {
    const net = Number(r.net != null ? r.net : r.amount) || 0;
    let gross = r.gross, fee = r.fee, est = !!r.fee_estimated;
    if (gross == null || fee == null) {
      gross = net / 0.85;
      fee = gross - net;
      est = true;
    }
    return { date: r.date, net, gross: Number(gross), fee: Number(fee), fee_estimated: est, amount: net };
  });
}
function windowMeta(daily) {
  const rows = enrichDaily(daily);
  const net = rows.reduce((s, r) => s + r.net, 0);
  const gross = rows.reduce((s, r) => s + r.gross, 0);
  const fee = rows.reduce((s, r) => s + r.fee, 0);
  return { rows, net, gross, fee, days: rows.length, estimated: rows.some(r => r.fee_estimated) };
}
let lastEarnSeries = [];
function downloadEarnCsv() {
  const rows = lastEarnSeries || [];
  if (!rows.length) { alert("暂无收益明细可下载"); return; }
  const lines = ["日期,实领收益,账面收益,服务费,费用是否估算"];
  for (const r of rows) {
    lines.push([r.date, r.net, r.gross, r.fee, r.fee_estimated ? "是" : "否"].join(","));
  }
  const blob = new Blob(["\ufeff" + lines.join("\n")], { type: "text/csv;charset=utf-8" });
  const a = document.createElement("a");
  a.href = URL.createObjectURL(blob);
  a.download = "绿叶放贷-每日收益.csv";
  a.click();
  URL.revokeObjectURL(a.href);
}

function daysLeft(ms) {
  if (!ms) return null;
  const d = (ms - Date.now()) / 86400000;
  if (d < 0) return "已到期";
  if (d < 1) return "不到 1 天";
  return `约 ${Math.ceil(d)} 天`;
}
function fmtAmt(n) {
  const x = Number(n) || 0;
  if (x > 0 && x < 0.01) return fmt(x, 4);
  return fmt(x, 2);
}
function idleCopy(available) {
  if (available <= 0) return { count: "无余额", amt: "0.00", tip: null };
  if (available < 0.01) return { count: "少量闲置", amt: fmt(available, 4), tip: "不足最小挂单" };
  return { count: "可挂出", amt: fmt(available, 2), tip: null };
}

function setView(name) {
  for (const id of ["overview", "detail", "settings"])
    document.getElementById("view-" + id).hidden = id !== name;
  document.querySelectorAll(".nav button").forEach(btn => btn.classList.toggle("on", btn.dataset.view === name));
  if (name === "settings" && sessionStorage.getItem("cfgUnlocked") === "1") revealSettings();
  if (name === "overview" && chart) setTimeout(() => { try { chart.resize(); } catch (_) {} }, 0);
}

async function refresh(fromButton) {
  const err = document.getElementById("error");
  const btn = document.getElementById("refreshBtn");
  if (btn && fromButton) {
    btn.classList.add("busy");
    btn.classList.remove("ok");
    const txt = btn.querySelector(".txt");
    if (txt) txt.textContent = "读取中";
  }
  try {
    const r = await fetch("data.json?t=" + Date.now(), { cache: "no-store" });
    if (r.status === 404) throw new Error("暂无数据 — 等机器人跑完第一轮后就会出现");
    if (!r.ok) throw new Error("读取 data.json 失败: HTTP " + r.status);
    payload = await r.json();
    err.textContent = "";
    err.classList.remove("show");
  } catch (e) {
    err.textContent = "更新失败：" + e.message;
    err.classList.add("show");
    if (btn && fromButton) {
      btn.classList.remove("busy");
      const txt = btn.querySelector(".txt");
      if (txt) txt.textContent = "刷新";
    }
    return;
  }
  render();
  if (btn && fromButton) {
    btn.classList.remove("busy");
    btn.classList.add("ok");
    const txt = btn.querySelector(".txt");
    if (txt) txt.textContent = "已更新";
    // 看板约每 2 分钟由 Actions 发布;每次读取都带时间戳并禁用缓存
    const line = document.getElementById("statusLine");
    if (line) {
      const tip = document.createElement("span");
      tip.className = "sep";
      tip.textContent = "·";
      // soft note appended once visually via status rebuild on next render; keep button state briefly
    }
    setTimeout(() => {
      btn.classList.remove("ok");
      if (txt) txt.textContent = "刷新";
    }, 1600);
  }
}

function table(headers, rows) {
  if (!rows.length) return '<div class="empty">目前没有数据</div>';
  return `<div class="table-wrap"><table><tr>${headers.map(h => `<th>${h}</th>`).join("")}</tr>` +
    rows.map(r => `<tr>${r.map(c => `<td>${c}</td>`).join("")}</tr>`).join("") + "</table></div>";
}

function yesterdayAmount(daily) {
  if (!daily || !daily.length) return null;
  const last = daily[daily.length - 1].date;
  const dt = new Date(last + "T00:00:00Z");
  dt.setUTCDate(dt.getUTCDate() - 1);
  const hit = daily.find(x => x.date === dt.toISOString().slice(0, 10));
  return hit ? hit.amount : null;
}

function filterDaily(daily, range) {
  if (!daily || !daily.length) return [];
  if (range === "all") return daily.slice();
  const days = Number(range);
  if (!Number.isFinite(days)) return daily.slice();
  const last = daily[daily.length - 1].date;
  const end = new Date(last + "T00:00:00Z");
  const start = new Date(end);
  start.setUTCDate(start.getUTCDate() - (days - 1));
  return daily.filter(x => x.date >= start.toISOString().slice(0, 10));
}

function availableRanges(daily) {
  const n = (daily || []).length;
  const out = [];
  if (n >= 30) out.push({ key: "30", label: "30天" });
  if (n >= 90) out.push({ key: "90", label: "90天" });
  if (n >= 180) out.push({ key: "180", label: "180天" });
  out.push({ key: "all", label: "全部" });
  return out;
}

function groupLoans(items) {
  const map = new Map();
  for (const p of items || []) {
    const rate = Number(p.rate_pct) || 0;
    const key = [p.period, rate.toFixed(8), p.used ? 1 : 0, fmt(p.amount, 2)].join("|");
    if (!map.has(key)) {
      map.set(key, {
        count: 0, amountEach: Number(p.amount) || 0, total: 0,
        rate_pct: rate, apr_pct: Number(p.apr_pct) || rate * 365,
        period: p.period, used: !!p.used,
        opened_ms: p.opened_ms, expires_ms: p.expires_ms,
      });
    }
    const g = map.get(key);
    g.count += 1;
    g.total += Number(p.amount) || 0;
    g.opened_ms = Math.min(g.opened_ms || p.opened_ms, p.opened_ms);
    g.expires_ms = Math.max(g.expires_ms || p.expires_ms, p.expires_ms);
  }
  return [...map.values()].sort((a, b) => b.total - a.total);
}

function renderStatus() {
  const el = document.getElementById("statusLine");
  const runs = payload.runs || [];
  const when = ts(payload.generated_ms);
  if (!runs.length) {
    el.innerHTML = `数据同步 · <span>${esc(when)}</span>`;
    return;
  }
  const latest = runs[0];
  const cls = latest.ok ? "ok" : "bad";
  const label = latest.ok ? "运行正常" : "最近失败";
  const dry = latest.dry_run ? " · 模拟运行" : "";
  // One line only: status + single timestamp (prefer data generated time)
  el.innerHTML = `<span class="${cls}">● ${label}${dry}</span><span class="sep">·</span><span>${esc(when)}</span>`;
}

function renderRuns(hostId, limit) {
  const runs = payload.runs || [];
  const host = document.getElementById(hostId);
  const runsSum = document.getElementById("runsSummary");
  if (runsSum && hostId === "runsFull") {
    runsSum.textContent = runs.length ? `运行记录 · ${runs.length} 条` : "运行记录 · 暂无";
  }
  if (!runs.length) { host.innerHTML = '<div class="empty">暂无记录</div>'; return; }
  const capped = limit != null;
  const show = capped ? runs.slice(0, limit) : runs;
  let html = show.map(r => `
    <details class="run">
      <summary>
        <span>${r.ok ? "✅" : "❌"}</span>
        <span class="runTime">${ts(r.ts_ms)}</span>
        ${r.dry_run ? '<span class="tag amber">模拟运行</span>' : ""}
      </summary>
      <pre>${esc(r.log || "(无输出)")}</pre>
    </details>`).join("");
  if (runs.length > RUN_PREVIEW) {
    html += capped
      ? `<button type="button" class="more" onclick="runsExpanded=true;renderDetailRuns()">展开更多（共 ${runs.length} 次）</button>`
      : `<button type="button" class="more" onclick="runsExpanded=false;renderDetailRuns()">收起，只看最近 ${RUN_PREVIEW} 次</button>`;
  }
  host.innerHTML = html;
}
function renderDetailRuns() { renderRuns("runsFull", runsExpanded ? null : RUN_PREVIEW); }

function historyLabel(daily, d30, d7) {
  const n = (daily || []).length;
  if (n <= 0) return "暂无利息记录";
  if (n < 7) return `近 ${n} 日记录合计`;
  if (n < 30) return `近 ${n} 日记录 · 近7日 +${fmt(d7, 2)}`;
  // only show 7d subline when it differs from 30d
  if (Math.abs(Number(d30) - Number(d7)) < 1e-9) return "近30日与近7日相同";
  return `含近7日 +${fmt(d7, 2)}`;
}

function renderOverview(d, unit) {
  const items = (d.lent && d.lent.items) || [];
  const offers = d.offers || [];
  const balance = Number(d.balance) || 0;
  const available = Math.max(0, Number(d.available) || 0);
  const lentTotal = Number(d.lent.total) || 0;
  const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);
  const denom = balance > 0 ? balance : (lentTotal + offerTotal + available);
  const pct = amt => denom > 0 ? amt / denom * 100 : 0;
  const today = Number(d.earnings.today) || 0;
  const tomorrow = items.reduce((s, p) => s + (Number(p.amount) || 0) * (Number(p.rate_pct) || 0) / 100, 0);
  const yAmt = yesterdayAmount(d.earnings.daily);

  document.getElementById("heroCcy").textContent = unit;
  document.getElementById("heroTotal").innerHTML =
    `${fmt(balance, 2)}<span class="balance-unit" id="heroUnit">${esc(unit)}</span>`;
  document.getElementById("heroSub").innerHTML =
    `今日实领 <strong>+${fmt(today, 2)} ${esc(unit)}</strong>` +
    (yAmt != null ? ` · 昨日 +${fmt(yAmt, 2)}` : "");
  document.getElementById("heroShare").textContent =
    lentTotal > 0 ? `已放贷 ${fmt(pct(lentTotal), 0)}%` : "暂无放贷";

  const idle = idleCopy(available);
  const rows = [
    { name: "放贷中", count: `${items.length} 笔`, amtText: fmt(lentTotal, 2), p: pct(lentTotal), color: "var(--mint)", tip: null },
    { name: "挂单中", count: `${offers.length} 笔`, amtText: fmt(offerTotal, 2), p: pct(offerTotal), color: "var(--sky)", tip: null },
    { name: "闲置", count: idle.count, amtText: idle.amt, p: pct(available), color: "var(--sand)", tip: idle.tip },
  ];
  // One horizontal row of three cells; keep 笔数 / 不足最小挂单 under the amount
  document.getElementById("alloc").innerHTML = rows.map(r => `
    <div class="alloc-row">
      <div class="name">${esc(r.name)}</div>
      <div class="amt" style="color:${r.color}">${esc(r.amtText)}</div>
      <div class="meta"><span>${esc(r.tip || r.count)}</span><span>${fmt(r.p, 1)}%</span></div>
    </div>`).join("");
  document.getElementById("allocBar").innerHTML =
    `<i class="lent" style="width:${pct(lentTotal).toFixed(2)}%"></i>` +
    `<i class="offer" style="width:${pct(offerTotal).toFixed(2)}%"></i>` +
    `<i class="idle" style="width:${pct(available).toFixed(2)}%"></i>`;

  const histSub = historyLabel(d.earnings.daily, d.earnings.d30, d.earnings.d7);
  const ledger = windowMeta(d.earnings.daily || []);
  const ledgerHint = (() => {
    if (!ledger.rows.length) return "暂无入账记录";
    const first = ledger.rows[0].date;
    const last = ledger.rows[ledger.rows.length - 1].date;
    if (ledger.rows.length === 1) return `${first} · 仅 1 日记录`;
    return `${first} 至 ${last} · ${ledger.rows.length} 日记录`;
  })();
  const tomorrowNet = tomorrow * 0.85;
  const grossApr = lentTotal ? d.lent.apr_pct : 0;
  const netApr = grossApr * 0.85;
  const kpiHtml = [];
  if (items.length) {
    kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">预计明日收益</div>
        <div class="num pos">+${fmt(tomorrow, 2)}</div>
      </div>
      <div class="col">
        <div class="lab">实际收益</div>
        <div class="num pos">+${fmt(tomorrowNet, 2)}</div>
        <div class="hint">扣15%后</div>
      </div>
    </div>`);
  } else {
    kpiHtml.push(`
    <div class="kpi">
      <div class="lab">预计明日收益</div>
      <div class="num">–</div>
      <div class="sub">当前无在贷</div>
    </div>`);
  }
  if (lentTotal) {
    kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">在贷年化</div>
        <div class="num pos">${fmt(grossApr, 1)}%</div>
      </div>
      <div class="col">
        <div class="lab">实际年化</div>
        <div class="num pos">${fmt(netApr, 1)}%</div>
        <div class="hint">扣15%后</div>
      </div>
    </div>`);
  } else {
    kpiHtml.push(`
    <div class="kpi">
      <div class="lab">在贷年化</div>
      <div class="num">–</div>
      <div class="sub">无在贷</div>
    </div>`);
  }
  kpiHtml.push(`
    <div class="kpi">
      <div class="lab">窗口实领</div>
      <div class="num pos">+${fmt(d.earnings.window_total != null ? d.earnings.window_total : d.earnings.d30, 2)}</div>
      <div class="sub">${esc(histSub)}</div>
    </div>`);
  kpiHtml.push(`
    <div class="kpi split">
      <div class="col">
        <div class="lab">总收益</div>
        <div class="num pos">${ledger.rows.length ? "+" + fmt(ledger.net, 2) : "–"}</div>
      </div>
      <div class="col">
        <div class="lab">账面</div>
        <div class="num pos">${ledger.rows.length ? "+" + fmt(ledger.gross, 2) : "–"}</div>
      </div>
      <div class="range">${esc(ledgerHint)}</div>
    </div>`);
  document.getElementById("kpis").innerHTML = kpiHtml.join("");

  // Interest history + 收益详情
  const daily = d.earnings.daily || [];
  const ranges = availableRanges(daily);
  if (!ranges.some(r => r.key === chartRange)) chartRange = "all";
  const host = document.getElementById("rangeChips");
  host.innerHTML = ranges.map(r =>
    `<button type="button" class="chip ${r.key === chartRange ? "on" : ""}" data-range="${r.key}">${r.label}</button>`
  ).join("");
  host.querySelectorAll(".chip").forEach(btn => {
    btn.onclick = () => { chartRange = btn.dataset.range; renderOverview(d, unit); };
  });
  const seriesRaw = filterDaily(daily, chartRange);
  const meta = windowMeta(seriesRaw);
  lastEarnSeries = meta.rows.slice().reverse(); // newest first for table/csv
  const e = d.earnings || {};
  const netTotal = e.net_total != null ? Number(e.net_total) : meta.net;
  const grossTotal = e.gross_total != null ? Number(e.gross_total) : (meta.days ? meta.gross : (netTotal / 0.85));
  const feeTotal = e.fee_total != null ? Number(e.fee_total) : (grossTotal - netTotal);
  const winDays = e.window_days != null ? Number(e.window_days) : meta.days;
  const winApr = e.window_apr_pct != null ? Number(e.window_apr_pct)
    : (lentTotal && winDays ? (netTotal / winDays) * 365 / lentTotal * 100 : 0);
  const feeEst = (e.fee_mode || "").startsWith("estimated") || meta.estimated || e.gross_total == null;
  document.getElementById("earnCards").innerHTML = [
    { lab: "实领收益", val: "+" + fmt(meta.net, 4), pos: true, tiny: winDays ? `近 ${winDays} 日记录` : "暂无记录" },
    { lab: "账面收益", val: "+" + fmt(meta.gross, 4), pos: true, tiny: feeEst ? "由实领反推毛利息" : "账本毛利息" },
    { lab: "服务费", val: fmt(meta.fee, 4), tiny: feeEst ? "估算 · 按 15% 平台费" : "账本费用" },
    { lab: "窗口年化", val: winDays && lentTotal ? fmt(winApr, 2) + "%" : "–",
      tiny: winDays && lentTotal ? `按近期实领与当前本金 · ${winDays} 日，非在贷年化` : "本金或天数不足" },
  ].map(c => `
    <div class="earn-card">
      <div class="lab">${esc(c.lab)}</div>
      <div class="val ${c.pos ? "pos" : ""}">${esc(c.val)}</div>
      <div class="tiny">${esc(c.tiny)}</div>
    </div>`).join("");

  const table = document.getElementById("earnTable");
  if (!meta.rows.length) {
    table.innerHTML = '<tr><td class="empty" style="border:0">暂无每日收益</td></tr>';
  } else {
    table.innerHTML = `<tr><th>日期</th><th>实领收益</th><th>账面收益</th><th>服务费</th></tr>` +
      lastEarnSeries.map(r => `<tr>
        <td>${esc(r.date)}</td>
        <td>+${fmt(r.net, 4)}</td>
        <td>+${fmt(r.gross, 4)}</td>
        <td>${fmt(r.fee, 4)}${r.fee_estimated ? " ·估" : ""}</td>
      </tr>`).join("");
  }
  document.getElementById("feeNote").textContent = e.fee_note ||
    (feeEst ? "说明：实领来自 Bitfinex 入账；账面/服务费按 15% 平台费估算。预计明日收益是在贷毛利息合计，实际收益为扣15%后的估算，与已入账的今日实领不是同一口径。" :
      "说明：预计明日收益是在贷毛利息合计，实际收益为扣15%后的估算，与已入账的今日实领不是同一口径。");

  const sum = meta.net;
  const list = document.getElementById("dayList");
  const wrap = document.getElementById("chartWrap");
  const title = document.getElementById("chartTitle");
  if (list) { list.hidden = true; list.innerHTML = ""; }
  if (!meta.rows.length) {
    wrap.classList.remove("show");
    if (title) title.hidden = true;
    if (chart) { chart.destroy(); chart = null; }
    document.getElementById("chartHint").textContent = "暂无每日利息历史";
  } else {
    if (title) title.hidden = false;
    wrap.classList.add("show");
    const labels = meta.rows.map(x => x.date.slice(5));
    const values = meta.rows.map(x => x.net);
    const n = values.length;
    const pointR = n <= 4 ? 5 : (n <= 14 ? 4 : 3);
    if (chart) chart.destroy();
    chart = new Chart(document.getElementById("chart"), {
      type: "line",
      data: {
        labels,
        datasets: [{
          label: "每日实领",
          data: values,
          borderColor: "#4ade80",
          backgroundColor: "rgba(74, 222, 128, 0.14)",
          fill: true,
          tension: n < 3 ? 0 : 0.3,
          borderWidth: 2.5,
          pointRadius: pointR,
          pointHoverRadius: pointR + 2,
          pointBackgroundColor: "#4ade80",
          pointBorderColor: "#0a0f0c",
          pointBorderWidth: 2,
          pointHitRadius: 16,
        }],
      },
      options: {
        maintainAspectRatio: false,
        interaction: { mode: "index", intersect: false },
        layout: { padding: { top: 10, right: 10 } },
        plugins: {
          legend: { display: false },
          tooltip: {
            backgroundColor: "#182119",
            titleColor: "#f2f7f3",
            bodyColor: "#4ade80",
            borderColor: "#2a3a2f",
            borderWidth: 1,
            displayColors: false,
            padding: 10,
            titleFont: { size: 12, weight: "700" },
            bodyFont: { size: 13, weight: "800" },
            callbacks: {
              title: items => {
                const i = items[0] && items[0].dataIndex;
                return (meta.rows[i] && meta.rows[i].date) || "";
              },
              label: ctx => "实领 +" + fmt(ctx.parsed.y, 4),
            },
          },
        },
        scales: {
          x: {
            offset: true,
            ticks: {
              color: "#9bb0a3",
              maxRotation: 0,
              minRotation: 0,
              autoSkip: true,
              maxTicksLimit: n <= 6 ? n : 6,
              font: { size: 11, weight: "700" },
            },
            grid: { display: false },
            border: { color: "#2a3a2f" },
          },
          y: {
            beginAtZero: true,
            grace: "8%",
            ticks: {
              color: "#9bb0a3",
              font: { size: 11, weight: "700" },
              maxTicksLimit: 5,
              callback: v => {
                if (typeof v !== "number" || !Number.isFinite(v)) return "";
                if (Math.abs(v) < 1e-9) return "0";
                return "+" + fmt(v, v < 0.1 ? 3 : 2);
              },
            },
            grid: { color: "#24312a" },
            border: { color: "#2a3a2f" },
          },
        },
      },
    });
    document.getElementById("chartHint").textContent =
      `实领合计 +${fmt(sum, 2)} · ${n} 个交易日`;
  }

}

function renderDetail(d, unit) {
  const items = d.lent.items || [];
  const groups = groupLoans(items);
  const offers = d.offers || [];
  const lentTotal = Number(d.lent.total) || 0;
  const sumEl = document.getElementById("lentSummary");
  if (!groups.length) {
    sumEl.textContent = "放贷中 · 暂无";
  } else {
    sumEl.textContent = `放贷中 · ${items.length} 笔 · 合计 ${fmt(lentTotal, 2)} ${unit}`;
  }
  const tableSum = document.getElementById("lentTableSummary");
  if (tableSum) {
    tableSum.textContent = items.length ? `展开逐笔明细表 · ${items.length} 笔` : "展开逐笔明细表 · 暂无";
  }

  document.getElementById("lentGroups").innerHTML = groups.length ? groups.map(g => {
    const left = daysLeft(g.expires_ms);
    const soon = left && (left === "已到期" || left === "不到 1 天" || /^约 [1-3] 天$/.test(left));
    return `
    <details class="loan-card">
      <summary>
        <div class="loan-head">
          <div>
            <div class="loan-count">${g.count} 笔</div>
            <div class="loan-each">每笔 ${fmt(g.amountEach, 2)} ${esc(unit)}</div>
          </div>
          <div class="loan-total">${fmt(g.total, 2)}</div>
        </div>
        <div class="loan-peek">
          <span>在贷年化 <b>${fmt(g.apr_pct, 1)}%</b></span>
          <span>实际年化 <b>${fmt(g.apr_pct * 0.85, 1)}%</b></span>
          <span class="${soon ? "soon" : ""}">到期 ${esc(left || "–")}</span>
        </div>
        <div class="loan-toggle loan-toggle-open">展开交易细节</div>
        <div class="loan-toggle loan-toggle-close">收起交易细节</div>
      </summary>
      <div class="loan-detail">
        <div class="loan-grid">
          <div><span>日息</span><b>${fmt(g.rate_pct, 4)}%</b><i>实领 ${fmt(g.rate_pct * 0.85, 4)}%</i></div>
          <div><span>在贷年化</span><b>${fmt(g.apr_pct, 1)}%</b><i>实际年化 ${fmt(g.apr_pct * 0.85, 1)}%</i></div>
          <div><span>期限</span><b>${g.period} 天</b></div>
          <div><span>状态</span><b>${g.used ? "生息中" : "已提供"}</b></div>
        </div>
        <div class="loan-expire">
          <span>到期 ${esc(ts(g.expires_ms))}</span>
          <strong class="${soon ? "soon" : ""}">${esc(left || "–")}</strong>
        </div>
      </div>
    </details>`;
  }).join("") : '<div class="empty">目前没有放贷中部位</div>';

  document.getElementById("lentTable").innerHTML = table(
    ["状态", "金额", "日利率", "年化", "天数", "开始", "到期"],
    items.map(p => [
      p.used ? '<span class="tag">生息中</span>' : '<span class="tag mute">已提供</span>',
      fmt(p.amount, 2), fmt(p.rate_pct, 4) + "%", fmt(p.apr_pct, 1) + "%（实际 " + fmt(p.apr_pct * 0.85, 1) + "%）",
      p.period, ts(p.opened_ms), ts(p.expires_ms),
    ]));

  document.getElementById("offerTable").innerHTML = offers.length ? offers.map(o => `
    <div class="offer-card">
      <div class="offer-head">
        <div>
          <div class="loan-count">挂单</div>
          <div class="loan-each">${esc(ts(o.created_ms))}</div>
        </div>
        <div class="offer-amt">${fmt(o.amount, 2)} ${esc(unit)}</div>
      </div>
      <div class="offer-grid">
        <div><span>日息</span><b>${fmt(o.rate_pct, 4)}%</b><i>实领 ${fmt(o.rate_pct * 0.85, 4)}%</i></div>
        <div><span>年化</span><b>${fmt(o.apr_pct, 1)}%</b><i>实际 ${fmt(o.apr_pct * 0.85, 1)}%</i></div>
        <div><span>期限</span><b>${o.period} 天</b></div>
        <div><span>状态</span><b>等待成交</b></div>
      </div>
    </div>`).join("") : '<div class="empty">当前没有挂单</div>';
  const offerSum = document.getElementById("offerSummary");
  if (offerSum) {
    if (!offers.length) {
      offerSum.textContent = "挂单等待成交 · 暂无";
    } else {
      const offerTotal = offers.reduce((s, o) => s + (Number(o.amount) || 0), 0);
      offerSum.textContent = `挂单等待成交 · ${offers.length} 笔 · ${fmt(offerTotal, 2)} ${unit}`;
    }
  }
  renderDetailRuns();
}

function render() {
  const sel = document.getElementById("ccy");
  const currencies = Object.keys(payload.currencies || {});
  const prev = sel.value;
  sel.innerHTML = currencies.map(c => `<option value="${esc(c)}">${esc(displayCcy(c))}</option>`).join("");
  if (currencies.includes(prev)) sel.value = prev;
  else if (currencies.includes("UST")) sel.value = "UST";
  else if (currencies[0]) sel.value = currencies[0];
  sel.onchange = render;

  const ccyKey = sel.value || currencies[0];
  const d = payload.currencies[ccyKey];
  const unit = displayCcy((d && d.currency) || ccyKey || "");
  const err = document.getElementById("error");
  if (d && d.error) { err.textContent = "此币种数据读取失败：" + d.error; err.classList.add("show"); }

  if (d && !d.error) {
    renderOverview(d, unit);
    renderDetail(d, unit);
  }
  if (sessionStorage.getItem("cfgUnlocked") === "1") revealSettings();
  document.getElementById("updatedFoot").textContent = ts(payload.generated_ms);
  renderStatus();
}

async function passwordOk(pw) {
  const g = payload && payload.password;
  if (!g) return false;
  const km = await crypto.subtle.importKey("raw", new TextEncoder().encode(pw), "PBKDF2", false, ["deriveBits"]);
  const bits = await crypto.subtle.deriveBits(
    { name: "PBKDF2", salt: b64d(g.salt), iterations: g.iters, hash: "SHA-256" }, km, 256);
  return hex(bits) === hex(b64d(g.hash));
}

async function unlockSettings() {
  const errEl = document.getElementById("cfgErr");
  const pw = document.getElementById("cfgPw").value;
  errEl.textContent = "";
  if (!payload || !payload.password) {
    errEl.textContent = "这份数据没有带密码设置 — 请确认 Secret DASHBOARD_PASSWORD 已配置";
    return;
  }
  if (!await passwordOk(pw)) { errEl.textContent = "密码错误"; return; }
  sessionStorage.setItem("cfgUnlocked", "1");
  revealSettings();
}

function revealSettings() {
  document.getElementById("cfgLock").hidden = true;
  document.getElementById("cfgPanel").hidden = false;
  renderSettings(false);
}

const GLOBAL_FIELDS = [
  { key: "paused", label: "⏸ 暂停挂单（收回未成交单、不挂新单）", type: "bool" },
  { key: "loop_interval_seconds", label: "长跑模式每隔几秒检查一次", min: 15, step: 15 },
  { key: "publish_every_minutes", label: "看板每隔几分钟发布一次", min: 2, step: 1 },
];
const CCY_FIELDS = [
  { key: "enabled", label: "启用此币种", type: "bool" },
  { key: "max_lend_amount", label: "最大放贷总额（0 = 不限）", min: 0, step: 100 },
  { key: "reserve_amount", label: "保留不放贷的金额", min: 0, step: 50 },
  { key: "min_daily_rate_pct", label: "利率地板", type: "rate", min: 0, step: 0.001 },
  { key: "max_period_days", label: "挂单天期上限（程序硬性 ≤ 7）", min: 2, max: 7, step: 1 },
  { key: "band_hours", label: "成交带回看几小时", min: 1, max: 48, step: 1 },
  { key: "start_percentile", label: "新挂单起始分位", min: 0, max: 99, step: 5 },
  { key: "floor_percentile", label: "递减到的最低分位", min: 0, max: 99, step: 5 },
  { key: "decay_minutes", label: "几分钟降到最低分位", min: 0, step: 30 },
  { key: "reprice_tolerance_pct", label: "偏高超过几 % 才重挂", min: 0, step: 1 },
  { key: "spike_percentile", label: "尖峰锁仓分位（100 = 不锁）", min: 50, max: 100, step: 1 },
  { key: "spike_lookback_hours", label: "尖峰回看小时数", min: 24, step: 24 },
  { key: "num_ladder_steps", label: "拆成几笔", min: 1, max: 20, step: 1 },
  { key: "rung_spread_percentile", label: "每笔分位间距", min: 0, max: 20, step: 1 },
  { key: "min_offer_size", label: "单笔最小金额", min: 150, step: 10 },
  { key: "max_offer_size", label: "单笔最大金额", min: 150, step: 500 },
];

function fieldHtml(f, path, value) {
  const id = "f_" + path.replace(/\W/g, "_");
  if (f.type === "bool")
    return `<div class="field"><label for="${id}">${f.label}</label>
      <input type="checkbox" id="${id}" data-path="${path}" ${value ? "checked" : ""}></div>`;
  const attrs = [`min="${f.min ?? 0}"`, `step="${f.step ?? 1}"`, f.max != null ? `max="${f.max}"` : ""].join(" ");
  const apr = f.type === "rate" ? `<span class="apr" id="${id}_apr"></span>` : "";
  return `<div class="field"><label for="${id}">${f.label}</label>
    <input type="number" id="${id}" data-path="${path}" data-rate="${f.type === "rate" ? 1 : 0}"
           value="${value ?? 0}" ${attrs}>${apr}</div>`;
}

function renderSettings(reset) {
  const cfg = payload && payload.config;
  const host = document.getElementById("cfgForm");
  if (!cfg) { host.innerHTML = '<div class="empty">这份数据还没带设置 — 等机器人下一轮跑完就会出现</div>'; return; }
  if (host.dataset.built && !reset) return;
  host.dataset.built = "1";
  let html = '<div class="box"><h3>全局</h3><div class="fields">' +
    GLOBAL_FIELDS.map(f => fieldHtml(f, f.key, cfg[f.key])).join("") + "</div></div>";
  for (const [ccy, c] of Object.entries(cfg.currencies || {}))
    html += `<div class="box"><h3>${esc(displayCcy(ccy))} <span style="color:var(--muted);font-weight:500;font-size:12px">(${esc(ccy)})</span></h3><div class="fields">` +
      CCY_FIELDS.map(f => fieldHtml(f, `currencies.${ccy}.${f.key}`, c[f.key])).join("") + "</div></div>";
  host.innerHTML = html;
  host.querySelectorAll("input").forEach(el => el.addEventListener("input", buildCfg));
  buildCfg();
}

function buildCfg() {
  const cfg = JSON.parse(JSON.stringify(payload.config));
  document.querySelectorAll("#cfgForm input").forEach(el => {
    const keys = el.dataset.path.split(".");
    let o = cfg;
    for (let i = 0; i < keys.length - 1; i++) o = o[keys[i]];
    const last = keys[keys.length - 1];
    if (el.type === "checkbox") { o[last] = el.checked; return; }
    const v = Number(el.value);
    o[last] = Number.isFinite(v) ? v : o[last];
    if (el.dataset.rate === "1") {
      const tag = document.getElementById(el.id + "_apr");
      if (tag) tag.textContent = (v * 365).toFixed(1) + "%";
    }
  });
  document.getElementById("cfgJson").value = JSON.stringify(cfg, null, 2);
}

function copyCfg() {
  const ta = document.getElementById("cfgJson");
  navigator.clipboard.writeText(ta.value).then(
    () => alert("设置已复制！\n点「在 GitHub 编辑」，在编辑器中全选(Ctrl+A)粘贴，然后 Commit。"),
    () => { ta.removeAttribute("readonly"); ta.select(); alert("请手动复制上方内容"); });
}

document.getElementById("cfgPw").addEventListener("keydown", e => { if (e.key === "Enter") unlockSettings(); });
refresh();
setInterval(refresh, 60000);
(function applyViewQuery() {
  const q = new URLSearchParams(location.search);
  const v = q.get("view");
  if (v === "detail" || v === "settings") setView(v);
  if (q.get("expand") === "1") {
    const openFirst = () => {
      const fold = document.getElementById("lentFold");
      if (fold) fold.open = true;
      const card = document.querySelector("details.loan-card");
      if (card) card.open = true;
    };
    openFirst();
    setTimeout(openFirst, 400);
  }
})();
