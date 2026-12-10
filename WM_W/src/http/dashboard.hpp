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
#connection,#edit-status{min-height:1.5em;color:var(--muted);margin:.35rem 0}
.table-wrap{overflow:auto}
table{width:100%;border-collapse:collapse;white-space:nowrap;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:.65rem .8rem;border-bottom:1px solid var(--line)}
thead th{background:#e8e9e4;font-size:.86rem}
tbody th{font-weight:600}
tbody tr:nth-child(even){background:#f7f6f1}
.state{display:inline-block;padding:.15rem .45rem;border:1px solid var(--line);background:#f0efe9;font-size:.88rem}
.allowed{border-color:#aab8a5;background:#e8eee4;color:#344e38}
.restricted{border-color:#c49c87;background:#f5e9e1;color:#743521}
form{display:flex;flex-wrap:wrap;gap:.8rem;align-items:end}
label{display:grid;gap:.25rem;font-size:.9rem;font-weight:600;flex:1 1 11rem}
input,select,button{font:inherit;border:1px solid #9fa6aa;padding:.5rem .65rem;background:#fff;color:var(--ink);min-width:0}
button{background:var(--navy);border-color:var(--navy);color:white;cursor:pointer}
button:disabled{opacity:.5;cursor:default}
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
<table><thead><tr><th scope="col">Estación</th><th scope="col">Ciudad</th><th scope="col">Temperatura</th><th scope="col">Precipitación</th><th scope="col">Condiciones de riego</th><th scope="col">Última lectura</th></tr></thead><tbody id="rows"></tbody></table>
</div>
</section>
<section class="panel" id="editor" hidden>
<h2>Cambiar ciudad</h2>
<form id="assignment">
<label>Estación<select id="station" required></select></label>
<label>Nueva ciudad<select id="city" required></select></label>
<label>Clave de edición<input id="token" type="password" autocomplete="off" required></label>
<button id="save">Guardar cambio</button>
</form>
<p id="edit-status" role="status"></p>
</section>
</main>
<script>
const byId = id => document.getElementById(id);
const format = new Intl.NumberFormat('es', {maximumFractionDigits: 1});
const date = new Intl.DateTimeFormat('es', {dateStyle: 'short', timeStyle: 'medium'});
const station = byId('station'), city = byId('city'), token = byId('token'), save = byId('save');
function choices(select, values) {
  if (select.options.length === values.length &&
      values.every(([value, name], index) => select.options[index].value === value &&
        select.options[index].text === name)) return;
  const previous = select.value;
  select.replaceChildren(...values.map(([value, name]) => new Option(name, value)));
  if (values.some(([value]) => value === previous)) select.value = previous;
}
async function refresh() {
  try {
    const response = await fetch('/api/dashboard');
    if (!response.ok) throw new Error();
    const data = await response.json();
    byId('connection').textContent = data.stations.length ? '' : 'No hay estaciones configuradas.';
    byId('editor').hidden = !data.editable || !data.stations.length;
    choices(station, data.stations.map(item => [item.id, 'WS ' + item.id]));
    choices(city, [['', 'Selecciona una ciudad'], ...data.cities.map(name => [name, name])]);
    byId('rows').replaceChildren(...data.stations.map(item => {
      const row = document.createElement('tr');
      const weather = item.reading;
      const condition = !weather ? 'Esperando lectura' : weather.restricted ? 'Restricción meteorológica' : 'Clima favorable';
      const heading = document.createElement('th');
      heading.scope = 'row';
      heading.textContent = 'WS ' + item.id;
      row.append(heading);
      const fields = [item.city, weather ? format.format(weather.temperature_c) + ' °C' : '—',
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
      return row;
    }));
  } catch {
    byId('connection').textContent = 'Sin conexión con WM_W. Se volverá a intentar.';
  } finally {
    setTimeout(refresh, 4000);
  }
}
byId('assignment').addEventListener('submit', async event => {
  event.preventDefault();
  save.disabled = true;
  const status = byId('edit-status');
  try {
    const response = await fetch('/api/stations/' + encodeURIComponent(station.value) + '/city', {
      method: 'PUT',
      headers: {'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token.value},
      body: JSON.stringify({city: city.value})
    });
    const data = await response.json();
    status.textContent = response.ok ? 'Cambio guardado. Se aplicará en el siguiente ciclo.' : data.error;
    if (response.ok) token.value = '';
  } catch {
    status.textContent = 'No se pudo confirmar el cambio.';
  } finally {
    save.disabled = false;
  }
});
refresh();
</script>
</body>
</html>
)HTML";
} // namespace wm_http
