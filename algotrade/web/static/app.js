// Основа страницы: подключение к серверу, график, история, левое меню, каталог активов.
// Индикаторы, стратегии и опционы — в indicators.js, strategy.js, options.js.

// Таймфреймы графика приходят с сервера (/config): собираемые в БД + те, что из них складываются.
let TIMEFRAMES = [["1м", 60], ["5м", 300], ["15м", 900], ["1ч", 3600], ["4ч", 14400], ["1д", 86400], ["1н", 604800]];
let COLLECTED = [60];
const HISTORY_FROM_TF = 60;                               // история из БД — от 1 минуты
const TZ_SHIFT = -new Date().getTimezoneOffset() * 60;   // график рисует время как UTC — сдвигаем в местное
const WEEK = 604800, MONDAY = 345600;                     // 1970-01-05 — понедельник
const MAX_LIVE = 1800;
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

const state = {
  watch: [], series: new Map(), sources: [], usTickers: new Set(), selected: null, pendingSelect: null,
  tf: Number(storageGet("tf") || 60), loadAll: false, barCount: 0, lastTime: 0,
  filter: "", tab: storageGet("tab") || "all", sort: storageGet("sort") || "group",
  favorites: new Set(JSON.parse(storageGet("favorites") || "[]")),
  collapsed: new Set(JSON.parse(storageGet("collapsed") || "[]")),
  logos: new Map(),  // key -> {urls, kind} | "pending"
};
let chart, candles, lowerChart = null, lowerAnchor = null, ws;

function storageGet(k) { try { return localStorage.getItem(k); } catch { return null; } }
function storageSet(k, v) { try { localStorage.setItem(k, v); } catch {} }
const keyOf = e => `${e.source}:${e.symbol}`;
const sourceTitle = id => state.sources.find(s => s.id === id)?.title || id;

// ── классификация инструментов для вкладок и бейджей ─────────────────────
const CATEGORIES = [
  ["all", "Все"], ["fav", "★"], ["crypto", "Крипта"], ["us", "Акции США"], ["ru", "Россия"],
  ["deriv", "Деривативы"], ["opt", "Опционы"],
];
const OPTION_RE = /-\d{6}-[\d.]+-[CP]$/, FUTURE_RE = /:[A-Z]+-\d{6}$/;
const CCXT_IDS = () => new Set(state.sources.filter(s => s.group === "Криптобиржи").map(s => s.id));

function baseOf(symbol) { return symbol.split(/[/:_@-]/)[0].toUpperCase(); }

function classify(e) {
  const s = e.symbol, src = e.source;
  if (CCXT_IDS().has(src)) {
    if (OPTION_RE.test(s)) return { cat: "opt", type: "ОПЦ" };
    const base = baseOf(s);
    const stockBase = state.usTickers.has(base) || (base.endsWith("X") && state.usTickers.has(base.slice(0, -1)))
      || (base.endsWith("ON") && state.usTickers.has(base.slice(0, -2)));
    if (FUTURE_RE.test(s)) return { cat: stockBase ? "us" : "deriv", type: "ФЬЮЧ" };
    if (s.includes(":")) return { cat: stockBase ? "us" : "deriv", type: "ПЕРП" };
    return stockBase ? { cat: "us", type: "ТОКЕН" } : { cat: "crypto", type: "СПОТ" };
  }
  if (src === "moex_iss") return { cat: "ru", type: "АКЦИЯ" };
  if (src === "moex_etf") return { cat: "ru", type: "ФОНД" };
  if (src === "moex_fx") return { cat: "ru", type: "ВАЛЮТА" };
  if (src === "moex_fut") return { cat: "deriv", type: "ФЬЮЧ" };
  if (src === "moex_opt") return { cat: "opt", type: "ОПЦ" };
  if (src === "tinvest") {
    if (s.endsWith("_TQTF")) return { cat: "ru", type: "ФОНД" };
    if (s.endsWith("_SPBFUT") || /FUT/.test(s)) return { cat: "deriv", type: "ФЬЮЧ" };
    return { cat: "ru", type: "АКЦИЯ" };
  }
  if (src === "finam") return s.endsWith("@MISX") ? { cat: "ru", type: "АКЦИЯ" } : { cat: "us", type: "АКЦИЯ" };
  if (src === "finnhub") return { cat: "us", type: "АКЦИЯ" };
  return { cat: "crypto", type: "" };
}

// ── логотипы ─────────────────────────────────────────────────────────────
// Сервер отдаёт список адресов картинки; пробуем по очереди, иначе остаётся буквенный аватар.
const logoQueue = new Map();
let logoTimer = null;

