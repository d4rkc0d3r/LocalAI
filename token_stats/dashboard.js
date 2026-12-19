"use strict";

const DATA_FILE = "parsed_request_stats.md";

const MODEL_COLORS = [
  "#4f8cff", "#3ddc97", "#ffa94d", "#e599f7",
  "#ff6b9d", "#4dd0e1", "#ffca28", "#a1887f"
];
const FALLBACK_COLOR = "#5c6370";

/* ---------- state ---------- */
let records = [];           // parsed rows: {model, cached, input, output, date}
let models = [];            // unique model names
let modelColor = {};        // model -> color
let metric = "tokens";      // active metric button (either the main or the speed group)
let speedActive = false;    // true = speed group active (single unified chart)
let aggMode = "daily";        // "daily" | "weekly" | "monthly" | "entries" (days that have entries)

/* ---------- helpers ---------- */
const fmt = n => n.toLocaleString("en-US");

// Luna pricing, USD per MTok (1e6 tokens)
const LUNA = { cached: 0.01, input: 0.10, output: 0.50 };
// Electricity estimate: 300 W while processing input, 230 W while generating, 0.30 €/kWh
const PWR = { pref: 300, gen: 230, price: 0.30 };
function elecCost(pms, oms) {  // €
  return ((pms * PWR.pref + oms * PWR.gen) / 3.6e9) * PWR.price;
}
const MTOK = 1e6;

// Speed group = aggregate-over-time metrics (tps / percentages). The main
// group is stacked per model; the speed group is one flat bar per day and is
// aggregate over ALL models unless a model is selected in the By Model panel.
const SPEED_METRICS = new Set(["output", "prompt", "cache", "ot"]);
const isSpeed = m => SPEED_METRICS.has(m);
const speedLabel = m => ({ output: "Output tps", prompt: "Input tps", cache: "Cache Hit %", ot: "Input time %" }[m]);

// Model selected in the By Model panel / dropdown (null = all models).
// Shared across both metric groups: main-group stacks collapse to this model
// when set; speed curves switch from all-model aggregate to its own.
let selectedModel = null;

// "Group variants" toggle: when on, model names ending in one of these
// suffixes are pooled together under their shared base name (e.g.
// "X-xhigh" + "X-high" + "X-medium" + "X-low" + "X-vision" -> "X").
// Off = raw names, one entry per variant.
let groupModels = false;
const GROUP_SUFFIX_RE = /-(xhigh|high|medium|low|vision|fast)$/;
function modelKey(name) { return GROUP_SUFFIX_RE.test(name) ? name.replace(GROUP_SUFFIX_RE, "") : name; }

function metricLabel(m) {
  return { tokens: "Tokens", outputs: "Output Tokens", requests: "Requests", time: "Time", luna: "Luna equiv. $", electric: "Electricity €" }[m];
}

function metricOf(r, m) {
  if (m === "requests") return 1;
  if (m === "time") return r.promptMs + r.outputMs;
  if (m === "outputs") return r.output;
  if (m === "luna") return (r.cached * LUNA.cached + r.input * LUNA.input + r.output * LUNA.output) / MTOK;
  if (m === "electric") return elecCost(r.promptMs, r.outputMs);
  return r.cached + r.input + r.output;
}

function isCurrency(m) { return m === "luna" || m === "electric"; }
function curSym(m) { return m === "electric" ? "€" : "$"; }

// Format a metric value appropriately (currency / time / plain number)
function fmtValue(m, v) {
  if (isCurrency(m)) return curSym(m) + v.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (m === "time")  return fmtHms(v);
  // speed averages: 1 decimal for tps/% (input tps rounded to whole)
  if (isSpeed(m)) return m === "prompt" ? fmt(Math.round(v)) + " tps"
                    : m === "cache" || m === "ot" ? v.toFixed(1) + "%"
                    : v.toFixed(1) + " tps";
  return fmt(v);
}

function compactValue(m, n, top) {
  if (isCurrency(m)) return curSym(m) + compactMoney(n);
  if (m === "time")  return compactHms(n, top < 5 * 3600000);
  return compact(n);
}

// Compact duration label for axis ticks: 2h / 45m / 30s
// When the axis top is under 5h, include minutes: 1h 15m / 4h 30m
function compactHms(n, precise) {
  const s = Math.round(n / 1000);
  const h = Math.floor(s / 3600);
  const m = Math.floor((s % 3600) / 60);
  if (h > 0) return precise ? h + "h " + m + "m" : h + "h";
  if (m > 0) return m + "m";
  return s + "s";
}

// Compact currency with sane precision for axis labels
function compactMoney(n) {
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
  if (n >= 100) return String(Math.round(n));
  return n.toFixed(2);
}

function dayKey(d) {           // "YYYY-MM-DD" from a "YYYY-MM-DD HH:MM:SS.mmm" string
  return String(d).slice(0, 10);
}

function shortDay(day) {       // "2026-10-08" -> "Oct 08"
  const [, m, d] = day.split("-");
  const months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
  return months[+m - 1] + " " + d;
}

function monthName(day) {      // "2026-10-08" -> "Oct"
  return ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][+day.slice(5, 7) - 1];
}

// For yearly range: one slot per available month — the day closest to its 15th
function monthMidLabels(days) {
  const best = {};
  for (const day of days) {
    const ym = day.slice(0, 7);
    const dist = Math.abs(+day.slice(8) - 15);
    const b = best[ym];
    if (!b || dist < b.dist) best[ym] = { day, dist };
  }
  const out = {};
  for (const ym in best) out[best[ym].day] = monthName(ym + "-01");
  return out;
}

// ---------- aggregation buckets ----------
// Calendar day -> bucket key for the active aggregation: days (daily/entries),
// the week's Monday (weekly), or "YYYY-MM" (monthly)
function bucketKeyForDay(day, mode) {
  if (mode === "monthly") return day.slice(0, 7);
  if (mode === "weekly") {
    const d = new Date(day + "T00:00:00");
    d.setDate(d.getDate() - ((d.getDay() + 6) % 7));   // Mon = start of week
    return localDay(d);
  }
  return day;
}

function bucketTitle(key) {        // human text for a bucket (tooltip titles, subtitle)
  if (aggMode === "monthly") return monthName(key) + " " + key.slice(0, 4);
  if (aggMode === "weekly") {       // key is the Monday; show the whole week "Oct 05 – Oct 11"
    const end = new Date(key + "T00:00:00");
    end.setDate(end.getDate() + 6);
    return shortDay(key) + " – " + shortDay(localDay(end));
  }
  return shortDay(key);
}

