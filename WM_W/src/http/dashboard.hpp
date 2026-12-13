#pragma once

#include <string_view>

namespace wm_http {
inline constexpr std::string_view dashboardPage = R"HTML(<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Oficina meteorológica · WM_W</title>
<style>
:root{color-scheme:light;--paper:#f5f3ed;--surface:#fffefa;--line:#c8c9c4;--ink:#172b3b;--muted:#525d66;--navy:#20384a}
*{box-sizing:border-box}
body{margin:0;background:var(--paper);color:var(--ink);font:1rem/1.5 system-ui,sans-serif}
header{background:var(--navy);color:#fffefa;border-bottom:3px solid #b29865}
header .wrap{padding-top:2rem;padding-bottom:1.75rem}
.wrap{max-width:68rem;margin:auto;padding-inline:1.25rem}
.service{margin:0 0 .4rem;color:#e0e5e8;font-size:.8rem;font-weight:600;letter-spacing:.08em;text-transform:uppercase}
h1{font:normal clamp(1.9rem,5vw,2.8rem)/1.15 Georgia,serif;margin:0}
main.wrap{padding-top:1.75rem;padding-bottom:2rem}
.panel{background:var(--surface);border:1px solid var(--line);padding:1.25rem;margin-bottom:1rem}
h2{font:normal 1.35rem/1.2 Georgia,serif;margin:0 0 .8rem}
#central-heading{font:normal 1.1rem/1.2 Georgia,serif;margin:.8rem 0 .4rem}
#connection,#edit-status,#search-status,#central-status,#openweather-status{min-height:1.5em;color:var(--muted);margin:.35rem 0}
.table-wrap{overflow:auto}
table{width:100%;border-collapse:collapse;white-space:nowrap;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:.65rem .8rem;border-bottom:1px solid var(--line)}
thead th{background:#e8e9e4;font-size:.86rem}
tbody th{font-weight:600}
tbody tr:nth-child(even){background:#f7f6f1}
.state{display:inline-block;padding:.15rem .45rem;border:1px solid var(--line);background:#f0efe9;font-size:.88rem}
.allowed{border-color:#aab8a5;background:#e8eee4;color:#344e38}
.restricted{border-color:#c49c87;background:#f5e9e1;color:#743521}
form{display:flex;flex-wrap:wrap;gap:.8rem;align-items:start}
form>button{margin-top:1.6rem}
label{display:grid;gap:.25rem;font-size:.9rem;font-weight:600;flex:1 1 11rem}
.city-picker{flex:1 1 15rem;min-width:0}
input,select,button{font:inherit;border:1px solid #9fa6aa;padding:.5rem .65rem;background:#fff;color:var(--ink);min-width:0}
button{background:var(--navy);border-color:var(--navy);color:white;cursor:pointer}
button:disabled{opacity:.5;cursor:default}
button.secondary{background:var(--surface);color:var(--navy)}
#city-results{width:100%;margin-top:.25rem}
#central-token-label{max-width:22rem;margin-bottom:.8rem}
#openweather-form{border-top:1px solid var(--line);padding-top:.8rem}
#openweather-state{color:var(--muted);font-size:.875rem;font-weight:normal}
[hidden]{display:none!important}
:focus-visible{outline:2px solid var(--navy);outline-offset:2px}
</style>
</head>
<body>
<header><div class="wrap"><p class="service">WM_W</p><h1>Oficina meteorológica</h1></div></header>
<main class="wrap">
<section class="panel">
<h2>Estaciones de riego</h2>
<p id="connection" role="status">Cargando lecturas…</p>
<div class="table-wrap">
<table><thead><tr><th scope="col">Estación</th><th scope="col">Ciudad</th><th scope="col">Temperatura</th><th scope="col">Precipitación</th><th scope="col">Condiciones de riego</th><th scope="col">Última lectura</th><th scope="col">Acciones</th></tr></thead><tbody id="rows"></tbody></table>
</div>
</section>
<section class="panel" id="editor">
<h2 id="editor-title">Añadir seguimiento</h2>
<form id="assignment">
<label>ID de estación<input id="station" inputmode="numeric" pattern="[1-9][0-9]{0,18}" required></label>
<div class="city-picker">
<label>Buscar ciudad<input id="city" type="search" autocomplete="off" maxlength="120" aria-controls="city-results" aria-describedby="search-status"></label>
<select id="city-results" size="3" aria-label="Ciudades encontradas" hidden></select>
<p id="search-status" role="status"></p>
</div>
<button id="save" disabled>Añadir estación</button>
<button type="button" class="secondary" id="cancel" hidden>Cancelar</button>
</form>
<p id="edit-status" role="status"></p>
</section>
<section class="panel" id="central-settings" hidden>
<h2>Configuración</h2>
<label id="central-token-label" hidden>Clave de administración<input id="central-token" type="password" autocomplete="off"></label>
<h3 id="central-heading">Conexión con Central</h3>
<form id="central-form" aria-labelledby="central-heading">
<label>URL de API_Central<input id="central-url" type="url" required maxlength="512"></label>
<button id="central-save">Guardar dirección</button>
</form>
<p id="central-status" role="status"></p>
<form id="openweather-form">
<label>Clave de OpenWeather
<input id="openweather-key" type="password" autocomplete="off" required maxlength="512" aria-describedby="openweather-state">
<span id="openweather-state"></span>
</label>
<button id="openweather-save">Guardar clave</button>
</form>
<p id="openweather-status" role="status"></p>
</section>
</main>
<script>
const byId = id => document.getElementById(id);
const format = new Intl.NumberFormat('es', {maximumFractionDigits: 1});
const date = new Intl.DateTimeFormat('es', {dateStyle: 'short', timeStyle: 'medium'});
const station = byId('station'), city = byId('city'), save = byId('save');
const results = byId('city-results'), searchStatus = byId('search-status'), editStatus = byId('edit-status');
let editing = false, saving = false, suggestions = [];
let searchTimer, searchRequest, refreshVersion = 0;
let centralSettingsReady = false;

function updateSave() {
  save.disabled = saving || results.selectedIndex < 0;
}

function searchCities() {
  clearTimeout(searchTimer);
  searchRequest?.abort();
  suggestions = [];
  results.replaceChildren();
  results.hidden = true;
  updateSave();
  const query = city.value.trim();
  searchStatus.textContent = '';
  if (query.length < 2) return;
  searchTimer = setTimeout(async () => {
    const request = new AbortController();
    searchRequest = request;
    searchStatus.textContent = 'Buscando ciudades…';
    try {
      const response = await fetch('/api/cities/search?q=' + encodeURIComponent(query), {
        signal: request.signal
      });
      const data = await response.json();
      if (request.signal.aborted) return;
      if (!response.ok) {
        searchStatus.textContent = data.error;
        return;
      }
      suggestions = data.cities;
      results.replaceChildren(...suggestions.map((item, index) => new Option(item.label, index)));
      results.selectedIndex = -1;
      results.hidden = !suggestions.length;
      searchStatus.textContent = suggestions.length ? 'Selecciona una ciudad de la lista.' : 'No se encontraron ciudades.';
    } catch (error) {
      if (!request.signal.aborted) searchStatus.textContent = 'No se pudo completar la búsqueda.';
    }
  }, 300);
}

function editStation(id = '') {
  editing = Boolean(id);
  station.value = id;
  station.readOnly = editing;
  city.value = '';
  byId('editor-title').textContent = editing ? 'Cambiar ciudad de WS ' + id : 'Añadir seguimiento';
  byId('cancel').hidden = !editing;
  save.textContent = editing ? 'Guardar cambio' : 'Añadir estación';
  editStatus.textContent = '';
  searchCities();
  if (editing) city.focus();
}

async function refresh() {
  const version = ++refreshVersion;
  try {
    const response = await fetch('/api/dashboard');
    if (!response.ok) throw new Error();
    const data = await response.json();
    if (version !== refreshVersion) return;
    if (!centralSettingsReady && data.central_settings) {
      const {access, central_api_url} = data.central_settings;
      byId('central-settings').hidden = access === 'unavailable';
      byId('central-token-label').hidden = access !== 'token';
      byId('central-token').required = access === 'token';
      byId('central-url').value = central_api_url || '';
      centralSettingsReady = true;
    }
    byId('openweather-state').textContent = data.openweather_configured ? 'Hay una clave configurada.' : 'Pendiente de configurar.';
    byId('connection').textContent = data.stations.length ? '' : 'Todavía no hay estaciones en seguimiento.';
    byId('rows').replaceChildren(...data.stations.map(item => {
      const row = document.createElement('tr');
      const weather = item.reading;
      const condition = !weather ? 'Esperando lectura' : weather.restricted ? 'Restricción meteorológica' : 'Clima favorable';
      const heading = document.createElement('th');
      heading.scope = 'row';
      heading.textContent = 'WS ' + item.id;
      row.append(heading);
      const fields = [item.city_label, weather ? format.format(weather.temperature_c) + ' °C' : '—',
        weather ? (weather.raining ? 'Lluvia' : 'Sin lluvia') : '—', condition,
        weather ? date.format(new Date(weather.fetched_at)) + (weather.stale ? ' · Desactualizada' : '') : '—'];
      for (const [index, value] of fields.entries()) {
        const cell = row.insertCell();
        if (index === 3) {
          const label = document.createElement('span');
          label.className = 'state' + (!weather ? '' : weather.restricted ? ' restricted' : ' allowed');
          label.textContent = value;
          cell.append(label);
        } else cell.textContent = value;
      }
      const change = document.createElement('button');
      change.className = 'secondary';
      change.textContent = 'Cambiar ciudad';
      change.setAttribute('aria-label', 'Cambiar ciudad de WS ' + item.id);
      change.addEventListener('click', () => editStation(item.id));
      row.insertCell().append(change);
      return row;
    }));
  } catch {
    if (version === refreshVersion) byId('connection').textContent = 'Sin conexión con WM_W. Se volverá a intentar.';
  }
}
city.addEventListener('input', searchCities);
city.addEventListener('keydown', event => {
  if (event.key === 'ArrowDown' && !results.hidden) {
    event.preventDefault();
    results.focus();
    if (results.selectedIndex < 0) results.selectedIndex = 0;
    updateSave();
  }
});
results.addEventListener('change', updateSave);
byId('cancel').addEventListener('click', () => editStation());
async function saveSettings(path, body, button, status) {
  const token = byId('central-token');
  if (token.required && location.protocol !== 'https:') {
    status.textContent = 'Abre el panel mediante HTTPS para guardar la configuración remota.';
    return null;
  }
  if (token.required && !token.reportValidity()) return null;
  button.disabled = true;
  status.textContent = 'Guardando…';
  try {
    const headers = {'Content-Type': 'application/json'};
    if (token.required) headers.Authorization = 'Bearer ' + token.value;
    const response = await fetch(path, {
      method: 'PUT', headers, body: JSON.stringify(body)
    });
    const data = await response.json();
    if (!response.ok) {
      status.textContent = data.error;
      return null;
    }
    token.value = '';
    return data;
  } catch {
    status.textContent = 'No se pudo confirmar el cambio.';
    return null;
  } finally {
    button.disabled = false;
  }
}

byId('central-form').addEventListener('submit', async event => {
  event.preventDefault();
  const url = byId('central-url');
  const status = byId('central-status');
  const data = await saveSettings('/api/settings/central', {central_api_url: url.value.trim()}, byId('central-save'), status);
  if (data) {
    url.value = data.central_api_url;
    status.textContent = 'Dirección guardada. WM_W enviará las actualizaciones a este destino.';
  }
});

byId('openweather-form').addEventListener('submit', async event => {
  event.preventDefault();
  const key = byId('openweather-key');
  const status = byId('openweather-status');
  const data = await saveSettings('/api/settings/openweather', {api_key: key.value.trim()}, byId('openweather-save'), status);
  if (data) {
    key.value = '';
    byId('openweather-state').textContent = 'Hay una clave configurada.';
    status.textContent = 'Clave guardada. WM_W la usará en las próximas consultas.';
  }
});
byId('assignment').addEventListener('submit', async event => {
  event.preventDefault();
  const selection = suggestions[results.selectedIndex];
  if (!selection || saving) return;
  saving = true;
  updateSave();
  const assignment = editing ? 'Cambio' : 'Seguimiento';
  try {
    const response = await fetch('/api/stations/' + encodeURIComponent(station.value) + '/city', {
      method: editing ? 'PUT' : 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({city: selection})
    });
    const data = await response.json();
    if (response.ok) {
      editStation();
      editStatus.textContent = assignment + ' guardado. WM_W consultará el clima en el siguiente ciclo.';
      await refresh();
    } else editStatus.textContent = data.error;
  } catch {
    editStatus.textContent = 'No se pudo confirmar la asignación.';
  } finally {
    saving = false;
    updateSave();
  }
});
async function poll() {
  await refresh();
  setTimeout(poll, 4000);
}
poll();
</script>
</body>
</html>
)HTML";
} // namespace wm_http
