const CLS = {
  "Available": "s-av",
  "Watering": "s-wa",
  "Leak": "s-le",
  "Out of service": "s-oo",
  "Disconnected": "s-di",
};

const LABEL = {
  "Available": "AVAILABLE",
  "Watering": "WATERING",
  "Leak": "LEAK",
  "Out of service": "Out of Service",
  "Disconnected": "DISCONNECTED",
};

const ALLOWED = {
  IRRIGATION: ["Available"],
  STOP: ["Watering"],
  BLOCK: ["Available", "Watering"],
  ACTIVATE: ["Out of service"],
};

const STATUS_ORDER = ["Available", "Watering", "Leak", "Out of service", "Disconnected"];
const VALID_TABS = new Set(["stations", "auth", "weather", "operators", "audit"]);

let apiBase = "";
let pollIntervalMs = 1000;
let pollTimer = null;
let polling = false;

let activeTab = "stations";
let selectedStationId = null;
let logFilter = "all";
let logCollapsed = false;

let auditEntries = [];
let auditFilter = "";
let auditLimit = 200;
let apiReady = false; // true once /config.json has been read

let state = {
  stations: [],
  weather: { error: null, cities: {}, stations: [] },
  operators: [],
  events: [],
};

const $ = (id) => document.getElementById(id);

const esc = (s) =>
  String(s ?? "").replace(/[&<>"']/g, (c) => ({
    "&": "&amp;",
    "<": "&lt;",
    ">": "&gt;",
    '"': "&quot;",
    "'": "&#39;",
  }[c]));

const blinkStyle = () => `animation-delay:-${Date.now() % 1000}ms`;
const fmtNum = (v, d = 1) => (v === null || v === undefined ? "\u2013" : Number(v).toFixed(d));

function fmtIso(iso) {
  if (!iso) return "\u2013";
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return esc(iso);
  return `<span title="${esc(iso)}">${esc(dt.toLocaleString())}</span>`;
}

function formatCommError(err) {
  if (!err) return "";
  if (typeof err === "string") return err;
  if (typeof err === "object") {
    return err.message || err.reason || err.error || err.detail || JSON.stringify(err);
  }
  return "Communication / decryption error";
}

function apiUrl(path) {
  return `${apiBase}${path}`;
}

/* ==================== FLASH FEEDBACK ==================== */
function showFlash(text, type = "info") {
  const bar = $("flashBar");
  $("flashText").textContent = text;
  bar.className = "flash-bar" + (type === "ok" ? " flash-ok" : type === "err" ? " flash-err" : "");
  bar.style.display = "flex";
}

function hideFlash() {
  $("flashBar").style.display = "none";
}

/* ==================== NAVIGATION (HASH TABS) ==================== */
function readTabFromHash() {
  const raw = (window.location.hash || "").replace(/^#/, "").trim().toLowerCase();
  return VALID_TABS.has(raw) ? raw : "stations";
}

function setActiveTab(tab, updateHash = true) {
  if (!VALID_TABS.has(tab)) tab = "stations";
  activeTab = tab;

  document.querySelectorAll("#navTabs .tab").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.tab === tab);
  });
  document.querySelectorAll(".tab-pane").forEach((pane) => {
    pane.classList.toggle("active", pane.id === `tab-${tab}`);
  });

  if (updateHash && window.location.hash !== `#${tab}`) {
    window.location.hash = `#${tab}`;
  }

  if (tab === "audit" && apiReady) refreshAudit();
}

/* ==================== HTTP HELPERS ==================== */
async function fetchJson(path) {
  const res = await fetch(apiUrl(path), { cache: "no-store" });
  const data = await res.json().catch(() => null);
  if (!res.ok) {
    throw new Error((data && data.error) || `HTTP ${res.status}`);
  }
  return data;
}

async function sendJson(path, method, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(apiUrl(path), opts);
  const data = await res.json().catch(() => ({}));
  return { ok: res.ok, status: res.status, data };
}

/* ==================== COMMANDS & ACTIONS ==================== */
function readDuration() {
  const box = $("duration");
  const raw = box.value.trim();
  if (raw === "") return { ok: true, value: null };
  if (!/^\d+$/.test(raw) || parseInt(raw, 10) <= 0) {
    box.classList.add("bad");
    showFlash("Duration must be a positive whole number (or empty for indefinite).", "err");
    return { ok: false };
  }
  return { ok: true, value: parseInt(raw, 10) };
}

