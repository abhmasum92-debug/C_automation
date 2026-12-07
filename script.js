/* ========= CONFIG & STATE ========= */
const SERVED = location.protocol === "http:" || location.protocol === "https:";
const _urlParams = new URLSearchParams(location.search || "");
const WS_TOKEN = _urlParams.get("token") || "";
const OVERS_OVERRIDE = Number(_urlParams.get("overs")) || 0;

const API_BASE = SERVED ? location.origin : "http://127.0.0.1:5000";
const WS_URL = (SERVED
  ? (location.protocol === "https:" ? "wss://" : "ws://") + location.host + "/ws"
  : "ws://127.0.0.1:5000/ws") + (WS_TOKEN ? `?token=${encodeURIComponent(WS_TOKEN)}` : "");

const TELEGRAM_ID = "@abc_trc123";
const MAX_LOG = 200;
const MAX_MS = 1000;
const RECONNECT_MS = 3000;
const RECONNECT_JITTER = 0.6;
const SETTINGS_KEY = "cricketPanelSettings";
const FIXTURE_POLL_MS = 15000;
const FIXTURE_FETCH_TIMEOUT_MS = 20000;
const BASELINE_RETRY_MS = 3000;
const BASELINE_MAX_TRIES = 5;
const WICKET_HOLD_MS = 500;
const FETCH_TIMEOUT_MS = 10000;
const PING_INTERVAL_MS = 30000;
const MAX_CACHED_MATCHES = 100;
const OVER_DONE_DELAY_MS = 900;
const MATCH_UPDATE_DEBOUNCE_MS = 16;

// ===== AUTH =====
const AUTH_ENABLED = true;
const AUTH_KEY = "sp-engine-auth";
const AUTH_USER = "admin";
const AUTH_PASS = "admin";

const $ = id => document.getElementById(id);
const esc = s => String(s).replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));

const EL = {
  score: $("score"), overTxt: $("overTxt"), team: $("team"),
  status: $("status"), ball: $("ball"),
  overNo: $("overNo"), overDots: $("overDots"),
  lgR: $("lgR"), lgB: $("lgB"),
  fixture: $("fixture"), terminal: $("terminal"),
  barClick: $("barClick"), barClickTxt: $("barClickTxt"),
  barOdds: $("barOdds"), barOddsTxt: $("barOddsTxt"),
};

const S = {
  started: false, ws: null, ping: null, reconnect: null,
  prevMs: null, label: "", matchKey: "", active: false, auto: false, idle: true,
  fmt: "", cur: null, isFreeHitNext: false, unk: new Set(),
  oversOverride: OVERS_OVERRIDE,
  pendingKey: "", pendingLabel: "", pendingFmt: "",
};

let _evSeq = 0;
let _baselineTimer = null;
let _baselineAbort = null;
let _refreshTimer = null;
let _pendingVerifyUrl = "";
let _verifyInProgress = false;
let _lastLaunchedWebsiteUrl = "";
const _dec = new TextDecoder();

/* ========= Logging ========= */
function log(msg, err) {
  const t = EL.terminal;
  if (!t) return;
  const li = document.createElement("li");
  const time = new Date().toLocaleTimeString();
  if (err) { li.className = "err"; li.textContent = `[${time}] ${msg}`; }
  else li.innerHTML = `[${time}] ${msg}`;
  const atBottom = t.scrollTop + t.clientHeight >= t.scrollHeight - 20;
  t.appendChild(li);
  while (t.children.length > MAX_LOG) t.firstChild.remove();
  if (atBottom) t.scrollTop = t.scrollHeight;
}
function matchLabel() { return S.label || "match"; }

/* ========= Bars ========= */
const BAR_MAX = 5000, BAR_MIN_HEIGHT = 8, BAR_MAX_HEIGHT = 90;
function setBar(id, ms) {
  const el = id === "barClick" ? EL.barClick : EL.barOdds;
  const t  = id === "barClick" ? EL.barClickTxt : EL.barOddsTxt;
  if (!el) return;
  const out = ms > BAR_MAX;
  const scaled = Math.min(BAR_MAX, Math.max(0, ms));
  const h = scaled === 0 ? 2
    : BAR_MIN_HEIGHT + Math.log1p(scaled) / Math.log1p(BAR_MAX) * (BAR_MAX_HEIGHT - BAR_MIN_HEIGHT);
  const hStr = h + "px";
  const txt = out ? "OUT TO LIMIT" : Math.round(ms) + "ms";
  const col = out ? "var(--red)" : "";

  if (el.dataset._h === hStr) {
    if (t && t.textContent === txt) return;
  }
  el.dataset._h = hStr;
  el.style.height = hStr;
  if (t) { t.textContent = txt; t.style.color = col; }
}

/* ========= Pie chart ========= */
const GREY = "#555";
let chart = null;

function initChart() {
  if (chart) return;
  const canvas = document.getElementById("latChart");
  if (!canvas) return;
  if (typeof Chart === "undefined") {
    if (!initChart._retry) {
      initChart._retry = setTimeout(() => {
        initChart._retry = null;
        initChart();
        if (chart && _pieData.dirty) _pieScheduleRender();
      }, 100);
    }
    return;
  }
  try {
    chart = new Chart(canvas.getContext("2d"), {
      type: "pie",
      data: {
        labels: ["R", "B"],
        datasets: [{ data: [1, 1], backgroundColor: [GREY, GREY], borderWidth: 0 }],
      },
      options: {
        responsive: false, animation: false,
        plugins: { legend: { display: false }, tooltip: { enabled: false } },
      },
    });
  } catch (e) { console.warn("chart init failed:", e); }
}

function setPie(vals, cols, borderColor = "transparent", borderWidth = 0) {
  if (!chart) return;
  try {
    chart.data.datasets[0].data = vals;
    chart.data.datasets[0].backgroundColor = cols;
    chart.data.datasets[0].borderColor = borderColor;
    chart.data.datasets[0].borderWidth = borderWidth;
    chart.update("none");
  } catch (e) {}
}
let _pieData = { r: null, b: null, dirty: false };
let _pieCancelRender = null;
function pieOff() {
  _pieData = { r: null, b: null, dirty: false };
  if (_pieCancelRender) { _pieCancelRender(); _pieCancelRender = null; }
  setPie([1, 1], [GREY, GREY], "#fff", 1);
  if (EL.lgR) EL.lgR.textContent = "N/A";
  if (EL.lgB) EL.lgB.textContent = "N/A";
}
function _pieRenderNow() {
  if (!_pieData.dirty) return;
  if (document.visibilityState !== "visible") return;
  if (!chart) {
    initChart();
    if (!chart) return;
  }
  _pieData.dirty = false;
  if (EL.lgR) EL.lgR.textContent = Number.isFinite(_pieData.r) ? Math.round(_pieData.r) + "ms" : "N/A";
  if (EL.lgB) EL.lgB.textContent = Number.isFinite(_pieData.b) ? Math.round(_pieData.b) + "ms" : "N/A";
  const hasR = Number.isFinite(_pieData.r);
  const hasB = Number.isFinite(_pieData.b);
  const r = hasR ? Math.min(Math.max(0, _pieData.r), MAX_MS) || 1 : 1;
  const b = hasB ? Math.min(Math.max(0, _pieData.b), MAX_MS) || 1 : 1;
  setPie([r, b], [hasR ? "#ff2a2a" : GREY, hasB ? "#17f0e0" : GREY]);
}

function _pieScheduleRender() {
  if (_pieCancelRender) return;
  const id = requestAnimationFrame(() => {
    _pieCancelRender = null;
    _pieRenderNow();
  });
  _pieCancelRender = () => cancelAnimationFrame(id);
}
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && _pieData.dirty) {
    _pieScheduleRender();
  }
});
function pieOnFast(r, b) {
  _pieData.r = Number.isFinite(r) ? Math.max(0, r) : null;
  _pieData.b = Number.isFinite(b) ? Math.max(0, b) : null;
  _pieData.dirty = true;
  _pieScheduleRender();
}

/* ========= Rings ========= */
const RINGS = [
  {key:"0.5 over",       label:"0.5 OVER",  color:"#e5102a", n:5, hl:"background:#bdbdf0;color:#000"},
  {key:"0.5 under",      label:"0.5 UNDER", color:"#bdbdf0", n:3, hl:"background:#ff2a2a"},
  {key:"wicket in fall", label:"WICKET",    color:"#e5102a", n:3, hl:"background:#ff2a2a"},
  {key:"2 run over",     label:"2/3 OVER",  color:"#e0962c", n:5, hl:"background:#17f0e0;color:#000"},
  {key:"4 run over",     label:"4/6 OVER",  color:"#e020e0", n:3, hl:"background:#16f055;color:#000"},
  {key:"batsman under",  label:"BATSMAN",   color:"#1ee0f5", n:3, hl:"background:#2a2af0"},
];
const RING_STATE = {};
let _ringsInit = false;

function initRings() {
  if (_ringsInit) return;
  const container = $("rings");
  if (!container) return;
  container.innerHTML = "";
  RINGS.forEach(r => {
    RING_STATE[r.key] = 0;
    const b = document.createElement("button");
    b.type = "button";
    b.className = "ring";
    b.dataset.key = r.key;
    b.dataset.color = r.color;
    b.innerHTML = `${r.label}<svg viewBox="0 0 110 110"><circle cx="55" cy="55" r="38" fill="none" stroke="${r.color}" stroke-width="16" stroke-dasharray="190 50" transform="rotate(-30 55 55)"/><text x="55" y="65" text-anchor="middle">${r.n}</text></svg>`;
    b.onclick = () => clickAction(r);
    container.appendChild(b);
  });
  _ringsInit = true;
}

function bumpRingByKey(key) {
  if (RING_STATE[key] == null) return;
  RING_STATE[key]++;
  const ring = document.querySelector(`.ring[data-key="${key}"]`);
  if (!ring) return;
  const txt = ring.querySelector("text");
  if (txt) txt.textContent = RING_STATE[key];
  const color = ring.dataset.color || "#fff";
  ring.style.boxShadow = `0 0 14px ${color}88`;
  setTimeout(() => { ring.style.boxShadow = ""; }, 350);
}

function bumpRingLegacy(betType) {
  const norm = String(betType || "").toLowerCase().trim();
  const mapping = {
    "0.5 over": "0.5 over", "0.5 under": "0.5 under",
    "wicket": "wicket in fall", "wicket in fall": "wicket in fall",
    "2/3 over": "2 run over", "2 run over": "2 run over",
    "4/6 over": "4 run over", "4 run over": "4 run over",
    "batsman": "batsman under", "batsman under": "batsman under",
    "delivery": "0.5 over",
  };
  bumpRingByKey(mapping[norm] || norm);
}

/* ========= Fetch helpers ========= */
async function _fetchJson(url, opts, timeoutMs = FETCH_TIMEOUT_MS) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(url, { ...(opts || {}), signal: ctrl.signal });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    if (ctrl.signal.aborted) throw new Error(`Request timed out: ${url.replace(API_BASE, "")}`);
    throw err;
  } finally { clearTimeout(timer); }
}
async function postApi(path, body) {
  const t0 = performance.now();
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body),
      signal: ctrl.signal,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return performance.now() - t0;
  } catch (err) {
    if (ctrl.signal.aborted) throw new Error(`Request timed out: ${path}`);
    throw err;
  } finally { clearTimeout(timer); }
}
async function postApiJson(path, body, timeoutMs = FETCH_TIMEOUT_MS) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeoutMs);
  try {
    const res = await fetch(`${API_BASE}${path}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(body || {}),
      signal: ctrl.signal,
    });
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return await res.json();
  } catch (err) {
    if (ctrl.signal.aborted) throw new Error(`Request timed out: ${path}`);
    throw err;
  } finally { clearTimeout(timer); }
}

async function clickAction(r) {
  try {
    const ms = await postApi("/api/click", { action: r.key, telegram: TELEGRAM_ID, match: matchLabel() });
    setBar("barClick", ms);
    bumpRingByKey(r.key);
    log(`clicked on <span class="hl" style="${r.hl}">${esc(r.key)}</span> on ${esc(matchLabel())} (${Math.round(ms)}ms)`);
  } catch (e) {
    log(`# ERROR click "${esc(r.key)}" failed: ${esc(e.message)}`, true);
  }
}

/* ========= Fixtures ========= */
let _warnedEmpty = false;
const PUSHED_MATCHES = {};

