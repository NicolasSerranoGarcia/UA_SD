# Building and running WM_W

WM_W polls OpenWeather for each tracked city every four seconds, serves the latest readings over HTTP, and notifies Central about weather restrictions. Use `--check-config` to validate settings before starting the service.

## Local and lab machines

Copy `WM_W/env.example` to `WM_W/.env`. Enter the OpenWeather key in the panel, set `OPENWEATHER_API_KEY` in the environment, or put the key on one line in `WM_W/config/openweather.key` and set `OPENWEATHER_API_KEY_FILE=/etc/wm-w/openweather.key`. Set `CENTRAL_API_URL` for the initial destination or leave it empty to enter the address in the panel. The offline configuration check requires both the key and a Central URL.

Build and start WM_W from the repository root.

```sh
docker compose -f WM_W/compose.yaml -p wm-weather run --rm --build weather --check-config
docker compose -f WM_W/compose.yaml -p wm-weather run --rm --service-ports weather
```

Open `http://localhost:8080/` on the lab PC to add or edit stations. Under **Conexión con Central**, enter the HTTP(S) base URL and select **Guardar dirección**. WM_W stores the address in SQLite and sends the current weather state of every tracked station to the new destination without restarting. Compose publishes the configuration panel on the lab PC's loopback interface.

Under **Configuración**, enter the new **Clave de OpenWeather** and select **Guardar clave**. It applies to city search and weather readings as soon as it is saved. The key field starts empty and clears after saving. WM_W stores the key in the private SQLite volume, and the saved value takes precedence over the environment variable and key file on restart.

```sh
curl http://localhost:8080/health
```

Use one WM_W container on Lab PC 1 for the evaluation.
The host port defaults to `8080`. Set `WM_W_HOST_PORT` in `.env` if that port is in use.

To launch an independent container without Compose, use the same local environment file.

```sh
docker build -t wm-weather WM_W
mkdir -p WM_W/config
docker run --rm --env-file WM_W/.env -e WM_W_LOCAL_SETTINGS=1 -p 127.0.0.1:8080:8080 \
  --mount "type=bind,source=$(pwd)/WM_W/config,target=/etc/wm-w" \
  wm-weather
```

The direct Docker example assumes `WM_W_PORT=8080`. Use the actual container port on the right side of `-p` if you change it.

## Native build

Use CMake 3.21 or newer, a C++23 compiler, Boost 1.83 or newer with Program_options, URL, JSON and Beast headers, libcurl 7.85 or newer, OpenSSL and SQLite development headers (`libssl-dev` and `libsqlite3-dev` on Ubuntu). The test build also needs Python 3. Run these commands from the repository root.

```sh
cmake -S WM_W -B WM_W/build -DBUILD_TESTING=ON
cmake --build WM_W/build
ctest --test-dir WM_W/build --output-on-failure
```

| Command-line option       | Environment variable    | Purpose                                                                               |
| ------------------------- | ----------------------- | ------------------------------------------------------------------------------------- |
|                           | `OPENWEATHER_API_KEY` | Initial OpenWeather key when no saved key or key file is available. |
| `--openweather-api-key-file` | `OPENWEATHER_API_KEY_FILE` | Path to a file containing the initial OpenWeather key on one line. |
| `--central-api-url`     | `CENTRAL_API_URL`     | Initial HTTP(S) base URL. The saved panel setting takes precedence on restart. |
| `--openweather-api-url` |                         | Base URL for the weather and geocoding APIs. Accepts HTTP on `127.0.0.1` for a local mock. |
| `--port`                | `WM_W_PORT`           | Weather HTTP port. Defaults to `8080`.                                              |
| `--database`            | `WM_W_DB_PATH`        | SQLite file. Defaults to `config/stations.db` relative to the working directory, or `/etc/wm-w/stations.db` in Docker. |

Command-line options take precedence over the environment. Run `./build/WM_W --help` from `WM_W/` to see all the flags. With the required settings supplied, run `./build/WM_W` to start, or add `--check-config` to validate settings offline.

WM_W stores assignments in SQLite. Compose mounts `WM_W/config` so the database survives container recreation. When initializing a database alongside an existing `cities.json`, WM_W imports the old station assignments. Fresh installations start with an empty station list.

## Weather data and alerts

In **Añadir seguimiento**, enter the station's `--ws-id`, type a city name and select an autocomplete result. The suggestions show the region and country when available. Choose **Cambiar ciudad** in a station's row to select a new location without restarting WM_W. The next polling cycle uses the new coordinates. Central keeps the previous restriction until a fresh reading is available.

Each assignment controls the city's weather simulation for that station. Station enrollment still takes place in Registry. WM_W searches cities from its backend using the existing OpenWeather key. [OpenWeather Geocoding API](https://openweathermap.org/api/geocoding-api)

## Railway

- Select branch `feature/wm_w` and set the service root directory to `/WM_W` to use its Dockerfile.
- Set `OPENWEATHER_API_KEY` and `CENTRAL_API_URL` to provide initial values or enter them in the panel.
  The service uses Railway's `PORT` when `WM_W_PORT` is unset.