async function cmdSelected(command) {
  if (selectedStationId === null) {
    showFlash("Select a station first.", "err");
    return;
  }
  const body = { command };
  if (command === "IRRIGATION") {
    const d = readDuration();
    if (!d.ok) return;
    body.duration = d.value;
  }
  try {
    const { ok, data } = await sendJson(`/api/stations/${selectedStationId}/command`, "POST", body);
    showFlash(
      ok ? `${command} sent to WS-${selectedStationId}.` : `Error: ${data.error || "request failed"}`,
      ok ? "ok" : "err"
    );
    setTimeout(refresh, 400);
  } catch (e) {
    showFlash(`Network error sending ${command}: ${e.message}`, "err");
  }
}

async function cmdAll(command) {
  const body = { command };
  let extra = "";
  if (command === "IRRIGATION") {
    const d = readDuration();
    if (!d.ok) return;
    body.duration = d.value;
    extra = d.value === null ? " (indefinite duration)" : ` (duration ${d.value}s)`;
  }
  if (!confirm(`Send ${command}${extra} to every eligible station?`)) return;

  try {
    const { ok, data } = await sendJson("/api/command-all", "POST", body);
    showFlash(
      ok
        ? `${command}: sent to ${data.sent.length} WS, skipped ${data.skipped.length}.`
        : `Error: ${data.error || "request failed"}`,
      ok ? "ok" : "err"
    );
    setTimeout(refresh, 400);
  } catch (e) {
    showFlash(`Network error sending ${command} to all: ${e.message}`, "err");
  }
}

async function revokeStationKey(stationId) {
  if (
    !confirm(
      `Revoke the symmetric key for WS-${stationId}?\n\n` +
        `The station will be switched to Out of Service and its monitor will have to re-authenticate.`
    )
  ) {
    return;
  }
  try {
    const { ok, data } = await sendJson(`/api/stations/${stationId}/key`, "DELETE");
    showFlash(
      ok
        ? `Symmetric key revoked for WS-${stationId} (status -> Out of Service).`
        : `Error revoking key for WS-${stationId}: ${data.error || "request failed"}`,
      ok ? "ok" : "err"
    );
    setTimeout(refresh, 300);
  } catch (e) {
    showFlash(`Network error revoking key for WS-${stationId}: ${e.message}`, "err");
  }
}

async function deleteOperator(operatorId) {
  if (!confirm(`Delete idle operator FO-${operatorId} from Central?`)) {
    return;
  }
  try {
    const { ok, data } = await sendJson(`/api/operators/${operatorId}`, "DELETE");
    showFlash(
      ok
        ? `Operator FO-${operatorId} deleted.`
        : `Error deleting FO-${operatorId}: ${data.error || "request failed"}`,
      ok ? "ok" : "err"
    );
    setTimeout(refresh, 300);
  } catch (e) {
    showFlash(`Network error deleting FO-${operatorId}: ${e.message}`, "err");
  }
}

/* ==================== RENDERING ==================== */
function renderStatusCell(status) {
  const w = status === "Watering";
  const cls = CLS[status] || "";
  const label = LABEL[status] || esc(status || "Unknown");
  return `<td class="stc ${cls}" ${w ? `style="${blinkStyle()}"` : ""}>${label}</td>`;
}

