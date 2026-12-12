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

```text
{"station_id":1,"nonce":"a3f19c04e2b87d651094ab2c","ciphertext":"8f21e4...a09c","tag":"d4e5f6a7b8c90123456789abcdef0123"}\n
```

In the example, `...` abbreviates the ciphertext and `\n` represents one
actual line-feed byte after the JSON object.

| Field | Type | Description |
| --- | --- | --- |
| `station_id` | integer | Station identifier in cleartext. Allows `WM_Central` to look up the station's symmetric key and is bound to the ciphertext via GCM AAD. |
| `nonce` | string (hex) | 12-byte random IV/nonce unique to this message. |
| `ciphertext` | string (hex) | Encrypted plaintext NAP v2.0 frame. |
| `tag` | string (hex) | 16-byte AES-GCM authentication tag. |

> **Note on Central → Monitor responses (`ACK` / `NACK`):** Even though the Monitor only communicates with a single Central and already knows its own symmetric key, responses use the same JSON envelope and `\n` framing so both peers share a single encryption/decryption implementation across NAP and Kafka.

### Decryption & Key Errors

* **On `WM_Central`:** If the TCP line is not valid JSON, `station_id` has no active symmetric key (unauthenticated or key revoked), or AES-GCM authentication fails (`InvalidTag`), `WM_Central` **must discard** the message, log a security/communication incident in the audit log (e.g., `"Unable to connect to WS <id>. Unintelligible messages."`), and may close the connection without sending an encrypted `NACK`.
* **On `WM_WS_M` (Monitor):** If decrypting an `ACK`/`NACK` fails (`InvalidTag`), the Monitor discards the response and treats the frame as unauthenticated/corrupted.

---

## Plaintext NAP Frame Format (Inside `ciphertext`)

Once decrypted, the UTF-8 payload follows the standard NAP structure:

```text
NAP#<protocol-version>#<ack-code>#<NAP-PC>[#fields]#<LRC>#FIN
```

| Component | Description |
| --- | --- |
| `NAP` | Protocol initiator. |
| `<protocol-version>` | Protocol version. MUST be `2.0`. |
| `<ack-code>` | Unique code shared by a request and its response. For example, a response to a status request with `<ack-code>` equal to `4` must also use `4`. |
| `<NAP-PC>` | Protocol code identifying the message type. |
| `[#fields]` | Message-specific fields separated by `#`. |
| `<LRC>` | Longitudinal Redundancy Check computed over the plaintext frame (same calculation as v1.0). |
| `FIN` | Plaintext frame terminator. |

---

## Protocol Codes (NAP-PC)

| Code | Message Type | Direction | Status in v2.0 |
| --- | --- | --- | --- |
| `0` | ~~Registration~~ | — | **Removed** (moved to `WM_Registry` REST) |
| `1` | ~~Activation~~ | — | **Removed** (moved to `API_Central` REST) |
| `2` | Status | Monitor → Central | Active |
| `3` | ACK (success response) | Central → Monitor | Active |
| `4` | NACK (error response) | Central → Monitor | Active |

*(Numeric codes `2`, `3`, and `4` retain their v1.0 values for backwards compatibility with existing constants and parsers.)*

---

## Requests (Monitor → Central)

### Status (`NAP-PC = 2`)

Sent periodically or on state change by the Monitor to report the station's health to Central.

```text
NAP#2.0#<ack-code>#2#<station-id>#<status>#<LRC>#FIN
```

| Field | Description |
| --- | --- |
| `<station-id>` | Station identifier. MUST match the `station_id` field of the outer JSON envelope. |
| `<status>` | Station status: `"OK"` if the station is operational, or `"KO"` if a leak has been detected. |

---

## Responses (Central → Monitor)

### ACK: Success Response (`NAP-PC = 3`)

Sent by Central when the decrypted `Status` frame is valid and processed successfully:

```text
NAP#2.0#<ack-code>#3#<station-id>#<LRC>#FIN
```

* `<ack-code>` matches the code from the corresponding `Status` request.
* `<station-id>` is the station to which the `ACK` is addressed.

### NACK: Error Response (`NAP-PC = 4`)

Sent by Central when the envelope was decrypted successfully with a valid key, but the inner plaintext NAP frame contains a protocol or validation error:

```text
NAP#2.0#<ack-code>#4#<error-code>#<station-id>#<LRC>#FIN
```

* `<station-id>` is the station to which the `NACK` is addressed.
* An `<ack-code>` of `0` indicates that Central could not locate the `NAP` initiator or parse the decrypted frame.

### NACK Error Codes

| Code | Error | Description |
| --- | --- | --- |
| `0` | Syntax error | The decrypted NAP frame could not be parsed, failed LRC validation, or has an unsupported `<protocol-version>`. |
| `1` | ~~Station ID already exists~~ | **Removed** in v2.0 (registration moved to `WM_Registry`). |
| `2` | ~~Unknown station requested activation~~ | **Removed** in v2.0 (activation moved to `API_Central`). |
| `3` | Unknown NAP-PC | The `<NAP-PC>` code is unknown or deprecated (`0`, `1`). |
| `4` | Invalid status / Station mismatch | `<status>` is not `"OK"`/`"KO"`, or the inner `<station-id>` does not match the outer envelope `station_id`. |