function aggTitle() {             // chart title prefix, e.g. "Weekly Tokens"
  return { daily: "Daily", weekly: "Weekly", monthly: "Monthly", entries: "Days with entry" }[aggMode];
}

// X-axis label per bucket; dense charts are thinned:
// weekly -> ~8 week labels; monthly -> month names (year if multi-year);
// daily/entries 30d -> every 3rd day; 365 -> month name near the 15th
function buildAxisLabels(keys) {
  const out = {};
  if (aggMode === "weekly") {
    const every = Math.max(1, Math.ceil(keys.length / 8));
    keys.forEach((k, i) => { if (i % every === 0) out[k] = shortDay(k); });
    return out;
  }
  if (aggMode === "monthly") {
    const multiYear = new Set(keys.map(k => k.slice(0, 4))).size > 1;
    for (const k of keys) out[k] = monthName(k) + (multiYear ? " " + k.slice(2, 4) : "");
    return out;
  }
  const range = document.getElementById("rangeSel").value;
  if (range === "365") return monthMidLabels(keys);
  if (range === "90") { for (const k of keys) if (+k.slice(8) % 7 === 0) out[k] = shortDay(k); return out; }
  if (range === "30") { for (const k of keys) if (+k.slice(8) % 3 === 0) out[k] = shortDay(k); return out; }
  for (const k of keys) out[k] = shortDay(k);
  return out;
}

/* ---------- data loading ---------- */
function parseMarkdown(md) {
  const rows = [];
  let header = null;
  for (const line of md.split(/\r?\n/)) {
    const t = line.trim();
    if (!t.startsWith("|")) continue;
    const cells = t.split("|").slice(1, -1).map(c => c.trim());
    if (cells[1] === "---" || /^-+$/.test(cells[1])) continue;   // separator
    if (!header) { header = cells; continue; }
    const rec = {};
    header.forEach((h, i) => rec[h.toLowerCase().replace(/\s+/g, "_")] = cells[i]);
    const date = rec.date;
    if (!date || !/^\d{4}-\d{2}-\d{2}/.test(date)) continue;
    rows.push({
      model: rec.model || "unknown",
      cached: parseInt(rec.cached, 10) || 0,
      input: parseInt(rec.input, 10) || 0,
      output: parseInt(rec.output, 10) || 0,
      promptMs: parseFloat(rec.prompt_ms) || 0,
      outputMs: parseFloat(rec.output_ms) || 0,
      date,
      day: dayKey(date)
    });
  }
  return rows;
}

async function loadData() {
  const status = document.getElementById("status");
  try {
    const res = await fetch(DATA_FILE, { cache: "no-cache" });
    if (!res.ok) throw new Error("HTTP " + res.status);
    records = parseMarkdown(await res.text());
    status.classList.remove("error");
    status.textContent = fmt(records.length) + " requests loaded";
    if (!records.length) throw new Error("no rows parsed");
    render();
  } catch (e) {
    status.classList.add("error");
    status.textContent = "Failed to load " + DATA_FILE + " — serve this folder over http " +
      "(e.g. python -m http.server) and reload. (" + e.message + ")";
  }
}

/* ---------- range / aggregation ---------- */
function localDay(d) {        // "YYYY-MM-DD" in local time (toISOString would drift across timezones)
  return d.getFullYear() + "-" + String(d.getMonth() + 1).padStart(2, "0") + "-" + String(d.getDate()).padStart(2, "0");
}

function rangeStartDay(range) {
  if (range === "all") return null;
  // calendar mode anchors on today
  const anchor = localDay(new Date());
  const d = new Date(anchor + "T00:00:00");
  d.setDate(d.getDate() - (parseInt(range, 10) - 1));
  return localDay(d);
}

// "Only days with data" mode: the latest X distinct days that have entries
function rangeStartDataDay(range) {
  const days = [...new Set(records.map(r => r.day))].sort();
  return days[Math.max(0, days.length - parseInt(range, 10))];
}

// The X calendar days the window covers (ending today); null for "all".
function dayListForRange(range) {
  if (range === "all") return null;
  const out = [];
  const end = new Date(localDay(new Date()) + "T00:00:00");
  for (let i = parseInt(range, 10) - 1; i >= 0; i--) {
    const d = new Date(end);
    d.setDate(d.getDate() - i);
    out.push(localDay(d));
  }
  return out;
}

// Bucket keys covering the window (so gaps draw as empty bars). null for
// "all" and "entries" — those are derived from the data itself.
function bucketListForRange(range) {
  if (range === "all" || aggMode === "entries") return null;
  if (aggMode === "daily") return dayListForRange(range);
  const start = rangeStartDay(range);
  const today = localDay(new Date());
  const out = [];
  let last = null;
  const d = new Date(start + "T00:00:00");
  while (localDay(d) <= today) {
    const k = bucketKeyForDay(localDay(d), aggMode);
    if (k !== last) { out.push(k); last = k; }
    d.setDate(d.getDate() + 1);
  }
  return out;
}

function filterByRange(range) {
  if (aggMode === "entries" && range !== "all") {
    const start = rangeStartDataDay(range);
    return start ? records.filter(r => r.day >= start) : []; // no records at all
  }
  const start = rangeStartDay(range);
  return records.filter(r => !start || r.day >= start);
}

// Tokens-per-second: sum tokens and sum ms first, then divide (not an average of per-request tps)
// Input tps counts only non-cached input tokens; output tps counts output tokens.
function speedTokens(r, m)  { return m === "output" ? r.output : r.input; }
function speedMs(r, m)      { return m === "output" ? r.outputMs : r.promptMs; }

// Cache Hit % bars: color by how good the hit rate is
function cacheColor(pct) {
  if (pct > 95) return "#1f8b4c";   // deep green
  if (pct > 90) return "#63c76d";   // lighter green
  if (pct > 80) return "#e8c531";   // yellow
  if (pct > 50) return "#f28b82";   // light red
  return "#d1242f";                 // deep red
}

