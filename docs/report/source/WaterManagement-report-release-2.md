---
title: WaterManagement
subtitle: Distributed Systems — Practical assignment 2 · Release 2
author:
  - Adrián Casero Galindo — 48801791T
  - Nicolás Serrano García — 77043897S
date: Academic year 2026–2027 · December 2026
lang: en-GB
classoption: titlepage
papersize: a4
fontsize: 11pt
geometry: margin=24mm
colorlinks: true
linkcolor: NavyBlue
urlcolor: NavyBlue
header-includes:
  - |
    ```{=latex}
    \usepackage{float}
    \usepackage{needspace}
    \floatplacement{figure}{H}
    \setlength{\emergencystretch}{2em}
    ```
---

<div class="page-break"></div>

# General overview {#overview}

In the first release, we separated the work of watering from the work of
supervision. Kafka carried the commands and the results, and two socket
protocols let Central and Monitor see whether a station could still operate.
We carried that arrangement into Release 2. A station now enrols before it
can join, Central supplies an encryption key for that station, and the weather
office can restrict watering while the rest of the system keeps running.
We also gave Central a web dashboard that two operators can open independently.

![Our Release 2 deployment. Central's API runs in the Central service. Central and Registry each have their own SQLite file. The Engine–Monitor link stays inside each station.](../figures/architecture-release-2.png){width=100%}

| Component | What we use it for | Where we run it for the assessment |
|---|---|---|
| WM_Central and API_Central | Coordinate watering, supervise stations, issue and revoke keys, accept weather updates, and expose the system state | Railway, one container with a SQLite volume |
| Kafka | Deliver operations, acknowledgements, telemetry and summaries | Railway, a separate broker |
| WM_Registry | Enrol stations and issue, renew and verify credentials over HTTPS | Railway, a separate container and SQLite volume |
| Front | Display live Central state in the browser and submit dashboard actions through the API | Railway, a separate web container |
| WM_FO | Allow each field operator to request work, follow a watering session and read the final summary | Lab PC 1, one container per operator |
| WM_W | Assign simulated cities, query OpenWeather and notify Central of readings and restrictions | Lab PC 1, one container with local SQLite |
| WM_WS_M and WM_WS_E | Authenticate and supervise the station, operate its valve and record water use | Lab PC 2, one Monitor and Engine container per station |

We use Python for Central, Registry, FO and the small Front server. Flask
serves the REST APIs and the browser pages. Front's browser code uses
JavaScript and the address supplied by its server at runtime. WM_W, Monitor
and Engine are C++23 applications. We use Boost and libcurl in the REST
clients, ninttp for the station sockets and librdkafka in Engine. Qt is an
alternative Monitor interface. The lab commands use the terminal build.
The [source map](#sources) points to the implementations.

# Following a watering request {#watering}

Suppose operator 1 asks station 1 to water for 20 seconds. The following
sequence is the one we use to explain both releases.

1. FO publishes its request on `fo-req`. Central checks the station and
   operator state, and records the operation code for the reply. A station
   that is unavailable, blocked, leaking or restricted by weather cannot
   accept a new start.
2. Central sends the accepted `IRRIGATION` command on `central-ops`, using
   the station ID as the Kafka key. Engine authenticates and decrypts it,
   checks its local state and records the operation before opening the valve.
3. Engine reports `OK` or `KO` on `ws-start-conf`. Central uses the
   operation code to match the acknowledgement to the request and answers
   FO on `central-notis`. This also covers a fault that appears between
   Central's initial check and Engine's attempt to open the valve.
4. Engine sends live flow and accumulated use on `ws-telemetry`. Central
   exposes the figures through its API and forwards the operator's view on
   `fo-telemetry`. At the deadline, Engine closes the valve and publishes
   `ws-finish-conf` with the final duration, volume and serving operator.
   FO shows that summary even when another participant requested the stop.

We also keep the local Engine menu for indefinite watering, stopping, fault
simulation and repair. An indefinite run ends when stopped. A simulated
leak closes the valve and changes the health report to `KO`. Repair
restores health and allows the usual activation checks to run again. A
blocked station stays blocked until the appropriate reason is cleared.
FO keeps the single-request view and the batch-file workflow. Each line in
a batch contains `station_id#seconds`. FO waits for the current result
before moving to the next request.

Engine learns its ID from Monitor on HCP. Monitor sends `ID <station_id>`,
checks health with `HC`, authorises the local Engine with `AC` after
Central acknowledges healthy reporting, and uses `DC` to report loss of
Central after activation. Engine is the HCP server and Monitor is the
client. Monitor is also the client of Central's separate NAP TCP listener.
We keep the health checks independent of Kafka so a station's connection
status and its flow readings can be followed separately.

| Kafka topic | Direction | Payload protection |
|---|---|---|
| `central-ops` | Central → Engine | Per-station AES-256-GCM envelope |
| `ws-start-conf` | Engine → Central | Per-station AES-256-GCM envelope |
| `ws-finish-conf` | Engine → Central | Per-station AES-256-GCM envelope |
| `ws-telemetry` | Engine → Central | Per-station AES-256-GCM envelope |
| `fo-req` | FO → Central | FO message in JSON |
| `central-notis`, `fo-telemetry` | Central → FO | FO message in JSON |

# Registry, authentication and keys {#enrolment}

We give a station two steps. The first is enrolment, which establishes its
ID and city in Registry. The second is authentication, which starts a new
secure monitoring session with Central. **Register and authenticate** (`B`)
performs both when setting up a new station.

## Registry's HTTPS API

The station enters its numeric ID and initial city in Monitor. Registration
places the ID in the resource path and the city slug in the JSON body.
HTTPS protects the path, the body and the credentials in transit. Monitor
verifies the server certificate using its configured trust store. We use the
public HTTPS certificate on Railway. For our local integration test, we
explicitly supplied the test CA to both Monitor and Central.

The operations below are relative to `/api/registry/stations`. A correctly
configured external client such as Postman can use the same contract.

| Request | What we send | Successful result |
|---|---|---|
| `PUT /{id}` | `{"city":"alicante"}` for a free station ID | `201` with access token, renewal credential, issue time and expiry |
| `GET /{id}` | `Authorization: Bearer` with the access token | `200` with ID, city and expiry |
| `POST /{id}/token` | Bearer renewal credential and an empty body | `200` with a replacement access token and expiry |
| `DELETE /{id}` | Bearer renewal credential or valid access token | `204` and removal of the enrolment |

Registry generates both credentials from the system random generator.
It stores SHA-256 digests in its own SQLite database and compares the
submitted credential with the digest. The access token in this delivery
expires **30 seconds** after issue. The renewal credential survives expiry
and belongs to the same enrolment. A renewal replaces the access token.
Registry responds with `401` for an invalid, expired or missing bearer,
`409` for an already enrolled ID, and a controlled `503` if SQLite is
unavailable. The dashboard displays token state, timestamps and recent
operation results. We show those fields to trace the flow while keeping
credential values private.

## Authentication and key hand-off

We use the specification's REST option for the authentication exchange.
**Authenticate** (`A`) sends the saved access token and station ID to
Central's `POST /api/auth` over HTTPS. Central asks Registry to verify the
raw token in the Bearer header. A correct verification gives Central the
registered city and the expiry timestamp. Central generates a new 32-byte
random symmetric key, commits it to SQLite, and replies with the station
ID, city, algorithm, key and issue time. An unregistered station or an
invalid token is denied. A Registry outage can be handled with a
previously verified token whose cached digest matches and whose expiry is
still in the future. A Registry denial or TLS verification failure follows
the corresponding error path.

Monitor keeps the session key in memory and writes it to a private file
shared with Engine. The file carries the station ID, so Engine can check
that the key belongs to its station during HCP identification. In Compose,
Engine mounts the key volume read-only. Monitor removes the temporary key
file when monitoring stops cleanly. The Registry enrolment uses a separate
persistent directory. Monitor can store enrolments for different Registry
origins and selects the credential associated with the configured origin.

The access token is checked when we authenticate. NAP and Kafka use the
session key afterwards. In the integration run, we let the token expire
while NAP continued to report successfully. **Refresh status** (`P`)
showed the expired token when it checked Registry. After reopening Monitor
or starting another session, we use **Renew token** (`N`) if necessary,
then **Authenticate** to obtain a new session key. Each station receives a
separate key and the key is generated at runtime.

# Why we chose AES-256-GCM {#encryption}

We needed to keep the contents of a station message private and to verify
its origin and integrity before acting on it. That matters for both a
heartbeat and a command that can open a valve. We chose **AES-256-GCM**
because it gives us authenticated encryption with associated data (AEAD)
in one operation. We can authenticate the station ID in the envelope
while leaving it readable for key lookup. A receiver must verify the tag
before interpreting the heartbeat or dispatching the JSON command. This
uses the GCM design described by NIST and the AES-256-GCM interface specified
in RFC 5116. [NIST SP 800-38D](https://doi.org/10.6028/NIST.SP.800-38D) ·
[RFC 5116, sections 5.1 and 5.2](https://www.rfc-editor.org/rfc/rfc5116#section-5.2)

Using the same standard in Python and C++ also kept the boundary
straightforward to test. Central uses `AESGCM` from Python's
`cryptography` package and the station uses OpenSSL's EVP interface. Both
implementations use a 256-bit key, a fresh random 96-bit nonce for every
message and a 128-bit tag. The authenticated data is the UTF-8 bytes of the
station's canonical decimal ID. Nonces must be unique for a given key.
We draw them from the operating system or OpenSSL random generator and
rotate the per-station key when the station authenticates.

| Envelope field | What the receiver uses |
|---|---|
| `station_id` | Visible numeric ID for routing and key lookup. GCM binds it through the associated data. |
| `nonce` | 12 bytes, represented by 24 hexadecimal characters |
| `ciphertext` | Hexadecimal representation of the encrypted message |
| `tag` | 16 bytes, represented by 32 hexadecimal characters |

The entire inner NAP frame, including its legacy LRC and message type, is
inside `ciphertext`. The LRC remains part of framing, and the GCM tag is
the cryptographic integrity check. Monitor sends status on NAP 2.0 and
Central returns encrypted ACKs or NACKs. Each TCP message is one
newline-terminated JSON envelope. The ACK refers to the request sequence.
Kafka uses the same envelope format around its inner JSON payloads in both
directions. Engine checks the recipient and uses operation codes to
correlate and deduplicate work. Timing, station routing metadata and the
Kafka topic name remain visible on their respective transports.

The HTTPS bootstrap establishes Central's identity and protects the key
in transit. The WS–Central application payloads are then protected by
AES-GCM, with an independent key for every station. FO topics and the
local HCP session are outside that WS–Central encryption boundary. Optional
Kafka broker TLS, SASL and ACLs, and certificate-based WS identification at
Registry, are outside this deployment.

## What we see when a key changes

If Central and Monitor use different keys, Central rejects the next
unintelligible NAP message and records a communication incident for that
station. The Front raises a communication/crypto banner. Monitor records
the exchange failure in its activity log and its status indicates that
supervision is retrying. Engine loses Central's authorisation for new
starts. Its Kafka worker records decryption errors when it receives
station records with an invalid tag. The other station keeps its own key
and remains available in our two-station test.

For intentional revocation, we use **Revoke key** in Front's **Auth & Keys**
tab. `DELETE /api/stations/{id}/key` clears the key in Central and puts
the station Out of service. The next valid **Authenticate** in Monitor
installs a fresh key, after renewal if the access token has expired.
Supervision returns when both ends exchange valid NAP messages and Engine
is healthy. Weather and operator blocks continue to follow their own
rules. The demo below distinguishes revocation from a Registry
deregistration, which removes the station's enrolment credentials.

# Weather, monitoring and audit {#weather-and-front}

## The weather office

We enter a station ID and use the city search in WM_W. The search shows
the region and country with the result, and the selected coordinates are
stored in SQLite. This gives us an explicit mapping from a known station
ID to its simulated city. **Cambiar ciudad** changes that mapping while
every application is running. The city recorded in Registry is the
enrolment city. WM_W's selected city is the one we use to simulate weather.

Every **four seconds**, WM_W asks OpenWeather for current conditions at
each distinct tracked location. We request metric units and use
`main.temp`, the `weather[].id` conditions and the observation timestamp.
The restriction predicate is `temperature < 0 °C or rain`. A dry reading
at exactly zero is favourable under this rule. The provider key comes
from **Configuración** in WM_W, `OPENWEATHER_API_KEY` or a file set with
`OPENWEATHER_API_KEY_FILE`. A key saved in the panel takes precedence on
restart and is used straight away for weather readings and city search.
WM_W stores it on the backend.
[OpenWeather current weather data](https://openweathermap.org/api/current)

WM_W sends a `PUT /api/stations/{id}/weather-restriction` to API_Central.
The JSON carries the city, temperature, rain flag, observation and fetch
timestamps, and the active or stale condition. With this direction the
weather office can run on a lab PC behind NAT. Central serves the latest
received readings through `GET /api/weather` and
`GET /api/weather/{city}`. The following table shows the effects we check.

| What the weather office reports | What Central does |
|---|---|
| Rain or sub-zero conditions at an available station | Sends encrypted `BLOCK` to Engine on `central-ops`. |
| The same alert during a watering session | Marks a pending block. The watering finishes normally. Central sends `BLOCK` after the final confirmation. |
| Favourable conditions return | Clears the weather restriction. Sends `ACTIVATE` to an eligible station blocked by weather. |
| OpenWeather fails or the data is stale | Surfaces an unavailable-weather warning and preserves the existing restriction. WM_W retries and reports the next fresh reading. |

WM_W also reports temperature or rain changes that leave the restriction
unchanged. That lets Front show current readings without causing
redundant station commands. We can change the Central destination from
**Conexión con Central** in the local panel, and WM_W sends the current
weather state to the new destination.

## The browser views

Front fetches its Central base URL and refresh interval from
`/config.json`. The browser polls `/api/stations`, `/api/weather`,
`/api/operators` and `/api/events`. The Stations tab shows the
operational state, current operator, flow and volume. **Auth & Keys**
shows key status and token expiry. **Weather & Alerts** shows current
conditions, pending blocks and weather failures. **Operators** shows the
registered field operators and their current assignments. **Audit** reads
`/api/audit` and can filter by station, action, result or origin.
Separate browser sessions view the same API state.

## What we record

Our Central audit is JSON Lines. Each record has UTC time, actor, origin,
module, action, result and a description. When applicable, it also carries
the station, operator and structured details. We record successful and
denied authentications, key revocations, leaks, changes in availability,
weather alerts, blocks, errors and recoveries. Central writes a rotating
file under its database directory by default and can mirror it to the
deployment logs. Tokens and keys are redacted. Registry keeps its own
request audit and a bounded activity history for its panel.

For WS events, Central can record the HTTP client or TCP peer address it
observes, then reuse the latest known station address for its Kafka
events. A proxy may be the peer on TCP. Central records a FO's operator ID
and the origin label `kafka`. The correction guide also asks for the FO's
IP address. That field remains pending because our FO messages carry the
operator ID but omit the client IP.

# Failures and recovery {#recovery}

When we design a recovery test, we keep the rest of the system running.
We can then see which link failed and whether the same station and
operator IDs still work when it returns.

| What we interrupt | Expected behaviour and how we recover |
|---|---|
| Registry or its API | The running station uses its established key. New enrolments and renewals wait. A still-valid, cached credential can be used for Central authentication on a Registry outage. When Registry returns, we retry from Monitor. |
| Front or access to API_Central only | Browser users see a connection error or lose the page. A watering session can finish through the existing NAP and Kafka paths. Reopen Front when the HTTP path is restored. |
| WM_W or OpenWeather | Existing watering keeps its station-side behaviour. On an OpenWeather failure, a running WM_W publishes a stale update and Front reports the provider problem. Restart WM_W with its volume after a process failure, or wait for the next successful provider poll. |
| Central or the NAP path | Engine stops accepting new starts after Monitor reports lost Central connectivity. With Monitor still supervising, existing watering can finish. When Central returns, Monitor retries using its current key if it is still accepted. |
| Monitor | Engine loses local supervision and closes the valve. Central shows the lost station connection. We relaunch Monitor alone, renew if necessary and authenticate. |
| Engine | Monitor detects the failed health exchange and reports the station fault. We restart the Engine container with its original state volume. The valve starts closed and the journal retains the committed water usage and pending protocol results. |
| FO | The station keeps watering. We relaunch that operator with the same ID and refresh the view. Session details that existed only in FO memory have to be reconstructed from available results. |
| Kafka | The station continues supervising its Engine over HCP and Central over NAP while the broker is unavailable. Kafka command dispatch and confirmations resume when the broker returns. Engine retains pending durable messages for retry. |

Central uses SQLite in WAL mode for persistent station and authentication
state. The Engine journal alternates recovery snapshots and retains
pending confirmations. We recover measurements and queued results with
the valve closed. Central still has runtime-only state, including live
telemetry and pending operation tracking, so we distinguish recovery of
the service from recovery of every in-flight operation.

When a failure appears, we check the affected interfaces. Examples are
“Unable to connect to WS 11. Unintelligible messages” on Central and Front,
the OpenWeather warning on Front, and a short Registry or connection
message in Monitor with the technical details in the activity log. We
check the recovery on the same screens, then try a fresh watering request
to confirm that health and permission to start have both returned.

# Deployment and lab walkthrough {#deployment}

## What we prepare before the assessment

We use the same source revision across the cloud services and prepare the
Docker images before entering the lab. The class assessment needs the
whole scenario connected. We arrive with Railway running and start the
two lab PCs independently. The commands below run from the repository
root. The operator and station IDs are examples and can be changed to free
positive IDs at the professor's request.

### Cloud services on Railway

1. Connect the `UA_SD` repository and grant the teaching staff access as
   instructed. Create the Kafka broker with a persistent data volume.
   Configure a public TCP proxy and an advertised listener reachable by
   the lab clients. Check bootstrap **and** advertised broker addresses
   from the lab. Create the seven topics in the [topic table](#watering)
   before launching clients. We use four partitions for `central-ops`
   and three for the other topics in our integration setup. All clients
   read the broker metadata for the deployed partitions.
2. Deploy **WM_Registry** from `/WM_Registry` using its Dockerfile.
   Mount a volume at `/var/lib/wm-registry`, set
   `DB_DIR=/var/lib/wm-registry` and `PORT=8080`, and attach the
   HTTPS domain to target port 8080. Open the dashboard and check that
   `GET /api/registry/stations` returns JSON.
3. Deploy **WM_Central** from `/WM_Central` using its Dockerfile.
   Mount a volume at `/data` and set `DB_DIR=/data`,
   `SERVER_IP=0.0.0.0`, `WS_PORT=8080` and `WEB_PORT=8000`. Set
   `KAFKA_IP` and `KAFKA_PORT` to the reachable broker. Set
   `REGISTRY_URL` to Registry's HTTPS origin and keep certificate
   verification enabled. Add HTTPS public networking to target port
   8000 for API_Central and a TCP proxy to target port 8080 for NAP.
   Central stores its SQLite database and audit on its volume.
4. Deploy **Front** from `/Front` using its Dockerfile. Set
   `API_CENTRAL_URL` to Central's **public HTTPS origin** and expose
   target port 3000, or set `FRONT_PORT` to the chosen target port.
   Open the public domain in a browser and confirm that the page reads
   Central's API. Front has no persistent database.

| Connection | Address used in the lab examples |
|---|---|
| Registry HTTPS | `https://registry-web.up.railway.app` |
| Central HTTPS | `https://central-production-48e1.up.railway.app` |
| Central NAP TCP | `altaria.proxy.rlwy.net:40931` |
| Kafka bootstrap | `iriguchi.proxy.rlwy.net:37040` |
| Front | The public domain assigned to the Front service |

The external HTTPS entry points use port 443. Their target ports are
the service ports listed above. The NAP proxy and the Kafka endpoint are
TCP addresses. We use the Railway domains and proxy ports in the table
as starting values and confirm them in the project settings when
deploying. Registry and Central use different SQLite files.
[Railway target ports](https://docs.railway.com/networking/domains/working-with-domains#target-ports) ·
[Railway TCP proxies](https://docs.railway.com/networking/tcp-proxy)

For a fresh single-broker deployment, create the topics from a machine
with Kafka's command-line tools. Set `BROKER` to the reachable bootstrap
address. For an existing broker, list its topics and create the missing
ones with the corresponding partition counts.
[Apache Kafka topic administration](https://kafka.apache.org/44/operations/basic-kafka-operations/)

```sh
BROKER=iriguchi.proxy.rlwy.net:37040
kafka-topics.sh --bootstrap-server "$BROKER" --list
kafka-topics.sh --bootstrap-server "$BROKER" --create --topic central-ops \
  --partitions 4 --replication-factor 1
for topic in fo-req central-notis fo-telemetry ws-start-conf ws-finish-conf ws-telemetry; do
  kafka-topics.sh --bootstrap-server "$BROKER" --create --topic "$topic" \
    --partitions 3 --replication-factor 1
done
```

### Lab PC 1 images and weather settings

Copy `WM_W/env.example` to `WM_W/.env` when setting up the lab PC.
Place the OpenWeather key on one line in `WM_W/config/openweather.key`.
Put the following settings in `WM_W/.env`, keeping the key file local to
the machine. Compose mounts the directory at `/etc/wm-w`.

```dotenv
OPENWEATHER_API_KEY_FILE=/etc/wm-w/openweather.key
CENTRAL_API_URL=https://central-production-48e1.up.railway.app
WM_W_PORT=8080
```

```sh
docker build -t wm-fo WM_FO
docker compose -f WM_W/compose.yaml -p wm-weather build weather
docker compose -f WM_W/compose.yaml -p wm-weather run --rm weather --check-config
```

### Lab PC 2 images and station variables

Build the two shared images before starting the station pairs. The
Compose file names the images `wm-ws-engine:latest` and
`wm-ws-monitor:latest`. Each project has its own network and station
volumes, including the key and the recovery state.

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 build engine monitor
```

## Lab PC 1: start the operators and WM_W

Start FO 1 and FO 2 in separate terminals. Open
`http://localhost:8001/` and `http://localhost:8002/` in two browser
tabs. An additional FO uses another operator ID and another host port.
Its published ports must match the configured web listener.

```sh
docker run --rm --name wm-fo-1 -p 127.0.0.1:8001:8001 \
  wm-fo 1 --web-port 8001 --kafka-ip iriguchi.proxy.rlwy.net --kafka-port 37040
```

```sh
docker run --rm --name wm-fo-2 -p 127.0.0.1:8002:8002 \
  wm-fo 2 --web-port 8002 --kafka-ip iriguchi.proxy.rlwy.net --kafka-port 37040
```

Start the weather office from a third terminal.

```sh
docker compose -f WM_W/compose.yaml -p wm-weather run \
  --rm --service-ports --name wm-weather weather
```

Open `http://localhost:8080/`. In **Configuración**, we can edit the
Central HTTPS origin and enter a new **Clave de OpenWeather**. Select
**Guardar clave** to apply it while the office is running. If we use
the public Railway dashboard for an additional WM_W instance, we set
`WM_W_SETTINGS_TOKEN` in the Weather service and enter that value in
**Clave de administración** over HTTPS. After the stations come online,
use **Añadir seguimiento** to enter station 1 and select
**Alicante**, then repeat for station 2 with **Elche**. Use **Cambiar
ciudad** to change either association during the demonstration. The local
Compose dashboard is bound to the lab PC's loopback interface.

## Lab PC 2: start two Monitor–Engine pairs

We open four terminals. For the station 1 terminals we set `ID=1`,
with `CITY=alicante` in the Monitor terminal. For the station 2
terminals we set `ID=2`, with `CITY=elche` in the Monitor terminal.
Run the Engine command first for each pair, then its Monitor command.

**Engine terminal** (run once per station with its corresponding `ID`):

```sh
STATION_KEY_FILE=/var/run/wm-ws-key/session.key \
  docker compose -f WM_WS/compose.yaml -p "ws-$ID" run \
    --rm --no-deps --use-aliases --name "wm-engine-$ID" engine
```

```{=latex}
\needspace{11\baselineskip}
```

**Monitor terminal** (run once per station with its `ID` and `CITY`):

```sh
WS_ID="$ID" MONITOR_LOCATION="$CITY" \
CENTRAL_API_URL=https://central-production-48e1.up.railway.app \
CENTRAL_HOSTNAME=altaria.proxy.rlwy.net CENTRAL_PORT=40931 \
REGISTRY_URL=https://registry-web.up.railway.app \
STATION_KEY_FILE=/var/run/wm-ws-key/session.key \
  docker compose -f WM_WS/compose.yaml -p "ws-$ID" run \
    --rm --no-deps --name "wm-monitor-$ID" monitor
```

Use the same project name for the two containers of a station.
`--use-aliases` gives Engine the hostname `engine` on that network.
Both pairs can use internal HCP port 8080 and the same key-file path
because their networks and volumes are separate. Monitor sends the ID
from `WS_ID` to its Engine. We set `WS_ID` on Monitor and keep Engine's
identity tied to that HCP connection.

Choose **Register and authenticate** (`B`) on a new installation.
For an existing enrolment, choose **Authenticate** (`A`), using
**Renew token** (`N`) first if it has expired. Use **Connections**
(`C`) to edit the Registry and Central HTTPS addresses, plus Central's
NAP host and port. Monitor saves those addresses per station. The new
settings take effect when we authenticate again. We check that Engine
shows the expected station ID and that Front sees both stations.

To add another station, repeat the pair with a new project and a free ID.
To simulate a crash, use `docker kill wm-engine-2` or
`docker kill wm-monitor-2` from another terminal. Start the affected
container again with the same command and project. The run commands
use `--rm`, so a new container reuses the project's persistent volumes.

## What we show to the professor

1. We show the Railway services, both stations and both field operators.
   We open Front in two browser sessions. On Registry we enrol a spare
   station in an external HTTPS client, verify it with a bearer, show the
   `401` after expiry or with an invalid bearer, then deregister it.
   We keep actual bearer values out of the report.
2. We run a timed FO request and a local indefinite start and stop. We
   compare the operation code, live volume and final summary, then
   simulate a leak and repair from the Engine menu. We also check a
   manual block and a rejected start.
3. We change a station's city in WM_W without restarting. We follow a
   weather restriction through Central and Engine. During an active
   watering, we check the deferred block and the final acknowledgement
   before the station goes Out of service. Then we show restoration
   under favourable weather. A controlled local provider fixture lets
   us reproduce both rain and frost regardless of the weather on the day.
4. We wait for token expiry and check `P`, then use `N` and `A`.
   We inspect the mismatched-key result from the isolated test and use
   **Revoke key** in Front for the live revocation demonstration. We
   reauthenticate from Monitor and confirm recovery with another request.
5. We interrupt individual services and check each affected interface,
   using the [recovery table](#recovery). We keep the audit tab and the
   station activity logs available to explain the transitions.

The student column of the official correction guide must reflect the
scenario actually demonstrated. The guide asks for a completed
double-sided copy on the assessment day.

# Results and screenshots {#results}

We used real application processes in an isolated Ubuntu integration
run. Central, Front, Registry, FO, WM_W and two Monitor–Engine pairs
exchanged messages over localhost. We used a librdkafka test broker,
an OpenWeather fixture, temporary SQLite files and verified test HTTPS
certificates for the station authentication path. The browser images
come from that run. It is reproducible with controlled weather and
faults. The Railway and two-PC instructions above are the assessment
scenario.

| Check | Result we recorded |
|---|---|
| Engine CTest suite | 90 passed, including station recovery, Kafka encryption, and key rotation |
| Monitor CTest suite | 41 passed, including HCP/NAP supervision and the Qt state display |
| WM_W CTest suite | 15 passed, including frost, rain, stale readings, changing cities, switching the Central destination and rotating the OpenWeather key |
| Registry test suite with the 30-second setting | 13 passed, including expiry at the boundary, renewal, deregistration and activity history |
| Local system run with two stations | We observed HTTPS enrolment and authentication, encrypted NAP, independent keys, and an FO request through encrypted Kafka. Two independent Front tabs showed the same stations. |
| Local weather run | The ongoing watering finished during a frost alert, then Central blocked and restored the station. A city change and a simulated provider outage appeared in Front. |
| Local key and credential run | The access token expired while the station stayed available. We renewed it, exercised a one-sided key mismatch and verified that the other station stayed available. We then verified cached authentication during a Registry outage, key revocation, reauthentication and deregistration. |

The result that made the distinction clearest was watching station 11
finish a real timer in Engine while Front already displayed the
weather restriction. With station 12 still connected, we could change
the first station's location and key in separate tests and see exactly
which part of the system responded.

<div class="page-break"></div>

## Integrated screenshots

![Front during a timed irrigation requested by FO 7. The station table and weather warning show the integrated state while Central defers the block.](../screenshots/release-2/front-watering.png){width=100%}

![A second Front tab reads both stations from the same API while the first view remains open.](../screenshots/release-2/front-second-view.png){width=100%}

![The negative temperature reaches Front through WM_W and API_Central. The watering has finished and the station weather table shows the active restriction.](../screenshots/release-2/front-weather-block.png){width=100%}

![The next favourable reading clears the weather restriction and station 11 is Available again.](../screenshots/release-2/front-weather-clear.png){width=100%}

![The weather office shows the station's new city and the configuration controls for Central and OpenWeather. We made the changes while the system stayed running.](../screenshots/release-2/weather-office.png){width=100%}

![Front shows the OpenWeather warning while retaining the last reading. The simulated weather location is now Elche.](../screenshots/release-2/front-weather-outage.png){width=100%}

![Registry after the access token expired. Refreshing Monitor's enrolment status produced the verification result 401.](../screenshots/release-2/registry-expiry.png){width=100%}

![After Renew token, station 11 has a new issue time and expiry. The activity table shows renewal and successful verification.](../screenshots/release-2/registry-renewal.png){width=100%}

![Front with a deliberate one-sided key mismatch in the isolated lab run. The communication error is associated with station 11.](../screenshots/release-2/front-key-mismatch.png){width=100%}

![Front after revoking the station key from Central. The station is Out of service until Monitor authenticates again.](../screenshots/release-2/front-key-revoked.png){width=100%}

![Central audit entries visible in Front after reauthentication. The table shows event times, actors, origins, actions and results.](../screenshots/release-2/front-audit.png){width=100%}

<div class="page-break"></div>

# Source code and hand-in {#sources}

The [UA_SD repository snapshot][repository] contains the source used
for this report, including the 30-second Registry access token and the
editable OpenWeather key. The table gives entry points for reading the
code and explaining the same flow during the defence.

| Part | Source to read |
|---|---|
| Central and REST | [WM_Central.py][central] coordinates the NAP and Kafka workers. [api_central.py][api] implements authentication, key revocation, the weather update and dashboard endpoints. [DBManager.py][db] owns the SQLite schema and queued writes. |
| Registry | [Flask API][registry] handles the enrolment routes. [SQLite store][registry-store] issues and verifies credentials, records expiry and stores the activity history. |
| Station | [Monitor transport and supervision][monitor] connects HCP with NAP. [Monitor enrolment][enrol] implements the HTTPS exchanges and writes private credentials. [Engine][engine] owns the local watering state and [station commands][station] apply Kafka operations. |
| Wire protection | [NAP 2.0 specification][nap] and [HCP specification][hcp] define the socket messages. [Python encryption][crypto-py] and [C++ encryption][crypto-cpp] implement the same envelope. [Kafka contracts][readme] document the inner topic payloads and routing. |
| Weather office | [Weather service][weather] runs the poller and publisher. [OpenWeather client][openweather] parses observations. [HTTP server][weather-http] provides city search, assignments and Central configuration. |
| Browser and operators | [Front][front] contains the server and dashboard assets. [WM_FO][fo] contains the operator web interface, Kafka client and batch workflow. |
| Audit and deployment | [AuditManager.py][audit] implements Central's structured audit. [Station Compose and instructions][compose] and [WM_W setup][weather-build] give the container configuration and runtime options. |

## Three decisions in the code

The Registry token's expiry follows directly from its issue time. We
store it with the digest and use the exclusive expiry boundary when
verifying the bearer. This is the setting restored for this delivery.

```python
TOKEN_LIFETIME_SECONDS = 30

# IssuedToken
@property
def expires_at(self):
    return self.issued_at + TOKEN_LIFETIME_SECONDS
```

In Central, we bind the station ID to the encrypted bytes by using it
as associated data. The C++ implementation passes the same associated
data to OpenSSL before it processes the plaintext. [Python encryption][crypto-py] ·
[C++ encryption][crypto-cpp]

```python
nonce = os.urandom(NONCE_BYTES)
aad = str(sid).encode(FORMAT)
ct_and_tag = AESGCM(key).encrypt(nonce, plaintext, aad)
ciphertext, tag = ct_and_tag[:-TAG_BYTES], ct_and_tag[-TAG_BYTES:]
```

In WM_W, a decoded observation makes the weather decision. Its
publisher sends that result, along with the reading, to API_Central.
[Weather service][weather]

```cpp
bool restricted() const { return temperatureC < 0.0 || raining; }
```

The [Release 2 specification][spec] and [correction guide][rubric] set
the assessment scenario and the evidence expected in this report.
The [Release 1 report][release-one] documents the original station
design and tests. The `prompts/` directory keeps the assistant
prompts grouped by student, as required for the hand-in.
[Prompts used for the practical][prompts]

[repository]: https://github.com/NicolasSerranoGarcia/UA_SD/tree/84a1766b4911159a5e49b3951f358d070cabb774
[central]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Central/WM_Central.py
[api]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Central/modules/web/api_central.py
[db]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Central/modules/utils/DBManager.py
[registry]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Registry/src/wm_registry/app.py
[registry-store]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Registry/src/wm_registry/store.py
[monitor]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/WM_WS_M/src/app/app.cpp
[enrol]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/WM_WS_M/src/registry/enrollment.cpp
[engine]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/WM_WS_E/src/engine/engine.cpp
[station]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/WM_WS_E/src/kafka/station.cpp
[nap]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/shared/NAP-protocol-v2.md
[hcp]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/shared/HCP-protocol-spec.md
[crypto-py]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Central/modules/utils/CryptoManager.py
[crypto-cpp]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/shared/station_envelope.cpp
[readme]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/Readme.md
[weather]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_W/src/weather/service.cpp
[openweather]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_W/src/weather/openweather.cpp
[weather-http]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_W/src/http/server.cpp
[front]: https://github.com/NicolasSerranoGarcia/UA_SD/tree/84a1766b4911159a5e49b3951f358d070cabb774/Front
[fo]: https://github.com/NicolasSerranoGarcia/UA_SD/tree/84a1766b4911159a5e49b3951f358d070cabb774/WM_FO
[audit]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_Central/modules/utils/AuditManager.py
[compose]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_WS/BUILDING.md
[weather-build]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/WM_W/BUILDING.md
[spec]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/release2_description.pdf
[rubric]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/correction-guide2.pdf
[release-one]: https://github.com/NicolasSerranoGarcia/UA_SD/blob/84a1766b4911159a5e49b3951f358d070cabb774/docs/report/WaterManagement-report.pdf
[prompts]: https://github.com/NicolasSerranoGarcia/UA_SD/tree/84a1766b4911159a5e49b3951f358d070cabb774/prompts
