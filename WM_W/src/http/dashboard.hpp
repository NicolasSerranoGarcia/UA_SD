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
:root{color-scheme:light;--surface:#fff;--line:#dce6e0;--ink:#16332b;--muted:#526a61;--green:#146449}
*{box-sizing:border-box}
body{margin:0;background:#f3f7f4;color:var(--ink);font:16px/1.5 system-ui,sans-serif}
header{background:#123d32;color:#fff;padding:3rem max(1.25rem,calc((100vw - 68rem)/2))}
header p{margin:0 0 .4rem;color:#c5e0d4;font-size:.85rem;letter-spacing:.13em}
h1{font-size:clamp(2rem,5vw,3rem);line-height:1.15;margin:0}
main{max-width:70.5rem;margin:auto;padding:2rem 1.25rem}
section{background:var(--surface);border:1px solid var(--line);border-radius:1rem;padding:1.35rem;margin-bottom:1rem}
h2{font-size:1.1rem;margin:0 0 .8rem}
#connection,#edit-status{min-height:1.5em;color:var(--muted);margin:.35rem 0}
.table-wrap{overflow:auto}
table{width:100%;border-collapse:collapse;white-space:nowrap;font-variant-numeric:tabular-nums}
th,td{text-align:left;padding:.8rem;border-bottom:1px solid var(--line)}
th{font-size:.85rem;color:var(--muted);font-weight:600}
tbody tr:last-child td{border-bottom:0}
.state{display:inline-block;padding:.22rem .55rem;border-radius:.35rem;background:#edf2ef;font-size:.88rem}
.allowed{background:#ddf0e5;color:#16543d}.restricted{background:#fce8df;color:#813925}
form{display:flex;flex-wrap:wrap;gap:.8rem;align-items:end}
label{display:grid;gap:.25rem;font-size:.9rem;font-weight:600;flex:1 1 11rem}
input,select,button{font:inherit;border:1px solid #aebfb5;border-radius:.55rem;padding:.55rem .65rem;background:#fff;color:var(--ink);min-width:0}
button{background:var(--green);border-color:var(--green);color:white;cursor:pointer}
button:disabled{opacity:.5;cursor:default}
:focus-visible{outline:2px solid #187653;outline-offset:3px}
</style>
</head>
<body>
<header><p>WM_W</p><h1>Oficina meteorológica</h1></header>
<main>
<section>
<h2>Estaciones de riego</h2>
<p id="connection" role="status">Cargando lecturas…</p>
<div class="table-wrap">
<table><thead><tr><th>Estación</th><th>Ciudad</th><th>Temperatura</th><th>Precipitación</th><th>Condiciones de riego</th><th>Última lectura</th></tr></thead><tbody id="rows"></tbody></table>
</div>
</section>
<section id="editor" hidden>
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
      const fields = ['WS ' + item.id, item.city, weather ? format.format(weather.temperature_c) + ' °C' : '—',
        weather ? (weather.raining ? 'Lluvia' : 'Sin lluvia') : '—', condition,
        weather ? date.format(new Date(weather.fetched_at)) + (weather.stale ? ' · Desactualizada' : '') : '—'];
      for (const [index, value] of fields.entries()) {
        const cell = row.insertCell();
        if (index === 4) {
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