function renderGlobalAlertsAndBadges() {
  const { stations, weather, operators } = state;

  const leakIds = stations.filter((s) => s.status === "Leak").map((s) => `WS-${s.id}`);
  const commErrStations = stations.filter((s) => Boolean(formatCommError(s.comm_error)));
  const revokedStations = stations.filter((s) => s.auth && s.auth.key_revoked);
  const restrictedStations = stations.filter((s) => s.weather && s.weather.restricted);
  const staleReadings = (weather.stations || []).filter((w) => w.stale);
  const activeOps = operators.filter((o) => o.serving_station !== null && o.serving_station !== undefined);

  // Tab badges
  const bSt = $("badgeStations");
  bSt.textContent = String(stations.length);
  bSt.className = "tab-badge" + (leakIds.length ? " alert-red" : "");

  const bAuth = $("badgeAuth");
  const authIssues = revokedStations.length + commErrStations.length;
  bAuth.textContent = authIssues ? `${authIssues}!` : "";
  bAuth.className = "tab-badge" + (commErrStations.length ? " alert-red" : revokedStations.length ? " alert-orange" : "");

  const bWeather = $("badgeWeather");
  if (weather.error || staleReadings.length) {
    bWeather.textContent = "ERR";
    bWeather.className = "tab-badge alert-red";
  } else if (restrictedStations.length) {
    bWeather.textContent = String(restrictedStations.length);
    bWeather.className = "tab-badge alert-orange";
  } else {
    bWeather.textContent = "";
    bWeather.className = "tab-badge";
  }

  const bOp = $("badgeOperators");
  bOp.textContent = activeOps.length ? `${activeOps.length}/${operators.length}` : String(operators.length);
  bOp.className = "tab-badge";

  // Global alert banners
  const banners = [];
  if (leakIds.length) {
    banners.push(
      `<div class="alert-banner alert-danger"><span><strong>LEAK DETECTED:</strong> ${esc(leakIds.join(", "))}</span></div>`
    );
  }
  if (commErrStations.length) {
    const items = commErrStations.map((s) => `WS-${s.id} (${formatCommError(s.comm_error)})`).join("; ");
    banners.push(
      `<div class="alert-banner alert-danger"><span><strong>COMMUNICATION / CRYPTO ERROR:</strong> ${esc(items)}</span></div>`
    );
  }
  if (weather.error || staleReadings.length) {
    const msg = weather.error || "OpenWeather data is stale; using last known state.";
    banners.push(
      `<div class="alert-banner alert-warn"><span><strong>WEATHER SERVICE WARNING:</strong> ${esc(msg)}</span></div>`
    );
  } else if (restrictedStations.length) {
    const list = restrictedStations.map((s) => `WS-${s.id} (${s.location})`).join(", ");
    banners.push(
      `<div class="alert-banner alert-info"><span><strong>ACTIVE WEATHER RESTRICTION:</strong> ${esc(list)}</span></div>`
    );
  }

  $("globalAlerts").innerHTML = banners.join("");
}

function buildStationFlags(s) {
  const pills = [];
  if (s.comm_error) {
    pills.push(`<span class="pill pill-red" title="${esc(formatCommError(s.comm_error))}">Comm error</span>`);
  }
  if (s.auth && s.auth.key_revoked) {
    pills.push(`<span class="pill pill-red">Key revoked</span>`);
  } else if (s.auth && !s.auth.has_key) {
    pills.push(`<span class="pill pill-muted">No key</span>`);
  }
  if (s.weather && s.weather.pending_block) {
    pills.push(`<span class="pill pill-orange">Weather block pending</span>`);
  } else if (s.weather && s.weather.restricted) {
    pills.push(`<span class="pill pill-orange">Weather restricted</span>`);
  }
  if (s.weather && s.weather.stale) {
    pills.push(`<span class="pill pill-muted" title="${esc(s.weather.error || "Stale weather data")}">Weather stale</span>`);
  }
  return pills.length ? `<div class="flags-cell">${pills.join("")}</div>` : "\u2013";
}