function avatarHtml(source, symbol, cls = "") {
  const base = baseOf(symbol);
  return `<div class="av ${cls}" data-logo="${esc(`${source}:${symbol}`)}" style="background:${avatarColor(base)}"><span>${esc(base.slice(0, 4))}</span></div>`;
}

function wantLogos(items) {
  for (const e of items) {
    const k = keyOf(e);
    if (!state.logos.has(k)) { state.logos.set(k, "pending"); logoQueue.set(k, { source: e.source, symbol: e.symbol }); }
  }
  if (logoQueue.size && !logoTimer) logoTimer = setTimeout(flushLogos, 60);
  applyLogos();
}

async function flushLogos() {
  logoTimer = null;
  const items = [...logoQueue.values()];
  logoQueue.clear();
  try {
    const res = await (await fetch("/logos", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ items }) })).json();
    for (const [k, v] of Object.entries(res.logos || {})) state.logos.set(k, v);
  } catch {
    for (const it of items) state.logos.delete(keyOf(it));
  }
  applyLogos();
}

function applyLogos(root = document) {
  for (const av of root.querySelectorAll(".av[data-logo]:not([data-done])")) {
    const info = state.logos.get(av.dataset.logo);
    if (!info || info === "pending") continue;
    av.dataset.done = "1";
    if (!info.urls || !info.urls.length) continue;
    const img = new Image();
    let i = 0;
    img.alt = "";
    img.className = info.kind || "";
    img.referrerPolicy = "no-referrer";
    img.onload = () => av.classList.add("has-img");
    img.onerror = () => { i += 1; if (i < info.urls.length) img.src = info.urls[i]; else img.remove(); };
    img.src = info.urls[0];
    av.append(img);
  }
}

function avatarColor(text) {
  let h = 0;
  for (const ch of text) h = (h * 31 + ch.charCodeAt(0)) % 360;
  return `linear-gradient(135deg, hsl(${h} 62% 52%), hsl(${(h + 40) % 360} 62% 40%))`;
}

// ── график ───────────────────────────────────────────────────────────────
function chartOptions() {
  return {
    autoSize: true,
    layout: { background: { color: css("--bg") }, textColor: css("--muted"), fontFamily: "Inter, -apple-system, sans-serif" },
    grid: { vertLines: { color: css("--line-soft") }, horzLines: { color: css("--line-soft") } },
    timeScale: { timeVisible: true, secondsVisible: true, borderColor: css("--line"), rightOffset: 4 },
    rightPriceScale: { borderColor: css("--line") },
    crosshair: { mode: LightweightCharts.CrosshairMode.Normal },
  };
}

function makeChart() {
  chart = LightweightCharts.createChart($("chart"), chartOptions());
  candles = chart.addCandlestickSeries({
    upColor: css("--up"), downColor: css("--down"), borderVisible: false,
    wickUpColor: css("--up"), wickDownColor: css("--down"),
  });
  // Дошли до левого края — догружаем более старую историю; нижняя панель едет вместе с графиком.
  chart.timeScale().subscribeVisibleLogicalRangeChange(range => {
    const s = state.series.get(state.selected);
    if (range && s && range.from < 15) loadMore(s, state.tf);
    if (range && lowerChart && !syncing) { syncing = true; lowerChart.timeScale().setVisibleLogicalRange(range); syncing = false; }
  });
}

let syncing = false;
function ensureLower(show) {
  const el = $("lower");
  el.classList.toggle("show", show);
  if (show && !lowerChart) {
    lowerChart = LightweightCharts.createChart(el, chartOptions());
    // невидимая серия со всеми барами: шкала времени совпадает с основным графиком бар в бар
    lowerAnchor = lowerChart.addLineSeries({ visible: false, lastValueVisible: false, priceLineVisible: false });
    const s = state.series.get(state.selected);
    if (s) lowerAnchor.setData(mergedBars(s, state.tf).map(b => ({ time: b.time })));
    lowerChart.timeScale().subscribeVisibleLogicalRangeChange(range => {
      if (range && !syncing) { syncing = true; chart.timeScale().setVisibleLogicalRange(range); syncing = false; }
    });
  }
  chart.applyOptions({ timeScale: { visible: !show } });
  if (show) {
    const r = chart.timeScale().getVisibleLogicalRange();
    if (r) lowerChart.timeScale().setVisibleLogicalRange(r);
  }
  return lowerChart;
}

function decimalsOf(v) {
  const str = String(v); const i = str.indexOf(".");
  return i < 0 ? 0 : Math.min(8, str.length - i - 1);
}

// Начало бара таймфрейма tf для времени t (уже в местном времени).
function align(t, tf) {
  return tf === WEEK ? Math.floor((t - MONDAY) / WEEK) * WEEK + MONDAY : Math.floor(t / tf) * tf;
}
const chartTime = (t, tf) => align(t + TZ_SHIFT, tf);

