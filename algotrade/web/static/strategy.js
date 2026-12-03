// Стратегии: редактор Pine Script / Python, бэктест на сервере, отчёт и сделки на графике.

const Strategy = (() => {
  const TEMPLATES = {
    pine: `//@version=5
strategy("Моя стратегия", overlay=true, default_qty_type=strategy.percent_of_equity, default_qty_value=100, commission_value=0.1)

length = input.int(20, "Период")
ma = ta.sma(close, length)
plot(ma, "SMA", color=color.orange)

if ta.crossover(close, ma)
    strategy.entry("Long", strategy.long)
if ta.crossunder(close, ma)
    strategy.close("Long")
`,
    python: `"""Моя стратегия: цена пересекает скользящую среднюю."""

PARAMS = {"length": 20}


def init(bt):
    bt.ma = ta.sma(bt.close, bt.params["length"])
    bt.plot("SMA", bt.ma, color="#f59e0b")


def on_bar(bt, i):
    if ta.crossed_above(bt.close, bt.ma, i):
        bt.buy()
    elif ta.crossed_below(bt.close, bt.ma, i):
        bt.close_position()
`,
  };
  const HELP = `<h4>Pine Script (подмножество v5)</h4>
<div style="padding:0 8px 8px;line-height:1.55">strategy(), indicator(), input.int/float/bool/string/source, plot();
переменные, var, :=, +=, кортежи <code>[m, s, h] = ta.macd(close, 12, 26, 9)</code>, история <code>close[1]</code>;
if / else if / else, тернарный ?:, and / or / not, функции <code>f(x) => x * 2</code>;
ta.sma ema rma wma rsi stdev highest lowest atr tr macd bb stoch vwap change mom roc crossover crossunder cross barssince cum;
math.*, nz, na; strategy.entry / order / close / close_all / exit(stop=, limit=), strategy.position_size,
strategy.position_avg_price, strategy.equity. Циклов for/while, массивов и request.security нет.</div>
<h4>Python</h4>
<div style="padding:0 8px 8px;line-height:1.55"><code>init(bt)</code> — один раз, <code>on_bar(bt, i)</code> — на закрытии каждого бара.
Данные: bt.open / high / low / close / volume / time (списки), bt.params, bt.position, bt.position_price, bt.equity.
Приказы: bt.buy(), bt.sell() (шорт), bt.close_position(), bt.exit(stop=, limit=). Графики: bt.plot(name, ряд, color, pane="price"|"lower").
Индикаторы: ta.sma ema rma wma rsi stdev highest lowest atr macd bbands stoch vwap change crossover crossunder,
ta.crossed_above(a, b, i), ta.crossed_below(a, b, i). Также доступны math и NA.</div>
<div style="padding:0 8px 8px" class="muted">Ордера исполняются по открытию следующего бара; стоп и тейк — внутри бара (если задеты оба, считается стоп).
Стратегии сохраняются в папку strategies/ проекта — их видно всем, кто работает с репозиторием.</div>`;

  let list = [], lang = "pine", result = null, resultKey = null, overlay = [], tab = "summary", params = {}, equityChart = null;

  const tfLabel = tf => (TIMEFRAMES.find(t => t[1] === tf) || [String(tf)])[0];
  const fmt = (v, d = 2) => v == null ? "—" : Number(v).toLocaleString("ru-RU", { maximumFractionDigits: d, minimumFractionDigits: d });
  const fmtTime = t => new Date(t * 1000).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit" });

  // ── редактор ──
  function setCode(code) { $("code").value = code; gutter(); }
  function gutter(errLine) {
    const n = $("code").value.split("\n").length;
    $("gutter").innerHTML = Array.from({ length: n }, (_, i) => i + 1 === errLine ? `<span class="err">${i + 1}</span>` : String(i + 1)).join("\n");
    $("gutter").scrollTop = $("code").scrollTop;
  }
  function setLang(l) {
    lang = l;
    for (const b of $("langSeg").children) b.classList.toggle("on", b.dataset.lang === l);
  }

  async function loadList(selectName) {
    try { list = (await (await fetch("/strategies")).json()).items; } catch { list = []; }
    const sel = $("stratList");
    sel.replaceChildren(new Option("— новая стратегия —", ""));
    for (const s of list) sel.append(new Option(`${s.name} · ${s.lang === "pine" ? "Pine" : "Python"}`, s.name));
    const name = selectName ?? storageGet("strategy") ?? list[0]?.name ?? "";
    sel.value = list.some(s => s.name === name) ? name : "";
    pick(sel.value, true);
  }

  function pick(name, keepCode) {
    const s = list.find(x => x.name === name);
    storageSet("strategy", name);
    params = {};
    $("params").replaceChildren();
    if (s) { setLang(s.lang); $("stratName").value = s.name; setCode(s.code); }
    else if (!keepCode || !$("code").value) { $("stratName").value = ""; setCode(TEMPLATES[lang]); }
  }

  async function save() {
    const name = $("stratName").value.trim();
    if (!name) { $("stratName").focus(); return; }
    const res = await (await fetch("/strategies", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ name, lang, code: $("code").value }) })).json();
    if (res.error) return message(res.error, true);
    await loadList(res.name);
    $("resSub").textContent = `сохранено в strategies/${res.name}${lang === "pine" ? ".pine" : ".py"}`;
  }

  async function remove() {
    const name = $("stratList").value;
    if (!name || !confirm(`Удалить стратегию «${name}»?`)) return;
    await fetch(`/strategies?name=${encodeURIComponent(name)}`, { method: "DELETE" });
    await loadList("");
  }

  // ── бэктест ──
  function readSettings() {
    const out = { allow_short: $("setShort").checked };
    const num = (id, key) => { const v = $(id).value; if (v !== "") out[key] = Number(v); };
    num("setCapital", "initial_capital"); num("setFee", "commission_pct"); num("setQty", "qty_value");
    if (out.qty_value != null) out.qty_type = "percent_of_equity";
    return out;
  }

  function message(text, isError) {
    $("resBody").innerHTML = `<div class="res-msg${isError ? " err" : ""}">${esc(text)}</div>`;
  }

  async function run() {
    const s = state.series.get(state.selected);
    if (!state.selected) return message("Сначала выберите инструмент слева.");
    // таймфрейм бэктеста: из поля, иначе как на графике; секундные графики — бэктест на 1ч
    let btTf = Number($("setTf").value) || state.tf;
    if (btTf < 60) btTf = 3600;
    if (btTf !== state.tf) {  // переключаем график на таймфрейм бэктеста — сделки лягут на те же бары
      [...$("tf").children].find(b => b.textContent === tfLabel(btTf))?.click();
    }
    for (const inp of $("params").querySelectorAll("input, select")) params[inp.dataset.k] = inp.type === "checkbox" ? inp.checked : inp.value;
    const btn = $("runBt");
    btn.disabled = true; btn.textContent = "Считаю…";
    message("Загружаю историю и считаю стратегию…");
    gutter();
    try {
      const body = {
        key: state.selected, tf: state.tf, bars: Number($("setBars").value) || 2000, lang, code: $("code").value,
        settings: readSettings(), params, tz_shift: TZ_SHIFT,
      };
      const resp = await fetch("/backtest", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) });
      if (!resp.ok) throw new Error(`сервер ответил ${resp.status}: ${(await resp.text()).slice(0, 300)}`);
      const res = await resp.json();
      if (res.error) {
        $("resTitle").textContent = "Ошибка";
        $("resSub").textContent = "";
        gutter(res.line);
        message(res.error + (res.traceback ? "\n\n" + res.traceback : ""), true);
        return;
      }
      result = res; resultKey = `${state.selected}|${state.tf}`;
      if (s) mergeCandles(s, res.candles);
      renderParams(res.inputs);
      renderResult();
      redraw();
      chart.timeScale().fitContent();
    } catch (e) {
      message(String(e), true);
    } finally {
      btn.disabled = false; btn.textContent = "▶ Бэктест";
    }
  }

  // свечи бэктеста — в историю графика, чтобы маркеры сделок легли на бары
  function mergeCandles(s, list) {
    if (!list || !list.length) return;
    const h = histOf(s, state.tf);
    const have = new Set(h.bars.map(b => b.time));
    h.bars = h.bars.concat(list.filter(c => !have.has(c.time))).sort((a, b) => a.time - b.time);
    setData(s, false);
  }

  function renderParams(inputs) {
    const box = $("params");
    box.replaceChildren();
    const shown = (inputs || []).filter(inp => inp.type !== "source");
    $("paramsBox").hidden = !shown.length;
    $("paramsCount").textContent = shown.length ? `(${shown.length})` : "";
    let group = null;
    for (const inp of shown) {
      if (inp.group && inp.group !== group) {
        group = inp.group;
        const g = document.createElement("div"); g.className = "pgroup"; g.textContent = group; box.append(g);
      }
      const label = document.createElement("label");
      const value = params[inp.title] ?? inp.default;
      const k = esc(inp.title);
      let field;
      if (inp.options && inp.options.length)
        field = `<select data-k="${k}">${inp.options.map(o => `<option${String(o) === String(value) ? " selected" : ""}>${esc(o)}</option>`).join("")}</select>`;
      else if (typeof inp.default === "boolean") field = `<input data-k="${k}" type="checkbox" ${value ? "checked" : ""}>`;
      else if (inp.type === "color" || /^#[0-9a-f]{6}$/i.test(String(inp.default))) field = `<input data-k="${k}" type="color" value="${esc(String(value).slice(0, 7))}">`;
      else field = `<input data-k="${k}" type="${typeof inp.default === "number" ? "number" : "text"}" step="any" value="${esc(value ?? "")}">`;
      label.innerHTML = `${k}${field}`;
      box.append(label);
    }
  }

  function renderResult() {
    const r = result, m = r.metrics;
    $("resTitle").textContent = r.title || $("stratName").value || "Результаты";
    const entry = state.watch.find(e => keyOf(e) === state.selected);
    const via = r.data_source && entry && r.data_source !== entry.source ? ` · данные ${sourceTitle(r.data_source)}` : "";
    $("resSub").textContent = `${entry ? entry.symbol : ""} · ${tfLabel(state.tf)} · ${r.bars} баров (${fmtTime(r.from)} — ${fmtTime(r.to)})${via} · ${r.elapsed} с`;
    if (tab === "trades") return renderTrades();
    const cls = v => v == null ? "" : v > 0 ? "up" : v < 0 ? "down" : "";
    const cards = [
      ["Чистая прибыль", `${fmt(m.net_profit)} <small class="${cls(m.net_profit_pct)}">${m.net_profit_pct == null ? "" : (m.net_profit_pct > 0 ? "+" : "") + fmt(m.net_profit_pct)}%</small>`, cls(m.net_profit)],
      ["Купить и держать", m.buy_hold_pct == null ? "—" : `${m.buy_hold_pct > 0 ? "+" : ""}${fmt(m.buy_hold_pct)}%`, cls(m.buy_hold_pct)],
      ["Макс. просадка", `${fmt(m.max_drawdown_pct)}%`, m.max_drawdown_pct > 0 ? "down" : ""],
      ["Сделок", fmt(m.trades, 0), ""],
      ["Прибыльных", m.win_rate == null ? "—" : `${fmt(m.win_rate, 1)}%`, ""],
      ["Profit factor", fmt(m.profit_factor), m.profit_factor == null ? "" : m.profit_factor >= 1 ? "up" : "down"],
      ["Средняя сделка", fmt(m.avg_trade), cls(m.avg_trade)],
      ["Sharpe (год)", fmt(m.sharpe), cls(m.sharpe)],
      ["Время в рынке", m.exposure_pct == null ? "—" : `${fmt(m.exposure_pct, 1)}%`, ""],
      ["Итоговый капитал", fmt(m.final_equity), ""],
    ];
    $("resBody").innerHTML = (r.note ? `<div class="res-note">${esc(r.note)}</div>` : "")
      + `<div class="cards">${cards.map(([k, v, c]) => `<div class="card"><span>${k}</span><b class="${c}">${v}</b></div>`).join("")}</div><div id="equity"></div>`;
    if (equityChart) { equityChart.remove(); equityChart = null; }
    equityChart = LightweightCharts.createChart($("equity"), { ...chartOptions(), rightPriceScale: { borderColor: css("--line") } });
    const line = equityChart.addAreaSeries({ lineColor: css("--accent"), topColor: "rgba(91,140,255,.28)", bottomColor: "rgba(91,140,255,0)", lineWidth: 2, priceLineVisible: false });
    line.setData(r.equity.map(p => ({ time: chartTime(p.time, state.tf), value: p.value })).filter((p, i, a) => i === 0 || p.time > a[i - 1].time));
    equityChart.timeScale().fitContent();
  }

  function renderTrades() {
    const rows = result.trades.map((t, i) => `<tr><td>${i + 1}</td><td class="${t.direction === "long" ? "up" : "down"}">${t.direction === "long" ? "Лонг" : "Шорт"}</td>
      <td>${fmtTime(t.entry_time)}</td><td>${fmt(t.entry_price, 4)}</td><td>${fmtTime(t.exit_time)}</td><td>${fmt(t.exit_price, 4)}</td>
      <td>${fmt(t.qty, 4)}</td><td class="${t.pnl > 0 ? "up" : "down"}">${fmt(t.pnl)}</td><td class="${t.pnl > 0 ? "up" : "down"}">${fmt(t.pnl_pct)}%</td>
      <td>${t.bars}</td><td>${esc({ close: "сигнал", stop: "стоп", limit: "тейк", reverse: "разворот", end: "конец данных" }[t.exit_reason] || t.exit_reason)}</td></tr>`).join("");
    $("resBody").innerHTML = result.trades.length
      ? `<table class="grid"><thead><tr><th>#</th><th>Тип</th><th>Вход</th><th>Цена</th><th>Выход</th><th>Цена</th><th>Кол-во</th><th>P&amp;L</th><th>%</th><th>Баров</th><th>Причина</th></tr></thead><tbody>${rows}</tbody></table>`
      : `<div class="res-msg">Сделок нет</div>`;
  }

  // ── сделки и линии стратегии на графике ──
  function clearOverlay() {
    for (const s of overlay) { try { (s.__lower ? lowerChart : chart).removeSeries(s); } catch {} }
    overlay = [];
    candles.setMarkers([]);
  }

  const showing = () => result && resultKey === `${state.selected}|${state.tf}`;
  const hasLower = () => !!showing() && result.plots.some(p => p.pane === "lower");

  function redraw() {
    clearOverlay();
    if (!showing()) return;
    const tf = state.tf;
    const markers = result.markers.map(mk => ({ ...mk, time: chartTime(mk.time, tf) })).sort((a, b) => a.time - b.time);
    candles.setMarkers(markers);
    const lower = ensureLower(Indicators.hasLower() || hasLower());
    const colors = ["#f59e0b", "#14b8a6", "#a855f7", "#ec4899", "#84cc16"];
    result.plots.forEach((p, i) => {
      const target = p.pane === "lower" ? lower : chart;
      const color = p.color && /^#|^rgb/.test(p.color) ? p.color : ({ red: "#f43f5e", green: "#22c55e", blue: "#5b8cff", orange: "#f59e0b", teal: "#14b8a6", purple: "#a855f7", yellow: "#eab308", aqua: "#06b6d4", fuchsia: "#d946ef", gray: "#9aa4b2", white: "#e3e8ef", black: "#111" }[p.color] || colors[i % colors.length]);
      const width = Math.max(1, Math.min(p.width || 2, 10));
      const points = p.style === "points";
      const s = target.addLineSeries({
        color, lineWidth: points ? 1 : width, lineVisible: !points, pointMarkersVisible: points, pointMarkersRadius: Math.max(2, width / 2),
        priceLineVisible: false, lastValueVisible: false, crosshairMarkerVisible: !points, title: "",
      });
      s.__lower = p.pane === "lower";
      // null — разрыв линии (как plot.style_linebr), color — цвет конкретного бара
      const data = [];
      for (const d of p.data) {
        const time = chartTime(d.time, tf);
        if (data.length && time <= data[data.length - 1].time) continue;
        data.push(d.value == null ? { time } : d.color ? { time, value: d.value, color: d.color } : { time, value: d.value });
      }
      s.setData(data);
      overlay.push(s);
    });
  }

  function onSelect() {
    if (!result) return;
    if (!showing()) { clearOverlay(); ensureLower(Indicators.hasLower()); }
  }

  function fillTfSelect() {
    const sel = $("setTf");
    sel.replaceChildren(new Option("как на графике", ""));
    for (const [label, sec] of TIMEFRAMES) if (sec >= 60) sel.append(new Option(label, sec));
    sel.value = storageGet("btTf") || "";
    sel.onchange = () => storageSet("btTf", sel.value);
  }

  function init() {
    fillTfSelect();
    $("stratBtn").onclick = () => {
      const open = $("strat").classList.toggle("show");
      $("stratBtn").classList.toggle("on", open);
      storageSet("stratOpen", open ? "1" : "");
    };
    if (storageGet("stratOpen")) { $("strat").classList.add("show"); $("stratBtn").classList.add("on"); }
    for (const b of $("langSeg").children) b.onclick = () => {
      const prev = lang;
      setLang(b.dataset.lang);
      if (prev !== lang && (!$("code").value.trim() || $("code").value === TEMPLATES[prev])) setCode(TEMPLATES[lang]);
    };
    $("stratList").onchange = ev => pick(ev.target.value);
    $("stratSave").onclick = save;
    $("stratDel").onclick = remove;
    $("runBt").onclick = run;
    $("resClear").onclick = () => { result = null; clearOverlay(); ensureLower(Indicators.hasLower()); message("График очищен."); };
    $("stratHelp").dataset.pop = "1";
    $("stratHelp").onclick = () => { $("helpPop").innerHTML = HELP; openPop($("helpPop"), $("stratHelp")); };
    for (const b of $("resTabs").children) b.onclick = () => {
      tab = b.dataset.tab;
      for (const x of $("resTabs").children) x.classList.toggle("on", x === b);
      if (result) renderResult();
    };
    const code = $("code");
    code.addEventListener("input", () => gutter());
    code.addEventListener("scroll", () => { $("gutter").scrollTop = code.scrollTop; });
    code.addEventListener("keydown", ev => {
      if (ev.key === "Tab") {
        ev.preventDefault();
        const { selectionStart: a, selectionEnd: b, value } = code;
        code.value = value.slice(0, a) + "    " + value.slice(b);
        code.selectionStart = code.selectionEnd = a + 4;
        gutter();
      } else if ((ev.metaKey || ev.ctrlKey) && ev.key === "Enter") { ev.preventDefault(); run(); }
      else if ((ev.metaKey || ev.ctrlKey) && ev.key === "s") { ev.preventDefault(); save(); }
    });
    loadList();
  }

  // для робота: сохранённая стратегия и текущие значения параметров
  function current() {
    for (const inp of $("params").querySelectorAll("input, select")) params[inp.dataset.k] = inp.type === "checkbox" ? inp.checked : inp.value;
    return { name: $("stratList").value, params: { ...params }, allowShort: $("setShort").checked, dirty: !!$("stratList").value && list.find(x => x.name === $("stratList").value)?.code !== $("code").value };
  }

  return { init, redraw, onSelect, hasLower, current };
})();
