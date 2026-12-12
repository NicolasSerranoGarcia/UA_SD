# WM_Central — API_Central

`API_Central` is the HTTP/HTTPS REST interface exposed by `WM_Central` (Flask). It handles watering station authentication and per-station symmetric key distribution (validating credentials against `WM_Registry` with an offline SQLite fallback), key revocation, and station monitoring and command dispatch.

## Configuration & Deployment

### Environment Variables

| Variable | Default | Description |
| ----- | ----- | ----- |
| `SERVER_IP` | `0.0.0.0` | Bind IP address for the `WM_Central` NAP TCP socket server. |
| `WS_PORT` | `8080` | TCP listening port for incoming Watering Station (`WM_WS_M`) NAP connections. |
| `WEB_PORT` | `8000` | HTTP listening port for `API_Central` (Flask REST API and built-in Web UI). |
| `KAFKA_IP` | — | Hostname or IP address of the Kafka bootstrap server. |
| `KAFKA_PORT` | — | Port of the Kafka bootstrap server. |
| `DB_DIR` | `./data` | Directory where Central stores `stations.db` (SQLite in WAL mode). |
| `REGISTRY_URL` | `https://registry-web.up.railway.app` | Base HTTPS URL of `WM_Registry` (no trailing slash or path). |
| `REGISTRY_CA_CERT` | `true` | TLS verification for `WM_Registry`: `"true"` (system CAs), `"false"` (disable, local testing only), or path to a `.pem` CA file. |
| `REGISTRY_TIMEOUT` | `5.0` | HTTP request timeout in seconds when querying `WM_Registry`. |

Ensure `requests` and `flask` are listed in `WM_Central/requirements.txt`.

### Deploy on Railway

1. Create a service from this repository with **Root Directory** set to `/WM_Central`.

2. Attach a persistent volume and point `DB_DIR` to its mount path so `stations.db` (stations, cached credential hashes, and active symmetric keys) persists across deploys.

3. Configure `SERVER_IP`, `WS_PORT`, `WEB_PORT`, `KAFKA_IP`, `KAFKA_PORT`, `DB_DIR`, and `REGISTRY_URL=https://registry-web.up.railway.app` in **Variables**.

4. Expose `WEB_PORT` in **Settings → Networking → Public Networking** (Railway terminates public HTTPS on port 443 and forwards traffic to Flask with `X-Forwarded-For` and `X-Forwarded-Proto` headers, handled via `werkzeug.middleware.proxy_fix.ProxyFix`) and expose `WS_PORT` via **TCP Proxy** for NAP connections.

## REST API Contract

All request and response bodies use `application/json` (except `GET /`). Error responses follow a consistent schema:

```json
{
  "error": "Human-readable error description."
}
```

### Endpoint Summary

| Method | Path | Primary Consumer | Description |
| ----- | ----- | ----- | ----- |
| `POST` | `/api/auth` | `WM_WS_M` (Monitor) | Authenticate a station against `WM_Registry` and issue a per-station `AES-256-GCM` symmetric key. |
| `DELETE` | `/api/stations/{station_id}/key` | Central UI / Admin | Revoke a station's symmetric key and set its status to `Out of service`. |
| `GET` | `/api/stations` | Front / Central UI | List all stations with their status, serving operator, and live telemetry. |
| `GET` | `/api/events` | Front / Central UI | Retrieve recent operational and security events. |
| `POST` | `/api/stations/{station_id}/command` | Front / Central UI | Dispatch an operational command (`IRRIGATION`, `BLOCK`, `ACTIVATE`, `STOP`) to a single station via Kafka. |
| `POST` | `/api/command-all` | Front / Central UI | Dispatch an operational command to all eligible stations via Kafka. |
| `GET` | `/` | Browser | Serve the built-in Central Web UI (`static/index.html`). |
| `PUT` | `/api/stations/{station_id}/weather-restriction` | `WM_W` (Weather Office) | Push live weather telemetry, alerts (`< 0 °C` or rain), runtime city updates, and OpenWeather errors (`stale`). |
| `GET` | `/api/weather` | Front / Central UI | Retrieve the latest weather snapshot grouped by city and per station, including any active OpenWeather error. |
| `GET` | `/api/weather/{city}` | Front / Central UI | Retrieve the latest weather reading received for a single city slug. |