// Свечи любого мелкого таймфрейма (UTC) -> бары таймфрейма tf (местное время).
function aggregate(list, tf) {
  const out = [];
  for (const c of list) {
    const time = chartTime(c.time, tf), last = out[out.length - 1];
    if (last && last.time === time) {
      last.high = Math.max(last.high, c.high); last.low = Math.min(last.low, c.low); last.close = c.close;
      last.volume += c.volume || 0;
    } else out.push({ time, open: c.open, high: c.high, low: c.low, close: c.close, volume: c.volume || 0 });
  }
  return out;
}

// История с сервера + бары из живых секундных свечей. На стыке открытие берём
// из истории, а экстремумы и закрытие — с учётом живых данных.
function combine(bar, live) {
  if (!bar) return live;
  if (!live) return bar;
  return { time: bar.time, open: bar.open, high: Math.max(bar.high, live.high), low: Math.min(bar.low, live.low), close: live.close, volume: Math.max(bar.volume || 0, live.volume || 0) };
}

function mergedBars(s, tf) {
  const h = tf >= HISTORY_FROM_TF && s.hist[tf] ? aggregate(s.hist[tf].bars, tf) : [];
  const byTime = new Map(h.map(b => [b.time, b]));
  for (const b of aggregate(s.candles, tf)) byTime.set(b.time, combine(byTime.get(b.time), b));
  return [...byTime.values()].sort((a, b) => a.time - b.time);
}

function setData(s, keepPosition) {
  const range = chart.timeScale().getVisibleLogicalRange();
  const data = mergedBars(s, state.tf);
  if (!s.last && data.length)  // без живой цены точность берём из истории
    s.decimals = Math.max(s.decimals, ...data.slice(-50).map(b => Math.min(decimalsOf(b.close), 6)));
  candles.applyOptions({ priceFormat: { type: "price", precision: s.decimals, minMove: 1 / 10 ** s.decimals } });
  candles.setData(data);
  if (lowerAnchor) lowerAnchor.setData(data.map(b => ({ time: b.time })));
  const added = data.length - state.barCount;
  state.barCount = data.length;
  state.lastTime = data.length ? data[data.length - 1].time : 0;
  // История добавилась слева — сдвигаем окно, чтобы картинка не прыгала.
  if (keepPosition && range && added > 0) chart.timeScale().setVisibleLogicalRange({ from: range.from + added, to: range.to + added });
  Indicators.refresh(data);
  Strategy.redraw();
}

async function render() {
  let s = state.series.get(state.selected);
  if (!s && state.selected) {  // живых котировок ещё нет (или источник недоступен) — строим по истории
    s = newSeries(state.selected);
    state.series.set(state.selected, s);
    s.row = $("list").querySelector(`.row[data-key="${CSS.escape(state.selected)}"]`);
  }
  $("empty").style.display = s ? "none" : "grid";
  $("empty").textContent = state.watch.length ? (state.selected ? "Ждём первые котировки…" : "Выберите инструмент слева") : "Список пуст — нажмите «＋ Добавить активы»";
  renderHeader();
  renderAlternatives();
  if (!s) { renderHistoryStatus(); return; }
  if (!s.liveLoaded) {  // секундные свечи с момента запуска сервера
    s.liveLoaded = true;
    try {
      const res = await (await fetch(`/live?key=${encodeURIComponent(s.key)}`)).json();
      const firstT = s.candles.length ? s.candles[0].time : Infinity;
      s.candles = res.candles.filter(c => c.time < firstT).concat(s.candles).slice(-MAX_LIVE);
    } catch {}
    if (s.key !== state.selected) return;
  }
  chart.applyOptions({ timeScale: { secondsVisible: state.tf < 60 } });
  state.barCount = 0;
  setData(s, false);
  chart.timeScale().scrollToRealTime();
  renderHistoryStatus();
  if (state.tf >= HISTORY_FROM_TF) loadMore(s, state.tf);
}

function renderHeader() {
  const s = state.series.get(state.selected);
  const entry = state.watch.find(e => keyOf(e) === state.selected);
  $("title").textContent = entry ? `${entry.symbol} · ${entry.name || sourceTitle(entry.source)}${entry.exchange ? " · " + entry.exchange : ""}` : "—";
  const avKey = entry ? keyOf(entry) : "";
  if ($("titleAv").dataset.key !== avKey) {
    $("titleAv").dataset.key = avKey;
    $("titleAv").innerHTML = entry ? avatarHtml(entry.source, entry.symbol, "lg") : "";
    if (entry) wantLogos([entry]);
  }
  if (!s || !s.last) { $("price").textContent = ""; $("meta").textContent = ""; return; }
  const l = s.last;
  $("price").textContent = `${l.price} ${l.currency || ""}`;
  $("price").className = changeClass(s);
  const parts = [];
  if (l.bid != null && l.ask != null) parts.push(`bid ${l.bid} / ask ${l.ask}`);
  parts.push(new Date(l.ts).toLocaleTimeString());
  if (l.delayed) parts.push("данные с задержкой 15 мин");
  $("meta").textContent = parts.join("  ·  ");
}

