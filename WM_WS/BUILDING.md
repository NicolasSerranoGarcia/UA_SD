# Watering station commands

Run from the repository root in Bash. Use a C++23 compiler and CMake 3.21+.
On Windows, add `.exe` to executable paths; some generators also add `Release/`.
Use a separate terminal for each Engine and Monitor command.

For the Release 2 enrollment menu, see [WM_Registry deployment and Monitor commands](../WM_Registry/BUILDING.md). Monitor uses the Railway Registry by default.

## Secure station setup

The commands below start a secure station pair. Monitor uses Central's HTTPS
origin for `POST /api/auth` and its separate TCP address for NAP. Choose
**Authenticate** for a registered station or **Register and authenticate** for
a new one. Central must support the HTTPS and TLS-PSK NAP endpoints.

Run native Engine and Monitor as the same user. Both must use the same
station key file in a directory controlled by that user.

After HTTPS authentication, Monitor uses the returned `symmetric_key` for NAP
and writes the same 32 bytes to the private file for Engine. Engine loads the
key when Monitor connects over HCP and starts exchanging Kafka messages after
Monitor authorizes the session. Monitor removes the file when it exits cleanly.
Engine releases its copy when HCP disconnects.

In secure mode, Central wraps `central-ops` commands and Engine wraps
`ws-start-conf` and `ws-telemetry` in AES-256-GCM envelopes. The envelope contains
a numeric `station_id`, a random 12-byte `nonce` in hex, the JSON `ciphertext`
in hex, and a 16-byte `tag` in hex. The AAD is the ASCII decimal representation
of `station_id`, with no padding or quoting. Use that decimal ID as the Kafka
key. Central routes decrypted `ws-telemetry` to `fo-telemetry`. `ws-finish-conf`
continues to carry the usual JSON result.

## Weather restriction commands

Central publishes the effective restriction to `central-ops` using the station
ID as the Kafka key. Send a new operation code when the restriction changes and
reuse that code when retrying the same update. On first startup, send the
current restriction once the station is listening and retry until it acknowledges.
In secure mode, the command and confirmation below are the JSON payloads inside
their encrypted envelopes.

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

## 1. Build and run from source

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

## 2. Build and run Docker images

### Build images — terminal Monitor

```sh
docker build -f WM_WS/WM_WS_E/Dockerfile \
  --build-arg BUILD_TESTING=OFF \
  -t wm-engine WM_WS

docker build -f WM_WS/WM_WS_M/Dockerfile \
  --build-arg BUILD_TESTING=OFF \
  --build-arg BUILD_GUI=OFF \
  -t wm-monitor WM_WS
```

### Create the network

```sh
docker network create wm-network
```

### Run Engine — terminal 1

```sh
docker run -it --name wm-engine-1 --network wm-network \
  -v wm-engine-state-1:/var/lib/wm-ws \
  -v wm-station-key-1:/var/run/wm-ws-key:ro \
  -v wm-station-logs-1:/var/log/wm-ws \
  wm-engine ./build/WM_WS_E \
  --queue iriguchi.proxy.rlwy.net:37040 \
  --hcp-port 8080 \
  --hcp-timeout-ms 2000 \
  --station-key-file /var/run/wm-ws-key/session.key \
  --state-file /var/lib/wm-ws/state.jsonl \
  --log-file /var/log/wm-ws/wm-ws-engine.log
```

### Run Monitor — terminal 2

```sh
docker run -it --name wm-monitor-1 --network wm-network \
  -v wm-station-key-1:/var/run/wm-ws-key \
  -v wm-registry-credentials-1:/var/lib/wm-ws/registry \
  -v wm-station-logs-1:/var/log/wm-ws \
  wm-monitor ./build/WM_WS_M \
  --ws-id 1 \
  --engine-hostname wm-engine-1 \
  --engine-port 8080 \
  --hcp-timeout-ms 2000 \
  --hcp-retry-ms 1000 \
  --nap-interval-ms 1000 \
  --nap-timeout-ms 2000 \
  --central-hostname altaria.proxy.rlwy.net \
  --central-port 40931 \
  --central-api-url https://central-production-48e1.up.railway.app \
  --station-key-file /var/run/wm-ws-key/session.key \
  --registry-state-dir /var/lib/wm-ws/registry \
  --monitor-location alicante \
  --log-file /var/log/wm-ws/wm-ws-monitor.log
```

## 3. Build and run with Compose

From the repository root, run the following commands in separate terminals.
From inside `WM_WS`, use `-f compose.yaml`. End each command with the service
name so Compose uses the image's default command and passes the configured
environment to the executable.

Use the same project name for both commands so they share a network and the
station's volumes. To start another station, use a different project name in
both commands and set `WS_ID` and `MONITOR_LOCATION` for its Monitor.
After a module exits, rerun its command to reuse the existing volumes.

### Engine — terminal 1

```sh
STATION_KEY_FILE=/var/run/wm-ws-key/session.key \
  docker compose -f WM_WS/compose.yaml -p ws-1 run \
    --rm --build --no-deps --use-aliases engine
```

### Monitor — terminal 2

```sh
WS_ID=1 MONITOR_LOCATION=alicante \
CENTRAL_API_URL=https://central-production-48e1.up.railway.app \
CENTRAL_HOSTNAME=altaria.proxy.rlwy.net CENTRAL_PORT=40931 \
STATION_KEY_FILE=/var/run/wm-ws-key/session.key \
  docker compose -f WM_WS/compose.yaml -p ws-1 run \
    --rm --build --no-deps monitor
```

## Restart and cleanup

### Restart Engine created with `docker run` — terminal 1

```sh
docker start -ai wm-engine-1
```

### Restart Monitor created with `docker run` — terminal 2

```sh
docker start -ai wm-monitor-1
```

### Stop and delete `docker run` containers for station 1

```sh
docker stop wm-monitor-1 wm-engine-1
docker rm wm-monitor-1 wm-engine-1
```

### Stop and delete `docker run` containers for station 2

```sh
docker stop wm-monitor-2 wm-engine-2
docker rm wm-monitor-2 wm-engine-2
```

### Remove Compose projects — keep volumes

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 down --remove-orphans
docker compose -f WM_WS/compose.yaml -p ws-2 down --remove-orphans
```

### Remove the direct Docker network

```sh
docker network rm wm-network
```

### Delete direct Docker station 1 data, logs and Registry credentials

```sh
docker volume rm wm-engine-state-1 wm-station-logs-1 wm-station-key-1 wm-registry-credentials-1
```

### Delete Compose station data, logs, and Registry credentials

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 down --volumes --remove-orphans
docker compose -f WM_WS/compose.yaml -p ws-2 down --volumes --remove-orphans
```

If the station is still registered after removing the credential volume, reset its enrollment in Registry before registering again.

### Reset native build directories

```sh
rm -rf WM_WS/WM_WS_E/build WM_WS/WM_WS_M/build
```

### Rebuild Compose images without cache

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 build --no-cache --pull engine monitor
```