### 1. Station Authentication & Key Management

All responses from authentication and key management endpoints include the header `Cache-Control: no-store` to prevent proxies or clients from caching secret keys.

#### `POST /api/auth`

Authenticates a watering station (`WM_WS_M`) using the credential obtained from `WM_Registry` and returns a freshly generated 256-bit symmetric key unique to that station.

**Request Body**

```json
{
  "station_id": 1,
  "credential": "aB3dE5fG7hI9jK1lM3nO5pQ7rS9tU1vW3xY5zA7bC9d"
}
```

| Field | Type | Constraints |
| ----- | ----- | ----- |
| `station_id` | `integer` | Positive 64-bit signed integer (`1` to $2^{63} - 1$, booleans rejected). |
| `credential` | `string` | Non-empty bearer token previously issued by `WM_Registry`. |

**Success Response (`200 OK`)**

```json
{
  "station_id": 1,
  "city": "alicante",
  "algorithm": "AES-256-GCM",
  "symmetric_key": "7f3a9c1e2b4d6081a5c7e9f0123456789abcdef0123456789abcdef012345678",
  "issued_at": "2026-12-12T12:00:00Z"
}
```

| Field | Type | Description |
| ----- | ----- | ----- |
| `station_id` | `integer` | Confirmed ID of the authenticated station. |
| `city` | `string` | Official location returned by `WM_Registry` (or cached during fallback). |
| `algorithm` | `string` | Symmetric cipher agreed for NAP v2.0 and Kafka envelopes (`"AES-256-GCM"`). |
| `symmetric_key` | `string` | 32 random bytes encoded as 64 lowercase hexadecimal characters, unique per station. |
| `issued_at` | `string` | ISO-8601 UTC issuance timestamp (`YYYY-MM-DDTHH:MM:SSZ`). |

**Status Codes**

| HTTP Code | Condition | Central Behavior |
| ----- | ----- | ----- |
| `200 OK` | `WM_Registry` returned `200`, or `WM_Registry` was unreachable and local SQLite cache matched a non-expired credential. | Persists the new `symmetric_key` synchronously, updates `location = city`, caches SHA-256(`credential`) + `expires_at` (on live Registry verification), and logs audit entry. |
| `400 Bad Request` | Malformed JSON, missing/invalid `station_id` or `credential`, or `WM_Registry` returned `400`. | Denies request without issuing a key; logs audit entry. |
| `401 Unauthorized` | `WM_Registry` returned `401` (unregistered, invalid, revoked, or expired), or fallback cache check failed (`INVALID` / `EXPIRED`). | Purges cached credential hash on Registry `401` or cache expiration; denies request and logs source IP. |
| `503 Service Unavailable` | `WM_Registry` is unreachable/`5xx` with no cached entry, TLS verification with `WM_Registry` failed, or Central's SQLite write failed. | Returns controlled error without crashing `WM_Central`. TLS errors **never** trigger local fallback. |

**Verification Flow & Offline Fallback**

1. `WM_Central` **always** queries `WM_Registry` first via `GET {REGISTRY_URL}/api/registry/stations/{station_id}` with header `Authorization: Bearer <credential>`.

2. **Registry `200 OK`:** Central stores the SHA-256 digest of the credential (never the plaintext token) and `expires_at` in SQLite (`station_auth`), generates a new `symmetric_key`, and responds `200 OK`.

3. **Registry `401 Unauthorized`:** Central deletes the cached credential digest for `station_id` (preventing revoked stations from authenticating later during a Registry outage) and responds `401 Unauthorized`.

4. **Registry unreachable (`5xx`, timeout, or network error):** Central checks the local SQLite cache using constant-time digest comparison (`hmac.compare_digest`) and validates `expires_at` against current UTC time:

   * If valid and not expired: issues a fresh `symmetric_key` (preserving the cached digest and `expires_at`) and responds `200 OK`.

   * If expired: purges the cached credential and responds `401 Unauthorized`.

   * If invalid: responds `401 Unauthorized`.

   * If not cached: responds `503 Service Unavailable` (`{"error": "WM_Registry is not responding."}`).