function renderStationsTab() {
  const stations = state.stations;
  $("emptyStations").style.display = stations.length ? "none" : "block";
  $("tableTitle").textContent = `Watering stations (WS) - ${stations.length} registered`;

  $("rows").innerHTML = stations
    .map((s) => {
      const w = s.status === "Watering";
      return `<tr data-id="${s.id}" class="${s.id === selectedStationId ? "sel" : ""}">
        <td><b>WS-${s.id}</b></td>
        <td>${esc(s.location)}</td>
        ${renderStatusCell(s.status)}
        <td>${buildStationFlags(s)}</td>
        <td class="num">${w ? fmtNum(s.flux) : "\u2013"}</td>
        <td class="num">${w ? fmtNum(s.volume) : "\u2013"}</td>
        <td>${w && s.operator !== null && s.operator !== undefined ? "FO-" + s.operator : "\u2013"}</td>
      </tr>`;
    })
    .join("");

  // System summary
  const counts = Object.fromEntries(STATUS_ORDER.map((k) => [k, 0]));
  stations.forEach((s) => {
    if (s.status in counts) counts[s.status]++;
  });
  $("summary").innerHTML =
    STATUS_ORDER.map(
      (k) => `<div class="kv"><span>${k === "Out of service" ? "Out of Service" : k}</span><b>${counts[k]}</b></div>`
    ).join("") + `<div class="kv"><span><b>Total</b></span><b>${stations.length}</b></div>`;

  // Selected WS detail & button state
  const s = stations.find((x) => x.id === selectedStationId);
  if (s) {
    const w = s.status === "Watering";
    const tempTxt =
      s.weather && s.weather.temperature_c !== null && s.weather.temperature_c !== undefined
        ? `${fmtNum(s.weather.temperature_c)} \u00B0C`
        : "\u2013";
    const rainTxt =
      s.weather && s.weather.raining !== null && s.weather.raining !== undefined
        ? s.weather.raining
          ? "Yes"
          : "No"
        : "\u2013";
    const keyTxt = s.auth
      ? s.auth.key_revoked
        ? "Revoked"
        : s.auth.has_key
        ? "Active"
        : "None"
      : "\u2013";
    const commMsg = formatCommError(s.comm_error);

    $("detailTitle").textContent = `Selected WS - WS-${s.id}`;
    $("detail").innerHTML = `
      <div class="detail-status stc ${CLS[s.status] || ""}" ${w ? `style="${blinkStyle()}"` : ""}>
        ${LABEL[s.status] || esc(s.status)}
      </div>
      <div class="kv"><span>Location</span><b>${esc(s.location)}</b></div>
      <div class="kv"><span>Current flow</span><b>${w ? fmtNum(s.flux) + " L/min" : "\u2013"}</b></div>
      <div class="kv"><span>Accumulated</span><b>${w ? fmtNum(s.volume) + " L" : "\u2013"}</b></div>
      <div class="kv"><span>Operator</span><b>${w && s.operator !== null && s.operator !== undefined ? "FO-" + s.operator : "\u2013"}</b></div>
      <div class="kv"><span>Weather</span><b>${tempTxt} / Rain: ${rainTxt}</b></div>
      <div class="kv"><span>Symmetric key</span><b>${keyTxt}</b></div>
      ${
        s.weather && s.weather.pending_block
          ? `<div class="detail-note alert-warn">Adverse weather active: will switch to Out of Service once watering finishes.</div>`
          : s.weather && s.weather.restricted
          ? `<div class="detail-note alert-warn">Blocked by active weather restriction.</div>`
          : ""
      }
      ${
        commMsg
          ? `<div class="detail-note alert-danger"><strong>Comm error:</strong> ${esc(commMsg)}</div>`
          : ""
      }`;
  } else {
    $("detailTitle").textContent = "Selected WS";
    $("detail").innerHTML = '<div class="empty">Click a row to see its detail.</div>';
  }

  // Enable/disable action buttons with clear tooltips
  const st = s ? s.status : null;
  const wRestricted = Boolean(s && s.weather && s.weather.restricted);
  const keyRevoked = Boolean(s && s.auth && s.auth.key_revoked);

  const canStart = Boolean(st && ALLOWED.IRRIGATION.includes(st) && !wRestricted && !keyRevoked);
  const canStop = Boolean(st && ALLOWED.STOP.includes(st));
  const canBlock = Boolean(st && ALLOWED.BLOCK.includes(st));
  const canAct = Boolean(st && ALLOWED.ACTIVATE.includes(st) && !wRestricted && !keyRevoked);

  $("bStart").disabled = !canStart;
  $("bStart").title = !s
    ? "Select a station"
    : wRestricted
    ? "Cannot irrigate during an active weather restriction"
    : keyRevoked
    ? "Station key is revoked"
    : "";

  $("bStop").disabled = !canStop;
  $("bBlock").disabled = !canBlock;

  $("bAct").disabled = !canAct;
  $("bAct").title = !s
    ? "Select a station"
    : wRestricted
    ? "Cannot activate while weather restriction is active"
    : keyRevoked
    ? "Key revoked: monitor must re-authenticate first"
    : "";
}