function normStatus(s) {
  s = String(s || "").toLowerCase().trim();
  if (["3", "live", "started", "in progress", "inprogress"].includes(s)) return "started";
  if (["2", "completed", "finished", "result"].includes(s)) return "completed";
  if (["4", "cancelled", "canceled", "abandoned", "no result"].includes(s)) return "cancelled";
  return "not_started";
}

function normalizeMatches(result) {
  let arr = [];
  if (result?.data?.matches) arr = result.data.matches;
  else if (result?.matches) arr = result.matches;
  else if (Array.isArray(result)) arr = result;
  else if (result?.data && Array.isArray(result.data)) arr = result.data;
  else if (result?.fixtures) arr = result.fixtures;
  else if (result?.data?.fixtures) arr = result.data.fixtures;

  return arr.map(m => ({
    key: String(m.key || m.id || m.match_id || m.matchId || ""),
    id: m.id || m.key || m.match_id || m.matchId || "",
    title: m.title || m.name || m.teams?.title ||
      ((m.teams?.a?.name || m.team_a || m.home || "Team A") + " vs " +
       (m.teams?.b?.name || m.team_b || m.away || "Team B")),
    format: String(m.format || m.type || m.match_format || m.format_str || "-").toUpperCase(),
    status: normStatus(m.status),
    start_at: m.start_at || m.start || m.startAt || m.timestamp_start || m.date_start || null,
    teams: {
      a: { name: m.teams?.a?.name || m.team_a || m.home || m.teama?.name || "" },
      b: { name: m.teams?.b?.name || m.team_b || m.away || m.teamb?.name || "" }
    }
  }));
}

async function loadFixtures(quiet) {
  const endpoints = ["/api/fixtures", "/api/matches"];
  let result = null, lastErr = null;
  for (const ep of endpoints) {
    try { result = await _fetchJson(`${API_BASE}${ep}`, undefined, FIXTURE_FETCH_TIMEOUT_MS); break; }
    catch (err) { lastErr = err; if (!String(err.message).includes("404")) break; }
  }

  let matches = [];
  if (result) matches = normalizeMatches(result);

  const knownKeys = new Set(matches.map(m => String(m.key || m.id || "")));
  for (const p of Object.values(PUSHED_MATCHES)) {
    const k = String(p.key);
    if (!knownKeys.has(k)) { matches.push(p); knownKeys.add(k); }
  }

  if (matches.length > 0) {
    const added = renderMatches(matches);
    if (!quiet && added) log(`✅ Added ${added} new matches to fixtures.`);
    _warnedEmpty = false;
    _evictMatchCaches(matches);
  } else if (!_warnedEmpty) {
    _warnedEmpty = true;
    if (!result) {
      log(`# ❌ No /api/fixtures or /api/matches (last: ${esc(String(lastErr?.message || "unknown"))}). Waiting for push...`, true);
    } else {
      log("# ⚠️ Backend returned 0 matches. Check backend exchange API calls.", true);
    }
    if (EL.fixture && !EL.fixture.querySelector("tr[data-key]")) {
      EL.fixture.innerHTML = '<tr><td colspan="4" style="text-align:center;color:var(--red)">No matches yet — waiting for data...</td></tr>';
    }
  }
}

function _evictMatchCaches(matches) {
  const keep = new Set(matches.map(m => String(m.key || m.id || "")));
  keep.add(S.matchKey);
  keep.add(S.pendingKey);
  [MS, TEAMS, STATUS, START].forEach(store => {
    Object.keys(store).forEach(k => { if (!keep.has(k)) delete store[k]; });
  });
  if (Object.keys(MS).length > MAX_CACHED_MATCHES) {
    Object.keys(MS).forEach(k => { if (k !== S.matchKey && k !== S.pendingKey) delete MS[k]; });
  }
}

/* ── renderMatches: crash-proof with cell cache ── */
function renderMatches(matches) {
  const tbody = EL.fixture;
  if (!tbody) return 0;
  const order = { started: 0, not_started: 1, completed: 2, cancelled: 3 };
  matches = [...matches].sort((a, b) => (order[a.status] ?? 9) - (order[b.status] ?? 9));
  const rows = new Map(
    [...tbody.querySelectorAll("tr[data-key]")].map(tr => [tr.dataset.key, tr])
  );
  if (!rows.size) tbody.replaceChildren();
  let added = 0;

  matches.forEach(m => {
    const matchId = String(m.key || m.id || "N/A");
    TEAMS[matchId] = { a: m.teams?.a?.name, b: m.teams?.b?.name };
    const title = String(m.title || "");
    const format = String(m.format || "-").toUpperCase();
    const status = String(m.status || "not_started").toLowerCase();
    STATUS[matchId] = status;
    if (m.start_at) START[matchId] = m.start_at;
    const [stTxt, stCol] = statusView(status);
    const isActive = S.active && S.matchKey === matchId;
    const isSelected = S.pendingKey === matchId;
    let tr = rows.get(matchId);

    if (tr) {
      tr.dataset.title = title;
      tr.dataset.type = format;
      tr.dataset.status = status;

      const c = tr._cells || (tr._cells = {
        code: tr.querySelector("td:first-child code"),
        strong: tr.querySelector("td:nth-child(2) strong"),
        fmt: tr.querySelector("td:nth-child(3)"),
        status: tr.querySelector("td:last-child span"),
        activeBtn: tr.querySelector(".fixture-active-btn"),
      });

      if (c.code && c.code.textContent !== matchId) c.code.textContent = matchId;
      if (c.strong && c.strong.textContent !== title) c.strong.textContent = title;
      if (c.fmt && c.fmt.textContent !== format) c.fmt.textContent = format;
      if (c.status && c.status.textContent !== stTxt) {
        c.status.textContent = stTxt;
        c.status.style.color = stCol;
      }
      if (c.activeBtn) {
        c.activeBtn.hidden = !isActive && !isSelected;
        c.activeBtn.classList.toggle("on", isActive);
      }
      tr.style.background = isActive || isSelected ? "rgba(23,240,224,.08)" : "";
    } else {
      tr = document.createElement("tr");
      tr.dataset.key = matchId;
      tr.style.cursor = "pointer";

      const keyCell = document.createElement("td");
      const code = document.createElement("code");
      code.textContent = matchId;
      keyCell.append(code);

      const titleCell = document.createElement("td");
      const titleText = document.createElement("strong");
      titleText.textContent = title;
      const activeButton = document.createElement("button");
      activeButton.type = "button";
      activeButton.className = "fixture-active-btn";
      activeButton.textContent = "ACTIVE MATCH";
      titleCell.append(titleText, activeButton);

      const formatCell = document.createElement("td");
      formatCell.textContent = format;
      const statusCell = document.createElement("td");
      const statusSpan = document.createElement("span");
      statusSpan.textContent = stTxt;
      statusSpan.style.color = stCol;
      statusCell.append(statusSpan);

      tr.append(keyCell, titleCell, formatCell, statusCell);
      tr.addEventListener("click", () => selectMatch(tr.dataset.key, tr.dataset.title, tr.dataset.type));
      activeButton.addEventListener("click", event => {
        event.stopPropagation();
        activateMatch();
      });
      tbody.append(tr);
      rows.set(matchId, tr);

      tr._cells = {
        code, strong: titleText, fmt: formatCell, status: statusSpan, activeBtn: activeButton,
      };

      tr.dataset.title = title;
      tr.dataset.type = format;
      tr.dataset.status = status;
      activeButton.hidden = !isActive && !isSelected;
      activeButton.classList.toggle("on", isActive);
      tr.style.background = isActive || isSelected ? "rgba(23,240,224,.08)" : "";
      added++;
    }
  });
  return added;
}

function updateFixtureActiveButtons() {
  document.querySelectorAll("#fixture tr").forEach(tr => {
    const key = tr.dataset.key;
    const active = S.active && S.matchKey === key;
    const selected = S.pendingKey === key;
    const button = tr.querySelector(".fixture-active-btn");
    if (button) {
      button.hidden = !active && !selected;
      button.classList.toggle("on", active);
    }
    tr.style.background = active || selected ? "rgba(23,240,224,.08)" : "";
  });
}

function highlightFixtureRow(key) {
  document.querySelectorAll("#fixture tr").forEach(tr => {
    if (tr.dataset.key === key) tr.style.background = "rgba(23,240,224,.08)";
    else if (tr.style.background && tr.style.background.includes("rgba(23,240,224")) tr.style.background = "";
  });
}

/* ========= Viewport blank state ========= */
function blankViewport() {
  if (EL.score) EL.score.textContent = "--";
  if (EL.overTxt) EL.overTxt.textContent = "-- OVER";
  if (EL.team) EL.team.textContent = "--";
  if ($("matchTeams")) $("matchTeams").textContent = "-- vs --";
  if (EL.status) { EL.status.textContent = "Select a fixture to load"; EL.status.dataset._h = ""; }
  if (EL.overNo) EL.overNo.textContent = "-- OVER";
  if (EL.overDots) { EL.overDots.dataset.h = ""; EL.overDots.innerHTML = ""; }
  paintBall({ text: "--", kind: "msg" });
}

/* ========= Match selection / activation ========= */
function selectMatch(key, title, type) {
  S.pendingKey = key;
  S.pendingLabel = title;
  S.pendingFmt = type || "";
  if ($("entityKey")) $("entityKey").value = key;
  if ($("type")) $("type").value = type || "";
  if (S.matchKey === key && S.active) {
    log(`Selected: ${esc(title)} (already active)`);
    highlightFixtureRow(key);
    updateFixtureActiveButtons();
    return;
  }
  resetBall();
  S.matchKey = "";
  S.label = "";
  S.fmt = "";
  S.active = false;
  setActive(false);
  sendWatch();
  blankViewport();
  log(`Selected: ${esc(title)} — click ACTIVE MATCH to load`);
  highlightFixtureRow(key);
}

function activateMatch() {
  if (!S.pendingKey) { log("# Select a match from Fixture first", true); return; }
  if (S.active && S.matchKey === S.pendingKey) { log("# Already active for this match"); return; }
  S.matchKey = S.pendingKey;
  S.label = S.pendingLabel;
  S.fmt = (S.pendingFmt && S.pendingFmt !== "-") ? S.pendingFmt : "";
  const st = ms(S.matchKey);
  st.dots = []; st.dotsOver = null; st.order = null; st.seen.clear();
  st.objTs = 0; st.lastCommId = null; st.evAt = 0;
  st.has = false; st.runs = 0; st.wk = 0; st.ov = "0.0"; st.bat = null;
  st.result = ""; st.toss = ""; st.brk = ""; st.sum = [];
  st.day = null; st.session = null; st.dayLine = ""; st.rawState = ""; st.maxOv = 0;
  st.inn = null; st.batName = "";
  if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
  if (st._pendingMatchTimer) { clearTimeout(st._pendingMatchTimer); st._pendingMatchTimer = null; }
  st._pendingMatchUpdate = null;
  S.isFreeHitNext = false;
  if ($("matchTeams")) $("matchTeams").textContent = S.label;
  resetBall();
  startAll();
  setActive(true);
  resetViewport();
  showStatus(S.matchKey);
  sendWatch();
  renderLive(S.matchKey);
  postApiJson("/api/preview", { entity_match_id: S.matchKey }).catch(() => {});
  fetchBaseline(S.matchKey, 0);
  log(`✅ Activated: ${esc(S.label)}`);
}

/* ========= WebSocket ========= */
function sendWatch() {
  if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send("watch:" + (S.matchKey || ""));
}

function _handleRawMessage(raw, receivedAt = Date.now()) {
  if (raw === "pong") return;
  let m;
  try { m = JSON.parse(raw); }
  catch { log("# Data parse error", true); return; }

  if (m.t === "reset") {
    log(`# reset ${esc(String(m.from || ""))} -> ${esc(String(m.to || ""))}`);
    if (m.to) _activateMatchKey(m.to, null);
    return;
  }

  if (m.t === "bet" || m.type === "bet") {
    const action = m.action || m.key || m.kind;
    if (action) bumpRingLegacy(action);
    if (typeof m.ms === "number") setBar("barClick", m.ms);
    return;
  }

  if (m.t) {
    if (S.matchKey && m.id && String(m.id) !== S.matchKey) return;
    let delay = 10;
    if (m._server_ts) delay = Math.max(1, Math.round(receivedAt - m._server_ts));
    updateViewport(m);
    setBar("barOdds", delay);
    const r = (typeof m._lag_ms === "number") ? m._lag_ms : 0;
    pieOnFast(r, delay);
    return;
  }

  if (m.type) { handleLegacyMessage(m, receivedAt); return; }

  if (m.id != null && (m.comm || m.commentaries || m.comms || m.score || m.a || m.b)) {
    if (S.matchKey && String(m.id) !== S.matchKey) return;
    let delay = 10;
    if (m._server_ts) delay = Math.max(1, Math.round(receivedAt - m._server_ts));
    handleMatch(S.matchKey, { ...m, t: "match" });
    setBar("barOdds", delay);
    const r = (typeof m._lag_ms === "number") ? m._lag_ms : 0;
    pieOnFast(r, delay);
    return;
  }

  console.debug("[ws] unhandled message:", m);
}