> **Note on `expires_at`:** Offline fallback requires `WM_Registry` to include an ISO-8601 UTC `expires_at` field in its `200 OK` verification response. If `expires_at` is missing or null, Central treats the cached entry as expired during fallback.

**Station Operational Status After Authentication**

* **First-time authentication:** Station is inserted into `stations` with its official `city` and status `Disconnected`. It transitions to `Available` once `WM_WS_M` connects via NAP v2.0 and sends its first encrypted `OK` status frame.

* **Re-authentication after key revocation:** If the station was `Out of service` due to key revocation (`key_revoked = 1`), status resets to `Disconnected` so it can resume service upon NAP reconnection. Stations blocked by weather or operators remain unchanged.

* **Existing station in any other state:** Updates `location = city` and rotates `symmetric_key` without altering its current operational status.

#### `DELETE /api/stations/{station_id}/key`

Revokes the active symmetric key of a station and forces it out of service. The station must re-authenticate through `POST /api/auth` from `WM_WS_M` to obtain a new key.

**Success Response (`200 OK`)**

```json
{
  "station_id": 1,
  "revoked": true,
  "status": "Out of service"
}
```

**Status Codes**

| HTTP Code | Condition |
| ----- | ----- |
| `200 OK` | Symmetric key cleared (`key_revoked = 1`), `operator_serving` cleared, and station set to `Out of service`. |
| `404 Not Found` | `station_id` is invalid or does not exist in `stations`. |
| `503 Service Unavailable` | Failed to persist revocation in SQLite. |

### 2. Station Monitoring & Control

#### `GET /api/stations`

Returns the current operational snapshot of all known stations.

**Success Response (`200 OK`)**

```json
[
  {
    "id": 1,
    "location": "alicante",
    "status": "Watering",
    "operator": 13,
    "flux": 14.2,
    "volume": 28.5
  },
  {
    "id": 2,
    "location": "valencia",
    "status": "Disconnected",
    "operator": null,
    "flux": null,
    "volume": null
  }
]
```

* `operator`, `flux` (L/min, rounded to 1 decimal), and `volume` (L, rounded to 1 decimal) are populated only when `status == "Watering"` (and live telemetry exists for `flux`/`volume`); otherwise they are `null`.

#### `GET /api/events`

Returns the list of recent operational and security events stored in Central's shared state.

**Success Response (`200 OK`)**

```json
[
  "[12:01:05] WS-1 (alicante) authenticated via WM_Registry from 203.0.113.10"
]
```

#### `POST /api/stations/{station_id}/command`

Dispatches an operational command to a single station via the `central-ops` Kafka topic.

**Request Body**

```json
{
  "command": "IRRIGATION",
  "duration": 60
}
```

| Field | Type | Description |
| ----- | ----- | ----- |
| `command` | `string` | One of `"IRRIGATION"`, `"BLOCK"`, `"ACTIVATE"`, `"STOP"`. |
| `duration` | `integer \| null` | Optional (used only for `"IRRIGATION"`). Must be a positive integer (seconds) or `null`/omitted for indefinite irrigation. |

**Allowed Station Status Transitions**

| Command | Allowed Current Station Statuses |
| ----- | ----- |
| `IRRIGATION` | `Available` |
| `BLOCK` | `Available`, `Watering` |
| `ACTIVATE` | `Out of service` |
| `STOP` | `Watering` |

**Responses**

* **`202 Accepted`:** `{"ok": true, "operation_code": 18446744073709551615}`

* **`400 Bad Request`:** Invalid `command` or invalid `duration`.

* **`404 Not Found`:** Station does not exist.

* **`409 Conflict`:** Station's current status does not permit the requested command.

#### `POST /api/command-all`

Dispatches a command to all stations currently in a valid state for that command, skipping ineligible stations.

**Request Body**

Same schema as `POST /api/stations/{station_id}/command`.

**Responses**

