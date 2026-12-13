# Building and running WM_W

WM_W polls OpenWeather for each tracked city every four seconds, serves the latest readings over HTTP, and notifies Central about weather restrictions. Use `--check-config` to validate settings before starting the service.

## Local and lab machines

Copy `WM_W/env.example` to `WM_W/.env` and fill in `OPENWEATHER_API_KEY` locally, or bring your existing `.env` to the lab. Compose reads this file directly. `CENTRAL_API_URL` can use the example value for the offline configuration check. Git and the Docker build context exclude `.env` and `config/cities.json`.

From the repository root, run:

```sh
test -f WM_W/config/cities.json || cp WM_W/config/cities.example.json WM_W/config/cities.json
docker compose -f WM_W/compose.yaml -p wm-weather run --rm --build weather --check-config
docker compose -f WM_W/compose.yaml -p wm-weather run --rm --service-ports weather
```

From another terminal, query the running service:

```sh
curl http://localhost:8080/health
curl http://localhost:8080/weather/alicante
```

Use one WM_W container on Lab PC 1 for the evaluation.
The host port defaults to `8080`. Set `WM_W_HOST_PORT` in `.env` if that port is in use.

To launch an independent container without Compose, use the same local environment file.

```sh
docker build -t wm-weather WM_W
docker run --rm --env-file WM_W/.env -p 8080:8080 \
  --mount "type=bind,source=$(pwd)/WM_W/config,target=/etc/wm-w,readonly" \
  wm-weather
```

The direct Docker example assumes `WM_W_PORT=8080`. Use the actual container port on the right side of `-p` if you change it.

## Native build

Use CMake 3.21 or newer, a C++23 compiler, Boost 1.83 or newer with Program_options, URL, JSON and Beast headers, and libcurl 7.85 or newer. The test build also needs Python 3. Run these commands from the repository root.

```sh
cmake -S WM_W -B WM_W/build -DBUILD_TESTING=ON
cmake --build WM_W/build
ctest --test-dir WM_W/build --output-on-failure
```

| Command-line option       | Environment variable    | Purpose                                                                               |
| ------------------------- | ----------------------- | ------------------------------------------------------------------------------------- |
|                           | `OPENWEATHER_API_KEY` | Required in the process environment.                                                  |
| `--central-api-url`     | `CENTRAL_API_URL`     | Required HTTP(S) base URL.                                                            |
| `--openweather-api-url` |                         | Defaults to OpenWeather HTTPS. Accepts HTTP on `127.0.0.1` for a local mock.        |
| `--port`                | `WM_W_PORT`           | Weather HTTP port. Defaults to `8080`.                                              |
| `--config-file`         | `WM_W_CONFIG_FILE`    | City JSON file. Defaults to `config/cities.json` relative to the working directory. |

Command-line options take precedence over the environment. Run `./build/WM_W --help` from `WM_W/` to see all the flags. With the required settings supplied, run `./build/WM_W` to start, or add `--check-config` to validate settings offline.

The city file defines lowercase city slugs, their OpenWeather coordinates, and an optional mapping from station IDs to those slugs. In Docker, `ENV WM_W_CONFIG_FILE=/etc/wm-w/cities.json` points at the file in the mounted `WM_W/config` directory. The Docker `ENTRYPOINT` runs WM_W directly and passes it any arguments you put after the image name or Compose service name. For example, to check the shipped example file without copying it first, run:

```sh
docker compose -f WM_W/compose.yaml -p wm-weather run --rm --build weather \
  --check-config --config-file /etc/wm-w/cities.example.json
```

## Weather data and alerts

Edit the city configuration to add cities, change coordinates, or reassign a station. WM_W reads it on each polling cycle. If an edit is incomplete or invalid, WM_W keeps using the last valid configuration. Keep existing station IDs when reassigning a station so its prior restriction stays in effect until WM_W has a reading for the new city.

Open `/` to see each station's assigned city, latest reading and weather restriction. Set
`WM_W_EDITOR_TOKEN` to enable editing with a private token. The editor assigns an
existing city to an existing station and needs a writable configuration directory.
The lab Compose mount is read-only by default. Change it to read-write if you want to
edit cities from the local panel.

## Railway

- Select branch `feature/wm_w` and set the service root directory to `/WM_W` to use its Dockerfile.
- Set `OPENWEATHER_API_KEY`, `CENTRAL_API_URL` and, for editing, a private random `WM_W_EDITOR_TOKEN`.
  The service uses Railway's `PORT` when `WM_W_PORT` is unset.
- Mount a volume at `/etc/wm-w`. The container seeds `cities.json` from the example when the file is absent.
  Update the initial city and station list in that file to match the demo.
- Set the healthcheck to `/health` and use the service's HTTPS domain to open the panel.

## REST connections

| Direction            | Destination and port (TCP)                              | Method  | Resource                                              |
| -------------------- | ------------------------------------------------------- | ------- | ----------------------------------------------------- |
| WM_W → OpenWeather  | `https://api.openweathermap.org`, HTTPS `443`       | `GET` | `/data/2.5/weather`                                 |
| WM_W → API_Central  | `CENTRAL_API_URL`, usually HTTPS `443` in the cloud | `PUT` | `/api/stations/{id}/weather-restriction` |
| Local client → WM_W | Lab host, HTTP `8080` by default                      | `GET` | `/weather/{city}`                                   |
| Local client → WM_W | Lab host, HTTP `8080` by default                      | `GET` | `/health`                                           |
| Browser → WM_W | Same origin as the panel | `GET` | `/api/dashboard` |
| Browser → WM_W | Same origin as the panel | `PUT` | `/api/stations/{id}/city` |

`CENTRAL_API_URL` is the base address before `/api/stations/...`. An explicit port in that URL takes precedence. Without one, HTTPS uses `443` and HTTP uses `80`. [Central&#39;s local Flask server](../WM_Central/WM_Central.py) defaults to `WEB_PORT=8000`. If both modules run natively on the same PC, WM_W can use `http://localhost:8000`. In a container, use a Central hostname reachable from that container.

For local checks, `WM_W_PORT` sets the port inside the container and `WM_W_HOST_PORT` sets the port published on the lab PC by Compose. Both default to `8080`. WM_W sends readings and restrictions to Central from either deployment.

### WM_W polls OpenWeather

Every four seconds, WM_W sends a GET request for each distinct tracked city. The query uses `lat` and `lon` from the city file, `units=metric` for Celsius, and `appid` from `OPENWEATHER_API_KEY`. WM_W uses `main.temp`, `weather[].id` and `dt` from a successful response. [OpenWeather Current Weather API](https://openweathermap.org/api/current)

### WM_W sends a restriction to Central

`PUT /api/stations/{id}/weather-restriction` uses the numeric station ID from the city configuration. The request body is JSON with the reading and the effective restriction.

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

`GET /weather/alicante` uses the lowercase city slug from the city configuration. Neither GET endpoint needs a request body. WM_W replies with JSON and `Cache-Control: no-store`.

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