// ── переключение источника ───────────────────────────────────────────────
// Источник один — T-Invest, переключать нечего (в TradingBot здесь был выбор биржи).
async function renderAlternatives() {}

// ── история ──────────────────────────────────────────────────────────────
function histOf(s, tf) {
  return (s.hist[tf] ||= { bars: [], done: false, loading: false, error: null });
}

async function loadMore(s, tf) {
  if (tf < HISTORY_FROM_TF) return;
  const h = histOf(s, tf);
  if (h.loading || h.done) return;
  h.loading = true; renderHistoryStatus();
  const before = h.bars.length ? h.bars[0].time : "";
  try {
    const res = await (await fetch(`/history?key=${encodeURIComponent(s.key)}&tf=${tf}&before=${before}`)).json();
    const oldest = h.bars.length ? h.bars[0].time : Infinity;
    h.bars = res.candles.filter(c => c.time < oldest).concat(h.bars);
    h.done = res.done;
    h.unsupported = !!res.unsupported;
    h.error = res.error || null;
    if (res.source && res.source !== s.source) h.via = res.source;
  } catch (e) {
    h.error = String(e); h.done = true;
  }
  h.loading = false;
  const visible = s.key === state.selected && tf === state.tf;
  if (visible) { setData(s, true); renderHistoryStatus(); }
  if (visible && state.loadAll && !h.done) loadMore(s, tf);
  else if (h.done) state.loadAll = false;
}

function renderHistoryStatus() {
  const el = $("hist"), btn = $("all");
  const s = state.series.get(state.selected);
  btn.hidden = true;
  if (!s) { el.textContent = ""; return; }
  if (state.tf < HISTORY_FROM_TF) { el.textContent = "история — от 1 минуты"; return; }
  const h = histOf(s, state.tf);
  const from = h.bars.length ? new Date(h.bars[0].time * 1000).toLocaleDateString() : null;
  if (h.unsupported) el.textContent = "источник не даёт историю";
  else if (h.error) el.textContent = `история недоступна: ${h.error}`;
  else if (h.loading) el.textContent = from ? `история с ${from}, загружаю ещё…` : "загружаю историю…";
  else if (from) el.textContent = (h.done ? `вся история: с ${from}` : `история с ${from}`) + (h.via ? ` · данные ${sourceTitle(h.via)} (основной источник недоступен)` : "");
  else el.textContent = h.done ? "истории нет" : "";
  btn.hidden = h.done || h.unsupported || !!h.error;
  btn.textContent = state.loadAll ? "загружаю…" : "⏮ вся история";
}

// ── левое меню ───────────────────────────────────────────────────────────
function changePct(s) {
  if (!s || !s.last || !s.first) return null;
  return (Number(s.last.price) / s.first - 1) * 100;
}
function changeClass(s) {
  const p = changePct(s);
  return p == null || Math.abs(p) < 1e-9 ? "" : p > 0 ? "up" : "down";
}
function changeText(s) {
  const p = changePct(s);
  return p == null ? "" : `${p >= 0 ? "+" : ""}${p.toFixed(2)}%`;
}

function visibleEntries() {
  const f = state.filter.toUpperCase();
  return state.watch.filter(e => {
    if (f && !e.symbol.toUpperCase().includes(f) && !sourceTitle(e.source).toUpperCase().includes(f)) return false;
    if (state.tab === "all") return true;
    if (state.tab === "fav") return state.favorites.has(keyOf(e));
    return classify(e).cat === state.tab;
  });
}

function renderTabs() {
  const counts = { all: state.watch.length, fav: 0 };
  for (const e of state.watch) {
    const c = classify(e).cat;
    counts[c] = (counts[c] || 0) + 1;
    if (state.favorites.has(keyOf(e))) counts.fav++;
  }
  const box = $("tabs");
  box.replaceChildren();
  for (const [id, title] of CATEGORIES) {
    if (id !== "all" && !counts[id] && state.tab !== id) continue;
    const b = document.createElement("button");
    b.className = "tab" + (state.tab === id ? " on" : "");
    b.innerHTML = `${esc(title)} <b>${counts[id] || 0}</b>`;
    b.onclick = () => { state.tab = id; storageSet("tab", id); renderList(); };
    box.append(b);
  }
}

