# Monitor GUI

Configure Monitor with `-DBUILD_GUI=ON` to build the Qt6 panel. The default
`-DBUILD_GUI=OFF` runs the terminal app. Both builds share `src/WM_WS_M.cpp` as
their entry point; CMake defines `BUILD_GUI` as `1` or `0` for that executable
to select `gui::run` or `app::runTerminal`. Both builds take the
same command-line options and save diagnostics to `log/wm-ws-monitor.log`
(override with `--log-file`). Connection errors and HTTP codes go to this file.
The terminal shows the current monitoring state when you choose **Refresh
status** (`P`). In the Qt panel, this state updates automatically. On Windows the
executable keeps the console subsystem (`WIN32_EXECUTABLE OFF`), including
when the Qt window is enabled.

```sh
cmake -S WM_WS/WM_WS_M -B WM_WS/WM_WS_M/build/gui -DBUILD_GUI=ON
cmake --build WM_WS/WM_WS_M/build/gui
./WM_WS/WM_WS_M/build/gui/WM_WS_M --ws-id 1 --engine-ip 127.0.0.1 --central-hostname localhost --central-port 9000
```

`wm_ws_monitor` contains the monitoring logic and has no Qt dependency.
`app::run` accepts an optional stop token and `StatusObserver`. Observers run
on the calling thread and receive snapshots of startup, resolved Central,
Engine health, health response time, and the latest startup or Engine error.
Central status-reporting diagnostics are saved to the activity log. File logging
does not depend on an observer.

## Authenticate with Central

Monitor's build needs OpenSSL 1.1.1 or newer for AES-256-GCM.
The terminal and Qt builds enable secure enrollment and monitoring when
`--central-api-url` is set. Use Central's HTTPS origin for REST and its TCP
proxy hostname and port for NAP. Configure the Engine address as usual.

```sh
./WM_WS/WM_WS_M/build/gui/WM_WS_M --ws-id 1 --monitor-location alicante \
  --engine-hostname engine-1 --central-api-url https://central.example \
  --central-hostname nap.example --central-port 40931
```

Choose **Authenticate** (`A`) for an enrolled station or **Register and
authenticate** (`B`) to enroll and authenticate in one step. If Central rejects
an expired access token, choose **Renew token** and authenticate again.

Monitor sends `station_id` and the saved access token as `credential` in the
JSON request to `POST /api/auth`. Central's response contains `station_id`,
`city`, `algorithm` (`AES-256-GCM`), `symmetric_key` (64 hex digits), and
`issued_at` (UTC). The response city can reflect a simulated weather location
when Central authenticates with its cache. Monitor verifies the returned
station ID and uses the configured city for enrollment with Registry.
Monitor uses the decoded 32 bytes to encrypt NAP 2.0 status
frames and decrypt Central's ACKs and NACKs. Both directions use JSON envelopes
terminated by a newline over TCP, with the decimal station ID as AAD. Registry
and HTTPS authentication handle enrollment and activation. Monitor authorizes
Engine on the first valid ACK of a healthy status. With `--station-key-file`, Monitor also hands
that key to Engine for Kafka through a temporary private file. Pass the same
path to Engine. Monitor removes the file when monitoring exits cleanly.

For the Monitor Docker image, set `CENTRAL_API_URL`, `CENTRAL_HOSTNAME`
and `CENTRAL_PORT` to the corresponding HTTPS and NAP addresses. Set
`MONITOR_LOCATION` to the station's city and `REGISTRY_STATE_DIR` to a
mounted volume to retain enrollment across containers. Set `STATION_KEY_FILE`
to the shared path to enable the Engine handoff.

The HTTPS request uses the system trust store by default. Set
`--central-api-ca-file` when testing against a Central HTTPS endpoint signed
by a private CA. NAP uses the shared key from authentication.

For the Monitor-only integration check, build the terminal version and run
the fixture with Python 3, its `cryptography` package and the OpenSSL command-line tools.

```sh
python3 WM_WS/WM_WS_M/tests/central_auth_integration.py WM_WS/WM_WS_M/build/cli/WM_WS_M
```

Pass `--gui-driver WM_WS/WM_WS_M/build/gui/tests/monitor_registry_gui_driver`
to check the Qt authentication menu as well.

`wm_ws_monitor_gui` is the Qt adapter. Its `gui::Window` displays snapshots;
`gui::run` owns the Qt event loop and monitoring worker, dispatching snapshots
to the window through queued callbacks. A different frontend can link
`wm_ws_monitor` and supply its own observer without changing the backend.

Closing the window requests a stop and keeps the event loop responsive until
the worker finishes. Retry and health-check sleeps wake immediately on stop.
An in-flight socket operation can take its configured timeout; system DNS
resolution must return before shutdown completes. Startup failures remain
visible until the window is dismissed.

## Using the panel

The panel takes its visual cues from the assignment's page 6 desktop example:
light gray surfaces, white information panels, compact rows, thin borders and
colored status cells. It presents one Monitor rather than Central's map/dashboard.
Health and connection indicators also include text: green means a healthy response/available connection, red means
an Engine fault, and gray means waiting, disconnected or stopped. Monitor does
not infer watering or administrative blocking from a health response.

Status updates automatically. The top controls remain visible when the
status area scrolls in a smaller window:

- **Help (F1):** opens a separate explanation of statuses and controls.
- **Open Activity Log (Ctrl+L):** opens a read-only preview of the most recent
  64 KiB. Select **Refresh** to read new entries. Missing or inaccessible files
  show an error in the preview. The displayed path is selectable.
- **Quit Monitor (Ctrl+Q):** requests graceful shutdown, just like closing the
  window. The panel remains responsive while pending network operations finish.
  Engine will stop watering when it detects that Monitor disconnected.

Help and the activity log are nonmodal: monitoring and live updates continue
while they are open. Use Engine's own interface to start/stop watering or
simulate/repair a fault. Monitor does not offer those actions.
