# UA-SD
This repository contains all the resources related to Practice 2 of Distributed Systems.

## Shared protocols

### NAP protocol (v2.0)

This protocol is used over TCP sockets between `WM_Central` and `WM_WS_M` (Monitor) to report watering station status (`OK` / `KO`) and exchange acknowledgements (`ACK` / `NACK`). Station registration is handled via `WM_Registry` (HTTPS REST), while authentication and per-station symmetric key distribution are handled via `API_Central` (HTTPS REST). All NAP v2.0 frames travel encrypted with **AES-256-GCM** inside the newline-delimited JSON envelope described below.

See the [NAP 2.0 specification](shared/NAP-protocol-v2.md) for wire formats and error codes.

<br>

## Kafka

This section explains the structure, encryption policy, and distribution of the topics created in Kafka along with the JSON schemas used in each topic.

<img width="1000" height="1553" alt="image" src="https://github.com/user-attachments/assets/38edbe07-ba91-4fa7-9531-11264d445091" />



### Topic Overview

| Topic | Producer | Consumer(s) | Encryption | Partition Key |
| --- | --- | --- | --- | --- |
| `ws-telemetry` | Watering Station | Central | **AES-256-GCM** | — *(Central reads all partitions)* |
| `fo-telemetry` | Central | Field Operators | Plaintext | `operator_id` |
| `fo-req` | Field Operator | Central | Plaintext | — |
| `central-notis` | Central | Field Operators | Plaintext | `operator_id` |
| `ws-finish-conf` | Watering Station | Central | **AES-256-GCM** | — |
| `central-ops` | Central | Watering Station | **AES-256-GCM** | `station_id` |
| `ws-start-conf` | Watering Station | Central | **AES-256-GCM** | — |

---

### Message Encryption (WS ↔ Central)

All Kafka topics exchanged between `WM_Central` and Watering Stations (`ws-telemetry`, `ws-finish-conf`, `central-ops`, and `ws-start-conf`) are encrypted using **AES-256-GCM** with a unique per-station symmetric key issued by `API_Central` during authentication. Topics involving Field Operators (`fo-telemetry`, `fo-req`, and `central-notis`) remain in plaintext.

To allow `WM_Central` to identify which station's symmetric key to use when consuming from multi-station topics (and to detect tampering or revoked keys), every encrypted message is wrapped in the following JSON envelope:

```json
{
  "station_id": 1,
  "nonce": "a3f19c04e2b87d651094ab2c",
  "ciphertext": "8f21e4...a09c",
  "tag": "d4e5f6a7b8c90123456789abcdef0123"
}
```

| Field | Format | Description |
| --- | --- | --- |
| `station_id` | `integer` | Station identifier in cleartext so Central can look up the corresponding symmetric key. Bound to the ciphertext via GCM AAD. |
| `nonce` | `string` (24 hex chars) | 12 random bytes freshly generated for every message (never reused with the same key). |
| `ciphertext` | `string` (hex) | Encrypted UTF-8 bytes of the inner JSON payload. |
| `tag` | `string` (32 hex chars) | 16-byte AES-GCM authentication tag verifying integrity and authenticity. |

* **Algorithm:** `AES-256-GCM`
* **Symmetric Key:** 32 random bytes encoded as 64 hexadecimal characters, unique per station.
* **AAD (Additional Authenticated Data):** UTF-8 bytes of `str(station_id)` (e.g., `"1"`).

> **Note:** For all encrypted topics below, the JSON shown corresponds to the **decrypted inner payload** carried inside `ciphertext`.

---
<br>

### ws-telemetry *(Encrypted — AES-256-GCM)*

This topic is used by the watering station engine to send encrypted irrigation measurements (flow rate) to the Central system. Central consumes from all partitions, decrypts each message using the station's symmetric key, updates its internal state, and republishes the plaintext telemetry to `fo-telemetry` for Field Operators.

| `Producer` | `Consumer` | `Encryption` |
|---|---|---|
| Watering Station | Central | AES-256-GCM envelope |

<br>

The decrypted inner JSON structure used in this topic is the following:
```json
{
  "station_id": "<integer: ID of the station sending the data>",
  "flux_l_min": "<number: Irrigation flow rate in liters per minute>",
  "operator_id": "<integer|null: ID of the operator who started irrigation; null if irrigation was not started by any>"
}
```