function setEntityStatus(status, messages) {
  const el = $("entityStatus");
  if (!el) return;
  const s = String(status || "").toLowerCase();
  const suffix = messages != null ? ` (${messages})` : "";
  if (s === "connected") { el.textContent = `● Connected${suffix}`; el.style.color = "var(--green)"; }
  else if (s === "connecting") { el.textContent = "◐ Connecting..."; el.style.color = "var(--yellow)"; }
  else if (s === "missing_token") { el.textContent = "⚠ Missing token"; el.style.color = "var(--red)"; }
  else { el.textContent = "○ Disconnected"; el.style.color = "var(--yellow)"; }
}

function setPill(id, ok) {
  const el = $(id);
  if (!el) return;
  el.classList.toggle("pill-online", !!ok);
  el.classList.toggle("pill-offline", !ok);
}

function startLiveListener() {
  if (S.ws) { S.ws.onclose = null; try { S.ws.close(); } catch (e) {} }
  clearInterval(S.ping);
  clearTimeout(S.reconnect);
  S.ws = new WebSocket(WS_URL);
  S.ws.binaryType = "arraybuffer";
  S.ws.onopen = () => {
    log("# WebSocket connected.");
    setPill("pillWs", true);
    setPill("pillEngine", true);
    setEntityStatus("connected");
    clearInterval(S.ping);
    S.ping = setInterval(() => {
      if (S.ws && S.ws.readyState === WebSocket.OPEN) S.ws.send("ping");
    }, PING_INTERVAL_MS);
    sendWatch();
  };
  S.ws.onmessage = (event) => {
    const receivedAt = Date.now();
    const d = event.data;
    if (typeof d === "string") { _handleRawMessage(d, receivedAt); return; }
    if (d instanceof ArrayBuffer) {
      try { _handleRawMessage(_dec.decode(d), receivedAt); }
      catch { log("# binary decode error", true); }
      return;
    }
    if (d instanceof Blob) {
      d.text().then(raw => _handleRawMessage(raw, receivedAt)).catch(() => log("# blob decode error", true));
    }
  };
  S.ws.onerror = () => log("# WebSocket Error", true);
  S.ws.onclose = () => {
    clearInterval(S.ping);
    setPill("pillWs", false);
    setPill("pillEngine", false);
    setEntityStatus("disconnected");
    log("# WebSocket Disconnected");
    if (S.started) {
      const jitter = RECONNECT_MS * (0.7 + Math.random() * RECONNECT_JITTER);
      S.reconnect = setTimeout(startLiveListener, jitter);
    }
  };
}

function stopLiveListener() {
  clearInterval(S.ping);
  clearTimeout(S.reconnect);
  if (S.ws) {
    S.ws.onclose = null;
    try { S.ws.close(); } catch (e) {}
    S.ws = null;
    setPill("pillWs", false);
    setPill("pillEngine", false);
    log("# Live Listener Stopped.");
  }
}

/* ========= Per-match state ========= */
const TEAMS = {};
const MS = {};
function ms(key) {
  return (MS[key] ||= {
    runs: 0, wk: 0, ov: "0.0", bat: null,
    seen: new Set(), has: false, lastBallAt: 0, evAt: 0, objTs: 0, lastCommId: null,
    phase: "cold", cur: null, curOv: null, curBall: null,
    timers: [], overNo: 0, dots: [], dotsOver: null, order: null,
    pendingBall: null, _deferredOver: null,
    toss: "", result: "", sum: [], brk: "",
    day: null, session: null, dayLine: "", rawState: "", maxOv: 0,
    _dismissTimer: null,
    _pendingMatchTimer: null,
    _pendingMatchUpdate: null,
  });
}

const BREAKS = [
  { re: /innings break/, label: "INNINGS BREAK" },
  { re: /lunch/,         label: "LUNCH BREAK" },
  { re: /\btea\b/,       label: "TEA BREAK" },
  { re: /dinner/,        label: "DINNER BREAK" },
  { re: /drink/,         label: "DRINKS BREAK" },
  { re: /stump/,         label: null },
  { re: /time ?out|strategic/, label: "TIME OUT", skipTest: true },
  { re: /\brain\b/,      label: "RAIN DELAY" },
  { re: /bad ?light/,    label: "BAD LIGHT" },
  { re: /delay|interrupt|suspend/, label: "PLAY DELAYED" }
];
const isTest = () => /test|first[\s-]?class/i.test(S.fmt || "");

function breakLabel(txt, st) {
  for (const b of BREAKS) {
    if (!b.re.test(txt)) continue;
    if (b.skipTest && isTest()) continue;
    return b.label ?? (st.day !== null ? `Day ${st.day}: Stumps` : "STUMPS");
  }
  return "";
}

function applyPlayState(m, key) {
  const st = ms(key);
  const dayN = Number(m.day);
  if (dayN > 0) st.day = dayN;
  const sesN = Number(m.session);
  if (sesN > 0) st.session = sesN;
  if (st.day !== null) st.dayLine = `Day ${st.day}${st.session === null ? "" : ` · Session ${st.session}`}`;
  const sig = String(m.game || "");
  if (!sig) return;
  if (sig !== st.rawState) { st.rawState = sig; log(`# play state: ${esc(sig)}`); }
  const brk = breakLabel(sig.toLowerCase().replace(/[_-]+/g, " "), st);
  st.brk = (brk && Date.now() - st.lastBallAt < 10000) ? "" : brk;
}

function normOv(ov) {
  const [o, b] = String(ov).split(".");
  const oi = parseInt(o, 10) || 0, bi = parseInt(b, 10) || 0;
  return bi >= 6 ? `${oi + 1}.0` : `${oi}.${bi}`;
}
const fmtOvers = ov => normOv(ov);
const ovVal = ov => {
  const [o, b] = String(ov).split(".");
  return (parseInt(o, 10) || 0) * 6 + (parseInt(b, 10) || 0);
};

function showStatus(key) {
  if (key !== S.matchKey) return;
  const st = ms(key);
  const el = EL.status;
  if (!el) { renderBall(key); return; }
  const lines = [];
  if (st.toss && (st.has || STATUS[key] === "not_started")) lines.push(`<div>${esc(st.toss)}</div>`);
  if (STATUS[key] === "not_started" && START[key]) lines.push(`<div class="sub">Starts: ${esc(fmtStart(START[key]))}</div>`);
  if (STATUS[key] === "completed") (st.sum || []).forEach(t => lines.push(`<div class="sub">${esc(t)}</div>`));
  if (isTest() && st.dayLine && !st.result) lines.push(`<div class="sub">${esc(st.dayLine)}</div>`);
  const html = lines.join("");
  if (el.dataset._h !== html) {
    el.dataset._h = html;
    el.innerHTML = html;
  }
  renderBall(key);
}

function setText(el, val) {
  if (el && el.textContent !== val) el.textContent = val;
}

function renderLive(key) {
  const st = ms(key);
  const teams = TEAMS[key] || {};
  const aName = teams.a || "Team A";
  const bName = teams.b || "Team B";
  const status = STATUS[key] || "started";
  if (EL.team) {
    const batName = st.batName || (st.bat ? teams[st.bat] : "");
    let v;
    if (batName && status !== "not_started") v = batName;
    else if (status === "not_started") v = `${aName} vs ${bName}`;
    else v = aName !== "Team A" ? `${aName} vs ${bName}` : "--";
    setText(EL.team, v);
  }
  if (EL.score) {
    let v;
    if (st.has) v = `${st.runs}-${st.wk}`;
    else if (status === "not_started") v = "UPCOMING";
    else if (status === "completed") v = "FINISHED";
    else v = "--";
    setText(EL.score, v);
  }
  if (EL.overTxt) {
    setText(EL.overTxt, (st.has || st.ov !== "0.0") ? `${st.ov} OVER` : "-- OVER");
  }
}

/* ========= Ball box ========= */
function fitBallText(el) {
  const span = el.querySelector("span");
  if (!span || el.classList.contains("idle")) return;
  if (span.textContent.length < 8) return;

  const boxStyle = getComputedStyle(el);
  const availableHeight = el.clientHeight
    - parseFloat(boxStyle.paddingTop) - parseFloat(boxStyle.paddingBottom)
    - parseFloat(boxStyle.borderTopWidth) - parseFloat(boxStyle.borderBottomWidth);
  if (availableHeight <= 0) return;

  let fontSize = parseFloat(getComputedStyle(span).fontSize);
  const minFontSize = el.classList.contains("msg") ? 8 : 9;
  let guard = 20;
  while (fontSize > minFontSize && span.scrollHeight > availableHeight && guard-- > 0) {
    fontSize = Math.max(minFontSize, fontSize - 1);
    span.style.fontSize = `${fontSize}px`;
  }
}

const ANIMATED_KINDS = new Set(["wicket", "four", "six", "noball", "brk"]);

function paintBall(info) {
  const el = EL.ball;
  if (!el) return;
  const k = info.idle ? "idle" : `${info.kind || ""}|${info.text}|${_evSeq}`;
  if (el.dataset.k === k) return;
  if (info.idle && el.dataset.k === "idle") return;
  el.dataset.k = k;
  S.cur = info;
  if (info.idle) {
    el.className = "ball idle";
    el.innerHTML = `<span>Ball<i>.</i><i>.</i><i>.</i><i>.</i></span>`;
  } else {
    el.className = `ball ${info.kind || "raw"}`;
    el.innerHTML = `<span>${esc(info.text)}</span>`;
  }
  fitBallText(el);
  if (!info.idle && ANIMATED_KINDS.has(info.kind)) {
    el.style.animation = "none";
    void el.offsetHeight;
    el.style.animation = "";
  }
}

function maxOvers() {
  if (S.oversOverride > 0) return S.oversOverride;
  const mo = S.matchKey ? ms(S.matchKey).maxOv : 0;
  if (mo > 0) return mo;
  if (/T10/i.test(S.fmt)) return 10;
  if (/T20/i.test(S.fmt)) return 20;
  if (/ONE[\s_-]?DAY|ODI/i.test(S.fmt)) return 50;
  return 0;
}

function ballView(key) {
  const st = ms(key);
  if (st.result) return { text: st.result, kind: "msg" };
  if (st.brk) return { text: st.brk, kind: "brk" };
  switch (st.phase) {
    case "wait":    return { idle: true };
    case "freehit": return { text: "FREE HIT", kind: "freehit" };
    case "result":  if (st.cur) return st.cur; break;
    case "over":    if (st.cur) return st.cur; break;
    case "inn":     return { text: "INNINGS BREAK", kind: "brk" };
  }
  if (STATUS[key] === "not_started" && !st.has) return { text: "UPCOMING", kind: "msg" };
  if (STATUS[key] === "completed") return { text: "MATCH FINISHED", kind: "msg" };
  if (!st.has && st.toss) return { text: st.toss, kind: "msg" };
  return { text: "--", kind: "msg" };
}

function renderBall(key) {
  if (!S.matchKey || key !== S.matchKey) return;
  paintBall(ballView(key));
  renderDots(key);
}
function setBallIdle() {
  if (!S.matchKey) { paintBall({ text: "--", kind: "msg" }); renderDots(null); return; }
  renderBall(S.matchKey);
}
function clearBallTimers(st) { (st.timers || []).forEach(clearTimeout); st.timers = []; }
function resetBall() {
  const st = S.matchKey ? ms(S.matchKey) : null;
  if (st) {
    clearBallTimers(st);
    if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
    st.phase = "cold"; st.cur = null; st.curOv = null; st.curBall = null;
    st.pendingBall = null; st._deferredOver = null;
  }
  setBallIdle();
}

