# Watering station Registry

WM_Registry is a separate Railway service. It enrolls stations over HTTPS and stores their credentials in its own SQLite database.

## Deploy on Railway

1. Create a service from this repository and set its **Root Directory** to `/WM_Registry`. Railway builds the Dockerfile in that directory. [Railway monorepo deployment](https://docs.railway.com/deployments/monorepo)
2. Attach a volume at `/var/lib/wm-registry`. That is the image's default `DB_DIR`, where Registry stores `stations.db`. [Railway volumes](https://docs.railway.com/volumes)
3. Set `PORT=8080` and use **8080** as the public domain's target port in **Networking → Public Networking**. The Registry domain is `https://registry-web.up.railway.app`. Railway accepts public HTTPS on 443 and forwards requests to Gunicorn on 8080. [Railway public networking](https://docs.railway.com/networking/public-networking)

## Enroll a station

Run Monitor from the repository root. It uses the deployed Registry domain by default. Supply `--registry-url` to use a different HTTPS origin.

```sh
./WM_WS/WM_WS_M/build/WM_WS_M --ws-id 1 --monitor-location alicante \
  --registry-state-dir state/monitor-credentials
```

Or run Monitor in the existing station Compose project.

```sh
docker compose -f WM_WS/compose.yaml -p ws-1 run --rm --build --no-deps \
  monitor ./build/WM_WS_M --ws-id 1 --monitor-location alicante \
  --registry-state-dir /var/lib/wm-ws/registry
```

Choose **Register**. Monitor sends its ID and city over HTTPS and saves the 30-second access token, its expiry and the renewal credential in the private station file. Any client can register an unused ID. Registry rejects a second registration for an enrolled ID.

Use **Refresh status** (`P`) to check whether the current access token is valid. Wait 30 seconds after registration, check its status, then use **Renew token** (`N` or `renew`) to obtain a new one. Monitor keeps the renewal credential if the access token has expired or Registry is unavailable. **Deregister** can use the renewal credential after the access token has expired.

If Monitor has a credential from before the Registry upgrade, choose **Renew token** to obtain an expiring access token and update the local file.

If the station loses its saved credential, clear that enrollment from a shell in the running Registry deployment with `python -m wm_registry reset-enrollment --station-id 1`. The station can then register again. [Railway SSH](https://docs.railway.com/cli/ssh)

## Station dashboard

Open `/` to see each station's registration city, access token status, issuance
time and expiration. The page refreshes every two seconds. An enrollment stays
listed when its access token expires and disappears when it is removed.

The activity table shows up to 100 recent station API operations, including
enrollment, verification, renewal and deregistration. Each entry shows the time,
station ID, operation and HTTP result. HTTP 4xx responses appear for registered
stations. Events are stored in the Registry SQLite database and survive a restart
with the same database. The dashboard exposes only these fields and the token
metadata listed above.

## HTTPS contract

The station resource is `/api/registry/stations/{id}` on the Registry service's public HTTPS domain. `{id}` must be an integer from `1` to `9223372036854775807`.

| Request | Bearer credential | Successful response |
| --- | --- | --- |
| `PUT /api/registry/stations/{id}` | None | Send `{"city":"alicante"}`. Returns `201` with `station_id`, `city`, `credential`, `refresh_credential`, `issued_at` and `expires_at`. |
| `GET /api/registry/stations/{id}` | Valid access token | Returns `200` with `station_id` (integer), `city` and `expires_at` (ISO 8601 UTC). |
| `POST /api/registry/stations/{id}/token` | Renewal credential | Send an empty request body. Returns `200` with `station_id`, `city`, the new `credential`, `issued_at` and `expires_at`. |
| `DELETE /api/registry/stations/{id}` | Valid access token or renewal credential | Returns `204` with an empty body after revoking the enrollment and both credentials. |
| `GET /api/registry/stations` | None | Returns `200` with a `stations` array. List entries contain `station_id` as a decimal string and `city`. |
| `GET /api/registry/dashboard` | None | Returns `200` with `stations` and `activity`. Stations include `station_id`, `city`, `token_status` (`valid`, `expired` or `pending`), `issued_at` and `expires_at`. Activity entries include `timestamp`, `station_id`, `action` (`enroll`, `verify`, `renew` or `revoke`) and HTTP `status`. IDs are decimal strings and timestamps use ISO 8601 UTC. |

| HTTP status | When Registry returns it |
| --- | --- |
| `200 OK` | Registry verified an access token, renewed it, or returned station or dashboard data. |
| `201 Created` | Registry enrolled the station and issued its two credentials. |
| `204 No Content` | Registry removed the enrollment and revoked its credentials. |
| `400 Bad Request` | The numeric ID is zero or exceeds the supported range, or the enrollment body is malformed, too large, or missing a valid lowercase city slug. |
| `401 Unauthorized` | The requested station is unregistered, or the required Bearer credential is missing, invalid, expired or revoked. |
| `404 Not Found` | The URL does not match a resource, for example a station path with a nonnumeric ID. |
| `405 Method Not Allowed` | The HTTP method is unsupported for the requested resource. |
| `409 Conflict` | `PUT` tried to enroll an already registered station ID, including one whose access token expired. |
| `503 Service Unavailable` | Registry could not read or write SQLite. |

`credential` and `refresh_credential` are opaque, case-sensitive strings of 43 URL-safe Base64 characters. They are generated from 32 random bytes each. The access token expires after 30 seconds. The renewal credential remains valid until deregistration or an administrative reset. Each renewal replaces the previous access token.

Monitor sends `credential` in `POST /api/auth` to Central. Central forwards the raw value as `Authorization: Bearer <credential>` in its `GET /api/registry/stations/{id}` request. Registry hashes it with SHA-256 and compares it with the stored digest. Central uses `expires_at` from the verified response for its local cache when Registry is unavailable.

On startup, Registry migrates old enrollments without issuance timestamps. An existing credential becomes the renewal credential for the same station. Present it to `POST /token` to get an expiring access token. If the original credential was lost, use the administrative reset above.

Registry sends `Cache-Control: no-store` and logs credential operations with the station, peer IP, time and result. On Railway the peer IP can be the proxy address.

## TODO

See the [Release 2 checklist](../TODO.md#registry-and-secure-station-authentication) for the remaining integration tasks.

## Tests

In an active Python 3.12 or newer environment, run:

```sh
python -m pip install -e WM_Registry
python -m unittest discover -s WM_Registry/tests -p 'test_registry.py'
python WM_Registry/tests/monitor_integration.py WM_WS/WM_WS_M/build/cli/WM_WS_M \
  --gui-driver WM_WS/WM_WS_M/build/gui/tests/monitor_registry_gui_driver
```

The integration test uses an existing terminal build and optionally the Qt test driver. Use the corresponding `.exe` paths on Windows. It starts a temporary HTTPS Registry using an OpenSSL test certificate and exercises enrollment, expiry, renewal, restart and deregistration.