function renderAuthTab() {
  const stations = state.stations;
  const registered = stations.filter((s) => s.auth && s.auth.registered).length;
  const activeKeys = stations.filter((s) => s.auth && s.auth.has_key && !s.auth.key_revoked).length;
  const revoked = stations.filter((s) => s.auth && s.auth.key_revoked).length;
  const commErrors = stations.filter((s) => Boolean(formatCommError(s.comm_error))).length;

  $("authKpis").innerHTML = `
    <div class="kpi"><div class="kpi-label">Total Stations</div><div class="kpi-val">${stations.length}</div></div>
    <div class="kpi"><div class="kpi-label">Registered</div><div class="kpi-val">${registered}</div></div>
    <div class="kpi kpi-green"><div class="kpi-label">Active Keys</div><div class="kpi-val">${activeKeys}</div></div>
    <div class="kpi kpi-orange"><div class="kpi-label">Revoked Keys</div><div class="kpi-val">${revoked}</div></div>
    <div class="kpi kpi-red"><div class="kpi-label">Comm / Crypto Errors</div><div class="kpi-val">${commErrors}</div></div>
  `;

  $("emptyAuth").style.display = stations.length ? "none" : "block";
  $("authTitle").textContent = `Station authentication & symmetric keys - ${stations.length} stations`;

  $("authRows").innerHTML = stations
    .map((s) => {
      const a = s.auth || {};
      const commMsg = formatCommError(s.comm_error);

      const keyPill = a.key_revoked
        ? `<span class="pill pill-red">Revoked</span>`
        : a.has_key
        ? `<span class="pill pill-green">Active (AES-256-GCM)</span>`
        : `<span class="pill pill-muted">No key</span>`;

      const commCell = commMsg
        ? `<span class="pill pill-red" title="${esc(commMsg)}">${esc(commMsg)}</span>`
        : `<span class="pill pill-green">OK</span>`;

      const canRevoke = Boolean(a.has_key && !a.key_revoked);
      const actionBtn = a.key_revoked
        ? `<button type="button" class="btn-small" disabled>Revoked</button>`
        : `<button type="button" class="btn-small btn-danger" data-revoke="${s.id}" ${
            canRevoke ? "" : 'disabled title="No active symmetric key to revoke"'
          }>Revoke key</button>`;

      return `<tr>
        <td><b>WS-${s.id}</b></td>
        <td>${esc(s.location)}</td>
        ${renderStatusCell(s.status)}
        <td>${keyPill}</td>
        <td>${fmtIso(a.key_issued_at)}</td>
        <td>${fmtIso(a.expires_at)}</td>
        <td>${commCell}</td>
        <td class="center">${actionBtn}</td>
      </tr>`;
    })
    .join("");
}