/* ========= Over dots ========= */
function dotEntry(info, legal) {
  let t = info.chipText || info.text, c = "r";
  switch (info.kind) {
    case "wicket":  t = info.chipText || "W"; c = "w"; break;
    case "six":     t = "6"; c = "s"; break;
    case "four":    t = "4"; c = "f"; break;
    case "noball":  t = "NB"; c = "x"; break;
    case "wide":    t = "WD"; c = "x"; break;
    case "dot":     t = "0"; c = "d"; break;
    case "raw": if (String(info.text) === "0") { t = "0"; c = "d"; } break;
  }
  return { t, c, legal };
}

function makeDotId(ovIdx, ballNo, legal, codeOrKey, xballNo) {
  if (legal) return `p${ovIdx}.${ballNo}`;
  const xb = Number(xballNo);
  if (!isNaN(xb) && xb > 0) return `p${ovIdx}.x${xb}`;
  const key = String(codeOrKey || "").replace(/\s+/g, "_").slice(0, 24);
  return `p${ovIdx}.${ballNo}_${key || Math.random().toString(36).slice(2, 10)}`;
}

function ordinal(n) {
  const v = n % 100;
  if (v >= 11 && v <= 13) return n + "th";
  return n + (["th", "st", "nd", "rd"][n % 10] || "th");
}
function curOverNo(st) {
  if (st.pendingBall?.overIndex != null) return st.pendingBall.overIndex + 1;
  if (st.dotsOver != null) return Number(st.dotsOver) + 1;
  return Math.floor(ovVal(st.ov) / 6) + 1;
}
function renderDots(key) {
  const st = key && isLiveKey(key) ? ms(key) : null;
  const pending = st?.phase === "wait" ? st.pendingBall : null;
  const no = EL.overNo;
  if (no) {
    const t = key && isLiveKey(key) ? `${ordinal(curOverNo(ms(key)))} OVER` : "-- OVER";
    if (no.textContent !== t) no.textContent = t;
  }
  const el = EL.overDots;
  if (!el) return;
  const pendingOverChanged = pending && pending.overIndex !== st.dotsOver;
  const dots = st ? (pendingOverChanged ? [] : st.dots) : [];
  const legalCount = dots.filter(x => x.legal).length;
  let h = dots.map(x => `<span class="od ${x.c}" data-id="${esc(x.id)}">${esc(x.t)}</span>`).join("");
  const pendingSlot = pending ? pending.ballNo - legalCount - 1 : -1;
  for (let i = legalCount; i < 6; i++) {
    h += `<span class="od e">&middot;</span>`;
  }
  if (el.dataset.h !== h) { el.dataset.h = h; el.innerHTML = h; }
  el.querySelectorAll(".od.e").forEach((chip, index) => {
    chip.classList.toggle("pending", pending && index === pendingSlot);
  });
}

/* ========= Parser ========= */
const DISMISS_RE = /^(bowled|lbw|caught|c ?& ?b|caught behind|caught and bowled|run ?out|stumped?|hit ?wicket|retired|handled|obstruct|timed ?out|hit the ball twice)/i;
const WICKET_CHECK_RE = /^(?:(?:lbw|caught|run[\s_-]?out)\b.*\b(?:check(?:ing)?|review)\b|\b(?:check(?:ing)?|review)\b.*\b(?:lbw|caught|run[\s_-]?out)\b)/i;
const NOT_OUT_DECISION_RE = /^(?:(?:3rd|third)\s+umpire\b.*\bnot\s+out\b|not\s+out\b)/i;

function wicketChipText(e) {
  const r = Number(e.run) || 0;
  return r > 0 ? `W+${r}` : "W";
}

function resultFromEvent(low, ev) {
  if (WICKET_CHECK_RE.test(low)) return null;
  if (/^(dot|0)( ball)?[.!]*$/.test(low)) return { legal: true, info: { text: "0", kind: "dot" } };
  const num = /^(\d+)(?:\s+(?:runs?))?[.!]*$/.exec(low);
  if (num) {
    const n = Number(num[1]);
    if (n === 4) return { legal: true, info: { text: "4", kind: "four" } };
    if (n === 6) return { legal: true, info: { text: "6", kind: "six" } };
    return { legal: true, info: { text: String(n), kind: "run" } };
  }
  if (/^four/.test(low)) return { legal: true, info: { text: "4", kind: "four" } };
  if (/^six/.test(low))  return { legal: true, info: { text: "6", kind: "six" } };
  if (/^(wicket|out|w)[.!]*$/.test(low)) return { legal: true, info: { text: "W", kind: "wicket" } };
  if (DISMISS_RE.test(low)) return { legal: true, info: { text: "W", kind: "wicket" } };
  if (/^wide/.test(low)) return { legal: false, info: { text: "WD", kind: "wide" } };
  if (/^no[\s_-]?ball|^nb\b/.test(low)) return { legal: false, info: { text: "NB", kind: "noball" } };
  if (/^leg[\s_-]?bye/i.test(low)) {
    const mm = /(\d+)/.exec(ev); const cnt = mm ? mm[1] : "1";
    return { legal: true, info: { text: "legbye", kind: "raw", chipText: `${cnt}LB` } };
  }
  if (/^bye/i.test(low)) {
    const mm = /(\d+)/.exec(ev); const cnt = mm ? mm[1] : "1";
    return { legal: true, info: { text: "bye", kind: "raw", chipText: `${cnt}B` } };
  }
  return null;
}

function wicketLabel(t) {
  const s = t ? String(t).replace(/[_-]+/g, " ").trim().toUpperCase() : "";
  if (s === "RUNOUT") return "RUN OUT";
  if (s === "HITWICKET") return "HIT WICKET";
  if (s === "C & B" || s === "C AND B") return "CAUGHT & BOWLED";
  return s;
}

function classifyEvent(ev) {
  const low = ev.toLowerCase().trim();
  if (/^ball\b/i.test(low) && /\b(chalu|start|chalo|shuru|shuro)\b/i.test(low)) return { idle: true };
  if (WICKET_CHECK_RE.test(low)) return { text: ev, kind: "wicket-check" };
  if (/^confirm(ing)?\b|^checking\b/i.test(low)) return { text: "Confirming", kind: "raw" };
  if (/^no[\s_-]?ball|^nb\b/.test(low)) return { text: "NB", kind: "noball" };
  if (DISMISS_RE.test(low)) return { text: "W", kind: "wicket", sub: wicketLabel(ev) };
  if (/^(wicket|out|w)[.!]*$/.test(low)) return { text: "W", kind: "wicket" };
  if (/^four/.test(low) || /^4(?:\s+(?:runs?))?[.!]*$/.test(low)) return { text: "4", kind: "four" };
  if (/^six/.test(low) || /^6(?:\s+(?:runs?))?[.!]*$/.test(low)) return { text: "6", kind: "six" };
  if (/^(dot|0)( ball)?[.!]*$/.test(low)) return { text: "0", kind: "dot" };
  if (/^wide/.test(low)) return { text: "WIDE", kind: "wide" };
  if (/^leg[\s_-]?bye/i.test(low)) return { text: "legbye", kind: "raw" };
  if (/^bye/i.test(low)) return { text: "bye", kind: "raw" };

  if (/^(?:over[\s_-]?end|end[\s_-]?of[\s_-]?over|over[\s_-]?(?:complete[d]?|done))\b/i.test(low)) {
    return { text: ev, kind: "overdone" };
  }
  if (/^over\s+\d+[\s_-]?(?:end|complete[d]?|done)\b/i.test(low)) {
    return { text: ev, kind: "overdone" };
  }
  if (/^over[.!]*$/i.test(low)) {
    return { text: ev, kind: "overdone" };
  }

  const num = /^(\d+)(?:\s+(?:runs?))?[.!]*$/.exec(low);
  if (num) return { text: num[1], kind: "raw" };
  return { text: ev, kind: "raw" };
}

function scheduleOverDone(key, st, ovIdx) {
  clearBallTimers(st);
  if (ovIdx == null || ovIdx !== st.dotsOver) return;
  if (st.dots.filter(d => d.legal).length < 6) return;
  st.timers.push(setTimeout(() => {
    if (key !== S.matchKey) return;
    if (st.dotsOver !== ovIdx || st.phase !== "result") return;
    st.phase = "over";
    st.overNo = ovIdx + 1;
    renderBall(key);
  }, OVER_DONE_DELAY_MS));
}

function pendingBallPosition(e, st) {
  const rawOver = e.over != null ? String(e.over) : "";
  const ballRef = e.ball != null ? e.ball : e.xball;
  let overIndex = NaN;
  let ballNo = NaN;
  if (rawOver.includes(".")) {
    const parts = rawOver.split(".");
    overIndex = parseInt(parts[0], 10);
    ballNo = parseInt(parts[1], 10);
  } else {
    overIndex = parseInt(rawOver, 10);
    if (ballRef != null) ballNo = parseInt(ballRef, 10);
  }
  if (!Number.isFinite(overIndex)) {
    overIndex = st.dotsOver != null ? Number(st.dotsOver) : Math.floor(ovVal(st.ov) / 6);
  }
  if (!Number.isFinite(ballNo) || ballNo < 1) {
    const legalCount = overIndex === st.dotsOver
      ? st.dots.filter(dot => dot.legal).length : 0;
    ballNo = legalCount + 1;
  }
  return { overIndex, ballNo };
}

function insertDot(st, entry) {
  const idx = st.dots.findIndex(d => d.id === entry.id);
  if (idx >= 0) { st.dots[idx] = entry; return; }
  if (entry.legal && entry.ballNo != null) {
    for (let i = 0; i < st.dots.length; i++) {
      const d = st.dots[i];
      if (d.legal && d.ballNo != null && d.ballNo > entry.ballNo) { st.dots.splice(i, 0, entry); return; }
    }
  }
  st.dots.push(entry);
}

function addWicketToChip(st, rawOv, rawBall, code, xballNo) {
  let ovIdx = null, ballNo = null;
  if (rawOv != null && String(rawOv).includes(".")) {
    const parts = String(rawOv).split(".");
    ovIdx = parseInt(parts[0], 10);
    ballNo = parseInt(parts[1], 10);
  } else if (rawBall != null) {
    if (st.dotsOver != null) ovIdx = st.dotsOver;
    else if (rawOv != null && !isNaN(parseInt(rawOv, 10))) ovIdx = parseInt(rawOv, 10);
    ballNo = parseInt(rawBall, 10);
  }
  if (!Number.isFinite(ovIdx) || !Number.isFinite(ballNo)) return;
  if (st.dotsOver == null || ovIdx > st.dotsOver) { st.dots = []; st.dotsOver = ovIdx; }
  if (ovIdx === st.dotsOver) {
    const dotId = makeDotId(ovIdx, ballNo, true, code || "W", xballNo);
    const entry = { id: dotId, ballNo, xball: xballNo, ...dotEntry({ text: "W", kind: "wicket" }, true) };
    insertDot(st, entry);
  }
}

function removeWicketFromChip(st, rawOv, rawBall) {
  let ovIdx = null, ballNo = null;
  if (rawOv != null && String(rawOv).includes(".")) {
    const parts = String(rawOv).split(".");
    ovIdx = parseInt(parts[0], 10);
    ballNo = parseInt(parts[1], 10);
  } else if (rawBall != null) {
    ovIdx = st.dotsOver != null ? Number(st.dotsOver) : parseInt(rawOv, 10);
    ballNo = parseInt(rawBall, 10);
  }
  if (!Number.isFinite(ovIdx) || !Number.isFinite(ballNo)) {
    ovIdx = st.curOv;
    ballNo = st.curBall;
  }
  if (ovIdx !== st.dotsOver || !Number.isFinite(ballNo)) return;
  const idx = st.dots.findIndex(dot => dot.legal && dot.c === "w" && dot.ballNo === ballNo);
  if (idx >= 0) st.dots.splice(idx, 1);
}