- Mount a writable volume at `/etc/wm-w` to persist station assignments, the Central URL and the OpenWeather key.
- Set `WM_W_SETTINGS_TOKEN` to a private random value to enable **Configuración** on the public panel. Open the Railway HTTPS domain and enter that value in **Clave de administración** before saving the Central URL or OpenWeather key. The local Compose panel accepts edits through localhost without an administration key.
- Set the healthcheck to `/health`. The panel allows any client that reaches it to edit station assignments.

## REST connections

| Direction            | Destination and port (TCP)                              | Method  | Resource                                              |
| -------------------- | ------------------------------------------------------- | ------- | ----------------------------------------------------- |
| WM_W → OpenWeather  | `https://api.openweathermap.org`, HTTPS `443`       | `GET` | `/data/2.5/weather`                                 |
| WM_W → OpenWeather | Same OpenWeather origin | `GET` | `/geo/1.0/direct` |
| WM_W → API_Central  | `CENTRAL_API_URL`, usually HTTPS `443` in the cloud | `PUT` | `/api/stations/{id}/weather-restriction` |
| Local client → WM_W | Lab host, HTTP `8080` by default                      | `GET` | `/weather/{city}`                                   |
| Local client → WM_W | Lab host, HTTP `8080` by default                      | `GET` | `/health`                                           |
| Browser → WM_W | Same origin as the panel | `GET` | `/api/dashboard` |
| Browser → WM_W | Same origin as the panel | `GET` | `/api/cities/search?q={name}` |
| Browser → WM_W | Same origin as the panel | `POST` | `/api/stations/{id}/city` |
| Browser → WM_W | Same origin as the panel | `PUT` | `/api/stations/{id}/city` |
| Browser → WM_W | Same origin as the panel | `PUT` | `/api/settings/central` |
| Browser → WM_W | Same origin as the panel | `PUT` | `/api/settings/openweather` |

`CENTRAL_API_URL` is the base address before `/api/stations/...`. An explicit port in that URL takes precedence. Without one, HTTPS uses `443` and HTTP uses `80`. [Central&#39;s local Flask server](../WM_Central/WM_Central.py) defaults to `WEB_PORT=8000`. If both modules run natively on the same PC, WM_W can use `http://localhost:8000`. In a container, use a Central hostname reachable from that container.

For local checks, `WM_W_PORT` sets the port inside the container and `WM_W_HOST_PORT` sets the port published on the lab PC by Compose. Both default to `8080`. WM_W sends readings and restrictions to Central from either deployment.

### WM_W polls OpenWeather

Every four seconds, WM_W sends a GET request for each distinct set of tracked coordinates. The query uses the selected city's `lat` and `lon`, `units=metric` for Celsius, and `appid` with the active key. WM_W uses `main.temp`, `weather[].id` and `dt` from a successful response. [OpenWeather Current Weather API](https://openweathermap.org/api/current)

### WM_W sends a restriction to Central

`PUT /api/stations/{id}/weather-restriction` uses the numeric station ID entered in the panel. The request body is JSON with the reading and the effective restriction.

```json
{
  "city": "alicante",
  "active": true,
  "restricted": true,
  "temperature_c": 12.5,
  "raining": true,
  "observed_at": "2026-11-23T09:00:00Z",
  "fetched_at": "2026-11-23T09:01:04Z",
  "stale": false
}
```

`active` and `restricted` carry the same value. `true` means rain or a temperature below 0 °C. `false` clears the weather restriction. WM_W publishes each successful reading, including changes in temperature or rain that leave the restriction unchanged.

After a failed OpenWeather poll, or when the last successful fetch is at least eight seconds old, WM_W sends `stale: true`. It includes the last reading for the assigned city when available. Before the first valid reading in that city, including after a reassignment, it sends `null` for `temperature_c`, `raining`, `observed_at` and `fetched_at`. Stale updates omit `active` and `restricted` so Central keeps its last effective restriction until a fresh reading arrives.

WM_W retries failed writes and accepts a `2xx` response with or without a body. Central exposes the pushed updates to frontend clients through `GET /api/weather` and `GET /api/weather/{city}`. Central issues the station commands when the weather changes, allowing an irrigation already in progress to finish before blocking. [Central's weather contract](../WM_Central/BUILDING.md#3-weather--alerts-wm_w)

### Check local weather and liveness

`GET /weather/alicante` uses the lowercase city slug associated with an assignment. The GET endpoints accept requests without a body. WM_W replies with JSON and `Cache-Control: no-store`.

```json
{
  "city": "alicante",
  "temperature_c": 12.5,
  "raining": false,
  "restricted": false,
  "observed_at": "2026-11-23T09:00:00Z",
  "fetched_at": "2026-11-23T09:01:04Z",
  "stale": false
}
```

`GET /weather/{city}` returns `200` with the latest saved sample, `404` for an untracked city and `503` while waiting for the first valid reading. The timestamps distinguish when OpenWeather observed the conditions from when WM_W fetched them. The last reading is marked `stale:true` after a failed poll or when the last successful fetch was more than eight seconds ago. The existing restriction stays in effect.

`GET /health` returns `200` with `{"status":"ok"}` when WM_W can answer HTTP requests. Use the weather resource to check reading availability and freshness. The four-second poll happens between WM_W and OpenWeather.