function renderWeatherTab() {
  const weather = state.weather || { error: null, cities: {}, stations: [] };
  const stationById = new Map(state.stations.map((s) => [s.id, s]));

  // Error banner
  const errBanner = $("weatherErrorBanner");
  if (weather.error) {
    errBanner.textContent = `OpenWeather / WM_W error: ${weather.error}`;
    errBanner.style.display = "flex";
  } else {
    errBanner.style.display = "none";
  }

  // City cards
  const cityEntries = Object.entries(weather.cities || {});
  $("emptyCities").style.display = cityEntries.length ? "none" : "block";
  $("weatherCities").innerHTML = cityEntries
    .map(([slug, c]) => {
      const restricted = Boolean(c.restricted ?? c.active);
      const stale = Boolean(c.stale);
      const cardCls = stale ? "city-stale" : restricted ? "city-restricted" : "";
      const statusPill = stale
        ? `<span class="pill pill-orange">Stale</span>`
        : restricted
        ? `<span class="pill pill-red">Restricted</span>`
        : `<span class="pill pill-green">Favorable</span>`;
      const tempTxt =
        c.temperature_c !== null && c.temperature_c !== undefined ? `${fmtNum(c.temperature_c)} \u00B0C` : "\u2013";
      const rainTxt =
        c.raining === true ? "Raining" : c.raining === false ? "Dry" : "Unknown";

      return `<div class="city-card ${cardCls}">
        <div class="city-card-head">
          <span class="city-name">${esc(c.city || slug)}</span>
          ${statusPill}
        </div>
        <div class="city-temp">${tempTxt}</div>
        <div class="city-meta">
          <span>Precipitation: <b>${rainTxt}</b></span>
          <span>Observed: ${fmtIso(c.observed_at)}</span>
          <span>Fetched: ${fmtIso(c.fetched_at)}</span>
          ${c.error ? `<span style="color:var(--red)">Error: ${esc(c.error)}</span>` : ""}
        </div>
      </div>`;
    })
    .join("");

  // Station restrictions table
  const wStations = weather.stations || [];
  $("emptyWeatherStations").style.display = wStations.length ? "none" : "block";
  $("weatherStationsTitle").textContent = `Station weather restrictions - ${wStations.length} tracked`;

  $("weatherRows").innerHTML = wStations
    .map((rec) => {
      const sid = rec.station_id ?? rec.id;
      const stObj = stationById.get(sid);
      const restricted = Boolean(rec.restricted ?? rec.active);

      const restrPill = restricted
        ? `<span class="pill pill-red">Active</span>`
        : `<span class="pill pill-green">Clear</span>`;

      let enforcement = `<span class="pill pill-muted">Normal</span>`;
      if (rec.pending_block) {
        enforcement = `<span class="pill pill-orange">Deferred (finishing watering)</span>`;
      } else if (rec.blocked_by_weather) {
        enforcement = `<span class="pill pill-red">Blocked by weather</span>`;
      }
      if (rec.stale) {
        enforcement += ` <span class="pill pill-orange" title="${esc(rec.error || "Stale")}">Stale</span>`;
      }

      const rainTxt = rec.raining === true ? "Yes" : rec.raining === false ? "No" : "\u2013";

      return `<tr>
        <td><b>WS-${sid}</b></td>
        <td>${esc(rec.city || (stObj && stObj.location) || "\u2013")}</td>
        ${stObj ? renderStatusCell(stObj.status) : `<td class="center">\u2013</td>`}
        <td class="num">${fmtNum(rec.temperature_c)}</td>
        <td>${rainTxt}</td>
        <td>${restrPill}</td>
        <td>${enforcement}</td>
        <td>${fmtIso(rec.observed_at || rec.fetched_at)}</td>
      </tr>`;
    })
    .join("");
}

function renderOperatorsTab() {
  const operators = state.operators || [];
  const stationById = new Map(state.stations.map((s) => [s.id, s]));

  const serving = operators.filter((o) => o.serving_station !== null && o.serving_station !== undefined).length;
  const idle = operators.length - serving;

  $("opKpis").innerHTML = `
    <div class="kpi"><div class="kpi-label">Registered Operators</div><div class="kpi-val">${operators.length}</div></div>
    <div class="kpi kpi-green"><div class="kpi-label">Active (Serving)</div><div class="kpi-val">${serving}</div></div>
    <div class="kpi"><div class="kpi-label">Idle</div><div class="kpi-val">${idle}</div></div>
  `;

  $("emptyOperators").style.display = operators.length ? "none" : "block";
  $("opTitle").textContent = `Field operators (WM_FO) - ${operators.length} registered`;

  $("opRows").innerHTML = operators
    .map((op) => {
      const sid = op.serving_station;
      const isServing = sid !== null && sid !== undefined;
      const stObj = isServing ? stationById.get(sid) : null;
      const status = (stObj && stObj.status) || op.station_status;
      const watering = stObj && stObj.status === "Watering";

      const actionBtn = isServing
        ? `<button type="button" class="btn-small" disabled title="Cannot delete while serving a station">Active</button>`
        : `<button type="button" class="btn-small btn-danger" data-delete-op="${op.id}">Delete</button>`;

      return `<tr>
        <td><b>FO-${op.id}</b></td>
        <td>${
          isServing
            ? `<span class="pill pill-green">Serving</span>`
            : `<span class="pill pill-muted">Idle</span>`
        }</td>
        <td>${isServing ? `<b>WS-${sid}</b>` : "\u2013"}</td>
        <td>${isServing ? esc((stObj && stObj.location) || op.station_location || "\u2013") : "\u2013"}</td>
        ${isServing && status ? renderStatusCell(status) : `<td class="center">\u2013</td>`}
        <td class="num">${watering ? fmtNum(stObj.flux) : "\u2013"}</td>
        <td class="num">${watering ? fmtNum(stObj.volume) : "\u2013"}</td>
        <td class="center">${actionBtn}</td>


      </tr>`;
    })
    .join("");
}