/* ========= Ball event handler ========= */
function handleEvent(key, e, deferRender = false) {
  if (!S.matchKey || key !== S.matchKey) return;
  const st = ms(key);
  const ev = String(e.ev || "").trim();
  if (!ev) return;
  if (e.innings != null && e.innings !== "") {
    const inn = String(e.innings);
    if (st.inn != null && st.inn !== inn) newInnings(st);
    st.inn = inn;
  }
  const info = classifyEvent(ev);

  if (info.idle) {
    if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
    st.pendingBall = pendingBallPosition(e, st);
    st.phase = "wait"; st.cur = null; st.curOv = null; st.curBall = null; st.brk = "";
    if (!deferRender) renderBall(key);
    return;
  }

  st.pendingBall = null;

  if (info.kind === "overdone") {
    if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
    clearBallTimers(st);
    _evSeq++;
    st.lastBallAt = Date.now();
    st.evAt = Date.now();
    st.brk = "";
    st.phase = "result";
    st.cur = { text: info.text, kind: "overdone" };
    st.curOv = null;
    st.curBall = null;
    if (!deferRender) renderBall(key);
    log(`# ${esc(info.text)}`);
    return;
  }

  if (NOT_OUT_DECISION_RE.test(ev)) {
    if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
    removeWicketFromChip(st, e.over, e.ball != null ? e.ball : e.xball);
    _evSeq++;
    st.lastBallAt = Date.now();
    st.evAt = Date.now();
    st.brk = "";
    st.phase = "result";
    st.cur = { text: info.text, kind: "raw" };
    if (!deferRender) renderBall(key);
    return;
  }

  if (info.kind === "wicket") {
    if (st.cur && st.cur.kind === "wicket" && info.sub) {
      if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
      _evSeq++;
      st.cur = { text: info.sub, kind: "raw" };
      if (!deferRender) renderBall(key);
      return;
    }
    _evSeq++;
    st.lastBallAt = Date.now();
    st.evAt = Date.now();
    st.brk = "";
    const rawOv = e.over != null ? String(e.over) : "";
    const ballRef = e.ball != null ? e.ball : e.xball;
    addWicketToChip(st, rawOv, ballRef, e.code, e.xball);
    st.phase = "result";
    st.cur = { text: "W", kind: "wicket" };
    const ovIdx = parseInt(rawOv, 10);
    const ballNo = rawOv.includes(".")
      ? parseInt(rawOv.split(".")[1], 10)
      : (ballRef != null ? parseInt(ballRef, 10) : NaN);
    st.curOv = !isNaN(ovIdx) ? ovIdx : null;
    st.curBall = !isNaN(ballNo) ? ballNo : null;
    if (e.batsman_out) log(`# out: <b>${esc(e.batsman_out)}</b>${e.bowler ? ` (b ${esc(e.bowler)})` : ""}`);
    if (!deferRender) renderBall(key);
    scheduleOverDone(key, st, st.curOv);
    if (info.sub) {
      if (st._dismissTimer) clearTimeout(st._dismissTimer);
      const sub = info.sub;
      st._dismissTimer = setTimeout(() => {
        st._dismissTimer = null;
        if (st.cur && st.cur.kind === "wicket") {
          _evSeq++;
          st.cur = { text: sub, kind: "raw" };
          renderBall(key);
        }
      }, WICKET_HOLD_MS);
    }
    return;
  }

  if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
  _evSeq++;
  st.lastBallAt = Date.now();
  st.evAt = Date.now();
  st.brk = "";

  const rawOv = e.over != null ? String(e.over) : "";
  const ballRef = e.ball != null ? e.ball : e.xball;
  const low = ev.toLowerCase();
  const parsed = resultFromEvent(low, ev);
  let ovIdx = parseInt(rawOv, 10);
  let ballNo = rawOv.includes(".")
    ? parseInt(rawOv.split(".")[1], 10)
    : (ballRef != null ? parseInt(ballRef, 10) : NaN);
  if (isNaN(ovIdx) && st.dotsOver != null) ovIdx = Number(st.dotsOver);
  if (isNaN(ovIdx) && st.ov) ovIdx = Math.floor(ovVal(st.ov) / 6);
  if (isNaN(ballNo)) {
    const legalCount = st.dots.filter(x => x.legal).length;
    ballNo = legalCount + (parsed && parsed.legal ? 1 : 0);
    if (ballNo < 1) ballNo = 1;
  }

  if (parsed && !isNaN(ovIdx) && !isNaN(ballNo)) {
    if (st.dotsOver == null || ovIdx > st.dotsOver) { st.dots = []; st.dotsOver = ovIdx; }
    if (ovIdx === st.dotsOver) {
      const dotId = makeDotId(ovIdx, ballNo, parsed.legal, e.code || ev, e.xball);
      const entry = { id: dotId, ballNo, xball: e.xball, ...dotEntry(parsed.info, parsed.legal) };
      insertDot(st, entry);
    }
  }

  st.phase = "result";
  st.cur = { text: info.text, kind: info.kind };
  st.curOv = !isNaN(ovIdx) ? ovIdx : null;
  st.curBall = !isNaN(ballNo) ? ballNo : null;
  if (!deferRender) renderBall(key);
  scheduleOverDone(key, st, st.curOv);
}

/* ========= Match object handler ========= */
function newInnings(st) {
  st.wk = 0; st.runs = 0; st.ov = "0.0"; st.has = false;
  st.result = ""; st.brk = "";
  st.seen.clear(); st.dots = []; st.dotsOver = null; st.lastCommId = null;
  st.curOv = null; st.curBall = null;
  st.pendingBall = null; st._deferredOver = null;
  st.batName = ""; st.bat = null;
  if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
  S.isFreeHitNext = false;
}

function infoFromComm(e) {
  if (e.w) return { text: "W", kind: "wicket", chipText: wicketChipText(e), sub: e.dis ? wicketLabel(e.dis) : "" };
  if (e.nb > 0) return { text: e.bat > 0 ? `NO BALL +${e.bat}` : "NO BALL", kind: "noball" };
  if (e.wd > 0) {
    const wr = Math.max(0, e.run - 1);
    return { text: wr > 0 ? `WIDE +${wr}` : "WIDE", kind: "wide" };
  }
  if (e.six)  return { text: "6", kind: "six" };
  if (e.four) return { text: "4", kind: "four" };
  if (e.by > 0) return { text: "bye", kind: "raw", chipText: `${e.by}B` };
  if (e.lb > 0) return { text: "legbye", kind: "raw", chipText: `${e.lb}LB` };
  if (e.run === 0) return { text: "0", kind: "dot" };
  return { text: String(e.run), kind: "raw" };
}
const commLegal = e => !(e.wd > 0 || e.nb > 0);

function applyComm(key, m) {
  const st = ms(key);
  const commSrc = m.comm || m.commentaries || m.comms || [];
  const list = commSrc.slice().sort((a, b) => {
    const na = Number(a.id), nb = Number(b.id);
    if (!isNaN(na) && !isNaN(nb)) return na - nb;
    return String(a.id || "").localeCompare(String(b.id || ""));
  });
  if (!list.length) return;

  const maxOv = Math.max(...list.map(e => e.ov));
  const commLegalCount = list.filter(e => e.ov === maxOv && commLegal(e)).length;
  const chipLegalCount = st.dots.filter(x => x.legal).length;
  const chipOver = st.dotsOver;
  let hasValueDiff = false;
  if (chipOver === maxOv) {
    const chipByBall = {};
    st.dots.forEach(d => { if (d.legal && d.ballNo != null) chipByBall[d.ballNo] = d; });
    for (const e of list) {
      if (e.ov !== maxOv || !commLegal(e)) continue;
      const cb = chipByBall[e.b];
      if (cb) {
        const expect = e.w ? wicketChipText(e) : (e.six ? "6" : e.four ? "4" : String(e.run));
        if (cb.t !== expect) { hasValueDiff = true; break; }
      }
    }
  }
  const shouldRebuild = (chipOver == null || maxOv > chipOver
    || (maxOv === chipOver && commLegalCount > chipLegalCount) || hasValueDiff);
  if (shouldRebuild) {
    st.dots = list.filter(e => e.ov === maxOv)
      .map(e => ({
        id: makeDotId(e.ov, e.b, commLegal(e), e.id, e.x),
        ballNo: e.b, xball: e.x, ord: e.x || 0,
        ...dotEntry(infoFromComm(e), commLegal(e))
      }));
    st.dotsOver = maxOv;
  }

  const newest = list[list.length - 1];

  const ballSig = (newest.id != null && newest.id !== 0)
    ? String(newest.id)
    : `${newest.ov}.${newest.b ?? newest.x ?? 0}|${newest.run ?? 0}|${newest.w ? "W" : ""}|${newest.four ? 4 : newest.six ? 6 : ""}`;
  const isNewBall = ballSig !== st.lastCommId;
  st.lastCommId = ballSig;

  if (isNewBall && !isTest()) {
    if (newest.nb > 0) S.isFreeHitNext = true;
    else if (newest.wd === 0) S.isFreeHitNext = false;
  }

  if (isNewBall) {
    _evSeq++;
    const info = infoFromComm(newest);
    st.lastBallAt = Date.now();
    st.brk = "";
    st.cur = info;
    st.curOv = newest.ov;
    st.curBall = newest.b;
    st.phase = "result";
    renderBall(key);
    if (info.kind === "wicket" && info.sub) {
      if (st._dismissTimer) clearTimeout(st._dismissTimer);
      const sub = info.sub;
      st._dismissTimer = setTimeout(() => {
        st._dismissTimer = null;
        if (st.cur && st.cur.kind === "wicket") {
          _evSeq++;
          st.cur = { text: sub, kind: "raw" };
          renderBall(key);
        }
      }, WICKET_HOLD_MS);
    }
  }
}