function aggregateSpeedByDay(recs, m, bucketList) {
  const perDay = {};
  const detail = {};
  for (const r of recs) {
    const k = bucketKeyForDay(r.day, aggMode);
    const cell = perDay[k] || (perDay[k] = { tok: 0, ms: 0, cc: 0, ct: 0, pms: 0, os: 0, tms: 0 });
    cell.tok += speedTokens(r, m);
    cell.ms  += speedMs(r, m);
    cell.cc  += r.cached;
    cell.ct  += r.cached + r.input;
    cell.pms += r.promptMs;
    cell.os  += r.outputMs;
    cell.tms += r.promptMs + r.outputMs;
    const d = detail[k] || (detail[k] = { ptok: 0, pms: 0, otok: 0, oms: 0, cc: 0, ct: 0, tms: 0, models: {} });
    d.ptok += r.input;             d.pms += r.promptMs;
    d.otok += r.output;            d.oms += r.outputMs;
    d.cc   += r.cached;            d.ct  += r.cached + r.input;
    d.tms  += r.promptMs + r.outputMs;
    d.models[r.model] = 1;         // which models contribute to this bucket
  }
  if (bucketList) for (const d of bucketList) if (!(d in perDay)) perDay[d] = { tok: 0, ms: 0, cc: 0, ct: 0, pms: 0, os: 0, tms: 0 };
  // values come from the FINAL per-day sums (what the bars draw), so maxTotal
  // always matches the tallest bar — no running-average spikes
  const perVal = {};
  let maxTotal = 0;
  for (const day in perDay) {
    const c = perDay[day];
    perVal[day] = m === "cache"
      ? (c.ct ? c.cc / c.ct * 100 : 0)
      : m === "ot"
      ? (c.tms ? c.pms / c.tms * 100 : 0)
      : (c.ms ? c.tok / c.ms * 1000 : 0);
    if (perVal[day] > maxTotal) maxTotal = perVal[day];
  }
  return { days: Object.keys(perVal).sort(), perDay: perVal, maxTotal, detail };
}

function aggregateByDay(recs, metric, bucketList) {
  // returns { days: [bucketKey...], perDay: { key: { model: value } }, maxTotal, detail }
  // detail keeps raw sums per bucket+model (cached/input/output, or input/output ms
  // for the "time" metric) for the tooltip breakdown
  const timeD = metric === "time";
  const perDay = {};
  const detail = {};
  let maxTotal = 0;
  for (const r of recs) {
    const v = metricOf(r, metric);
    const k = bucketKeyForDay(r.day, aggMode);
    const m = perDay[k] || (perDay[k] = {});
    m[r.model] = (m[r.model] || 0) + v;
    const dm = detail[k] || (detail[k] = {});
    const dc = dm[r.model] || (dm[r.model] = (timeD || metric === "electric") ? { p: 0, o: 0 } : { c: 0, i: 0, o: 0 });
    if (timeD || metric === "electric") { dc.p += r.promptMs; dc.o += r.outputMs; }
    else                                { dc.c += r.cached; dc.i += r.input; dc.o += r.output; }
    let tot = 0;
    for (const bk in m) tot += m[bk];
    if (tot > maxTotal) maxTotal = tot;
  }
  if (bucketList) for (const d of bucketList) if (!(d in perDay)) perDay[d] = {};
  let days;
  if (bucketList) {
    days = bucketList.slice();
    for (const d in perDay) if (!days.includes(d)) days.push(d);
    days.sort();
  } else days = Object.keys(perDay).sort();
  return { days, perDay, maxTotal, detail };
}

function aggregateByModel(recs, metric) {
  // speed group: per-model AVERAGE over the range (sum tokens/ms first, then divide)
  if (isSpeed(metric)) {
    const acc = {};
    for (const r of recs) {
      const cell = acc[r.model] || (acc[r.model] = { tok: 0, ms: 0, cc: 0, ct: 0, os: 0, tms: 0, ptok: 0, pms: 0, otok: 0, oms: 0 });
      cell.tok += speedTokens(r, metric);
      cell.ms  += speedMs(r, metric);
      cell.cc  += r.cached;
      cell.ct  += r.cached + r.input;
      cell.os  += r.outputMs;
      cell.tms += r.promptMs + r.outputMs;
      cell.ptok += r.input;
      cell.pms  += r.promptMs;
      cell.otok += r.output;
      cell.oms  += r.outputMs;
    }
    const perModel = {};
    for (const m in acc) {
      const c = acc[m];
      perModel[m] = metric === "cache"  ? (c.ct  ? c.cc / c.ct  * 100 : 0)
                   : metric === "ot"    ? (c.tms ? c.pms / c.tms * 100 : 0)
                   :                       (c.ms  ? c.tok / c.ms * 1000 : 0);
    }
    // per-model token/time detail for the tps modes (tokens + time + tps in the tooltip)
    const detail = {};
    if (metric === "prompt" || metric === "output") {
      for (const m in acc) {
        const c = acc[m];
        detail[m] = metric === "prompt"
          ? { tok: c.ptok, ms: c.pms }
          : { tok: c.otok, ms: c.oms };
      }
    } else if (metric === "cache") {
      for (const m in acc) {
        const c = acc[m];
        detail[m] = { cc: c.cc, ct: c.ct };
      }
    } else if (metric === "ot") {
      for (const m in acc) {
        const c = acc[m];
        detail[m] = { p: c.pms, o: c.oms };
      }
    }
    return { perModel, detail };
  }

  const perModel = {};
  // per-model raw sums (cached/input/output, or input/output ms for "time") for tooltips
  const timeM = metric === "time";
  const detail = {};
  for (const r of recs) {
    perModel[r.model] = (perModel[r.model] || 0) + metricOf(r, metric);
    const eM = metric === "electric";
    const d = detail[r.model] || (detail[r.model] = (timeM || eM) ? { p: 0, o: 0 } : { c: 0, i: 0, o: 0 });
    if (timeM || eM) { d.p += r.promptMs; d.o += r.outputMs; }
    else             { d.c += r.cached; d.i += r.input; d.o += r.output; }
  }
  return { perModel, detail };
}

/* ---------- formatting ---------- */
function compact(n) {
  if (n >= 1e9) return (n / 1e9).toFixed(1).replace(/\.0$/, "") + "B";
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, "") + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1).replace(/\.0$/, "") + "K";
  return String(n);
}

/* ---------- tooltip ---------- */
const tooltip = document.getElementById("tooltip");