function matchesLogFilter(line) {
  if (logFilter === "all") return true;
  if (logFilter === "weather") return /weather|openweather|temperature|rain/i.test(line);
  if (logFilter === "auth") return /auth|registry|key|revoked|tls|decrypt|cipher|aes|crypto|fallback/i.test(line);
  if (logFilter === "errors") return /leak|disconnected|connection lost|error|\bko\b|denied|failed|unavailable/i.test(line);
  if (logFilter === "commands") return /command|irrigation|block|activate|stop/i.test(line);
  return true;
}

function renderLog() {
  const filtered = (state.events || []).filter(matchesLogFilter);
  $("logCount").textContent = String(filtered.length);

  const box = $("log");
  const atTop = box.scrollTop < 5;
  box.innerHTML = filtered
    .map((line) => {
      let cls = "";
      if (/leak|disconnected|connection lost|error|\bko\b|denied|revoked|failed/i.test(line)) cls = "l";
      else if (/out of service|block|weather alert|stale/i.test(line)) cls = "o";
      else if (/enrolled|activated|available|\bok\b|recovered|authenticated|restored|cleared|started|finished/i.test(line)) cls = "g";
      else if (/weather/i.test(line)) cls = "b";
      return `<div class="${cls}">${esc(line)}</div>`;
    })
    .join("");

  if (atTop) box.scrollTop = 0;
}

/* ==================== AUDIT TAB ==================== */
function auditTime(e) {
  return e.timestamp ?? e.ts ?? e.time ?? e.created_at ?? null;
}

function auditResultCls(r) {
  const s = String(r ?? "").toLowerCase();
  if (/error|fail|denied|\bko\b|reject|invalid|unauthor|revoked|expired|unavailable/.test(s)) return "pill-red";
  if (/\bok\b|success|granted|allowed/.test(s)) return "pill-green";
  return "pill-muted";
}

function renderAuditTab() {
  const q = auditFilter.trim().toLowerCase();
  const rows = auditEntries.filter((e) => !q || JSON.stringify(e).toLowerCase().includes(q));

  $("auditTitle").textContent = `Audit log - ${rows.length} of ${auditEntries.length} entries`;
  $("emptyAudit").style.display = rows.length ? "none" : "block";

  $("auditRows").innerHTML = rows
    .map((e) => {
      const detailsTitle = e.details ? esc(JSON.stringify(e.details)) : "";
      const t = auditTime(e);
      return `<tr>
        <td class="nowrap">${fmtIso(t)}</td>
        <td>${esc(e.actor)}</td>
        <td class="mono">${esc(e.source)}</td>
        <td>${esc(e.module)}</td>
        <td>${esc(e.action)}</td>
        <td class="center"><span class="pill ${auditResultCls(e.result)}">${esc(e.result)}</span></td>
        <td>${e.station_id != null ? "WS-" + esc(e.station_id) : "\u2013"}</td>
        <td>${e.operator_id != null ? "FO-" + esc(e.operator_id) : "\u2013"}</td>
        <td class="audit-desc" title="${detailsTitle}">${esc(e.description)}</td>
      </tr>`;
    })
    .join("");
}

async function refreshAudit() {
  const banner = $("auditErrorBanner");
  try {
    const data = await fetchJson(`/api/audit?limit=${auditLimit}`);
    auditEntries = Array.isArray(data) ? data : [];
    banner.style.display = "none";
  } catch (e) {
    banner.textContent = `Could not load /api/audit: ${e.message}`;
    banner.style.display = "flex";
  }
  renderAuditTab();
}

function renderAll() {
  renderGlobalAlertsAndBadges();
  renderStationsTab();
  renderAuthTab();
  renderWeatherTab();
  renderOperatorsTab();
  renderLog();
}

