# Watering station commands

Run from the repository root in Bash. Use a C++23 compiler and CMake 3.21+.
On Windows, add `.exe` to executable paths; some generators also add `Release/`.
Use a separate terminal for each Engine and Monitor command.

For the Release 2 enrollment menu, see [WM_Registry deployment and Monitor commands](../WM_Registry/BUILDING.md). Monitor uses the Railway Registry by default.

## Secure station setup

The commands below start a secure station pair. Monitor uses Central's HTTPS
origin for `POST /api/auth` and its separate TCP address for NAP. Choose
**Authenticate** for a registered station or **Register and authenticate** for
a new one. See [Central&#39;s HTTPS authentication contract](../WM_Central/BUILDING.md#post-apiauth)
and the [NAP 2.0 wire format](../shared/NAP-protocol-v2.md) for the TCP connection.

Run native Engine and Monitor as the same user. Both must use the same
station key file in a directory controlled by that user.

After HTTPS authentication, Monitor uses the returned `symmetric_key` to encrypt
NAP 2.0 heartbeats and verify encrypted ACKs over TCP. An acknowledged healthy
heartbeat allows Monitor to activate Engine over HCP. Monitor writes the same
32 bytes to the private file for Engine to use for Kafka. Monitor removes the
file when it exits cleanly.
Engine releases its copy when HCP disconnects.

In secure mode, Central wraps `central-ops` commands and Engine wraps
`ws-start-conf`, `ws-telemetry` and `ws-finish-conf` in AES-256-GCM envelopes. The envelope contains
a numeric `station_id`, a random 12-byte `nonce` in hex, the JSON `ciphertext`
in hex, and a 16-byte `tag` in hex. The AAD is the ASCII decimal representation
of `station_id`, with no padding or quoting. Use that decimal ID as the Kafka
key. Central routes decrypted `ws-telemetry` to `fo-telemetry`. The
`ws-finish-conf` payload inside the envelope carries the irrigation summary.

## Weather restriction commands

Central's weather API sends `BLOCK` and `ACTIVATE` through `central-ops` with the
station ID as the Kafka key. If the station is watering when an alert arrives,
Central waits for `ws-finish-conf` before sending `BLOCK`. Use the usual stop
control to finish an indefinite irrigation. When the alert clears, `ACTIVATE`
applies to stations blocked because of weather. [Central&#39;s weather contract](../WM_Central/BUILDING.md#3-weather--alerts-wm_w)

Engine also accepts an explicit `WEATHER_RESTRICTION` update. Use a new
operation code when the restriction changes and reuse that code for retries.
In secure mode the command and confirmation below go inside their envelopes.

```json
{"type":"WEATHER_RESTRICTION","station_id":1,"operation_code":42001,"operator_id":null,"active":true}
```

Engine saves the restriction and replies on `ws-start-conf`.

```json
{"station_id":1,"operation_code":42001,"status":"OK","reason":null}
```

An `OK` confirms the restriction update. If irrigation is active, it can finish
normally and Engine sends the usual `ws-finish-conf`. For an indefinite
irrigation, use the usual stop control when ready to finish. While restricted,
Engine rejects new manual and remote starts. Sending `active:false` clears the
weather restriction while preserving the station's administrative block,
fault and activation state.

## Build and run from source

### Build Engine

```sh
cmake -S WM_WS/WM_WS_E -B WM_WS/WM_WS_E/build \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_TESTING=OFF \
  -DBUILD_EXAMPLES=OFF
cmake --build WM_WS/WM_WS_E/build --config Release --parallel 2
```

### Build Monitor — Qt (`ON`) or terminal (`OFF`)

```sh
cmake -S WM_WS/WM_WS_M -B WM_WS/WM_WS_M/build \
  -DCMAKE_BUILD_TYPE=Release \
  -DBUILD_TESTING=OFF \
  -DBUILD_GUI=ON
cmake --build WM_WS/WM_WS_M/build --config Release --parallel 2
```

### Run Engine — terminal 1

```sh
./WM_WS/WM_WS_E/build/WM_WS_E \
  --queue iriguchi.proxy.rlwy.net:37040 \
  --hcp-port 8080 \
  --hcp-timeout-ms 2000 \
  --station-key-file state/ws-1/session.key \
  --state-file state/wm-ws-state.jsonl \
  --log-file log/wm-ws-engine.log
```

### Run Monitor — terminal 2

```sh
# Alternative: replace --engine-hostname localhost with --engine-ip 127.0.0.1.
./WM_WS/WM_WS_M/build/WM_WS_M \
  --ws-id 1 \
  --engine-hostname localhost \
  --engine-port 8080 \
  --hcp-timeout-ms 2000 \
  --hcp-retry-ms 1000 \
  --nap-interval-ms 1000 \
  --nap-timeout-ms 2000 \
  --central-hostname altaria.proxy.rlwy.net \
  --central-port 40931 \
  --central-api-url https://central-production-48e1.up.railway.app \
  --station-key-file state/ws-1/session.key \
  --monitor-location alicante \
  --log-file log/wm-ws-monitor.log
```

## Build and run with Compose

Run the commands from the repository root. From inside `WM_WS`, use
`-f compose.yaml`.

### Build Engine and Monitor images

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 build engine monitor
```

Rebuild both images from scratch and pull the latest base images with this command.

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 build --no-cache --pull engine monitor
```

### Run Engine — terminal 1

```sh
STATION_KEY_FILE=/var/run/wm-ws-key/session.key \
  docker compose -f WM_WS/compose.yaml -p ws-1 run \
    --rm --no-deps --use-aliases engine
```

### Run Monitor — terminal 2

```sh
WS_ID=1 MONITOR_LOCATION=alicante \
CENTRAL_API_URL=https://central-production-48e1.up.railway.app \
CENTRAL_HOSTNAME=altaria.proxy.rlwy.net CENTRAL_PORT=40931 \
STATION_KEY_FILE=/var/run/wm-ws-key/session.key \
  docker compose -f WM_WS/compose.yaml -p ws-1 run \
    --rm --no-deps monitor
```

Use the same project name for Engine and Monitor so they share a network and
the station's key volume. For another station, use a different project name
in both commands and set its `WS_ID` and `MONITOR_LOCATION`. Add `--build`
to either `run` command to rebuild that service before starting it.

### Change Monitor endpoints

Open **Connections** in the Qt enrollment panel or choose **C** in the terminal.
Set the Registry HTTPS origin, the Central API HTTPS origin and the Central NAP
host and TCP port. In the terminal, press Enter to keep a value or type
`cancel` to discard the edit. The Compose service opens the enrollment panel
even before Central's API origin is configured.

Monitor applies the saved addresses immediately and stops any active monitoring
session. Choose **Authenticate** to start a new session. If the selected
Registry has no credential for this station, use **Register and authenticate**.
Monitor keeps credentials associated with the Registry that issued them.
Address settings are stored per station in the Registry state directory and
take precedence over the startup addresses when Monitor opens again.