function applySummary(key, m) {
  const st = ms(key);
  const parts = [];
  let last = null;
  ["a", "b"].forEach(side => {
    const t = m[side];
    if (!t || !t.sc) return;
    parts.push(`${t.name || side.toUpperCase()} ${String(t.sc).replace(/^\*/, "")}`);
    const re = /(\d+)\s*\/\s*(\d+)\s*\(\s*([\d.]+)\s*ov/gi;
    let mm, lm = null;
    while ((mm = re.exec(t.sc))) lm = mm;
    if (lm) last = { side, runs: Number(lm[1]), wk: Number(lm[2]), ov: fmtOvers(lm[3]) };
  });
  st.sum = parts;
  if (last && !(m.inn > 0 && m.score)) {
    st.runs = last.runs; st.wk = last.wk; st.ov = last.ov;
    st.bat = last.side; st.has = true;
  }
}

function handleMatch(key, m) {
  if (!key || (m.id && String(m.id) !== key)) return;
  const st = ms(key);
  if (m.ts && st.objTs && m.ts < st.objTs) return;
  if (m.ts) st.objTs = m.ts;
  if (m.a || m.b) TEAMS[key] = { a: m.a?.name || TEAMS[key]?.a, b: m.b?.name || TEAMS[key]?.b };
  if (m.fmt) { S.fmt = m.fmt; if ($("type")) $("type").value = m.fmt; }
  if (m.start) START[key] = m.start;
  if (m.status) setMatchStatus(key, m.status);
  const mo = Number(m.max) || 0;
  if (mo > 0 && mo !== st.maxOv) { st.maxOv = mo; log(`# overs limit: ${mo}`); }
  if (m.toss) st.toss = String(m.toss);
  if (m.result) {
    if (m.result !== st.result && key === S.matchKey) log(`# result: ${esc(m.result)}`);
    st.result = String(m.result);
  }
  applySummary(key, m);
  applyPlayState(m, key);
  const inn = Number(m.inn) || 0;
  if (inn > 0 && m.score) {
    if (st.order != null && inn !== st.order) newInnings(st);
    st.order = inn;
  }
  if (m.score && typeof m.score === "object" && m.score.runs != null && m.score.wk != null) {
    const runs = Number(m.score.runs);
    const wk = Number(m.score.wk);
    if (Number.isFinite(runs) && Number.isFinite(wk)) {
      st.runs = runs;
      st.wk = wk;
      if (m.score.ov != null) st.ov = fmtOvers(m.score.ov);
      if (m.bat) st.bat = m.bat;
      st.has = true;
    }
  }
  applyComm(key, m);
  showStatus(key);
  renderLive(key);
}

/* ========= Match status ========= */
const STATUS = {};
const START = {};
const STATUS_VIEW = {
  started:     ["LIVE",     "var(--green)"],
  not_started: ["UPCOMING", "var(--yellow)"],
  completed:   ["FINISHED", "var(--text-muted)"],
  cancelled:   ["CANCELLED", "var(--red)"]
};
const statusView = s => STATUS_VIEW[s] || [String(s || "-").toUpperCase(), "var(--cyan)"];
const isLiveKey = key => !STATUS[key] || STATUS[key] === "started";

function fmtStart(v) {
  const n = Number(v);
  if (!n) return String(v);
  const d = new Date(n > 1e11 ? n : n * 1000);
  return isNaN(d) ? String(v) : d.toLocaleString();
}
function setMatchStatus(key, s) {
  s = String(s || "").toLowerCase();
  if (!STATUS_VIEW[s] || STATUS[key] === s) return;
  STATUS[key] = s;
  const [txt, col] = STATUS_VIEW[s];
  document.querySelectorAll("#fixture tr").forEach(tr => {
    if (tr.dataset.key !== key) return;
    tr.dataset.status = s;
    const sp = tr.querySelector("td:last-child span");
    if (sp) { sp.textContent = txt; sp.style.color = col; }
  });
  if (key === S.matchKey) log(`# status: ${esc(txt)}`);
}

function resetViewport() {
  if (EL.score) EL.score.textContent = "0-0";
  if (EL.overTxt) EL.overTxt.textContent = "0.0 OVER";
  if (EL.team) EL.team.textContent = "--";
  if (EL.status) EL.status.innerHTML = "";
}

async function fetchBaseline(key, tries) {
  tries = tries || 0;
  if (!S.matchKey || key !== S.matchKey) return;
  if (_baselineTimer) { clearTimeout(_baselineTimer); _baselineTimer = null; }
  if (_baselineAbort) { _baselineAbort.abort(); _baselineAbort = null; }
  const ctrl = new AbortController();
  _baselineAbort = ctrl;
  const timer = setTimeout(() => ctrl.abort(), FETCH_TIMEOUT_MS);
  try {
    const res = await fetch(`${API_BASE}/api/match/${encodeURIComponent(key)}`, { signal: ctrl.signal });
    clearTimeout(timer);
    if (!res.ok) {
      if (tries < BASELINE_MAX_TRIES)
        _baselineTimer = setTimeout(() => fetchBaseline(key, tries + 1), BASELINE_RETRY_MS);
      return;
    }
    const json = await res.json();
    if (!json.data) return;
    if (key === S.matchKey) handleMatch(key, json.data);
  } catch (e) {
    clearTimeout(timer);
    if (e.name === "AbortError") return;
  } finally {
    if (_baselineAbort === ctrl) _baselineAbort = null;
  }
}

let _hinted = false;
function updateViewport(m) {
  if (!S.matchKey) {
    if (S.pendingKey) return;
    if (!_hinted) { log("# Select a match from Fixture."); _hinted = true; }
    if (EL.status) EL.status.textContent = "Select a match from Fixture";
    setBallIdle();
    return;
  }
  if (m.id && String(m.id) !== S.matchKey) return;
  if (m.t === "ev") handleEvent(S.matchKey, m);
  else if (m.t === "match") handleMatch(S.matchKey, m);
}

/* ========= Controls ========= */
function startAll() {
  if (S.started) return;
  S.started = true;
  startLiveListener();
  log("# Live listener started.");
}
function stopAll() {
  S.started = false;
  stopLiveListener();
  pieOff();
  if (_baselineTimer) { clearTimeout(_baselineTimer); _baselineTimer = null; }
  if (_baselineAbort) { _baselineAbort.abort(); _baselineAbort = null; }
  setActive(false);
  resetBall();
  log("# Live listener stopped.");
}
function setActive(on) {
  S.active = !!on;
  updateFixtureActiveButtons();
}

/* ========= Settings ========= */
function _readSettings() {
  try { return JSON.parse(localStorage.getItem(SETTINGS_KEY) || '{}'); } catch { return {}; }
}
function _writeSettings(data) {
  try { localStorage.setItem(SETTINGS_KEY, JSON.stringify(data)); } catch {}
}
function saveDropdownSetting(name, url, percent) {
  const d = _readSettings();
  d[name] = { url, percent, ts: Date.now() };
  _writeSettings(d);
}
function removeDropdownSetting(name) {
  const d = _readSettings();
  delete d[name];
  _writeSettings(d);
}

/* ========= Modal helpers ========= */
let _modalResolve = null;
function showModal(title, msg, okText, danger = true) {
  return new Promise(resolve => {
    _modalResolve = resolve;
    const modal = $("modal");
    const t = $("modalTitle"), m = $("modalMsg"), ok = $("modalOk");
    if (!modal) { resolve(false); return; }
    if (t) t.textContent = title || "Confirm";
    if (m) m.textContent = msg || "";
    if (ok) { ok.textContent = okText || "Confirm"; ok.className = danger ? "btn-danger" : "btn-ghost"; }
    modal.hidden = false;
  });
}
function _closeModal(result) {
  const modal = $("modal");
  if (modal) modal.hidden = true;
  if (_modalResolve) { const r = _modalResolve; _modalResolve = null; r(result); }
}
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && !$("modal")?.hidden) _closeModal(false);
});

/* ========= Auth ========= */
function _isAuthed() {
  try {
    const raw = localStorage.getItem(AUTH_KEY);
    if (!raw) return false;
    const o = JSON.parse(raw);
    return o && o.user === AUTH_USER && o.ts && (Date.now() - o.ts) < 24 * 3600 * 1000;
  } catch { return false; }
}
function _setAuthed(user) {
  try { localStorage.setItem(AUTH_KEY, JSON.stringify({ user, ts: Date.now() })); } catch {}
}
function _clearAuthed() {
  try { localStorage.removeItem(AUTH_KEY); } catch {}
}
function showAuthGate() {
  const gate = $("authGate"), root = $("appRoot");
  if (gate) gate.hidden = false;
  if (root) root.hidden = true;
}
function showApp() {
  const gate = $("authGate"), root = $("appRoot");
  if (gate) gate.hidden = true;
  if (root) root.hidden = false;
}
function initAuthGate() {
  if (!AUTH_ENABLED) { showApp(); return; }
  if (_isAuthed()) { showApp(); return; }
  showAuthGate();
  const form = $("authForm");
  form?.addEventListener("submit", (e) => {
    e.preventDefault();
    const u = $("authUser")?.value.trim();
    const p = $("authPass")?.value;
    const err = $("authErr");
    if (u === AUTH_USER && p === AUTH_PASS) {
      _setAuthed(u);
      if (err) err.hidden = true;
      showApp();
      setTimeout(() => {
        init();
        if (!S.started) startAll();
      }, 0);
    } else {
      if (err) { err.textContent = "Invalid credentials"; err.hidden = false; }
    }
  });
}

/* ========= Stake ========= */
async function applyStake(val) {
  const s = Number(val);
  if (!Number.isFinite(s) || s < 1) return log("# ❌ Invalid stake", true);
  try {
    const res = await postApiJson("/api/stake", { stake: s });
    if (res?.status === "success") {
      if ($("stakeInput")) $("stakeInput").value = s;
      document.querySelectorAll(".stake-preset").forEach(b => {
        b.classList.toggle("active", Number(b.dataset.stake) === s);
      });
      log(`# ✅ Stake = ${s}`);
    } else log(`# ❌ ${esc(res?.message || "Stake apply failed")}`, true);
  } catch (err) { log(`# ❌ ${esc(err.message)}`, true); }
}

/* ========= Guard settings ========= */
async function loadGuardSettings() {
  const status = $("guardSettingsStatus");
  try {
    const settings = await _fetchJson(`${API_BASE}/api/guard`);
    const elMaxBets = $("guardMaxBetsInput");
    const elMaxStake = $("guardMaxStakeInput");
    if (elMaxBets) elMaxBets.value = settings.max_bets;
    if (elMaxStake) elMaxStake.value = settings.max_stake;
    if (status) { status.textContent = "Current server limits loaded"; status.style.color = "var(--text-muted)"; }
  } catch (err) {
    if (status) { status.textContent = `Could not load limits: ${err.message}`; status.style.color = "var(--red)"; }
  }
}

async function applyGuardSettings() {
  const raw = [ $("guardMaxBetsInput")?.value.trim(), $("guardMaxStakeInput")?.value.trim() ];
  const status = $("guardSettingsStatus");
  if (raw.some(v => v === "" || v == null)) {
    if (status) { status.textContent = "Enter both limits"; status.style.color = "var(--red)"; }
    return;
  }
  const [maxBets, maxStake] = raw.map(Number);
  if (!Number.isInteger(maxBets) || maxBets < 0 || !Number.isFinite(maxStake) || maxStake < 0) {
    if (status) { status.textContent = "Limits must be valid numbers ≥ 0"; status.style.color = "var(--red)"; }
    return;
  }
  const button = $("saveGuardSettingsBtn");
  if (button) button.disabled = true;
  try {
    const result = await postApiJson("/api/guard/settings", { max_bets: maxBets, max_stake: maxStake, min_odds: 0 });
    if (result?.status !== "success") throw new Error(result?.detail || "Update failed");
    if (status) { status.textContent = "Bet limits applied for this server session"; status.style.color = "var(--green)"; }
    log("# ✅ Bet guard limits updated");
  } catch (err) {
    if (status) { status.textContent = `Could not apply limits: ${err.message}`; status.style.color = "var(--red)"; }
    log(`# ❌ ${esc(err.message)}`, true);
  } finally {
    if (button) button.disabled = false;
  }
}

/* ========= Mulling handlers ========= */
let _mullingStartSeq = 0;

async function startMulling(kind) {
  const started = await postApiJson(`/api/mulling/${encodeURIComponent(kind)}`, { enabled: true })
    .catch(e => ({ status: "error", message: e.message }));
  if (started?.status === "success") {
    _mullingStartSeq += 1;
    log(`# ✅ Mulling click #${_mullingStartSeq} started for ${esc(kind)}`);
  } else log(`# ❌ Mulling start failed: ${esc(started?.message || "")}`, true);
}
async function stopMulling(kind) {
  const res = await postApiJson(`/api/mulling/${encodeURIComponent(kind)}`, { enabled: false })
    .catch(e => ({ status: "error", message: e.message }));
  if (res?.status === "success") log(`# 🛑 Mulling stopped for ${esc(kind)}`);
  else log(`# ❌ Mulling stop failed: ${esc(res?.message || "")}`, true);
}

/* ========= Admin dropdown ========= */
function toggleAdminDropdown(show) {
  const dd = $("adminDropdown");
  const btn = $("bAdmin");
  if (!dd || !btn) return;
  const willShow = show != null ? !!show : dd.hidden;
  dd.hidden = !willShow;
  btn.setAttribute("aria-expanded", willShow ? "true" : "false");
  if (willShow) { loadAdminUsers(); loadAdminStatus(); }
}

async function loadAdminStatus() {
  const box = $("adminStatusList");
  if (!box) return;
  try {
    const res = await _fetchJson(`${API_BASE}/api/status`).catch(() => null);
    const items = [];
    items.push(["WebSocket", S.ws && S.ws.readyState === WebSocket.OPEN ? "OK" : "DOWN",
      S.ws && S.ws.readyState === WebSocket.OPEN ? "val-ok" : "val-bad"]);
    items.push(["Active match", S.matchKey || "—", S.matchKey ? "val-ok" : "val-warn"]);
    if (res?.guard) items.push(["Guard", res.guard.status || "OK", res.guard.status === "ok" ? "val-ok" : "val-bad"]);
    if (res?.browser) items.push(["Browser", res.browser.status || "—", "val-ok"]);
    box.innerHTML = items
      .map(([k, v, c]) => `<div class="admin-status-row"><span>${esc(k)}</span><span class="${c}">${esc(v)}</span></div>`)
      .join("");
  } catch (e) {
    box.innerHTML = `<div class="admin-status-row"><span>Error</span><span class="val-bad">${esc(e.message)}</span></div>`;
  }
}

async function loadAdminUsers() {
  const list = $("adminUsersList");
  if (!list) return;
  list.innerHTML = `<div class="admin-users-empty">Loading…</div>`;
  try {
    const res = await _fetchJson(`${API_BASE}/api/admin/users`).catch(() => null);
    const users = res?.users || res?.data || [];
    if (!users.length) { list.innerHTML = `<div class="admin-users-empty">No users found</div>`; return; }
    list.innerHTML = users.map(u => `
      <div class="admin-user-row">
        <i class="fa-solid fa-user"></i>
        <span>${esc(u.username || u.name || u)}</span>
        ${u.role ? `<em>${esc(u.role)}</em>` : ""}
      </div>`).join("");
  } catch (e) {
    list.innerHTML = `<div class="admin-users-empty">Load failed: ${esc(e.message)}</div>`;
  }
}

