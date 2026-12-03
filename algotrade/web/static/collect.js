// Сбор данных и роботы: строка состояния под графиком, окно «Сбор данных и роботы», создание робота,
// окно «Настройки» (таймфреймы, глубина истории, интервалы проверок и догрузки — без правки кода).

const Collect = (() => {
  let status = null, robots = [];
  const fmtDate = iso => iso ? new Date(iso).toLocaleString("ru-RU", { day: "2-digit", month: "2-digit", year: "2-digit", hour: "2-digit", minute: "2-digit" }) : "—";
  const ago = iso => {
    if (!iso) return "—";
    const s = (Date.now() - new Date(iso).getTime()) / 1000;
    return s < 90 ? `${Math.round(s)} с назад` : s < 5400 ? `${Math.round(s / 60)} мин назад` : fmtDate(iso);
  };
  const TARGET = { "1": "лонг", "0": "без позиции", "-1": "шорт" };
  const MODE = { signals: "сигналы", sandbox: "песочница", real: "боевой счёт" };

  async function refresh() {
    try { status = await (await fetch("/status")).json(); } catch { status = null; }
    renderBar();
    if ($("collectDlg").open) { await loadRobots(); renderDialog(); }
  }

  async function loadRobots() {
    try { robots = (await (await fetch("/robots")).json()).items || []; } catch { robots = []; }
  }

  // строка под графиком: последняя свеча выбранного инструмента и доля сверенной истории
  function renderBar() {
    const el = $("collect");
    if (!status || !state.selected) { el.textContent = ""; return; }
    const sym = state.selected.split(":").slice(1).join(":");
    const rows = (status.coverage || []).filter(c => c.symbol === sym);
    const col = status.services?.collector;
    if (!rows.length) { el.textContent = "· не в сборе данных"; return; }
    const last = rows.map(r => r.last_candle).filter(Boolean).sort().pop();
    const done = rows.reduce((a, r) => a + r.chunks_done, 0), exp = rows.reduce((a, r) => a + r.chunks_expected, 0);
    const pct = exp ? (100 * done / exp).toFixed(1) : "100";
    let html = `· последняя закрытая свеча в БД: <b>${esc(fmtDate(last))}</b> · история сверена: <b>${pct}%</b>`;
    if (!col) html += ' · <span class="warn">сборщик не запускался</span>';
    else if (!col.alive) html += ' · <span class="bad-t">сборщик не отвечает</span>';
    else if (col.backfill?.queued) html += ` · догрузка: в очереди ${col.backfill.queued}`;
    el.innerHTML = html;
  }

  function serviceCard(title, s, lines) {
    const state = !s ? '<span class="warn">не запускался</span>' : s.alive ? '<span class="ok-t">работает</span>' : '<span class="bad-t">не отвечает</span>';
    return `<div><b>${esc(title)}</b> — ${state}${s ? `<div class="muted">обновлено ${esc(ago(s.updated_at))}</div>` : ""}${lines.map(l => `<div>${l}</div>`).join("")}</div>`;
  }

  function renderDialog() {
    if (!status) { $("collServices").innerHTML = '<div class="bad-t">нет ответа сервера</div>'; return; }
    const c = status.services?.collector, r = status.services?.robot;
    const lines = [];
    if (c) {
      for (const sh of c.streams || [])
        lines.push(`Поток ${sh.n}: ${sh.connected ? '<span class="ok-t">на связи</span>' : '<span class="bad-t">нет связи</span>'}, подписок ${sh.subscriptions}, переподключений ${sh.reconnects}` +
          (sh.last_error && !sh.connected ? ` <span class="muted">(${esc(sh.last_error)})</span>` : ""));
      lines.push(`Последнее обновление свечи: ${esc(ago(c.last_update))}; закрыто свечей: ${c.closed_candles}`);
      const b = c.backfill || {};
      const reasons = Object.entries(b.queued_by_reason || {}).map(([k, v]) => `${k}: ${v}`).join(", ");
      lines.push(`Догрузка: в очереди ${b.queued || 0}${reasons ? ` (${esc(reasons)})` : ""}; запросов ${b.requests || 0}; записано свечей ${b.candles_written || 0}; ошибок ${b.errors || 0}`);
      if (b.last_error) lines.push(`<span class="bad-t">${esc(b.last_error)}</span>`);
      for (const f of c.failed_subscriptions || []) lines.push(`<span class="warn">подписка: ${esc(f)}</span>`);
    }
    const rl = [];
    if (r) {
      rl.push(`Расчётов: ${r.runs}; боевые заявки ${r.real_trading_allowed ? '<span class="warn">разрешены</span>' : "выключены"}`);
      for (const [id, e] of Object.entries(r.errors || {})) rl.push(`<span class="bad-t">#${esc(id)}: ${esc(e)}</span>`);
    }
    $("collServices").innerHTML = serviceCard("Сборщик", c, lines) + serviceCard("Робот", r, rl);
    $("collUpdated").textContent = `история: ${status.history_years} лет · таймфреймы: ${status.timeframes.join(", ")}`;

    // роботы
    if (!robots.length) $("collRobots").innerHTML = '<div class="muted">Роботов нет. Откройте «⚡ Стратегии», сохраните стратегию и нажмите «🤖 Робот».</div>';
    else {
      $("collRobots").innerHTML = `<table class="ctable"><tr><th>#</th><th>Робот</th><th>Стратегия</th><th>Инструмент</th><th>ТФ</th><th>Лотов</th><th>Режим</th><th>Последний сигнал</th><th></th></tr>` +
        robots.map(x => `<tr data-id="${x.id}"><td>${x.id}</td><td>${esc(x.name)}</td><td>${esc(x.strategy)}</td><td>${esc(x.ticker)}_${esc(x.class_code)}</td><td>${esc(x.tf)}</td><td>${x.lots}${x.allow_short ? " ±" : ""}</td>
          <td>${esc(MODE[x.mode] || x.mode)}</td><td>${x.last_signal ? `${esc(TARGET[x.last_signal.target])} · ${esc(fmtDate(x.last_signal.bar_ts))}${x.last_signal.order_lots ? ` · заявка ${x.last_signal.order_lots > 0 ? "+" : ""}${x.last_signal.order_lots}` : ""}` : "—"}</td>
          <td><button class="btn sm tog">${x.enabled ? "Выключить" : "Включить"}</button> <button class="btn sm ghost del">✕</button></td></tr>`).join("") + "</table>";
      for (const tr of $("collRobots").querySelectorAll("tr[data-id]")) {
        const id = tr.dataset.id, robot = robots.find(x => String(x.id) === id);
        tr.querySelector(".tog").onclick = async () => {
          await fetch(`/robots/${id}`, { method: "PATCH", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ enabled: !robot.enabled }) });
          await loadRobots(); renderDialog();
        };
        tr.querySelector(".del").onclick = async () => {
          if (!confirm(`Удалить робота «${robot.name}»? Сигналы и история заявок удалятся вместе с ним.`)) return;
          await fetch(`/robots/${id}`, { method: "DELETE" });
          await loadRobots(); renderDialog();
        };
      }
    }

    // покрытие истории: строка — инструмент, колонка — таймфрейм
    const tfs = status.timeframes, bySym = new Map();
    for (const row of status.coverage || []) {
      if (!bySym.has(row.symbol)) bySym.set(row.symbol, { name: row.name, exchange: row.exchange, broker: row.broker, tf: {} });
      bySym.get(row.symbol).tf[row.tf] = row;
    }
    $("collHint").textContent = "— доля кусков истории, сверенных с T-Invest, и последняя закрытая свеча";
    $("collCoverage").innerHTML = `<table class="ctable"><tr><th>Инструмент</th><th>Биржа</th>${tfs.map(t => `<th>${esc(t)}</th>`).join("")}</tr>` +
      [...bySym].map(([sym, x]) => `<tr><td><b>${esc(sym)}</b> <span class="muted">${esc(x.name || "")}</span></td><td>${esc(x.exchange || "")}</td>` +
        tfs.map(t => {
          const r = x.tf[t];
          if (!r) return "<td>—</td>";
          return `<td title="сверено ${r.chunks_done} из ${r.chunks_expected} кусков с ${esc(fmtDate(r.history_from))}; свечей ≈ ${r.candles}"><span class="bar"><i style="width:${r.pct}%"></i></span>${r.pct}%<div class="muted">${esc(fmtDate(r.last_candle))}</div></td>`;
        }).join("") + "</tr>").join("") + "</table>";
  }

  async function openDialog() {
    $("collectDlg").showModal();
    await refresh();
  }

  function openRobot() {
    const cur = Strategy.current();
    if (!state.selected) return alert("Сначала выберите инструмент слева.");
    if (!cur.name) return alert("Сначала сохраните стратегию (кнопка «Сохранить») — робот запускает файл из папки strategies/.");
    if (cur.dirty && !confirm("В редакторе есть несохранённые изменения. Робот будет работать с сохранённой версией. Продолжить?")) return;
    if (!COLLECTED.includes(state.tf)) {
      const names = TIMEFRAMES.filter(t => COLLECTED.includes(t[1])).map(t => t[0]).join(", ");
      return alert(`Робот работает на таймфрейме, который собирается в БД: ${names}. Переключите график.`);
    }
    const tfName = (TIMEFRAMES.find(t => t[1] === state.tf) || [state.tf])[0];
    const sym = state.selected.split(":").slice(1).join(":");
    $("robotWhat").textContent = `Стратегия «${cur.name}» · ${sym} · ${tfName}`;
    $("rName").value = `${cur.name} ${sym.split("_")[0]} ${tfName}`;
    $("rShort").checked = cur.allowShort;
    $("robotErr").textContent = "";
    $("robotDlg").showModal();
  }

  async function createRobot(ev) {
    ev.preventDefault();
    const cur = Strategy.current();
    const body = {
      key: state.selected, tf: state.tf, strategy: cur.name, params: cur.params, name: $("rName").value.trim(),
      lots: Number($("rLots").value) || 1, mode: $("rMode").value, allow_short: $("rShort").checked, account_id: $("rAccount").value.trim(),
    };
    if (body.mode === "real" && !confirm("Робот будет ставить заявки на БОЕВОМ счёте (если на сервере ALLOW_REAL_TRADING=1). Продолжить?")) return;
    const res = await (await fetch("/robots", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) })).json();
    if (res.error) { $("robotErr").textContent = res.error; return; }
    $("robotDlg").close();
    addLog({ level: "INFO", msg: `робот #${res.id} создан: первый сигнал — на следующей закрытой свече`, ts: Date.now() / 1000 });
  }

  // ── окно «Настройки» ────────────────────────────────────────────────────
  let setDesc = null;
  const same = (a, b) => JSON.stringify(a) === JSON.stringify(b);
  const fmtVal = it => it.kind === "timeframes" ? it.default.join(", ") : `${it.default}${it.unit ? " " + it.unit : ""}`;

  function renderSettings() {
    const body = $("setBody");
    if (!setDesc) { body.innerHTML = '<div class="bad-t">нет ответа сервера</div>'; return; }
    let html = "", group = null;
    for (const it of setDesc.items) {
      if (it.group !== group) { group = it.group; html += `<h3>${esc(group)}</h3>`; }
      let ctl;
      if (it.kind === "timeframes")
        ctl = `<div class="tfs">${setDesc.timeframes.map(c => `<label><input type="checkbox" value="${esc(c)}"${it.value.includes(c) ? " checked" : ""}>${esc(c)}</label>`).join("")}</div>`;
      else
        ctl = `<div class="ctl"><input type="number" value="${it.value}" min="${it.min ?? ""}" max="${it.max ?? ""}" step="${it.kind === "float" ? "0.1" : "any"}" required><span class="unit">${esc(it.unit || "")}</span></div>`;
      const chg = it.changed ? `<span class="chg">изменено · по умолчанию ${esc(fmtVal(it))}</span>` : "";
      html += `<div class="srow" data-key="${esc(it.key)}"><div class="lbl">${esc(it.label)}${chg}</div>${ctl}${it.help ? `<div class="hint">${esc(it.help)}</div>` : ""}</div>`;
    }
    body.innerHTML = html;
  }

  function readSettings() {
    const values = {};
    for (const row of $("setBody").querySelectorAll(".srow")) {
      const it = setDesc.items.find(x => x.key === row.dataset.key);
      values[it.key] = it.kind === "timeframes"
        ? [...row.querySelectorAll("input:checked")].map(x => x.value)
        : Number(row.querySelector("input").value);
    }
    return values;
  }

  async function openSettings() {
    $("setMsg").textContent = ""; $("setMsg").className = "muted";
    $("settingsDlg").showModal();
    try { setDesc = await (await fetch("/settings")).json(); } catch { setDesc = null; }
    renderSettings();
  }

  async function saveSettings(values) {
    const msg = $("setMsg");
    const cur = Object.fromEntries(setDesc.items.map(it => [it.key, it.value]));
    const tf = values.TIMEFRAMES;
    if (tf && !same(tf, cur.TIMEFRAMES)) {
      const added = tf.filter(c => !cur.TIMEFRAMES.includes(c));
      if (added.length && !confirm(`Будет загружена история таймфреймов ${added.join(", ")} по всему watch-листу. Продолжить?`)) return;
    }
    if (values.HISTORY_YEARS > cur.HISTORY_YEARS && !confirm(`Глубина истории увеличится до ${values.HISTORY_YEARS} лет — недостающая история догрузится. Продолжить?`)) return;
    $("setSave").disabled = true;
    try {
      const res = await (await fetch("/settings", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ values }) })).json();
      if (res.error) { msg.textContent = res.error; msg.className = "bad-t"; return; }
      setDesc = res; renderSettings();
      msg.textContent = "Сохранено и применено"; msg.className = "ok-t";
    } catch (e) {
      msg.textContent = `ошибка: ${e}`; msg.className = "bad-t";
    } finally {
      $("setSave").disabled = false;
    }
  }

  function onSettings(changed) {
    addLog({ level: "INFO", msg: `настройки изменены: ${changed.join(", ")}`, ts: Date.now() / 1000 });
    refresh();
  }

  function init() {
    $("collectBtn").onclick = openDialog;
    $("robotBt").onclick = openRobot;
    $("robotForm").onsubmit = createRobot;
    $("settingsBtn").onclick = openSettings;
    $("settingsForm").onsubmit = ev => { ev.preventDefault(); if (setDesc) saveSettings(readSettings()); };
    $("setDefaults").onclick = () => {
      if (setDesc && confirm("Вернуть все настройки к значениям по умолчанию?"))
        saveSettings(Object.fromEntries(setDesc.items.map(it => [it.key, it.default])));
    };
    for (const b of document.querySelectorAll("#robotDlg [data-close], #collectDlg [data-close], #settingsDlg [data-close]")) b.onclick = () => b.closest("dialog").close();
    refresh();
    setInterval(refresh, 10000);
  }

  return { init, onSelect: renderBar, onSettings };
})();
