# WaterManagement Release 2 TODO

Open requirements from the [Release 2 specification](release2_description.pdf) and the [Release 2 correction guide](correction-guide2.pdf), checked against the current checkout. The guide carries over the [Release 1 criteria](correction-guide.pdf). Deployment and demo items below need verification on the final setup.

## Registry and secure station authentication

Registry already offers HTTPS enrollment, verification and deregistration. Monitor can register, deregister and check its saved credential. Central's current NAP activation checks whether the station ID exists in its database. FOs already register on their first request. [Registry API](WM_Registry/src/wm_registry/app.py) · [Monitor enrollment](WM_WS/WM_WS_M/src/registry/enrollment.cpp) · [Central NAP handler](WM_Central/modules/utils/NAPManager.py)

- [x] Issue a 30-second Registry token for the lab flow. Store the hash, UTC `issued_at` and `expires_at` in Registry's database. Return `401` for expired tokens and support getting a fresh token. Handle existing credentials that have no timestamps. [Registry HTTPS contract](WM_Registry/BUILDING.md#https-contract)
- [x] Save the access token, expiry and renewal credential in Monitor. Add manual renewal in terminal and Qt, support older credential files and keep the saved credentials when Registry is unavailable.
- [ ] Add TLS to the initial NAP authentication exchange. Monitor must verify Central's certificate and hostname before sending the station ID and token. Central must verify them with Registry over HTTPS and distinguish invalid, expired or unknown credentials from a Registry outage.
- [ ] Create or update Central's station record on successful authentication and bind subsequent health reports and activation to the authenticated station. Replace the legacy registration and activation path that relies on the station ID alone.
- [ ] Add **Authenticate** and **Register and authenticate** to Monitor's terminal and Qt menus alongside **Register**. Connect successful authentication to normal Engine supervision and provide reauthentication from the menu. Keep the Registry and Central addresses configurable.
- [ ] Demonstrate the Registry API from an external client. Show enrollment, verification with valid and invalid credentials, and deregistration. In Monitor, register, wait 30 seconds, show Central's rejection, then request a fresh token and authenticate successfully.

## Encryption and key changes

Engine currently sends and reads JSON through Kafka. FO consumes station telemetry directly, so adding payload encryption needs a compatible path for FO readings. [Engine Kafka service](WM_WS/WM_WS_E/src/kafka/service.cpp) · [FO Kafka client](WM_FO/modules/kafka_clients.py)

- [ ] Have Central issue and manage a distinct symmetric key per station and return it to Monitor over the secure connection. Pass the key from Monitor to Engine and configure key storage outside the source code. Keep credentials and key material out of logs and dashboard responses.
- [ ] Implement symmetric encryption for Central–station messages on the selected queues or sockets and document the message format and choice of algorithm. Preserve station routing, command confirmations, recovery and pending results. Keep FO's current readings and results working without requiring FO to use station keys.
- [ ] Detect wrong or unreadable encryption keys and report the incident in Engine, Central and Front. Verify that only the affected station loses communication and that it recovers when its keys match again.
- [ ] Add a Central action to revoke a specific station's key and put that station Out of Service. Restore service after Monitor reauthenticates and installs the replacement key, subject to the station's remaining blocks or faults.

## Weather, API and Front

WM_W already polls OpenWeather every four seconds, reloads the station and city file, and sends restriction updates. Central still lacks the receiving route. Its existing dashboard reads station states and events from Flask. [WM_W REST contract](WM_W/BUILDING.md) · [Central API](WM_Central/modules/web/web_api.py)

- [ ] Implement `PUT /api/stations/{id}/weather-restriction` in `API_Central` so WM_W can apply and cancel restrictions. Make retries safe and show the effective city, weather readings, active alerts, cancellations and stale readings in Central and Front.
- [ ] Connect weather restrictions to Engine. On rain or a temperature below 0 °C, refuse new starts, including manual starts, and let an active irrigation finish normally before the station becomes Out of Service. An idle station can become unavailable immediately. Agree on how to demonstrate this with indefinite watering.
- [ ] Clear only the weather restriction when conditions improve. Preserve administrative blocks, leaks and authentication failures. Demonstrate rain and frost, a return to good weather and a city change while the system is running.
- [ ] Expand `API_Central` to expose operators, current irrigations, station registration and activation, token status, weather, alerts, status messages and errors. Expose status and expiry information for tokens and keep the bearer values private.
- [ ] Complete the public Front using `API_Central`. Show the Release 2 fields alongside the existing station colours, flow, litres, current operator and controls. Verify that multiple browsers can view the same system state simultaneously.

## Audit and recovery

Central currently keeps a short in-memory event feed with text messages. Registry has its own structured request log. The report also notes that FO loses its displayed session on restart. [Central event feed](WM_Central/modules/shared/shared_state.py) · [Registry audit](WM_Registry/src/wm_registry/app.py) · [Release 1 report](docs/report/source/WaterManagement-report.md)

- [ ] Add Central's structured audit log with date and time, actor and source IP, action and parameters or description. Cover authentication successes and failures, leaks, station state changes, blocks, key revocations and errors. Define how to capture the FO's source IP, since the current Kafka request does not carry it to Central.
- [ ] Preserve Central's pending operation tracking across a restart. Central currently keeps the pending operation dictionaries in memory. Verify that a command acknowledged just after Central restarts still updates the correct station and reaches the originating FO.
- [ ] Restore the original FO's irrigation result after a restart. Verify this with an FO crash during irrigation and completion while it is offline.
- [ ] Verify that existing irrigation can continue if Front, `API_Central`, WM_W or Registry is unavailable. Restart each failed component and demonstrate recovery with the minimum number of restarts. Show controlled errors and restoration messages on the affected interfaces, including Central and Front for unavailable OpenWeather and Monitor for unavailable Registry or Central.
- [ ] Rerun the Release 1 scenarios on the integrated Release 2 setup. Cover timed and indefinite irrigation, local and remote controls, blocking and activation, leaks and repairs, abrupt Engine and Monitor exits, Central loss during watering, and recovery of pending measurements and results.

## Deployment and hand-in

- [ ] Verify the complete Docker deployment. Cloud runs Central, `API_Central`, SQLite, Kafka, Front and Registry. Lab PC 1 runs WM_W and multiple FOs. Lab PC 2 runs multiple Monitor and Engine pairs. Update the launch instructions for secure station startup and verify new instances and abrupt stops without rebuilding in the lab.
- [ ] Verify the final GitHub layout and instructor access. Include the Release 2 modules, `Readme.md`, `Nombres.txt` and the prompts used for this release.
- [ ] Update the report for Release 2 with component and protocol descriptions, source code, detailed deployment steps, test results and integrated screenshots. Include the encryption rationale and screenshots of token expiry, key mismatch and recovery, and weather restriction and restoration.
- [ ] Complete the student column of the Release 2 correction guide, print it double-sided and rehearse launching and explaining the integrated system from the report.

## Optional items in the guide

- [ ] Kafka TLS, SSL/SASL authentication and ACLs.
- [ ] Station identification at Registry using a certificate, which may be self-signed.
- [ ] WS–Central authentication through a REST API.
