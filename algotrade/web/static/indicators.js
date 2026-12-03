// Индикаторы на графике: считаются в браузере по тем же барам, что и свечи.
// Формулы — как в Pine Script (EMA/RMA начинаются с SMA, stdev по генеральной совокупности).

const TA = (() => {
  const isNa = v => v == null || Number.isNaN(v);
  const sma = (src, n) => {
    const out = new Array(src.length).fill(null); let sum = 0, cnt = 0;
    for (let i = 0; i < src.length; i++) {
      sum += src[i]; cnt++;
      if (cnt > n) { sum -= src[i - n]; cnt--; }
      if (cnt === n) out[i] = sum / n;
    }
    return out;
  };
  const smooth = (src, n, alpha) => {
    const out = new Array(src.length).fill(null); let prev = null, seed = 0, cnt = 0;
    for (let i = 0; i < src.length; i++) {
      const v = src[i];
      if (isNa(v)) { out[i] = prev; continue; }
      if (prev == null) { seed += v; cnt++; if (cnt === n) prev = seed / n; }
      else prev = alpha * v + (1 - alpha) * prev;
      out[i] = prev;
    }
    return out;
  };
  const ema = (src, n) => smooth(src, n, 2 / (n + 1));
  const rma = (src, n) => smooth(src, n, 1 / n);
  const wma = (src, n) => src.map((_, i) => {
    if (i < n - 1) return null;
    let s = 0; for (let k = 0; k < n; k++) s += src[i - n + 1 + k] * (k + 1);
    return s / (n * (n + 1) / 2);
  });
  const stdev = (src, n) => src.map((_, i) => {
    if (i < n - 1) return null;
    const w = src.slice(i - n + 1, i + 1), m = w.reduce((a, b) => a + b, 0) / n;
    return Math.sqrt(w.reduce((a, b) => a + (b - m) ** 2, 0) / n);
  });
  const rsi = (src, n) => {
    const up = [null], down = [null];
    for (let i = 1; i < src.length; i++) { const d = src[i] - src[i - 1]; up.push(Math.max(d, 0)); down.push(Math.max(-d, 0)); }
    const ru = rma(up, n), rd = rma(down, n);
    return ru.map((u, i) => isNa(u) || isNa(rd[i]) ? null : rd[i] === 0 ? (u === 0 ? 50 : 100) : 100 - 100 / (1 + u / rd[i]));
  };
  const minus = (a, b) => a.map((v, i) => isNa(v) || isNa(b[i]) ? null : v - b[i]);
  const window = (src, n, fn) => src.map((_, i) => i < n - 1 ? null : fn(...src.slice(i - n + 1, i + 1)));
  return { isNa, sma, ema, rma, wma, stdev, rsi, minus, window };
})();