const METRIC_TIPS = {
  tokens:   "cached + input + output tokens",
  outputs:  "output tokens generated",
  requests: "number of requests",
  time:     "total input + output time",
  luna:
    '<div class="tt-text">Luna6 price per MTok</div>' +
    '<div class="tt-grid" style="margin-top:8px">' +
    '<span class="lbl">cached</span><span class="val">$' + LUNA.cached.toFixed(2) + '</span>' +
    '<span class="lbl">input</span><span class="val">$' + LUNA.input.toFixed(2) + '</span>' +
    '<span class="lbl">output</span><span class="val">$' + LUNA.output.toFixed(2) + '</span>' +
    '</div>',
  electric:
    '<div class="tt-text">Rough estimate based on:</div>' +
    '<div class="tt-grid" style="margin-top:8px">' +
    '<span class="lbl">input draw</span><span class="val">' + PWR.pref + ' W</span>' +
    '<span class="lbl">output draw</span><span class="val">' + PWR.gen + ' W</span>' +
    '<span class="lbl">price</span><span class="val">' + PWR.price.toFixed(2) + ' €/kWh</span>' +
    '</div>' +
    '<div class="tt-text" style="margin-top:6px">cost = input time in seconds × ' + PWR.pref + ' W + output time in seconds × ' + PWR.gen + ' W</div>'
};

// Bar tooltip: per-model breakdown for one day
function showBarTooltip(e, day, metric) {
  const perDay = current.perDay[day] || {};
  // a model selection collapses stacks AND the tooltip to that model;
  // also drop models that have no requests in this particular bucket
  const inBucket = m => perDay[m] !== undefined;
  const shown = (selectedModel ? [selectedModel] : models).filter(inBucket);
  const modelTotals = {};
  let total = 0;
  for (const m of shown) {
    const v = perDay[m] || 0;
    modelTotals[m] = v;
    total += v;
  }
  const sorted = shown.slice().sort((a, b) => modelTotals[b] - modelTotals[a]);
  let html = '<div class="tt-title">' + bucketTitle(day) + " — " + metricLabel(metric) + "</div>";

  // Tokens / Luna / Electricity metrics: split each model's total into
  // cached / input / output (or input / output time for electricity)
  if (current.detail && (metric === "luna" || metric === "electric")) {
    const e = metric === "electric";
    const s = curSym(metric);
    const d = current.detail[day] || {};
    // one shared grid per metric (d2 = in/out, d3 = cached/in/out) so
    // columns line up across models
    html += '<div class="tt-detail ' + (e ? "d2" : "d3") + '">';
    for (const m of sorted) {
      const c = d[m] || { c: 0, i: 0, o: 0, p: 0 };
      html += '<div class="tt-name"><span class="tt-dot" style="background:' + modelColor[m] + '"></span>' +
        m + '<span class="tt-model-total">' + fmtValue(metric, modelTotals[m]) + '</span></div>';
      if (e) {
        html += '<span class="tt-cell"><span class="lbl">in</span><span class="num">' + fmtHms(c.p) + ' · €' + ((c.p * PWR.pref) / 3.6e9 * PWR.price).toFixed(4) + '</span></span>' +
          '<span class="tt-cell"><span class="lbl">out</span><span class="num">' + fmtHms(c.o) + ' · €' + ((c.o * PWR.gen) / 3.6e9 * PWR.price).toFixed(4) + '</span></span>';
      } else {
        html += '<span class="tt-cell"><span class="lbl">cached</span><span class="num">' + s + (c.c * LUNA.cached / MTOK).toFixed(4) + '</span></span>' +
          '<span class="tt-cell"><span class="lbl">in</span><span class="num">' + s + (c.i * LUNA.input / MTOK).toFixed(4) + '</span></span>' +
          '<span class="tt-cell"><span class="lbl">out</span><span class="num">' + s + (c.o * LUNA.output / MTOK).toFixed(4) + '</span></span>';
      }
    }
    html += '</div>';
  } else if (current.detail && metric === "tokens") {
    // Tokens: shared cached / in / out grid so columns align across models
    const d = current.detail[day] || {};
    html += '<div class="tt-detail d3">';
    for (const m of sorted) {
      const c = d[m] || { c: 0, i: 0, o: 0 };
      html += '<div class="tt-name"><span class="tt-dot" style="background:' + modelColor[m] + '"></span>' +
        m + '<span class="tt-model-total">' + fmtValue(metric, modelTotals[m]) + '</span></div>';
      html += '<span class="tt-cell"><span class="lbl">cached</span><span class="num">' + fmt(c.c) + '</span></span>' +
        '<span class="tt-cell"><span class="lbl">in</span><span class="num">' + fmt(c.i) + '</span></span>' +
        '<span class="tt-cell"><span class="lbl">out</span><span class="num">' + fmt(c.o) + '</span></span>';
    }
    html += '</div>';
  } else if (current.detail && metric === "time") {
    // Time: per-model in / out (with share %) breakdown, shared grid
    const d = current.detail[day] || {};
    html += '<div class="tt-detail d2">';
    for (const m of sorted) {
      const c = d[m] || { p: 0, o: 0 };
      html += '<div class="tt-name"><span class="tt-dot" style="background:' + modelColor[m] + '"></span>' +
        m + '<span class="tt-model-total">' + fmtValue(metric, modelTotals[m]) + '</span></div>';
      html += '<span class="tt-cell"><span class="lbl">in</span><span class="num">' + fmtHms(c.p) + '</span></span>' +
        '<span class="tt-cell"><span class="lbl">out</span><span class="num">' + fmtHms(c.o) + ' · ' + ((c.p + c.o) ? (c.o / (c.p + c.o) * 100).toFixed(1) : "0.0") + '%</span></span>';
    }
    html += '</div>';
  } else {
    for (const m of sorted) {
      html += '<div class="tt-row"><span><span class="tt-dot" style="background:' + modelColor[m] + '"></span>' +
        m + "</span><span>" + fmtValue(metric, modelTotals[m]) + "</span></div>";
    }
  }
  html += '<div class="tt-row tt-total"><span>Total</span><span>' + fmtValue(metric, total) + "</span></div>";
  tooltip.innerHTML = html;
  tooltip.style.display = "block";
  moveTooltip(e);
}

// Simple text tooltip for metric buttons
function showTip(e, title, text) {
  tooltip.innerHTML = '<div class="tt-title">' + title + '</div><div class="tt-text">' + text + '</div>';
  tooltip.style.display = "block";
  moveTooltip(e);
}

function hideTooltip() {
  tooltip.style.display = "none";
}