function renderList() {
  renderTabs();
  const list = $("list"), entries = visibleEntries();
  const frag = document.createDocumentFragment();
  if (!entries.length) {
    const d = document.createElement("div");
    d.className = "empty-list";
    d.textContent = state.watch.length ? "Ничего не найдено" : "Список пуст. Нажмите «＋ Добавить активы».";
    frag.append(d);
  }
  if (state.sort === "group") {
    const groups = new Map();
    for (const e of [...entries].sort((a, b) => keyOf(a).localeCompare(keyOf(b)))) {
      if (!groups.has(e.source)) groups.set(e.source, []);
      groups.get(e.source).push(e);
    }
    for (const [source, items] of groups) {
      const g = document.createElement("div");
      const collapsed = state.collapsed.has(source);
      g.className = "group" + (collapsed ? " collapsed" : "");
      g.innerHTML = `<span class="chev">▾</span>${esc(sourceTitle(source))}<span class="cnt">${items.length}</span>`;
      g.onclick = () => {
        collapsed ? state.collapsed.delete(source) : state.collapsed.add(source);
        storageSet("collapsed", JSON.stringify([...state.collapsed]));
        renderList();
      };
      frag.append(g);
      if (!collapsed) for (const e of items) frag.append(makeRow(e));
    }
  } else {
    const sorted = [...entries];
    if (state.sort === "name") sorted.sort((a, b) => a.symbol.localeCompare(b.symbol));
    else {
      const sign = state.sort === "gain" ? -1 : 1;
      sorted.sort((a, b) => sign * ((changePct(state.series.get(keyOf(a))) ?? -Infinity * sign) - (changePct(state.series.get(keyOf(b))) ?? -Infinity * sign)));
    }
    for (const e of sorted) frag.append(makeRow(e));
  }
  for (const s of state.series.values()) s.row = null;
  list.replaceChildren(frag);
  wantLogos(entries);
  for (const row of list.querySelectorAll(".row")) {
    const s = state.series.get(row.dataset.key);
    if (s) { s.row = row; fillRow(s); }
  }
}

function makeRow(e) {
  const key = keyOf(e), { type } = classify(e);
  const row = document.createElement("div");
  row.className = "row" + (key === state.selected ? " active" : "");
  row.dataset.key = key;
  const base = baseOf(e.symbol);
  const rest = e.symbol.slice(base.length);
  row.innerHTML = `
    ${avatarHtml(e.source, e.symbol)}
    <div class="nm"><span class="sym">${esc(base)}<small>${esc(rest)}</small></span>
      <div class="meta">${type ? `<span class="chip">${type}</span>` : ""}<span class="chip src">${esc(sourceTitle(e.source))}</span></div></div>
    <svg class="spark" viewBox="0 0 64 24" preserveAspectRatio="none"><polyline points=""/></svg>
    <div class="qt"><span class="px">—</span><span class="chg"></span></div>
    <div class="tools"><button class="star${state.favorites.has(key) ? " on" : ""}" title="В избранное">★</button><button class="x" title="Убрать из списка">✕</button></div>`;
  row.onclick = () => select(key);
  row.querySelector(".star").onclick = ev => {
    ev.stopPropagation();
    state.favorites.has(key) ? state.favorites.delete(key) : state.favorites.add(key);
    storageSet("favorites", JSON.stringify([...state.favorites]));
    renderList();
  };
  row.querySelector(".x").onclick = ev => { ev.stopPropagation(); send({ type: "remove", keys: [key] }); };
  return row;
}

function fillRow(s) {
  const row = s.row;
  if (!row || !s.last) return;
  if (s.last.delayed && !row.querySelector(".chip.delay"))
    row.querySelector(".meta").insertAdjacentHTML("afterbegin", '<span class="chip delay">15 мин</span>');
  updateRow(s);
  drawSpark(s);
}

function updateRow(s, prevPrice) {
  if (!s.row || !s.last) return;
  const px = s.row.querySelector(".px");
  px.textContent = s.last.price;
  const chg = s.row.querySelector(".chg");
  chg.textContent = changeText(s) || "0.00%"; chg.className = "chg " + changeClass(s);
  if (prevPrice != null && prevPrice !== s.last.price) {
    const cls = Number(s.last.price) > Number(prevPrice) ? "flash-up" : "flash-down";
    px.classList.remove("flash-up", "flash-down"); void px.offsetWidth; px.classList.add(cls);
    clearTimeout(s.flashTimer); s.flashTimer = setTimeout(() => px.classList.remove(cls), 600);
  }
}

