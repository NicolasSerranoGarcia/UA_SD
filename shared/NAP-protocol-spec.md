# NAP Protocol Specification — Version 1.0

For stations authenticated through `POST /api/auth`, see [NAP 2.0](NAP-protocol-v2.md).

## About

This protocol is intended for use between Central and Monitor to authenticate watering stations and send status of them.

## General Message Format

```text
NAP#<protocol-version>#<ack-code>#<NAP-PC>[#fields]#<LRC>#FIN
```

| Component | Description |
| --- | --- |
|`NAP`|Name of the protocol. It is used as message initiator|
| `<protocol-version>` | Version of the NAP protocol used by the message. |
| `<ack-code>` | Unique code shared by a request and its response. For example, a response to an activation request with `<ack-code>` equal to `4` must also use `4`. |
| `<NAP-PC>` | Protocol code identifying the message type. |
| `[#fields]` | Optional, message-specific fields. |
|`<LRC>` | Longitudinal Redundancy Check. |
| `FIN` | Message terminator. |

---

## Protocol Codes (NAP-PC)

| Code | Message Type |
| --- | --- |
| `0` | Registration |
| `1` | Activation |
| `2` | Status |
| `3` | ACK (success response) |
| `4` | NACK (error response) |

---

## Requests

### Registration

The monitor sends a registration request to the central server so that the server
can register the station in its database.

```text
NAP#<protocol-version>#<ack-code>#0#<station-id>#<location>#<LRC>#FIN
```

| Field | Description |
| --- | --- |
| `<station-id>` | Station identifier. |
| `<location>` | A consecutive sequence of characters that does not contain `#`. |

<br>

### Activation

```text
NAP#<protocol-version>#<ack-code>#1#<station-id>#<LRC>#FIN
```

| Field | Description |
| --- | --- |
| `<station-id>` | Station identifier. |

<br>

### Status

```text
NAP#<protocol-version>#<ack-code>#2#<station_id>#<status>#<LRC>#FIN
```

| Field | Description |
| --- | --- |
| `<station-id>` | Station identifier. |
| `<status>` | Status of the station. It can be: "OK" if the station is available or "KO" if there has been a leak.|

<br>

## Responses

### ACK: Success Response

If the request is fulfilled successfully, the server responds with the following
message:

```text
NAP#<protocol-version>#<ack-code>#3#<station_id>#<LRC>#FIN
```

The `<ack-code>` matches the code in the corresponding request.
The `<station_id>` is the station which the ack is directed to.

<br>

### NACK: Error Response

If an error occurs, the server sends the client the following message with the
appropriate [NACK error code](#nack-error-codes):

```text
NAP#<protocol-version>#<ack-code>#4#<error-code>#<station_id>#<LRC>#FIN
```
The `<station_id>` is the station which the nack is directed to.<br>
In this message, an `<ack_code> = 0` means that the central could not find the `NAP` initiator and was unable to parse the frame

<br>

### NACK Error Codes

| Code | Error | Description |
| --- | --- | --- |
| `0` | Syntax error | The message could not be parsed. |
| `1` | Station ID already exists | The station is already registered in the database. |
| `2` | Unknown station requested activation | The given station is not registered but has requested activation |
| `3` | Unknown NAP-PC | The NAP Protocol Code is a not known type |

<br>

# NAP Protocol Specification — Version 2.0

## About

This protocol is intended for use over TCP sockets between **WM_Central** and **WM_WS_M (Monitor)** to report the operational status of watering stations (`OK` / `KO`) and acknowledge those reports.

### Breaking Changes from Version 1.0

* **Registration (`NAP-PC = 0`) removed:** Station registration and deregistration are now handled via the `WM_Registry` REST API over HTTPS.
* **Activation / Authentication (`NAP-PC = 1`) removed:** Station authentication and symmetric key distribution are now handled via the `API_Central` REST API over HTTPS.
* **Symmetric encryption added:** All NAP v2.0 frames are encrypted with **AES-256-GCM** using the per-station symmetric key obtained during REST authentication, and transmitted over TCP inside a newline-delimited JSON envelope.

---

## Transport Layer & Encryption Envelope

Because NAP v2.0 runs over a continuous TCP byte stream and encrypts the inner `NAP#...#FIN` delimiters, every message on the wire MUST be serialized as a **single-line JSON object** (no unescaped newline characters inside) terminated by a line feed (`\n`, `0x0A`).

### Cryptographic Parameters

| Parameter | Specification |
| --- | --- |
| Algorithm | `AES-256-GCM` |
| Symmetric key | 32 bytes (64 hex chars), unique per station, issued by `API_Central` |
| `nonce` | 12 random bytes (24 hex chars), generated freshly for **every** message (never reused with the same key) |
| `ciphertext` | Hex-encoded encrypted UTF-8 bytes of the plaintext NAP v2.0 frame |
| `tag` | 16-byte GCM authentication tag (32 hex chars) |
| AAD (Additional Authenticated Data) | UTF-8 bytes of `str(station_id)` (e.g., `"1"` -> `0x31`) |

### Wire Format (Monitor → Central and Central → Monitor)

```json
{"station_id":"<station_id>",
 "nonce":"<nonce>",
 "ciphertext":"<ciphertext>",
 "tag":"<tag>"}\n