/* ========= Auto-activation ========= */
function _activateMatchKey(key, label) {
  const toKey = String(key || "").trim();
  if (!toKey) return;
  const alreadyActive = S.matchKey === toKey;
  S.matchKey = toKey;
  S.pendingKey = toKey;
  S.active = true;
  const t = TEAMS[toKey];
  S.label = label || (t?.a && t?.b ? `${t.a} vs ${t.b}` : toKey);
  if ($("entityKey")) $("entityKey").value = toKey;
  if ($("matchTeams")) $("matchTeams").textContent = S.label;
  const st = ms(toKey);
  if (!alreadyActive) {
    st.has = false; st.runs = 0; st.wk = 0; st.ov = "0.0";
    st.dots = []; st.dotsOver = null;
  }
  if (st._pendingMatchTimer) { clearTimeout(st._pendingMatchTimer); st._pendingMatchTimer = null; }
  st._pendingMatchUpdate = null;
  updateFixtureActiveButtons();
  renderLive(toKey);
  renderBall(toKey);
  sendWatch();
  if (!alreadyActive) {
    resetBall();
    postApiJson("/api/preview", { entity_match_id: toKey }).catch(() => {});
    fetchBaseline(toKey, 0);
  }
  log(`# ✅ Auto-activated match ${esc(toKey)}`);
}

/* ========= Legacy message handler ========= */
function entityEventForUi(m) {
  const rawOver = m.raw_over ?? m.over;
  const over = rawOver ?? (m.over_number != null && m.ball_number != null
    ? `${m.over_number}.${m.ball_number}` : "");
  return {
    ev: m.event,
    over,
    ball: m.ball_number ?? m.raw_ball,
    xball: m.xball,
    code: m.event_id,
    innings: m.innings,
    bowler: m.bowler,
  };
}

function handleLegacyMessage(m, receivedAt = Date.now()) {
  if (!m || !m.type) return;

  if (m.type === "entity_push_status") { setEntityStatus(m.status, m.messages); return; }
  if (m.type === "browser_status") { setPill("pillBrowser", !!m.main); return; }
  if (m.type === "browser_closed") {
    if (m.target === "main") setPill("pillBrowser", false);
    return;
  }
  if (m.type === "mulling_status") {
    const cb = document.querySelector(`input.radio-look[data-kind="${m.worker}"]`);
    if (cb) {
      cb.checked = !!m.enabled;
      const target = $(cb.dataset.target);
      if (target) target.hidden = !cb.checked;
    }
    return;
  }
  if (m.type === "verified") {
    const btn = $("verifyBtn");
    if (btn) {
      btn.classList.add("verified");
      btn.innerHTML = '<i class="fa-solid fa-check"></i> VERIFIED';
    }
    return;
  }
  if (m.type === "entity_active_match") { _activateMatchKey(m.match_id, null); return; }
  if (m.type === "entity_match_info") {
    const el = $("matchTeams");
    if (el && m.teams) el.textContent = m.teams;
    return;
  }
  if (m.type === "match_info") {
    const key = String((m.response && m.response.match_id) || "");
    if (!key || key !== S.matchKey) return;
    const st = ms(key);
    if (m.bat_side) st.bat = m.bat_side;
    if (m.bat_team) st.batName = m.bat_team;
    return;
  }
  if (m.type === "unlocked") {
    S.matchKey = "";
    S.pendingKey = "";
    S.pendingLabel = "";
    S.active = false;
    if ($("matchKey")) $("matchKey").value = "";
    if ($("entityKey")) $("entityKey").value = "";
    const lb = $("lockBtn");
    if (lb) {
      lb.classList.remove("locked");
      lb.classList.add("unlocked");
      lb.innerHTML = '<i class="fa-solid fa-lock-open"></i> LOCK';
    }
    updateFixtureActiveButtons();
    blankViewport();
    return;
  }
  if (m.type === "stake_update") {
    const val = Number(m.stake);
    if (Number.isFinite(val)) {
      if ($("stakeInput")) $("stakeInput").value = String(val);
      document.querySelectorAll(".stake-preset").forEach(b => {
        b.classList.toggle("active", Number(b.dataset.stake) === val);
      });
    }
    return;
  }
  if (m.type === "mulling_log") {
    const worker = esc(String(m.worker || "worker"));
    const message = esc(String(m.message || ""));
    if (message) log(`<span class="hl">[Mulling:${worker}]</span> ${message}`);
    return;
  }
  if (m.type === "worker_error") {
    log(`# ❌ ${String(m.worker || "worker")} worker: ${String(m.message || "Unknown error")}`, true);
    return;
  }
  if (m.type === "match_id_detected") {
    const key = String(m.match_id || "").trim();
    if (key && !m.locked && !$("lockBtn")?.classList.contains("locked")) {
      if ($("matchKey")) $("matchKey").value = key;
      const err = $("errMatchKey");
      if (err) err.hidden = true;
    }
    return;
  }
  if (m.type === "entity_snapshot") {
    const key = String(m.entity_match_id || "");
    if (!key || key !== S.matchKey) return;
    const st = ms(key);
    if (m.score && typeof m.score === "object") {
      const runs = Number(m.score.runs);
      const wk = Number(m.score.wk);
      if (Number.isFinite(runs) && Number.isFinite(wk)) {
        st.runs = runs;
        st.wk = wk;
        st.has = true;
      }
    } else {
      const score = /^\s*(\d+)\s*[-/]\s*(\d+)/.exec(String(m.score || ""));
      if (score) {
        st.runs = Number(score[1]);
        st.wk = Number(score[2]);
        st.has = true;
      }
    }
    const eventOver = m.event?.raw_over ?? m.event?.over;
    const over = m.over ?? eventOver;
    if (over != null && over !== "") st.ov = fmtOvers(over);
    if (m.bat_side) st.bat = m.bat_side;
    if (m.bat_team) st.batName = m.bat_team;

    const history = Array.isArray(m.history) && m.history.length
      ? m.history : (m.event ? [m.event] : []);
    history.forEach(event => handleEvent(key, entityEventForUi(event), true));
    renderLive(key);
    renderBall(key);
    return;
  }
  if (m.type === "entity_ball_event") {
    const key = String(m.entity_match_id || "");
    if (!key || key !== S.matchKey) return;
    const stc = ms(key);

    if (stc._pendingMatchTimer) { clearTimeout(stc._pendingMatchTimer); stc._pendingMatchTimer = null; }
    stc._pendingMatchUpdate = null;

    const delay = typeof m._server_ts === "number" && Number.isFinite(m._server_ts)
      ? Math.max(1, receivedAt - m._server_ts) : 10;
    const lag = typeof m.lag_ms === "number" && Number.isFinite(m.lag_ms)
      ? Math.max(0, m.lag_ms) : null;
    handleEvent(key, entityEventForUi(m), true);
    const st = ms(key);
    if (m.score && typeof m.score === "object") {
      const runs = Number(m.score.runs);
      const wk = Number(m.score.wk);
      if (Number.isFinite(runs) && Number.isFinite(wk)) {
        st.runs = runs;
        st.wk = wk;
        st.has = true;
      }
    } else {
      const score = /^\s*(\d+)\s*[-/]\s*(\d+)/.exec(String(m.score || ""));
      if (score) {
        st.runs = Number(score[1]);
        st.wk = Number(score[2]);
        st.has = true;
      }
    }
    const rawOver = m.raw_over ?? m.over;
    const eventOver = rawOver != null && String(rawOver).includes(".")
      ? rawOver
      : (m.over_number != null && m.ball_number != null
        ? `${m.over_number}.${m.ball_number}` : rawOver);
    if (eventOver != null && eventOver !== "") {
      const nextOver = fmtOvers(eventOver);
      if (st.phase === "wait") st._deferredOver = nextOver;
      else st.ov = nextOver;
    }
    if (st.phase !== "wait" && st._deferredOver != null) {
      if (ovVal(st._deferredOver) > ovVal(st.ov)) st.ov = st._deferredOver;
      st._deferredOver = null;
    }
    renderLive(key);
    renderBall(key);
    setBar("barOdds", delay);
    pieOnFast(lag, delay);
    return;
  }
  if (m.type === "match_update") {
    const key = String(m.entity_match_id || S.matchKey || "");
    if (!key || key !== S.matchKey) return;
    const st = ms(key);

    let pendingScore = null;
    if (m.score && typeof m.score === "object") {
      const runs = Number(m.score.runs);
      const wk = Number(m.score.wk);
      if (Number.isFinite(runs) && Number.isFinite(wk)) pendingScore = { runs, wk };
    } else {
      const parsed = /^\s*(\d+)\s*[-/]\s*(\d+)/.exec(String(m.score || ""));
      if (parsed) pendingScore = { runs: Number(parsed[1]), wk: Number(parsed[2]) };
    }

    let pendingOver = null;
    if (m.over != null && m.over !== "") pendingOver = fmtOvers(m.over);

    let overNumberChanged = false;
    if (pendingOver) {
      const prevOvNum = parseInt(String(st.ov).split(".")[0], 10);
      const nextOvNum = parseInt(String(pendingOver).split(".")[0], 10);
      overNumberChanged = Number.isFinite(prevOvNum) && Number.isFinite(nextOvNum)
        && nextOvNum > prevOvNum;
      if (overNumberChanged && st.phase !== "wait") {
        st.ov = pendingOver;
        st.dots = [];
        clearBallTimers(st);
        if (st._dismissTimer) { clearTimeout(st._dismissTimer); st._dismissTimer = null; }
        renderLive(key);
        renderBall(key);
        st._pendingMatchUpdate = null;
        if (st._pendingMatchTimer) { clearTimeout(st._pendingMatchTimer); st._pendingMatchTimer = null; }
        return;
      }
    }

    st._pendingMatchUpdate = { score: pendingScore, over: pendingOver };
    if (st._pendingMatchTimer) clearTimeout(st._pendingMatchTimer);
    st._pendingMatchTimer = setTimeout(() => {
      st._pendingMatchTimer = null;
      const pending = st._pendingMatchUpdate;
      if (!pending) return;
      st._pendingMatchUpdate = null;
      if (pending.score) {
        st.runs = pending.score.runs;
        st.wk = pending.score.wk;
        st.has = true;
      }
      if (pending.over) {
        if (st.phase === "wait") st._deferredOver = pending.over;
        else st.ov = pending.over;
      }
      renderLive(key);
    }, MATCH_UPDATE_DEBOUNCE_MS);
    return;
  }
  if (m.type === "fixture" && m.matches) {
    renderMatches(normalizeMatches({ data: { matches: m.matches } }));
    return;
  }
  if (m.type === "entity_status") { setEntityStatus(m.status, m.messages); return; }
  if (m.type === "bet" || m.type === "click") {
    bumpRingLegacy(m.action || m.key || m.kind || "");
    if (typeof m.ms === "number") setBar("barClick", m.ms);
    if (m.msg) log(`# bet: ${esc(m.msg)}`);
    return;
  }
  if (m.type === "latency_update") {
    const srvTs = Number(m._server_ts);
    const bMs = Number.isFinite(srvTs) ? Math.max(0, Date.now() - srvTs) : null;
    pieOnFast(typeof m.r === "number" ? m.r : null, bMs);
    return;
  }
  if (m.type === "latency" && typeof m.r === "number" && typeof m.b === "number") {
    pieOnFast(m.r, m.b);
    return;
  }
  if (m.type === "guard") {
    setPill("pillGuard", m.status === "ok" || m.status === "connected");
    return;
  }
}

async function completeMatchVerify(url) {
  const btn = $("verifyBtn");
  if (_verifyInProgress) {
    log("# ⏳ Verify processing, please wait");
    return false;
  }
  if (btn?.classList.contains("verified")) {
    log("# ✅ Already verified");
    return true;
  }

  _verifyInProgress = true;
  if (btn) {
    btn.classList.add("processing");
    btn.textContent = "VERIFY PROCESSING...";
  }
  try {
    const res = await postApiJson("/api/verify-match-url", {
      url,
      match_id: $("matchKey")?.value.trim() || "",
      entity_match_id: $("entityKey")?.value.trim() || "",
      format: $("type")?.value || "",
    }, 45000);
    if (res?.status !== "success") {
      log(`# ❌ Verify failed: ${esc(res?.message || "")}`, true);
      return false;
    }
    btn?.classList.add("verified");
    _pendingVerifyUrl = "";
    log("# ✅ Verified");
    return true;
  } finally {
    _verifyInProgress = false;
    btn?.classList.remove("processing");
    if (btn) {
      btn.innerHTML = btn.classList.contains("verified")
        ? '<i class="fa-solid fa-check"></i> VERIFIED'
        : '<i class="fa-solid fa-check"></i> VERIFY';
    }
  }
}