---
<br>

### fo-telemetry *(Plaintext)*

This topic is used by Central to forward decrypted irrigation telemetry to Field Operators without requiring encryption on `WM_FO`. It operates using key-based hashing for field operators: given our assumption of 1,500 field operators, each partition handles messages for 500 of them (if an irrigation request originates from one of these operators, the message is routed to the corresponding partition; otherwise, it is assigned to any partition).

| `Producer` | `Consumers` | `Encryption` |
|---|---|---|
| Central | Field Operators | None (Plaintext) |

<br>

The JSON structure used in this topic is the following:
```json
{
  "station_id": "<integer: ID of the station sending the data>",
  "flux_l_min": "<number: Irrigation flow rate in liters per minute>",
  "operator_id": "<integer|null: ID of the operator who started irrigation; null if irrigation was not started by any>"
}
```

`"operator_id"` → Key used for partition routing for field operators.

---
<br>

### fo-req *(Plaintext)*

This topic is the one the operators use to send operation commands to the central — such as start an irrigation, block a station or activate a station.

| `Producer` | `Consumer` | `Encryption` |
|---|---|---|
| Field Operator | Central | None (Plaintext) |

<br>

The JSON structure used in this topic is the following:
```json
{
  "operator_id": "<integer: Operator ID>",
  "station_id": "<integer: ID of the target station>",
  "command_type": "<string: Command type>",
  "operation_code": "<integer: Unique operation ID>",
  "duration": "<integer|null: Irrigation duration. Optional; null for indefinite irrigation>"
}
```

`"command_type"` can be one of the following values:
- `"IRRIGATION"` → Start irrigation.
- `"BLOCK"` → Block a station. (`"duration"` is ignored.) If the station is irrigating, it stops and enters state `Out of service`.
- `"ACTIVATE"` → Unblock a station. (`"duration"` is ignored.)
- `"STOP"` → Stops the irrigation of a station, and the station enters state `Available`.
- `"GET-STATIONS"` → Request the list of available stations from the Central system. (`"duration"` is ignored.)

---
<br>

### central-notis *(Plaintext)*

This topic is used by the central to send notifications to the field operators, such as operation confirmations or station status updates. It operates using key-based hashing for the field operators. Given our assumption of 1,500 field operators, each partition handles messages for 500 of them.

| `Producer` | `Consumer` | `Encryption` |
|---|---|---|
| Central | Field Operator | None (Plaintext) |

<br>

The JSON structure used in this topic is the following:
```json
{
  "operator_id": "<integer: ID of the operator the message is addressed to>",
  "type": "<string: Message type>",
  "operation_code": "<integer|null: ID of the confirmed or rejected operation; null if the message is not a response>",
  "status": "<string: OK if the operation was successful, KO if not>",
  "message": "<string: Message for the 'ALERT' and 'INFO' types>",
  "reason": "<string: Reason for KO response for 'RESPONSE' type | Alert for 'ALERT' type>",
  "stations": "<array|null: List of requested stations (only for GET-STATIONS)>",
  "summary": "<tuple|null: Summary data for an irrigation session>"
}
```

`"operator_id"` → Key used for partition routing.

`"type"` can be one of the following:
- `"RESPONSE"` → Used for responses or command confirmations. (`"summary"` is ignored.)
- `"SUMMARY"` → Used for summary data. (`"stations"` is ignored.)
- `"ALERT"` → Used for unexpected notifications. For example, if the station the operator is serving has a leak.
- `"INFO"` → Used to notify the FO about operation progress.

`"reason"`:
- If `"type"` == `"RESPONSE"` → explicative message of the KO response.
- If `"type"` == `"ALERT"` → `"DISCONNECTED"`: the station the FO was serving lost connection with central; `"LEAK"`: the station the FO was serving had a leak; `"BLOCK"`: the central or another FO blocked the station FO was serving; `"STOP"`: the central or another FO stopped the station FO was serving.

`"stations"` → list of tuples with the form (`<station_id>`, `<location>`, `<status>`)<br>
`"summary"` → tuple with the form (`<station_id>`, `<total_time (mins)>`, `<total_liters (L)>`)

---
<br>

### ws-finish-conf *(Encrypted — AES-256-GCM)*

This topic is used by the stations to send confirmation to the central unit that irrigation has finished. The message also contains a summary of the irrigation data.