// мини-график: последние ~60 цен, точка раз в 3 секунды
function sampleSpark(s) {
  const now = Date.now(), price = Number(s.last.price);
  if (!s.spark) s.spark = [];
  if (!s.sparkAt || now - s.sparkAt > 3000) { s.spark.push(price); s.sparkAt = now; if (s.spark.length > 60) s.spark.shift(); return true; }
  s.spark[s.spark.length - 1] = price;
  return false;
}

function drawSpark(s) {
  const line = s.row?.querySelector(".spark polyline");
  if (!line || !s.spark || s.spark.length < 2) return;
  const min = Math.min(...s.spark), max = Math.max(...s.spark), span = max - min || 1;
  line.setAttribute("points", s.spark.map((v, i) => `${(i / (s.spark.length - 1)) * 64},${22 - ((v - min) / span) * 20}`).join(" "));
  line.style.stroke = s.spark[s.spark.length - 1] >= s.spark[0] ? css("--up") : css("--down");
}

function select(key) {
  state.selected = key; state.loadAll = false;
  storageSet("selected", key);
  for (const row of $("list").querySelectorAll(".row")) row.classList.toggle("active", row.dataset.key === key);
  Strategy.onSelect();
  Collect.onSelect();
  render();
}

// ── данные с сервера ─────────────────────────────────────────────────────
function newSeries(key) {
  const [source, ...rest] = key.split(":");
  return { key, source, symbol: rest.join(":"), candles: [], decimals: 0, hist: {}, first: null, liveLoaded: false };
}

let indicatorTimer = null;
function upsert(item) {
  if (!state.watch.some(e => keyOf(e) === item.key)) return;
  let s = state.series.get(item.key), isNew = false;
  if (!s) {
    s = newSeries(item.key);
    state.series.set(item.key, s); isNew = true;
    s.row = $("list").querySelector(`.row[data-key="${CSS.escape(item.key)}"]`);
  }
  const prev = s.last?.price, wasEmpty = !s.last;
  s.last = item.last;
  if (s.first == null) s.first = Number(item.last.price);
  s.decimals = Math.max(s.decimals, decimalsOf(item.last.price));
  const c = item.candle, list = s.candles, tail = list[list.length - 1];
  if (tail && tail.time === c.time) list[list.length - 1] = c;
  else if (!tail || c.time > tail.time) { list.push(c); if (list.length > MAX_LIVE) list.shift(); }
  const sparkMoved = sampleSpark(s);
  if (isNew || wasEmpty) { fillRow(s); if (s.key === state.selected) render(); return; }
  updateRow(s, prev);
  if (sparkMoved) drawSpark(s);
  if (s.key === state.selected) {
    // пересобираем только текущий бар: живые секунды этого бара + бар из истории
    const tf = state.tf, start = chartTime(c.time, tf), inBar = [];
    for (let i = list.length - 1; i >= 0 && chartTime(list[i].time, tf) === start; i--) inBar.unshift(list[i]);
    const hist = tf >= HISTORY_FROM_TF && s.hist[tf] ? aggregate(s.hist[tf].bars.slice(-Math.ceil(tf / 60) - 1), tf).find(b => b.time === start) : null;
    const bar = combine(hist, aggregate(inBar, tf)[0]);
    if (bar && bar.time >= state.lastTime) {
      if (bar.time > state.lastTime) {
        state.barCount++; state.lastTime = bar.time;
        if (lowerAnchor) lowerAnchor.update({ time: bar.time });
      }
      candles.update(bar);
      if (!indicatorTimer) indicatorTimer = setTimeout(() => { indicatorTimer = null; Indicators.refresh(mergedBars(s, state.tf)); }, 1000);
    }
    renderHeader();
  }
}

function ensureSelection() {
  const keys = new Set(state.watch.map(keyOf));
  if (state.pendingSelect && keys.has(state.pendingSelect)) { state.selected = state.pendingSelect; state.pendingSelect = null; }
  if (!keys.has(state.selected)) {
    const saved = storageGet("selected");
    state.selected = keys.has(saved) ? saved : state.watch[0] ? keyOf(state.watch[0]) : null;
  }
}

function onWatchlist(items) {
  const before = state.selected;
  state.watch = items;
  const keys = new Set(items.map(keyOf));
  for (const key of [...state.series.keys()]) if (!keys.has(key)) state.series.delete(key);
  ensureSelection();
  renderList();
  if (state.selected !== before) { Strategy.onSelect(); render(); }
  if ($("catalog").open) renderResults();
  Collect.onSelect();
}

function onInit(msg) {
  const old = state.series;
  state.series = new Map();
  for (const s of msg.series) {
    const prev = old.get(s.key);
    state.series.set(s.key, Object.assign(newSeries(s.key), {
      last: s.last, first: s.first, decimals: decimalsOf(s.last.price),
      candles: [s.candle], hist: prev?.hist || {}, spark: prev?.spark || [Number(s.last.price)],
    }));
  }
  $("logs").replaceChildren();
  msg.logs.forEach(addLog);
  state.watch = msg.watchlist;
  ensureSelection();
  renderList(); render();
}