/* ==================== POLLING & INIT ==================== */
async function refresh() {
  if (polling) return;
  polling = true;
  try {
    const [stations, weather, operators, events] = await Promise.all([
      fetchJson("/api/stations"),
      fetchJson("/api/weather"),
      fetchJson("/api/operators"),
      fetchJson("/api/events"),
    ]);

    state = {
      stations: Array.isArray(stations) ? stations : [],
      weather: weather && typeof weather === "object" ? weather : { error: null, cities: {}, stations: [] },
      operators: Array.isArray(operators) ? operators : [],
      events: Array.isArray(events) ? events : [],
    };

    renderAll();

    if (activeTab === "audit") refreshAudit();

    $("conn").className = "conn-pill online";
    $("conn").innerHTML = "&#9679; CENTRAL online";
    $("updated").textContent = "Updated " + new Date().toLocaleTimeString();
  } catch (e) {
    $("conn").className = "conn-pill offline";
    $("conn").innerHTML = "&#9679; CENTRAL offline";
    $("updated").textContent = "Connection error";
  } finally {
    polling = false;
  }
}

function bindEvents() {
  // Navigation tabs
  $("navTabs").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-tab]");
    if (btn) setActiveTab(btn.dataset.tab, true);
  });
  window.addEventListener("hashchange", () => setActiveTab(readTabFromHash(), false));

  // Flash dismiss
  $("flashClose").addEventListener("click", hideFlash);

  // Duration input validation reset
  $("duration").addEventListener("input", () => $("duration").classList.remove("bad"));

  // Station command buttons
  $("bStart").addEventListener("click", () => cmdSelected("IRRIGATION"));
  $("bStop").addEventListener("click", () => cmdSelected("STOP"));
  $("bBlock").addEventListener("click", () => cmdSelected("BLOCK"));
  $("bAct").addEventListener("click", () => cmdSelected("ACTIVATE"));

  $("bStartAll").addEventListener("click", () => cmdAll("IRRIGATION"));
  $("bBlockAll").addEventListener("click", () => cmdAll("BLOCK"));
  $("bActAll").addEventListener("click", () => cmdAll("ACTIVATE"));
  $("bRefresh").addEventListener("click", refresh);

  // Station row selection
  $("rows").addEventListener("click", (e) => {
    const tr = e.target.closest("tr[data-id]");
    if (!tr) return;
    selectedStationId = parseInt(tr.dataset.id, 10);
    renderStationsTab();
  });

  // Revoke key button delegation
  $("authRows").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-revoke]");
    if (!btn || btn.disabled) return;
    revokeStationKey(parseInt(btn.dataset.revoke, 10));
  });

  // Delete operator button delegation
  $("opRows").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-delete-op]");
    if (!btn || btn.disabled) return;
    deleteOperator(parseInt(btn.dataset.deleteOp, 10));
  });

  // Log filters & collapse toggle
  $("logFilters").addEventListener("click", (e) => {
    const btn = e.target.closest("button[data-filter]");
    if (!btn) return;
    logFilter = btn.dataset.filter;
    document.querySelectorAll("#logFilters .filter-btn").forEach((b) => {
      b.classList.toggle("active", b.dataset.filter === logFilter);
    });
    renderLog();
  });

  $("logToggle").addEventListener("click", () => {
    logCollapsed = !logCollapsed;
    $("logWrap").style.display = logCollapsed ? "none" : "block";
    $("logToggle").textContent = logCollapsed ? "Show" : "Hide";
  });

    // Audit tab
  $("auditSearch").addEventListener("input", (e) => {
    auditFilter = e.target.value;
    renderAuditTab();
  });
  $("auditLimit").addEventListener("change", (e) => {
    auditLimit = parseInt(e.target.value, 10) || 200;
    refreshAudit();
  });
  $("auditRefresh").addEventListener("click", refreshAudit);

}

async function init() {
  bindEvents();
  setActiveTab(readTabFromHash(), false);

  try {
    const res = await fetch("/config.json", { cache: "no-store" });
    if (res.ok) {
      const cfg = await res.json();
      if (typeof cfg.api_central_url === "string") {
        apiBase = cfg.api_central_url.replace(/\/+$/, "");
      }
      if (Number.isInteger(cfg.poll_interval_ms) && cfg.poll_interval_ms >= 500) {
        pollIntervalMs = cfg.poll_interval_ms;
      }
    }
  } catch (_) {
    // Fallback to same-origin API if /config.json is unavailable
  }

  apiReady = true;
  if (activeTab === "audit") refreshAudit();

  $("apiTarget").textContent = apiBase ? `API: ${apiBase}` : "API: same-origin";

  await refresh();
  pollTimer = setInterval(refresh, pollIntervalMs);
}

init();