/* ========= Extra controls init ========= */
function initExtraControls() {
  /* ── Manual login confirm — cookie-check fallback ── */
  $("bConfirmLogin")?.addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    btn.setAttribute("data-busy", "1");
    btn.style.opacity = "0.6";
    try {
      const res = await fetch(`${API_BASE}/api/confirm-login`, { method: "POST" });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const d = await res.json();
      if (d?.status === "success") {
        const until = d.valid_until
          ? new Date(d.valid_until * 1000).toLocaleTimeString()
          : "1h";
        log(`# ✅ Login manually confirmed — valid until ${esc(until)}. Mulling will now pass the check.`);
      } else {
        log(`# ❌ Login confirm failed: ${esc(d?.message || "unknown")}`, true);
      }
    } catch (err) {
      log(`# ❌ confirm-login error: ${esc(err.message)}`, true);
    } finally {
      btn.removeAttribute("data-busy");
      btn.style.opacity = "";
    }
  });

  $("applyProxyBtn")?.addEventListener("click", async () => {
    const proxy = $("proxyInput")?.value.trim() || "";
    if (!proxy) return log("# Proxy URL required", true);
    try {
      const res = await postApiJson("/api/proxy/apply", { proxy });
      if (res?.status === "success") {
        if ($("proxyStatus")) { $("proxyStatus").textContent = `Active: ${proxy}`; $("proxyStatus").style.color = "var(--green)"; }
        log("# ✅ Proxy applied");
      } else log(`# ❌ ${esc(res?.message || "Proxy apply failed")}`, true);
    } catch (err) { log(`# ❌ ${esc(err.message)}`, true); }
  });
  $("resetProxyBtn")?.addEventListener("click", async () => {
    if ($("proxyInput")) $("proxyInput").value = "";
    if ($("proxyStatus")) { $("proxyStatus").textContent = "No proxy active"; $("proxyStatus").style.color = "var(--text-muted)"; }
    try { await postApiJson("/api/proxy/reset", {}); } catch {}
    log("# Proxy reset");
  });

  $("applyStakeBtn")?.addEventListener("click", () => applyStake($("stakeInput")?.value));
  $("resetStakeBtn")?.addEventListener("click", () => applyStake(15));
  document.querySelectorAll(".stake-preset").forEach(btn => {
    btn.addEventListener("click", () => applyStake(btn.dataset.stake));
  });

  $("saveGuardSettingsBtn")?.addEventListener("click", applyGuardSettings);

  $("submitSiteBtn")?.addEventListener("click", async () => {
    const btn = $("submitSiteBtn");
    const siteInput = $("site");
    const inputUrl = siteInput?.value.trim() || "";
    const url = inputUrl || _lastLaunchedWebsiteUrl;
    const errEl = $("errSite");
    if (!url) { if (errEl) { errEl.textContent = "Website URL required"; errEl.hidden = false; } return; }
    if (!inputUrl && siteInput) siteInput.value = url;
    if (btn) {
      btn.disabled = true;
      btn.classList.remove("launched");
      btn.textContent = "LAUNCHING...";
    }
    const resetBtn = $("refreshSiteBtn");
    if (resetBtn) resetBtn.disabled = true;
    if (errEl) errEl.hidden = true;
    let launched = false;
    try {
      const res = await postApiJson("/api/launch", { website_url: url }, 45000);
      if (res?.status === "success") {
        launched = true;
        _lastLaunchedWebsiteUrl = url;
        if (btn) {
          btn.classList.add("launched");
          btn.innerHTML = '<i class="fa-solid fa-check"></i> LAUNCHED';
        }
        log(`# ✅ Browser opened: ${esc(res.origin || "website")}`);
      } else log(`# ❌ ${esc(res?.message || "Launch failed")}`, true);
    } catch (err) { log(`# ❌ ${esc(err.message)}`, true); }
    finally {
      if (resetBtn) resetBtn.disabled = false;
      if (btn) {
        btn.disabled = false;
        if (!launched) {
          btn.classList.remove("launched");
          btn.innerHTML = '<i class="fa-solid fa-rocket"></i> LAUNCH';
        }
      }
    }
  });
  $("refreshSiteBtn")?.addEventListener("click", () => {
    if ($("site")) $("site").value = "";
    if ($("errSite")) $("errSite").hidden = true;
    const btn = $("submitSiteBtn");
    btn?.classList.remove("launched");
    if (btn) btn.innerHTML = '<i class="fa-solid fa-rocket"></i> LAUNCH';
    log("# Website URL reset");
  });

  $("verifyBtn")?.addEventListener("click", async () => {
    const btn = $("verifyBtn");
    if (_verifyInProgress) {
      log("# ⏳ Verify processing, please wait");
      return;
    }
    if (btn?.classList.contains("verified")) {
      log("# ✅ Already verified");
      return;
    }
    const url = $("matchUrl")?.value.trim() || "";
    if (!url) return log("# Match URL required", true);
    const lockBtn = $("lockBtn");
    if (!lockBtn?.classList.contains("locked")) {
      _verifyInProgress = true;
      if (btn) {
        btn.classList.add("processing");
        btn.textContent = "VERIFY PROCESSING...";
      }
      try {
        const res = await postApiJson("/api/parse-match-url", { url });
        if (res?.status !== "success" || !res.match_id) {
          log(`# ❌ Verify failed: ${esc(res?.message || "Match ID not found in URL")}`, true);
          return;
        }
        $("matchKey").value = String(res.match_id);
        _pendingVerifyUrl = url;
        log(`# Match URL parsed; Site Match Key set to ${esc(res.match_id)}. Click LOCK to continue.`);
      } catch (err) {
        log(`# ❌ ${esc(err.message)}`, true);
      } finally {
        _verifyInProgress = false;
        btn?.classList.remove("processing");
        if (btn) btn.textContent = "VERIFY";
      }
      return;
    }
    try {
      await completeMatchVerify(url);
    } catch (err) { log(`# ❌ ${esc(err.message)}`, true); }
  });
  $("resetVerifyBtn")?.addEventListener("click", () => {
    const btn = $("verifyBtn");
    if (_verifyInProgress) {
      log("# ⏳ Verify processing, please wait");
      return;
    }
    btn?.classList.remove("verified", "processing");
    if (btn) btn.innerHTML = '<i class="fa-solid fa-check"></i> VERIFY';
    _pendingVerifyUrl = "";
    log("# Verify reset");
  });

  $("lockBtn")?.addEventListener("click", async () => {
    const btn = $("lockBtn");
    const isLocked = btn?.classList.contains("locked");
    if (!isLocked) {
      const mid = $("matchKey")?.value.trim() || "";
      if (!mid) return log("# Match ID required", true);
      try {
        const res = await postApiJson("/api/lock", { match_id: mid });
        if (res?.status === "success") {
          btn.classList.add("locked");
          btn.classList.remove("unlocked");
          btn.innerHTML = '<i class="fa-solid fa-lock"></i> UNLOCK';
          log("# 🔒 Locked");
          const pendingUrl = _pendingVerifyUrl;
          if (pendingUrl && pendingUrl === $("matchUrl")?.value.trim()) {
            await completeMatchVerify(pendingUrl);
          }
        } else log(`# ❌ Lock failed: ${esc(res?.message || "")}`, true);
      } catch (err) { log(`# ❌ ${esc(err.message)}`, true); }
    } else $("resetLockBtn")?.click();
  });
  $("resetLockBtn")?.addEventListener("click", async () => {
    const btn = $("lockBtn");
    btn?.classList.remove("locked");
    btn?.classList.add("unlocked");
    if (btn) btn.innerHTML = '<i class="fa-solid fa-lock-open"></i> LOCK';
    const mid = $("matchKey")?.value.trim() || "";
    try { await postApiJson("/api/unlock", { match_id: mid }); } catch {}
    log("# 🔓 Lock reset");
  });

  document.querySelectorAll(".mulling-btn").forEach(btn => {
    btn.addEventListener("click", () => startMulling(btn.dataset.kind));
  });
  document.querySelectorAll(".dropdown .stop").forEach(btn => {
    btn.addEventListener("click", () => stopMulling(btn.dataset.kind));
  });

  document.querySelectorAll(".radio-look").forEach(cb => {
    cb.addEventListener("change", () => {
      const target = $(cb.dataset.target);
      if (target) target.hidden = !cb.checked;
    });
  });

  $("resetActiveMatch")?.addEventListener("click", () => {
    resetBall();
    S.matchKey = "";
    S.pendingKey = "";
    S.pendingLabel = "";
    S.pendingFmt = "";
    S.label = "";
    S.fmt = "";
    setActive(false);
    if ($("entityKey")) $("entityKey").value = "";
    if ($("type")) $("type").value = "";
    sendWatch();
    blankViewport();
    highlightFixtureRow("");
    updateFixtureActiveButtons();
    postApiJson("/api/preview", { entity_match_id: "" })
      .catch(err => log(`# ❌ Active-match reset failed: ${esc(err.message)}`, true));
    log("# Active match reset (viewport only; Mulling/lock unchanged)");
  });
  $("refreshFixtures")?.addEventListener("click", () => loadFixtures(false));
  $("clearTerminal")?.addEventListener("click", () => {
    if (EL.terminal) EL.terminal.innerHTML = "";
    log("# Terminal cleared");
  });

  $("bAuto")?.addEventListener("click", async () => {
    try {
      const res = await postApiJson("/api/auto", {});
      S.auto = res?.status === "success";
      log(S.auto ? "# 🚀 Auto launched" : `# ❌ Auto failed: ${esc(res?.message || "")}`, !S.auto);
    } catch (e) { log(`# ❌ ${esc(e.message)}`, true); }
  });
  $("bRestart")?.addEventListener("click", async () => {
    const ok = await showModal("Restart", "Restart the worker?", "Restart", true);
    if (!ok) return;
    try { await postApiJson("/api/restart", {}); log("# Restart requested"); }
    catch (e) { log(`# ❌ ${esc(e.message)}`, true); }
  });
  $("bStop")?.addEventListener("click", async () => {
    const ok = await showModal("Stop", "Stop the worker?", "Stop", true);
    if (!ok) return;
    try { await postApiJson("/api/stop", {}); log("# Stop requested"); stopAll(); }
    catch (e) { log(`# ❌ ${esc(e.message)}`, true); }
  });
  $("bAdmin")?.addEventListener("click", (e) => { e.stopPropagation(); toggleAdminDropdown(); });
  document.addEventListener("click", (e) => {
    const dd = $("adminDropdown");
    if (!dd || dd.hidden) return;
    const wrap = dd.parentElement;
    if (wrap && wrap.contains(e.target)) return;
    toggleAdminDropdown(false);
  });
  $("adminRefreshUsers")?.addEventListener("click", () => { loadAdminUsers(); loadAdminStatus(); });
  $("adminLogoutBtn")?.addEventListener("click", () => doLogout());
  $("adminAddUser")?.addEventListener("click", async () => {
    const name = prompt("New username:");
    if (!name) return;
    try {
      await postApiJson("/api/admin/users", { username: name.trim() });
      log(`# ✅ User created: ${esc(name)}`);
      loadAdminUsers();
    } catch (e) { log(`# ❌ ${esc(e.message)}`, true); }
  });

  $("modalCancel")?.addEventListener("click", () => _closeModal(false));
  $("modalOk")?.addEventListener("click", () => _closeModal(true));
  $("modal")?.addEventListener("click", (e) => { if (e.target === $("modal")) _closeModal(false); });

  loadGuardSettings();
}

function doLogout() {
  _clearAuthed();
  stopAll();
  showAuthGate();
}

/* ========= Init ========= */
let _initDone = false;
function init() {
  initChart();
  initRings();
  if (!_initDone) {
    _initDone = true;
    initExtraControls();
    blankViewport();
    setEntityStatus("disconnected");
    setPill("pillBrowser", false);
    setPill("pillEngine", false);
    pieOff();
    loadFixtures(false);
    setInterval(() => loadFixtures(true), FIXTURE_POLL_MS);
  }
  startAll();
}

/* ========= Bootstrap ========= */
document.addEventListener("DOMContentLoaded", () => {
  if (AUTH_ENABLED && !_isAuthed()) {
    initAuthGate();
  } else {
    showApp();
    init();
  }
});

window.addEventListener("beforeunload", () => {
  try { if (S.ws) S.ws.close(); } catch {}
});

window.__panel = { S, MS, TEAMS, STATUS, START, loadFixtures, activateMatch, selectMatch, pieOnFast, setBar };