| `Producer` | `Consumer` | `Encryption` |
|---|---|---|
| Watering Station | Central | AES-256-GCM envelope |

<br>

The decrypted inner JSON structure used in this topic is the following:
```json
{
  "station_id": "<integer: ID of the station sending the data>",
  "status": "FINISHED",
  "total_liters": "<number: Total liters of water used (L)>",
  "total_time": "<number: Total irrigation time (min)>",
  "operator_id": "<integer|null: ID of the operator who started irrigation; null if irrigation was not started by any>"
}
```

---
<br>

### central-ops *(Encrypted — AES-256-GCM)*

This topic is used by the central unit to send operational commands, such as locking a station or starting irrigation for a station, provided that the station is available. These commands can be sent by the central unit or by a field operator via central. It operates using key-based hashing: given our assumption of 2,000 stations, each partition handles messages for 500 of them.

| `Producer` | `Consumer` | `Encryption` |
|---|---|---|
| Central | Watering Station | AES-256-GCM envelope |

<br>

The decrypted inner JSON structure used in this topic is the following:
```json
{
  "operator_id": "<integer|null: ID of the operator sending the operation; null if sent by the Central system>",
  "station_id": "<integer: ID of the target station>",
  "type": "<string: Operation type>",
  "operation_code": "<integer: Unique operation ID>",
  "duration": "<integer|null: Irrigation duration; null to continue until irrigation is manually stopped>"
}
```

`"station_id"` → Key used for partition routing.

`"type"` can be one of the following:
- `"IRRIGATION"` → Start irrigation.
- `"BLOCK"` → Block a station. (`"duration"` is ignored.) If the station is irrigating, it stops and enters state `Out of service`.
- `"ACTIVATE"` → Unblock a station. (`"duration"` is ignored.)
- `"STOP"` → Stops the irrigation of a station, and the station enters state `Available`.

---
<br>

### ws-start-conf *(Encrypted — AES-256-GCM)*

This topic is used by the stations to send confirmation or rejection of each operation previously sent by the central unit. Via this topic, the station confirms to the central unit all operations received — whether they were initiated by the central unit itself or by a field operator.

| `Producer` | `Consumer` | `Encryption` |
|---|---|---|
| Watering Station | Central | AES-256-GCM envelope |

<br>

The decrypted inner JSON structure used in this topic is the following:
```json
{
  "station_id": "<integer: ID of the station sending the confirmation>",
  "operation_code": "<integer|null: ID of the confirmed or rejected operation; optional for station-initiated irrigation>",
  "status": "<string: OK or KO>",
  "reason": "<string|null: Reason for the KO response>"
}
```

For station-initiated irrigation, `operation_code` may be omitted or `null`; Central assigns the operation code internally. Confirmations of operations sent by Central must include the original integer `operation_code`.

<br>

## Front deployment

Build the Front service from the `/Front` directory on Railway. Set
`API_CENTRAL_URL` to the base URL of `API_Central` that browsers can reach,
and use `/health` for the HTTP health check. Front serves its dashboard on
port `3000` by default and also accepts `FRONT_PORT` or `PORT`. The browser
loads this configuration from `/config.json` and reads the station, weather,
operator and event data from Central.

For a local run with Central available on port `8000`, install the dependencies
in your Python environment and start Front from the repository root.

```sh
python -m pip install -r Front/requirements.txt
API_CENTRAL_URL=http://127.0.0.1:8000 python Front/app.py
```

Open `http://127.0.0.1:3000/` to view the dashboard.

## Audit Logging

`WM_Central` includes a centralized, thread-safe audit logging subsystem (`WM_Central/modules/utils/AuditManager.py`) that records security and operational events across all Central modules (`API_Central`, `NAP`, `Kafka`, `DBManager`, and `WM_Central`).

### Architecture & Storage