function wireTooltip(el, title, text) {
  el.addEventListener("mouseenter", e => showTip(e, title, text));
  el.addEventListener("mousemove", moveTooltip);
  el.addEventListener("mouseleave", hideTooltip);
}

function moveTooltip(e) {
  const pad = 14;
  let x = e.clientX + pad, y = e.clientY + pad;
  const r = tooltip.getBoundingClientRect();
  if (x + r.width > window.innerWidth - 8) x = e.clientX - r.width - pad;
  if (y + r.height > window.innerHeight - 8) y = e.clientY - r.height - pad;
  tooltip.style.left = x + "px";
  tooltip.style.top = y + "px";
}

/* ---------- render ---------- */
let current = { days: [], perDay: {}, maxTotal: 0, metric: "tokens", range: "7" };

function colorFor(i) {
  return MODEL_COLORS[i % MODEL_COLORS.length] || FALLBACK_COLOR;
}

function render() {
  const range = document.getElementById("rangeSel").value;

    // variant grouping: pool records of e.g. "X-xhigh" / "X-high" / "X-vision"
    // under their base name so every aggregation below treats them as one model.
    // Names are restored before render() returns.
    const origModels = records.map(r => r.model);
    if (groupModels) records.forEach((r, i) => { r.model = modelKey(origModels[i]); });

    // re-map the current selection to its group key so toggling the button
    // doesn't silently drop a selection; clear it if nothing matches
    if (selectedModel && !records.some(r => r.model === selectedModel)) {
      const k = modelKey(selectedModel);
      selectedModel = records.some(r => r.model === k) ? k : null;
    }

    models = records.map(r => r.model);
    const uniq = [...new Set(models)];

  const recs = filterByRange(range);
  // only models with at least one request in the selected range,
  // then drop models below the Min requests threshold
  const minReq = Math.max(1, parseInt(document.getElementById("minReqSel").value, 10) || 0);
  const reqCount = {};
  for (const r of recs) reqCount[r.model] = (reqCount[r.model] || 0) + 1;
  models = uniq.filter(m => (reqCount[m] || 0) >= minReq);

  // assign colors after the min-requests filtering: the models that survive
  // the filter get consecutive palette slots, so no palette entries are
  // wasted on models that are filtered out
  modelColor = {};
  models.forEach((m, i) => modelColor[m] = colorFor(i));

  const bucketList = bucketListForRange(range);

  // filtered records: only in-range, above-threshold models — everything downstream
  // (chart, per-model panel, totals) sees just these
  const filtered = minReq ? recs.filter(r => (reqCount[r.model] || 0) >= minReq) : recs;

  // speed group: aggregate over all models, or the selected model
  const speedRecs = selectedModel ? filtered.filter(r => r.model === selectedModel) : filtered;
  let agg;
  if (speedActive) agg = aggregateSpeedByDay(speedRecs, metric, bucketList);
  // main group: with a model selected, rescale the chart to that model only
  else agg = aggregateByDay(
    selectedModel ? filtered.filter(r => r.model === selectedModel) : filtered,
    metric, bucketList);
  const modelAgg = aggregateByModel(filtered, metric);   // always all models — the right panel is the selector

  // speed group: the Total row must aggregate the raw entries (sum tokens /
  // sum ms, sum cached / sum input, …) — NOT sum the per-model averages
  let speedTotal = null;
  if (speedActive) {
    let tok = 0, ms = 0, cc = 0, ct = 0, pms = 0, os = 0, tms = 0;
    for (const r of speedRecs) {
      tok += speedTokens(r, metric);
      ms  += speedMs(r, metric);
      cc  += r.cached;
      ct  += r.cached + r.input;
      pms += r.promptMs;
      os  += r.outputMs;
      tms += r.promptMs + r.outputMs;
    }
    speedTotal = metric === "cache"  ? (ct  ? cc / ct  * 100 : 0)
               : metric === "ot"    ? (tms ? pms / tms * 100 : 0)
               :                       (ms  ? tok / ms * 1000 : 0);
  }

  // a stale selection (e.g. range shrank past the model's data or it fell below
  // the min-requests threshold) clears itself
  if (selectedModel && !modelAgg.perModel[selectedModel]) selectedModel = null;
  syncModelSel();

  current = { ...agg, metric };   // range available on demand via rangeSel

  // subtitle: plain first-to-last date of the in-range data
  let minDate = "", maxDate = "";  // full "YYYY-MM-DD HH:..." so HH:00 sorts below HH:30
  for (const r of filtered) {
    if (!minDate || r.date < minDate) minDate = r.date;
    if (!maxDate || r.date > maxDate) maxDate = r.date;
  }
  document.getElementById("subtitle").textContent =
    filtered.length
      ? shortDay(dayKey(minDate)) + " — " + shortDay(dayKey(maxDate)) + "  ·  " + fmt(filtered.length) + " requests in range"
      : "no data in range";

  syncControls();
  renderChart(agg, metric);
  renderSummary(modelAgg.perModel, modelAgg.detail, metric, speedTotal);

  // restore raw model names for the next render
  records.forEach((r, i) => { r.model = origModels[i]; });
}

// Keeps the two metric button groups, the model dropdown and the
// By-Model row highlights in sync with state (called on every render —
// the buttons themselves still re-render the chart on click).
function syncControls() {
  for (const b of document.querySelectorAll("#metricBtns button"))
    b.classList.toggle("active", !speedActive && b.dataset.metric === metric);
  for (const b of document.querySelectorAll("#speedBtns button"))
    b.classList.toggle("active", speedActive && b.dataset.speed === metric);
}

// Keeps the model dropdown in the controls bar in sync with selectedModel.
function syncModelSel() {
  const sel = document.getElementById("speedModelSel");
  sel.innerHTML = '<option value="">All models</option>' +
    models.map(m => '<option value="' + m + '">' + m + "</option>").join("");
  sel.value = selectedModel || "";
}

function fmtHms(ms) {
  const total = Math.floor(ms / 1000);
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return h + "h " + String(m).padStart(2, "0") + "m " + String(s).padStart(2, "0") + "s";
  if (m > 0) return m + "m " + String(s).padStart(2, "0") + "s";
  return s + "s";
}