function addLog(item) {
  const el = document.createElement("div");
  el.className = item.level;
  el.textContent = `${new Date(item.ts * 1000).toLocaleTimeString()}  ${item.msg}`;
  const logs = $("logs");
  logs.prepend(el);
  while (logs.children.length > 50) logs.lastChild.remove();
}

function send(msg) { if (ws?.readyState === WebSocket.OPEN) ws.send(JSON.stringify(msg)); }

function connect() {
  const status = $("status");
  ws = new WebSocket(`${location.protocol === "https:" ? "wss" : "ws"}://${location.host}/ws`);
  ws.onopen = () => { status.className = "ok"; status.lastChild.textContent = "онлайн"; };
  ws.onclose = () => {
    status.className = ""; status.lastChild.textContent = "нет связи, переподключаюсь…";
    setTimeout(connect, 2000);
  };
  ws.onmessage = ev => {
    const msg = JSON.parse(ev.data);
    if (msg.type === "init") onInit(msg);
    else if (msg.type === "batch") msg.items.forEach(upsert);
    else if (msg.type === "watchlist") onWatchlist(msg.items);
    else if (msg.type === "log") addLog(msg.item);
    else if (msg.type === "settings") onSettings(msg.changed || []);
    else if (msg.type === "error") addLog({ level: "ERROR", msg: msg.msg, ts: Date.now() / 1000 });
  };
}

// ── каталог ──────────────────────────────────────────────────────────────
const cat = { source: null, results: [], label: "" };

async function loadSources() {
  try {
    const res = await (await fetch("/sources")).json();
    state.sources = res.items;
    state.usTickers = new Set(res.us_tickers || []);
  } catch {}
}

async function openCatalog() {
  await loadSources();
  renderSources();
  $("catalog").showModal();
  if (!cat.source) pickSource(storageGet("catSource") || "tinvest");
  else $("q").focus();
}

function renderSources() {
  const box = $("srcList");
  box.replaceChildren();
  let group = null;
  for (const s of state.sources) {
    if (s.group !== group) {
      group = s.group;
      const g = document.createElement("div"); g.className = "group"; g.textContent = group; box.append(g);
    }
    const b = document.createElement("button");
    b.className = "src" + (s.id === cat.source ? " on" : "") + (s.ready ? "" : " off");
    b.innerHTML = `<b>${esc(s.title)}</b><small>${esc(s.ready ? s.note : `нужен ${s.need}`)}</small>`;
    b.onclick = () => pickSource(s.id);
    box.append(b);
  }
}

function pickSource(id) {
  const s = state.sources.find(x => x.id === id) || state.sources[0];
  if (!s) return;
  cat.source = s.id; storageSet("catSource", s.id);
  renderSources();
  $("srcTitle").textContent = s.title;
  $("srcNote").textContent = s.ready ? `— ${s.note}` : `— чтобы подключить, задайте ${s.need} в .env и перезапустите сервер`;
  const presets = $("presets");
  presets.replaceChildren();
  for (const p of s.presets) {
    const b = document.createElement("button");
    b.className = "btn sm"; b.textContent = p.title; b.disabled = !s.ready;
    b.onclick = () => runPreset(s.id, p);
    presets.append(b);
  }
  $("q").disabled = !s.ready;
  cat.results = []; cat.label = "";
  renderResults(s.ready ? "Выберите набор или найдите инструмент по тикеру." : "Источник не настроен.");
  if (s.ready) $("q").focus();
}

async function runPreset(source, preset) {
  renderResults("Загружаю набор…");
  const res = await (await fetch(`/preset?source=${encodeURIComponent(source)}&id=${encodeURIComponent(preset.id)}`)).json();
  if (cat.source !== source) return;
  cat.results = (res.symbols || []).map(symbol => ({ symbol }));
  cat.label = preset.title;
  renderResults(res.error ? `Ошибка: ${res.error}` : "Набор пуст.");
}

async function runSearch(ev) {
  ev.preventDefault();
  const q = $("q").value.trim(), source = cat.source;
  if (!q || !source) return;
  renderResults("Ищу…");
  const res = await (await fetch(`/search?source=${encodeURIComponent(source)}&q=${encodeURIComponent(q)}`)).json();
  if (cat.source !== source) return;
  cat.results = res.items || [];
  cat.label = `поиск «${q}»`;
  renderResults(res.error ? `Ошибка: ${res.error}` : "Ничего не найдено.");
}