* **Format — JSON Lines (`.jsonl`):** Every audit event is serialized as a single-line, compact UTF-8 JSON object appended to `logs.jsonl`. Using JSON Lines avoids rewriting or locking a monolithic JSON array across concurrent Flask, NAP TCP, SQLite writer, and Kafka consumer threads, and prevents file corruption on abrupt restarts.
* **Persistence & Rotation:** Logs are stored in the persistent volume at `${DB_DIR}/logs.jsonl` (default: `./data/logs.jsonl`, overridable via `AUDIT_LOG_FILE`) using Python's thread-safe `RotatingFileHandler` (5 MB per file, up to 3 rotated backup files).
* **Dual Output:** By default (`AUDIT_TO_STDOUT=true`), every audit line is also mirrored to standard output so events can be inspected live in Railway **Deploy Logs** or `docker logs`.
* **Secret Redaction & Fault Isolation:** Sensitive keys (`credential`, `symmetric_key`, `key`, `key_hex`, `token`, `authorization`, `password`, `secret`) are automatically redacted to `"[REDACTED]"` before serialization. I/O or serialization errors are caught internally so audit failures never disrupt operational threads.
* **Noise Reduction:** High-frequency, non-state-changing traffic—such as per-second `ws-telemetry` samples, `GET-STATIONS` queries, routine SQLite reads/writes, and unchanged periodic weather updates from `WM_W`—is excluded. Communication/decryption errors (`comm_error`) and OpenWeather outages (`weather_unavailable`) are deduplicated so only state transitions and recoveries are recorded.

### Origin Resolution (`source`)

* **Watering Stations (`WS-<id>`) over REST & NAP:** Captured directly from the HTTP request behind Railway's reverse proxy (`ProxyFix` resolving `X-Forwarded-For`) or from the TCP socket peer address (`addr[0]`).
* **Watering Stations over Kafka:** `AuditManager` caches the latest known IP for each station in memory whenever it authenticates via `POST /api/auth` or connects over NAP, and attaches that IP to Kafka events (`ws-start-conf`, `ws-finish-conf`, decryption errors). If no IP has been cached yet, it falls back to `"kafka"`.
* **Field Operators (`FO-<id>`):** Recorded with their `operator_id` and `"kafka"` as `source`. Because operators communicate exclusively through the Kafka broker from containerized environments behind NAT, `WM_Central` never establishes a direct socket with `WM_FO` and only the broker connection is visible.
* **Weather Service (`WM_W`) & Central:** `WM_W` push requests record their real HTTP client IP via `ProxyFix`; internal automated actions (such as deferred weather blocks, SQLite errors, and startup/shutdown) use `"local"`.

---

### Log Entry Schema

Each line in `logs.jsonl` follows a uniform JSON schema:

```json
{
  "timestamp": "2026-12-13T10:15:30Z",
  "actor": "WS-1",
  "source": "203.0.113.10",
  "module": "API_Central",
  "action": "auth",
  "result": "ok_registry",
  "description": "Station WS-1 authenticated via WM_Registry",
  "station_id": 1,
  "details": {
    "http_status": 200,
    "city": "alicante"
  }
}
```

| Field | Type | Required | Description |
| --- | --- | --- | --- |
| `timestamp` | `string` | Yes | UTC event timestamp in ISO-8601 format (`YYYY-MM-DDTHH:MM:SSZ`). |
| `actor` | `string` | Yes | Entity originating the event (`WS-<id>`, `FO-<id>`, `WM_W`, `CENTRAL`, `WS-UNKNOWN`, `FO-UNKNOWN`, or `UNKNOWN`). |
| `source` | `string` | Yes | Event origin: client IP address, `"kafka"`, `"local"`, or `"unknown"`. |
| `module` | `string` | Yes | Central component generating the log (`API_Central`, `NAP`, `Kafka`, `DBManager`, or `WM_Central`). |
| `action` | `string` | Yes | Normalized event category (see catalog below). |
| `result` | `string` | Yes | Short outcome code (e.g., `OK`, `DENIED`, `ERROR`, `SENT`, `NACK`, `ok_registry`, `ok_fallback`). |
| `description` | `string` | Yes | Human-readable summary of the event. |
| `station_id` | `integer` | No | Affected Watering Station ID (omitted if not applicable). |
| `operator_id` | `integer` | No | Affected Field Operator ID (omitted if not applicable). |
| `details` | `object` | No | Structured event metadata (HTTP status, city, temperature, command, operation code, irrigation summary, database operation, error reason, etc.). |

#### Example Entries