function showSpeedDayTooltip(e, day, m, d, scope) {
  const p = d || { ptok: 0, pms: 0, otok: 0, oms: 0, cc: 0, ct: 0, tms: 0 };
  const pTps = p.pms ? p.ptok / p.pms * 1000 : 0;
  const oTps = p.oms ? p.otok / p.oms * 1000 : 0;
  const pct  = p.ct ? p.cc / p.ct * 100 : 0;
  const itPct = p.tms ? p.pms / p.tms * 100 : 0;
  const html =
    '<div class="tt-title">' + bucketTitle(day) + " — " + speedLabel(m) + (scope ? " · " + scope : "") + "</div>" +
    '<div class="tt-grid">' +
    (m === "cache"
      ? '<span class="lbl">input</span><span class="val">' + fmt(p.ct - p.cc) + '</span>' +
        '<span class="lbl">cached</span><span class="val">' + fmt(p.cc) + '</span>' +
        '<span class="lbl">cache hit</span><span class="val">' + pct.toFixed(1) + "%</span>"
      : m === "ot"
      ? '<span class="lbl">input time</span><span class="val">' + fmtHms(p.pms) + '</span>' +
        '<span class="lbl">output time</span><span class="val">' + fmtHms(p.oms) + '</span>' +
        '<span class="lbl">input share</span><span class="val">' + itPct.toFixed(1) + "%</span>"
      : m === "output"
      ? '<span class="lbl">tokens</span><span class="val">' + fmt(p.otok) + '</span>' +
        '<span class="lbl">time</span><span class="val">' + fmtHms(p.oms) + '</span>' +
        '<span class="lbl">tps</span><span class="val">' + oTps.toFixed(1) + '</span>'
      : '<span class="lbl">tokens</span><span class="val">' + fmt(p.ptok) + '</span>' +
        '<span class="lbl">time</span><span class="val">' + fmtHms(p.pms) + '</span>' +
        '<span class="lbl">tps</span><span class="val">' + pTps.toFixed(1) + '</span>') +
    '</div>';
  tooltip.innerHTML = html;
  tooltip.style.display = "block";
  moveTooltip(e);
}

function renderChart(agg, metric) {
  const { days, perDay, maxTotal, detail } = agg;
  const bars = document.getElementById("bars");
  const yAxis = document.getElementById("yAxis");
  const region = bars.parentElement;
  const speed = isSpeed(metric);
  // round the axis top up to clean steps: ×20 for requests, ×$0.05 for luna,
  // tps steps for the speed group (20 out / 200 in), step up from the largest
  // bar for ratio metrics so ticks stay whole percentages
  let top;
  if (speed) {
    if (metric === "cache" || metric === "ot") {
      // step from the largest bar, rounded up; steps of 20/10/5 keep every
      // tick (top / 5) a whole percentage, so no fractional markers exist
      const step = maxTotal > 50 ? 20 : maxTotal > 20 ? 10 : 5;
      top = Math.max(step, Math.ceil((maxTotal || 0) / step) * step);
    } else {
      const step = metric === "prompt" ? 200 : 20;
      top = Math.max(step, Math.ceil((maxTotal || 0) / step) * step);
    }
  }
  else if (metric === "requests") top = Math.max(20, Math.ceil((maxTotal || 1) / 20) * 20);
  else if (metric === "luna")         top = Number((Math.ceil((maxTotal || 1) / 0.05) * 0.05).toFixed(2));
  else if (metric === "electric")     top = Number((Math.ceil((maxTotal || 0.0005) / 0.0005) * 0.0005).toFixed(4));
  else if (metric === "time") {
    // 6 ticks (step = top/5): top = multiple of 25 min so every tick lands
    // on a 5-minute step
    top = Math.ceil((maxTotal || 300000) / 1500000) * 1500000;
  }
  else top = maxTotal || 1;

  // speed group is aggregate over all models (or the selected one); a model
  // selection in the main group collapses the stacks to that model
  const scope = speed ? (selectedModel || "all models") : (selectedModel || "");
  document.getElementById("chartTitle").textContent =
    aggTitle() + " " + (speed ? speedLabel(metric) : metricLabel(metric)) + (scope ? " · " + scope : "");

  // y axis ticks (6 labels, top → 0)
  const ticks = 5;
  yAxis.innerHTML = "";
  const isRatio = metric === "cache" || metric === "ot";
  for (let i = ticks; i >= 0; i--) {
    const el = document.createElement("div");
    el.textContent = speed
      ? Math.round(top * i / ticks) + (isRatio ? "%" : " tps")
      : compactValue(metric, top * i / ticks, top);
    yAxis.appendChild(el);
  }

  // faint grid lines at each tick height (skip the bottom line — it sits on the axis border)
  let grid = region.querySelector(".grid-lines");
  if (!grid) { grid = document.createElement("div"); grid.className = "grid-lines"; region.insertBefore(grid, bars); }
  grid.innerHTML = "";
  for (let i = 1; i <= ticks; i++) {
    const line = document.createElement("div");
    line.className = "grid-line";
    line.style.top = ((ticks - i) / ticks * 100) + "%";
    grid.appendChild(line);
  }

  const labelMap = buildAxisLabels(days);

  const xLabels = document.getElementById("xLabels");
  // dense ranges (yearly) get a 1px gap — fixed gaps can't shrink with flex,
  // and 365 × 4px would overflow the plot on its own
  const gap = days.length > 60 ? "1px" : "4px";
  bars.style.gap = gap;
  xLabels.style.gap = gap;

  bars.innerHTML = "";
  xLabels.innerHTML = "";
  if (!days.length) {
    const d = document.createElement("div");
    d.className = "empty";
    d.style.cssText = "display:flex;align-items:center;justify-content:center;width:100%;height:100%";
    d.textContent = "No data in the selected range";
    bars.appendChild(d);
    return;
  }

  // flat speed bars: the selected model's color, or a neutral light gray
  // for the all-models aggregate (a model color would be misleading)
  const speedCol = selectedModel
    ? (modelColor[selectedModel] || FALLBACK_COLOR)
    : "#a4aeba";

  for (const day of days) {
    const group = document.createElement("div");
    group.className = "bar-group";

    if (speed) {
      // one flat bar per day; colored by cache rate in Cache Hit % mode.
      // All-models aggregate: if only a single model contributed to the bar,
      // tint it with that model's color; mixed bars stay neutral gray.
      const segGroup = document.createElement("div");
      segGroup.className = "bar-seg-group";
      const v = perDay[day] || 0;
      let bg = metric === "cache" ? cacheColor(v) : speedCol;
      if (metric !== "cache" && !selectedModel && detail && detail[day]) {
        const contrib = Object.keys(detail[day].models || {});
        if (contrib.length === 1) bg = modelColor[contrib[0]] || FALLBACK_COLOR;
      }
      const segStack = document.createElement("div");
      segStack.style.height = (v / top * 100) + "%";
      segStack.style.background = bg;
      segStack.style.width = "100%";
      segGroup.appendChild(segStack);
      segGroup.addEventListener("mouseenter", e => showSpeedDayTooltip(e, day, metric, detail && detail[day], scope));
      segGroup.addEventListener("mousemove", moveTooltip);
      segGroup.addEventListener("mouseleave", hideTooltip);
      group.appendChild(segGroup);
    } else {
      // stacked per model (or just the selected model when one is picked)
      const stack = document.createElement("div");
      stack.className = "bar-stack";

      let total = 0;
      for (const m of (selectedModel ? [selectedModel] : models)) {
        const v = perDay[day][m] || 0;
        if (!v) continue;
        total += v;
        const seg = document.createElement("div");
        seg.className = "bar-seg";
        seg.style.height = (v / top * 100) + "%";
        seg.style.background = modelColor[m];
        stack.appendChild(seg);
      }
      if (total === 0) {
        const seg = document.createElement("div");
        seg.className = "bar-seg";
        seg.style.height = "0%";
        stack.appendChild(seg);
      }

      stack.addEventListener("mouseenter", e => showBarTooltip(e, day, metric));
      stack.addEventListener("mousemove", moveTooltip);
      stack.addEventListener("mouseleave", hideTooltip);
      group.appendChild(stack);
    }

    const label = document.createElement("div");
    label.className = "x-label";
    label.textContent = labelMap[day] || "";

    bars.appendChild(group);
    xLabels.appendChild(label);
  }
}

