# UA-SD
This repository contains all the resources related to Practice 2 of Distributed Systems.

## Shared protocols

### NAP protocol (v2.0)

This protocol is used over TCP sockets between `WM_Central` and `WM_WS_M` (Monitor) to report watering station status (`OK` / `KO`) and exchange acknowledgements (`ACK` / `NACK`). Station registration is handled via `WM_Registry` (HTTPS REST), while authentication and per-station symmetric key distribution are handled via `API_Central` (HTTPS REST). All NAP v2.0 frames travel encrypted with **AES-256-GCM** inside the newline-delimited JSON envelope described below.

The full specification for the protocol can be found [here](shared/NAP-protocol-spec.md).

![](shared/NAP-flow-diagram.png)

<br>

## Kafka

This section explains the structure, encryption policy, and distribution of the topics created in Kafka along with the JSON schemas used in each topic.

<img width="968" height="1393" alt="image" src="https://github.com/user-attachments/assets/c24fe36d-59be-4d74-a03a-85c1377df250" />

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

## Documentation

- [Report](docs/report/WaterManagement-report.pdf)
- [Implementation roadmap](docs/roadmap/implementation-roadmap.pdf)
- [Visual roadmap](docs/roadmap/visual-roadmap.pdf)