function renderResults(emptyText) {
  const box = $("results"), watched = new Set(state.watch.map(keyOf));
  box.replaceChildren();
  if (!cat.results.length) {
    const info = document.createElement("div"); info.id = "resInfo";
    info.textContent = emptyText || "Ничего не найдено.";
    box.append(info);
  }
  const frag = document.createDocumentFragment();
  let fresh = 0;
  for (const r of cat.results) {
    const key = `${cat.source}:${r.symbol}`, has = watched.has(key);
    if (!has) fresh++;
    const row = document.createElement("div");
    row.className = "res";
    row.innerHTML = `${avatarHtml(cat.source, r.symbol, "sm")}<span><b>${esc(r.symbol)}</b> <small>${esc(r.name || "")}</small></span><span class="type">${esc(r.type || "")}</span><button class="btn add">${has ? "✓" : "+"}</button>`;
    const b = row.querySelector(".add");
    b.disabled = has; b.title = has ? "уже в списке" : "добавить";
    b.onclick = () => send({ type: "add", items: [{ source: cat.source, symbol: r.symbol }] });
    frag.append(row);
  }
  box.append(frag);
  wantLogos(cat.results.slice(0, 300).map(r => ({ source: cat.source, symbol: r.symbol })));
  $("resCount").textContent = cat.results.length ? `${cat.label}: ${cat.results.length}, новых ${fresh}` : "";
  const all = $("addAll");
  all.disabled = !fresh;
  all.textContent = fresh ? `Добавить все (${fresh})` : "Добавить все";
}

function addAll() {
  const watched = new Set(state.watch.map(keyOf));
  const items = cat.results.map(r => ({ source: cat.source, symbol: r.symbol })).filter(e => !watched.has(keyOf(e)));
  if (items.length) send({ type: "add", items });
}

// всплывающие меню: открыть у кнопки, закрыть по клику мимо
function openPop(pop, anchor) {
  const r = anchor.getBoundingClientRect();
  pop.classList.add("show");
  const w = pop.offsetWidth;
  pop.style.left = `${Math.max(8, Math.min(r.left, innerWidth - w - 8))}px`;
  pop.style.top = `${r.bottom + 6}px`;
}
document.addEventListener("mousedown", ev => {
  for (const pop of document.querySelectorAll(".pop.show")) if (!pop.contains(ev.target) && !ev.target.closest("[data-pop]")) pop.classList.remove("show");
});

// ── управление ───────────────────────────────────────────────────────────
function renderTfButtons() {
  const box = $("tf");
  box.textContent = "";
  for (const [label, sec] of TIMEFRAMES) {
    const b = document.createElement("button");
    b.textContent = label; b.className = sec === state.tf ? "on" : "";
    b.onclick = () => {
      state.tf = sec; state.loadAll = false; storageSet("tf", sec);
      [...box.children].forEach(x => x.classList.toggle("on", x === b));
      Strategy.onSelect();
      render();
    };
    box.append(b);
  }
}

// настройки изменили в окне «Настройки» (в этой или другой вкладке)
async function onSettings(changed) {
  if (changed.includes("TIMEFRAMES")) {
    await loadConfig();
    renderTfButtons();
    Strategy.onSelect();
    render();
  }
  Collect.onSettings(changed);
}

function makeControls() {
  renderTfButtons();
  $("all").onclick = () => {
    const s = state.series.get(state.selected);
    if (!s) return;
    state.loadAll = true; renderHistoryStatus();
    loadMore(s, state.tf);
  };
  $("filter").oninput = ev => { state.filter = ev.target.value; renderList(); };
  $("sort").value = state.sort;
  $("sort").onchange = ev => { state.sort = ev.target.value; storageSet("sort", state.sort); renderList(); };
  $("addBtn").onclick = openCatalog;
  $("searchForm").onsubmit = runSearch;
  $("addAll").onclick = addAll;
  for (const b of document.querySelectorAll("[data-close]")) b.onclick = () => b.closest("dialog").close();
  setInterval(() => { if (state.sort === "gain" || state.sort === "loss") renderList(); }, 15000);
}

async function loadConfig() {
  try {
    const cfg = await (await fetch("/config")).json();
    if (cfg.timeframes?.length) TIMEFRAMES = cfg.timeframes;
    if (cfg.collected_seconds?.length) COLLECTED = cfg.collected_seconds;
  } catch {}
  if (!TIMEFRAMES.some(t => t[1] === state.tf)) state.tf = TIMEFRAMES[0][1];
}

async function boot() {
  await loadConfig();
  makeChart();
  makeControls();
  Indicators.init();
  Strategy.init();
  Collect.init();
  loadSources().then(() => { renderList(); renderHeader(); });
  connect();
}