// Builds the tt-grid breakdown HTML from a detail object
// ({c,i,o} for tokens & luna, {p,o} for time & electric)
function breakdownGrid(d, metric) {
  if (metric === "prompt" || metric === "output") {
    const c = d || { tok: 0, ms: 0 };
    const tps = c.ms ? c.tok / c.ms * 1000 : 0;
    return '<span class="lbl">tokens</span><span class="val">' + fmt(c.tok) + '</span>' +
      '<span class="lbl">time</span><span class="val">' + fmtHms(c.ms) + '</span>' +
      '<span class="lbl">tps</span><span class="val">' + tps.toFixed(1) + '</span>';
  }
  if (metric === "cache") {
    const c = d || { cc: 0, ct: 0 };
    const pct = c.ct ? c.cc / c.ct * 100 : 0;
    return '<span class="lbl">input</span><span class="val">' + fmt(c.ct - c.cc) + '</span>' +
      '<span class="lbl">cached</span><span class="val">' + fmt(c.cc) + '</span>' +
      '<span class="lbl">cache hit</span><span class="val">' + pct.toFixed(1) + "%</span>";
  }
  if (metric === "ot") {
    const c = d || { p: 0, o: 0 };
    const share = (c.p + c.o) ? c.p / (c.p + c.o) * 100 : 0;
    return '<span class="lbl">input time</span><span class="val">' + fmtHms(c.p) + '</span>' +
      '<span class="lbl">output time</span><span class="val">' + fmtHms(c.o) + '</span>' +
      '<span class="lbl">input share</span><span class="val">' + share.toFixed(1) + "%</span>";
  }
  if (metric === "time" || metric === "electric") {
    const c = d || { p: 0, o: 0 };
    if (metric === "time") {
      const share = (c.p + c.o) ? c.o / (c.p + c.o) * 100 : 0;
      return '<span class="lbl">input</span><span class="val">' + fmtHms(c.p) + '</span>' +
        '<span class="lbl">output</span><span class="val">' + fmtHms(c.o) + '</span>' +
        '<span class="lbl">output share</span><span class="val">' + share.toFixed(1) + "%</span>";
    }
    return '<span class="lbl">in</span><span class="val">' + fmtHms(c.p) + ' · €' + ((c.p * PWR.pref) / 3.6e9 * PWR.price).toFixed(4) + '</span>' +
      '<span class="lbl">out</span><span class="val">' + fmtHms(c.o) + ' · €' + ((c.o * PWR.gen) / 3.6e9 * PWR.price).toFixed(4) + '</span>';
  }
  const c = d || { c: 0, i: 0, o: 0 };
  const vals = metric === "luna"
    ? ["$" + (c.c * LUNA.cached / MTOK).toFixed(4),
       "$" + (c.i * LUNA.input / MTOK).toFixed(4),
       "$" + (c.o * LUNA.output / MTOK).toFixed(4)]
    : [fmt(c.c), fmt(c.i), fmt(c.o)];
  let g = ['cached', 'input', 'output'].map((lbl, i) =>
    '<span class="lbl">' + lbl + '</span><span class="val">' + vals[i] + '</span>'
  ).join('');
  // tokens metric: also show the cache hit rate
  if (metric === "tokens") {
    const t = c.c + c.i;
    const pct = t ? c.c / t * 100 : 0;
    g += '<span class="lbl">cache hit</span><span class="val">' + pct.toFixed(1) + "%</span>";
  }
  return g;
}