* **`202 Accepted`:**

```json
{
  "sent": [1, 4],
  "skipped": [2, 3]
}
```

* **`400 Bad Request`:** Invalid `command` or invalid `duration`.

---

### 3. Weather & Alerts (`WM_W`)

Weather integration uses a **push-only** model (`WM_W` → `API_Central`). `WM_Central` never opens outbound HTTP connections to `WM_W`, so the workflow works identically whether `WM_W` runs on Railway or locally behind NAT (no `WEATHER_URL` variable is required). All weather responses include `Cache-Control: no-store`.

#### `PUT /api/stations/{station_id}/weather-restriction`

Called by `WM_W` to push live weather readings, runtime city changes, adverse weather alerts (temperature `< 0 °C` or rain), alert cancellations, and OpenWeather connectivity failures (`stale: true`).

**Request Headers**
* `Content-Type: application/json`

**Request Body**

```json
{
  "city": "alicante",
  "active": false,
  "restricted": false,
  "temperature_c": 12.5,
  "raining": false,
  "observed_at": "2026-11-23T09:00:00Z",
  "fetched_at": "2026-11-23T09:01:04Z",
  "stale": false
}
```

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `city` | `string` | Yes | Non-empty city name/slug for the station. If the station exists in SQLite, Central updates `stations.location` at runtime without restarting. |
| `active` | `boolean` | Conditional\* | `true` when adverse weather (`< 0 °C` or rain) prohibits irrigation; `false` when weather is favorable. |
| `restricted` | `boolean` | Conditional\* | Alias accepted alongside or instead of `active` (compatible with `WM_W`'s weather payload). |
| `temperature_c` | `number \| null` | No | Current temperature in Celsius (`°C`). |
| `raining` | `boolean \| null` | No | `true` if rain is detected at the station's city. |
| `observed_at` | `string \| null` | No | ISO-8601 UTC timestamp of the OpenWeather observation. |
| `fetched_at` | `string \| null` | No | ISO-8601 UTC timestamp of when `WM_W` fetched the data. |
| `stale` | `boolean` | No | `true` when OpenWeather is unreachable or cached data is stale (`> 8 s`). Defaults to `false`. |
| `error` | `string \| null` | No | Optional error string. When `stale` is `true` and `error` is omitted, Central defaults to `"Unable to access the weather. Connection to OpenWeather not available."`. |

*\*At least one of `active` or `restricted` must be provided on normal updates. If `stale: true` is sent without `active`/`restricted`, Central preserves the station's previous restriction state.*

**Success Response (`200 OK`)**

```json
{
  "station_id": 1,
  "city": "alicante",
  "active": true,
  "action": "BLOCK_NOW",
  "station_registered": true,
  "weather": {
    "station_id": 1,
    "city": "alicante",
    "active": true,
    "restricted": true,
    "temperature_c": -1.5,
    "raining": false,
    "observed_at": "2026-11-23T09:00:00Z",
    "fetched_at": "2026-11-23T09:01:04Z",
    "stale": false,
    "error": null,
    "pending_block": false,
    "blocked_by_weather": true,
    "updated_at": "2026-11-23T09:01:04Z"
  }
}
```

**Status Codes**

| HTTP Code | Condition | Central Behavior |
| --- | --- | --- |
| `200 OK` | Valid payload processed (including idempotent retries or stations not yet registered in SQLite). | Updates in-memory weather state, updates `stations.location` if registered, and dispatches Kafka commands per the transition rules below. Returns `"station_registered": false` and `"action": "NONE"` if the station is not yet in SQLite (preventing `WM_W` retry loops). |
| `400 Bad Request` | Invalid `station_id`, malformed JSON, missing/invalid `city`, or wrong field types. | Rejects the payload without modifying state. |

**Station State Transition Rules (`action`)**

| `action` | Condition | Central Behavior |
| --- | --- | --- |
| `BLOCK_NOW` | Restriction becomes `true` while station is `Available`. | Sets `blocked_by_weather = true` and immediately sends `BLOCK` via Kafka (`central-ops`) to transition the station to `Out of service`. |
| `DEFER_BLOCK` | Restriction becomes `true` while station is `Watering`. | Does **not** interrupt the active watering. Sets `pending_block = true`; once `ws-finish-conf` arrives, Central automatically sends `BLOCK` to move the station to `Out of service`. |
| `ACTIVATE_NOW` | Restriction becomes `false` while station is `Out of service` **and** `blocked_by_weather == true` (and key is not revoked). | Clears `blocked_by_weather` and sends `ACTIVATE` via Kafka (`central-ops`) to restore the station. Stations blocked manually by an operator/Central or with a revoked key are **never** reactivated automatically. |
| `NONE` | Idempotent update, telemetry-only change (temperature/rain/stale), station in `Disconnected`/`Leak`/manually blocked, or unregistered station. | Updates weather telemetry in memory without sending a Kafka command. |

**Enforcement Rules**
* While `active == true`, manual `IRRIGATION` and `ACTIVATE` commands (from `API_Central` or `WM_FO`) are rejected.

---

#### `GET /api/weather`

Returns the latest weather state pushed by `WM_W`, grouped by city slug and per station, plus a top-level `error` field for the Front.

**Success Response (`200 OK`)**

```json
{
  "error": null,
  "cities": {
    "alicante": {
      "city": "alicante",
      "temperature_c": 12.5,
      "raining": false,
      "restricted": false,
      "observed_at": "2026-11-23T09:00:00Z",
      "fetched_at": "2026-11-23T09:01:04Z",
      "stale": false,
      "error": null,
      "updated_at": "2026-11-23T09:01:04Z"
    }
  },
  "stations": [
    {
      "station_id": 1,
      "city": "alicante",
      "active": false,
      "restricted": false,
      "temperature_c": 12.5,
      "raining": false,
      "observed_at": "2026-11-23T09:00:00Z",
      "fetched_at": "2026-11-23T09:01:04Z",
      "stale": false,
      "error": null,
      "pending_block": false,
      "blocked_by_weather": false,
      "updated_at": "2026-11-23T09:01:04Z"
    }
  ]
}
```

* When any station reports `stale: true` (or an explicit `error`), the top-level `"error"` field returns `"Unable to access the weather. Connection to OpenWeather not available."`.

---

#### `GET /api/weather/{city}`

Returns the latest weather reading stored for a specific city slug (case-insensitive).

**Success Response (`200 OK`)**

```json
{
  "city": "alicante",
  "temperature_c": 12.5,
  "raining": false,
  "restricted": false,
  "observed_at": "2026-11-23T09:00:00Z",
  "fetched_at": "2026-11-23T09:01:04Z",
  "stale": false,
  "error": null,
  "updated_at": "2026-11-23T09:01:04Z"
}
```

**Status Codes**

| HTTP Code | Condition |
| --- | --- |
| `200 OK` | Latest weather reading found for `{city}`. |
| `404 Not Found` | No weather data has been pushed by `WM_W` for `{city}` yet. |

## Security & Audit Logging

* **No secrets in code or logs:** Symmetric keys are generated at runtime using `secrets.token_hex(32)` and stored exclusively in SQLite. Neither `credential` nor `symmetric_key` is ever printed to stdout or audit logs.

* **Structured JSON Audit Log (`wm_central.audit`):** Every authentication and key-revocation attempt emits a single-line JSON object to standard output:

```json
{
  "timestamp": "2026-12-12T12:00:00Z",
  "source_ip": "203.0.113.10",
  "action": "auth",
  "station_id": 1,
  "status": 200,
  "result": "ok_registry"
}
```

  Common `result` values: `ok_registry`, `ok_fallback`, `denied_registry`, `denied_fallback_expired`, `denied_fallback_invalid`, `bad_request`, `tls_error`, `registry_unavailable`, `revoked`, `not_found`.

* **Downstream Encryption:** The issued `symmetric_key` is used with `AES-256-GCM` (`AAD = str(station_id)` in UTF-8) across NAP v2.0 TCP frames and encrypted Kafka topics (`ws-telemetry`, `ws-start-conf`, `ws-finish-conf`, `central-ops`).