const Indicators = (() => {
  const PALETTE = ["#5b8cff", "#f59e0b", "#a855f7", "#14b8a6", "#ec4899", "#84cc16", "#f97316", "#06b6d4"];
  const col = bars => ({
    open: bars.map(b => b.open), high: bars.map(b => b.high), low: bars.map(b => b.low),
    close: bars.map(b => b.close), volume: bars.map(b => b.volume || 0),
  });
  // calc(bars, params) -> [{name, values, kind?: "line"|"hist", color?}]
  const DEFS = {
    sma: { title: "SMA — скользящая средняя", short: "SMA", pane: "price", params: { length: 20 },
      calc: (b, p) => [{ values: TA.sma(col(b).close, p.length) }] },
    ema: { title: "EMA — экспоненциальная средняя", short: "EMA", pane: "price", params: { length: 50 },
      calc: (b, p) => [{ values: TA.ema(col(b).close, p.length) }] },
    wma: { title: "WMA — взвешенная средняя", short: "WMA", pane: "price", params: { length: 20 },
      calc: (b, p) => [{ values: TA.wma(col(b).close, p.length) }] },
    bb: { title: "Полосы Боллинджера", short: "BB", pane: "price", params: { length: 20, mult: 2 },
      calc: (b, p) => {
        const c = col(b).close, mid = TA.sma(c, p.length), sd = TA.stdev(c, p.length);
        const up = mid.map((m, i) => m == null ? null : m + p.mult * sd[i]);
        const lo = mid.map((m, i) => m == null ? null : m - p.mult * sd[i]);
        return [{ name: "верх", values: up }, { name: "середина", values: mid, dashed: true }, { name: "низ", values: lo }];
      } },
    vwap: { title: "VWAP (накопительная)", short: "VWAP", pane: "price", params: {},
      calc: b => {
        let pv = 0, v = 0;
        return [{ values: b.map(x => { const tp = (x.high + x.low + x.close) / 3; pv += tp * (x.volume || 0); v += x.volume || 0; return v ? pv / v : tp; }) }];
      } },
    rsi: { title: "RSI — индекс относительной силы", short: "RSI", pane: "lower", params: { length: 14 }, levels: [30, 70],
      calc: (b, p) => [{ values: TA.rsi(col(b).close, p.length) }] },
    macd: { title: "MACD", short: "MACD", pane: "lower", params: { fast: 12, slow: 26, signal: 9 },
      calc: (b, p) => {
        const c = col(b).close, m = TA.minus(TA.ema(c, p.fast), TA.ema(c, p.slow));
        const firstIdx = m.findIndex(v => v != null);
        const sig = new Array(m.length).fill(null);
        if (firstIdx >= 0) TA.ema(m.slice(firstIdx), p.signal).forEach((v, i) => { sig[firstIdx + i] = v; });
        return [{ name: "гистограмма", values: TA.minus(m, sig), kind: "hist" }, { name: "MACD", values: m }, { name: "сигнал", values: sig, color: "#f59e0b" }];
      } },
    stoch: { title: "Стохастик", short: "Stoch", pane: "lower", params: { length: 14, smooth: 3 }, levels: [20, 80],
      calc: (b, p) => {
        const c = col(b), hh = TA.window(c.high, p.length, Math.max), ll = TA.window(c.low, p.length, Math.min);
        const raw = c.close.map((v, i) => hh[i] == null ? null : hh[i] === ll[i] ? 50 : 100 * (v - ll[i]) / (hh[i] - ll[i]));
        const start = raw.findIndex(v => v != null), k = new Array(raw.length).fill(null), d = new Array(raw.length).fill(null);
        if (start >= 0) {
          TA.sma(raw.slice(start), p.smooth).forEach((v, i) => { k[start + i] = v; });
          const ks = k.findIndex(v => v != null);
          if (ks >= 0) TA.sma(k.slice(ks), 3).forEach((v, i) => { d[ks + i] = v; });
        }
        return [{ name: "%K", values: k }, { name: "%D", values: d, color: "#f59e0b" }];
      } },
    atr: { title: "ATR — средний истинный диапазон", short: "ATR", pane: "lower", params: { length: 14 },
      calc: (b, p) => {
        const tr = b.map((x, i) => i === 0 ? x.high - x.low : Math.max(x.high - x.low, Math.abs(x.high - b[i - 1].close), Math.abs(x.low - b[i - 1].close)));
        return [{ values: TA.rma(tr, p.length) }];
      } },
  };
  const PARAM_TITLES = { length: "Период", mult: "Множитель", fast: "Быстрая", slow: "Медленная", signal: "Сигнальная", smooth: "Сглаживание" };

  let active = [];
  const drawn = new Map();  // uid -> [series...]
  let lastBars = [];

  function load() {
    try { active = JSON.parse(storageGet("indicators") || "null") || [{ uid: 1, type: "ema", params: { length: 50 }, color: PALETTE[0] }]; }
    catch { active = []; }
    active = active.filter(a => DEFS[a.type]);
  }
  const save = () => storageSet("indicators", JSON.stringify(active));
  const label = a => `${DEFS[a.type].short}${Object.values(a.params).length ? " " + Object.values(a.params).join(", ") : ""}`;
  const hasLower = () => active.some(a => DEFS[a.type].pane === "lower");

  function clearDrawn(uid) {
    for (const s of drawn.get(uid) || []) {
      try { (s.__lower ? lowerChart : chart).removeSeries(s); } catch {}
    }
    drawn.delete(uid);
  }

  function refresh(bars) {
    lastBars = bars || lastBars;
    const lower = ensureLower(hasLower() || Strategy.hasLower());
    for (const a of active) {
      const def = DEFS[a.type];
      const lines = lastBars.length ? def.calc(lastBars, a.params) : [];
      const target = def.pane === "lower" ? lower : chart;
      let series = drawn.get(a.uid);
      if (!series || series.length !== lines.length + (def.levels ? 1 : 0)) {
        clearDrawn(a.uid);
        series = lines.map(l => {
          const opts = { color: l.color || a.color, lineWidth: 2, lineStyle: l.dashed ? 2 : 0, priceLineVisible: false, lastValueVisible: !l.dashed, title: "" };
          const s = l.kind === "hist" ? target.addHistogramSeries({ priceLineVisible: false, lastValueVisible: false }) : target.addLineSeries(opts);
          s.__lower = def.pane === "lower";
          return s;
        });
        if (def.levels) {  // уровни 30/70 и т.п. — линии цены на первой серии
          const holder = series[0];
          for (const lvl of def.levels) holder.createPriceLine({ price: lvl, color: css("--faint"), lineStyle: 2, lineWidth: 1, axisLabelVisible: false });
          series.push(holder);
        }
        drawn.set(a.uid, series);
      }
      lines.forEach((l, i) => {
        const data = [];
        l.values.forEach((v, j) => {
          if (v == null || Number.isNaN(v)) return;
          data.push(l.kind === "hist" ? { time: lastBars[j].time, value: v, color: v >= 0 ? "rgba(34,197,94,.55)" : "rgba(244,63,94,.55)" } : { time: lastBars[j].time, value: v });
        });
        series[i].setData(data);
      });
    }
    renderChips();
  }

  function renderChips() {
    const box = $("indChips");
    box.replaceChildren();
    for (const a of active) {
      const chip = document.createElement("span");
      chip.className = "ind-chip";
      chip.innerHTML = `<i style="background:${a.color}"></i>${esc(label(a))}<button title="Настроить" data-pop>⚙</button><button title="Убрать">✕</button>`;
      const [gear, x] = chip.querySelectorAll("button");
      gear.onclick = () => edit(a, gear);
      x.onclick = () => { clearDrawn(a.uid); active = active.filter(v => v !== a); save(); refresh(); };
      box.append(chip);
    }
  }

  function add(type) {
    const uid = Math.max(0, ...active.map(a => a.uid)) + 1;
    active.push({ uid, type, params: { ...DEFS[type].params }, color: PALETTE[(uid - 1) % PALETTE.length] });
    save();
    $("indMenu").classList.remove("show");
    refresh();
  }

  function edit(a, anchor) {
    const pop = $("indEdit"), def = DEFS[a.type];
    const fields = Object.entries(a.params).map(([k, v]) => `<label>${esc(PARAM_TITLES[k] || k)}</label><input data-k="${k}" type="number" step="any" value="${v}">`).join("");
    pop.innerHTML = `<h4>${esc(def.title)}</h4><div class="form">${fields}<label>Цвет</label><input data-k="__color" type="color" value="${a.color}"></div>
      <div class="form-actions"><button class="btn sm" data-act="cancel">Отмена</button><button class="btn sm primary" data-act="ok">Применить</button></div>`;
    pop.querySelector('[data-act="cancel"]').onclick = () => pop.classList.remove("show");
    pop.querySelector('[data-act="ok"]').onclick = () => {
      for (const inp of pop.querySelectorAll("input")) {
        if (inp.dataset.k === "__color") a.color = inp.value;
        else if (inp.value !== "") a.params[inp.dataset.k] = Number(inp.value);
      }
      clearDrawn(a.uid); save(); pop.classList.remove("show"); refresh();
    };
    openPop(pop, anchor);
  }

  function init() {
    load();
    const menu = $("indMenu");
    menu.innerHTML = "<h4>На графике</h4>" + Object.entries(DEFS).filter(([, d]) => d.pane === "price").map(([k, d]) => `<button class="item" data-t="${k}">${esc(d.title)}<small>${d.short}</small></button>`).join("")
      + "<h4>Под графиком</h4>" + Object.entries(DEFS).filter(([, d]) => d.pane === "lower").map(([k, d]) => `<button class="item" data-t="${k}">${esc(d.title)}<small>${d.short}</small></button>`).join("");
    for (const b of menu.querySelectorAll(".item")) b.onclick = () => add(b.dataset.t);
    $("indBtn").dataset.pop = "1";
    $("indBtn").onclick = () => menu.classList.contains("show") ? menu.classList.remove("show") : openPop(menu, $("indBtn"));
    renderChips();
  }

  return { init, refresh, hasLower };
})();