function renderSummary(perModel, detail, metric, speedTotal) {
  const list = document.getElementById("modelList");
  // speed group: total arrives pre-aggregated over the raw entries (render());
  // main group: plain sum of the per-model values
  const total = isSpeed(metric) && speedTotal !== null
    ? speedTotal
    : models.reduce((a, m) => a + (perModel[m] || 0), 0);

  document.getElementById("summaryTitle").textContent =
    (isSpeed(metric) ? speedLabel(metric) : metricLabel(metric)) + " by model";

  // only models with at least one request in range get a row — models that
  // fall out of the range would otherwise show up with a 0 value
  const sorted = models.filter(m => (perModel[m] || 0) !== 0)
    .sort((a, b) => (perModel[b] || 0) - (perModel[a] || 0));
  const maxV = sorted.length ? (perModel[sorted[0]] || 0) : 0;

  list.innerHTML = sorted.map(m => {
    const v = perModel[m] || 0;
    const pct = total ? (v / total * 100).toFixed(1) : "0.0";
    const w = maxV ? (v / maxV * 100) : 0;
    const pctLabel = isSpeed(metric) ? "" : '<span class="model-pct">' + pct + "%</span>";
    return '<div class="model-row" data-model="' + m + '">' +
      '<div class="model-row-head">' +
        '<span class="model-name">' + m + "</span>" +
        '<span class="model-value">' + fmtValue(metric, v) + "</span>" +
      "</div>" +
      '<div class="model-bar-row">' +
        '<div class="model-bar-track"><div class="model-bar-fill" style="width:' + w + '%;background:' + modelColor[m] + '"></div></div>' +
        pctLabel +
      "</div>" +
    "</div>";
  }).join("") || '<div class="empty">No data in range</div>';

  // cached / input / output breakdown on hover for tokens & luna & electric;
  // input / output / output-% for time
  const showBreakdown = !!(detail && (metric === "tokens" || metric === "luna" || metric === "electric" || metric === "time" || metric === "prompt" || metric === "output" || metric === "cache" || metric === "ot"));
  // same breakdown on the Total row, summed across all models
  const sumDetail = showBreakdown ? {} : null;
  if (showBreakdown) for (const m in detail) for (const k in detail[m]) sumDetail[k] = (sumDetail[k] || 0) + detail[m][k];
  for (const row of list.querySelectorAll(".model-row")) {
    const m = row.dataset.model;
    row.classList.toggle("selected", m === selectedModel);
    wireTooltip(row, m, showBreakdown
      ? '<div class="tt-grid">' + breakdownGrid(detail[m], metric) + '</div>'
      : "<span>" + fmtValue(metric, perModel[m] || 0) + "</span>");
    // selecting a model applies to BOTH metric groups; clicking the
    // selected row again switches back to all models
    row.addEventListener("click", () => toggleModelSelected(m));
  }

  const gt = document.getElementById("grandTotal");
  gt.hidden = !total;
  document.getElementById("grandValue").textContent = fmtValue(metric, total);
  if (total) {
    wireTooltip(gt, "Total", showBreakdown
      ? '<div class="tt-grid">' + breakdownGrid(sumDetail, metric) + '</div>'
      : "<span>" + fmtValue(metric, total) + "</span>");
  }
}

// Clicking a model row selects it for both charts; clicking the selected
// row again (or picking "All models" in the dropdown) clears the selection.
function toggleModelSelected(m) {
  selectedModel = selectedModel === m ? null : m;
  render();
}

/* ---------- wiring ---------- */
// Sensible default suggestions when the range changes (e.g. 7 days with a
// weekly aggregation would be a single bar). The user can still pick any
// mode manually afterwards.
function autoAdjustAgg(range) {
  if ((range === "7" && (aggMode === "weekly" || aggMode === "monthly"))
      || (range === "30" && aggMode === "monthly")
      || (range === "365" && aggMode === "daily")) {
    aggMode = range === "365" ? "weekly" : "daily";
    aggSel.value = aggMode;
  }
}

document.getElementById("rangeSel").addEventListener("change", () => {
  autoAdjustAgg(document.getElementById("rangeSel").value);
  render();
});

wireTooltip(document.getElementById("rangeSel"), "Range",
  "Last 7 Days / Last 30 Days / Last 90 Days / Last Year: calendar days ending today.<br>" +
  "Total: everything in the data file.<br>" +
  '<span style="color:var(--text-dim)">Aggregation is suggested automatically for some ranges; you can switch back at any time.</span>');

const aggSel = document.getElementById("aggSel");
wireTooltip(aggSel, "Aggregation",
  "Daily: one bar per calendar day (empty bars for gaps).<br>" +
  "Weekly: bars summed per ISO week (Mon–Sun).<br>" +
  "Monthly: bars summed per calendar month.<br>" +
  "Days with entry: only the X most recent days that have requests — no gaps.<br>" +
  '<span style="color:var(--text-dim)">Suggested automatically for some ranges; you can switch back at any time.</span>');
const rangeSelEl = document.getElementById("rangeSel");
aggSel.addEventListener("change", () => {
  aggMode = aggSel.value;
  // monthly with a short range would be a single bar — widen the range too
  if (aggMode === "monthly" && ["7", "30"].includes(rangeSelEl.value)) {
    rangeSelEl.value = "365";
  }
  render();
});

// styled tooltips on metric buttons
for (const b of document.querySelectorAll("#metricBtns button")) {
  wireTooltip(b, metricLabel(b.dataset.metric), METRIC_TIPS[b.dataset.metric] || "");
}

// tooltips on the speed panel's ratio mode buttons
const cacheSpeedBtn = document.querySelector('#speedBtns button[data-speed="cache"]');
if (cacheSpeedBtn) {
  wireTooltip(cacheSpeedBtn, "Cache Hit %", "cached / (cached + input)<br>summed per group before dividing");
}
const otSpeedBtn = document.querySelector('#speedBtns button[data-speed="ot"]');
if (otSpeedBtn) {
  wireTooltip(otSpeedBtn, "Input time %", "input time / total time<br>summed per group before dividing");
}

// The two button groups are mutually exclusive: whichever is pressed owns
// the single chart, stored in the shared `metric` state.
document.getElementById("metricBtns").addEventListener("click", e => {
  const btn = e.target.closest("button[data-metric]");
  if (!btn || (!speedActive && btn.dataset.metric === metric)) return;
  speedActive = false;
  metric = btn.dataset.metric;
  render();
});

document.getElementById("speedBtns").addEventListener("click", e => {
  const btn = e.target.closest("button[data-speed]");
  if (!btn || (speedActive && btn.dataset.speed === metric)) return;
  speedActive = true;
  metric = btn.dataset.speed;
  render();
});

document.getElementById("speedModelSel").addEventListener("change", e => {
  selectedModel = e.target.value || null;
  render();
});

const groupBtn = document.getElementById("groupBtn");
wireTooltip(groupBtn, "Group variants",
  "Pool model variants (-xhigh, -high, -medium, -low, -vision, -fast) that share a base name into one entry.<br>" +
  '<span style="color:var(--text-dim)">Off = raw names, one entry per variant.</span>');
groupBtn.addEventListener("click", () => {
  groupModels = !groupModels;
  groupBtn.classList.toggle("active", groupModels);
  render();
});

const minReqSel = document.getElementById("minReqSel");
wireTooltip(minReqSel, "Min requests",
  "Hide models with fewer than this many requests in the selected range.<br>" +
  '<span style="color:var(--text-dim)">Applies to the chart, per-model panel and totals.</span>');
minReqSel.addEventListener("input", () => render());

loadData();