```json
{"timestamp":"2026-12-13T10:16:02Z","actor":"WS-1","source":"203.0.113.10","module":"NAP","action":"ws_connect","result":"OK","description":"Station WS-1 connected via NAP","station_id":1,"details":{"previous_status":"Disconnected","new_status":"Available"}}
{"timestamp":"2026-12-13T10:17:15Z","actor":"FO-13","source":"kafka","module":"WM_Central","action":"fo_command","result":"SENT","description":"FO-13 requested IRRIGATION on WS-1","station_id":1,"operator_id":13,"details":{"command":"IRRIGATION","operation_code":1001,"duration":60}}
{"timestamp":"2026-12-13T10:18:20Z","actor":"WM_W","source":"198.51.100.25","module":"API_Central","action":"weather_alert","result":"BLOCK_DEFERRED","description":"Adverse weather alert for WS-1 (alicante): BLOCK deferred until watering finishes","station_id":1,"details":{"city":"alicante","temperature_c":-1.5,"raining":false,"deferred":true}}
{"timestamp":"2026-12-13T10:19:05Z","actor":"WS-1","source":"203.0.113.10","module":"Kafka","action":"comm_error","result":"ERROR","description":"Unable to connect to WS 1. Unintelligible messages.","station_id":1}
```

---

### Audited Events Catalog

| Category | `action` | Module(s) | Typical `result` Values |
| --- | --- | --- | --- |
| Authentication & Keys | `auth` | `API_Central` | `ok_registry`, `ok_fallback`, `denied_registry`, `denied_fallback_expired`, `denied_fallback_invalid`, `bad_request`, `tls_error`, `registry_unavailable`, `db_error` |
| Authentication & Keys | `key_revoke` | `API_Central` | `revoked`, `not_found`, `db_error` |
| Connectivity & Health | `ws_connect`, `ws_disconnect` | `NAP` | `OK`, `DISCONNECTED` |
| Connectivity & Health | `leak_detected`, `leak_recovered` | `NAP` | `OK` |
| Connectivity & Health | `nap_protocol_error` | `NAP` | `NACK` |
| Commands & Irrigation | `central_command`, `fo_command` | `API_Central`, `WM_Central` | `SENT`, `DENIED`, `SKIPPED`, `ERROR` |
| Commands & Irrigation | `command_result` | `WM_Central` | `OK`, `KO`, `ERROR` |
| Commands & Irrigation | `irrigation_started`, `irrigation_finished` | `WM_Central` | `OK`, `ERROR` |
| Weather (`WM_W`) | `weather_alert`, `weather_clear` | `API_Central`, `WM_Central` | `BLOCK_SENT`, `BLOCK_DEFERRED`, `BLOCK_FAILED`, `ACTIVATE_SENT`, `ACTIVATE_SKIPPED` |
| Weather (`WM_W`) | `weather_city_change`, `weather_unavailable`, `weather_restored`, `weather_bad_request` | `API_Central` | `OK`, `ERROR`, `bad_request` |
| Security & System | `comm_error`, `comm_restored` | `NAP`, `Kafka` | `ERROR`, `OK` |
| Security & System | `kafka_error` | `Kafka` | `ERROR` |
| Security & System | `db_error` | `DBManager` | `ERROR` |
| Security & System | `system_lifecycle` | `WM_Central` | `STARTED`, `STOPPED` |

---

### Configuration & Inspection

| Environment Variable | Default | Description |
| --- | --- | --- |
| `DB_DIR` | `./data` | Persistent volume directory where `stations.db` and `logs.jsonl` are stored. |
| `AUDIT_LOG_FILE` | `${DB_DIR}/logs.jsonl` | Optional explicit path override for the audit log file. |
| `AUDIT_TO_STDOUT` | `true` | Mirrors JSONL audit entries to stdout (`true` / `false`). |

**Inspecting the audit log:**

```bash
# Local Docker container
docker exec <wm_central_container> tail -f /app/data/logs.jsonl

# Railway deployment (via Railway CLI)
railway ssh -- cat /app/data/logs.jsonl

# Filter entries for a specific station or action using jq
jq 'select(.station_id == 1)' ./data/logs.jsonl
jq 'select(.action == "auth" or .action == "comm_error")' ./data/logs.jsonl
```

## Documentation

- [Release 2 report](docs/report/WaterManagement-report-release-2.pdf)
- [Release 1 report](docs/report/WaterManagement-report.pdf)
- [Implementation roadmap](docs/roadmap/implementation-roadmap.pdf)
- [Visual roadmap](docs/roadmap/visual-roadmap.pdf)
