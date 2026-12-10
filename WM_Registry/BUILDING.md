# Watering station Registry

WM_Registry is a separate Railway service. It enrolls stations over HTTPS and stores their credentials in its own SQLite database.

## Deploy on Railway

1. Create a service from this repository and set its **Root Directory** to `/WM_Registry`. Railway builds the Dockerfile in that directory. [Railway monorepo deployment](https://docs.railway.com/deployments/monorepo)
2. Attach a volume at `/var/lib/wm-registry`. That is the image's default `DB_DIR`, where Registry stores `stations.db`. [Railway volumes](https://docs.railway.com/volumes)
3. Set `PORT=8000` and use **8000** as the public domain's target port in **Networking → Public Networking**. The Registry domain is `https://uasd-production-752a45b0.up.railway.app`. Railway accepts public HTTPS on 443 and forwards requests to Gunicorn on 8000. [Railway public networking](https://docs.railway.com/networking/public-networking)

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

If Monitor has a credential from before the Registry upgrade, choose **Renew token** to obtain an expiring access token and update the local file. Central's NAP integration still needs to verify the access token against Registry.

If the station loses its saved credential, clear that enrollment from a shell in the running Registry deployment with `python -m wm_registry reset-enrollment --station-id 1`. The station can then register again. [Railway SSH](https://docs.railway.com/cli/ssh)

## Station dashboard

Open `/` to see registered station IDs and cities. The page reads
`GET /api/registry/stations` every three seconds. An enrollment stays
listed when its access token expires and disappears when it is removed.
The list contains only station IDs and cities.

## HTTPS contract

The resource is `/api/registry/stations/{id}` on the Registry service's public HTTPS domain. `{id}` is the station's positive numeric ID.

| Method and path suffix | Bearer credential | Request and response |
| --- | --- | --- |
| `PUT` | None | Send `{"city":"alicante"}`. Returns `201` with `station_id`, `city`, `credential`, `refresh_credential`, `issued_at` and `expires_at`. An enrolled ID returns `409`. |
| `GET` | Valid access token | Returns `200` with `station_id` and `city`. |
| `POST /token` | Renewal credential | Send an empty request body to `/api/registry/stations/{id}/token`. Returns `200` with `station_id`, `city`, `credential`, `issued_at` and `expires_at`. |
| `DELETE` | Valid access token or renewal credential | Returns `204` after revoking the enrollment and both credentials. |

The access token (`credential`) expires after 30 seconds. Registry returns the issue and expiry times in ISO 8601 UTC and stores them in SQLite as Unix timestamps alongside the credential hashes. Keep `refresh_credential` from the registration response. It remains valid until deregistration or an administrative reset. Each renewal replaces the previous access token. Send only the access token to Central.

On startup, Registry migrates old enrollments without issuance timestamps. An existing credential becomes the renewal credential for the same station. Present it to `POST /token` to get an expiring access token. If the original credential was lost, use the administrative reset above.

Central can use `GET` once it receives the access token through NAP. Invalid input returns `400`, denied or expired credentials return `401`, and an unavailable database returns `503`. Registry sends `Cache-Control: no-store` and logs the event, station, peer IP, time and result. On Railway the peer IP can be the proxy address.

## TODO

See the [Release 2 checklist](../TODO.md#registry-and-secure-station-authentication) for TLS over NAP and the remaining Monitor actions.

## Tests

In an active Python 3.12 or newer environment, run:

```sh
python -m pip install -e WM_Registry
python -m unittest discover -s WM_Registry/tests -p 'test_registry.py'
python WM_Registry/tests/monitor_integration.py WM_WS/WM_WS_M/build/cli/WM_WS_M \
  --gui-driver WM_WS/WM_WS_M/build/gui/tests/monitor_registry_gui_driver
```

The integration test uses an existing terminal build and optionally the Qt test driver. Use the corresponding `.exe` paths on Windows. It starts a temporary HTTPS Registry using an OpenSSL test certificate and exercises enrollment, expiry, renewal, restart and deregistration.
