import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen


class Fixture:
    def __init__(self):
        self.lock = threading.Lock()
        self.condition = None
        self.polls = []
        self.writes = []
        self.fail_first_write = True
        self.searching = threading.Event()
        self.continue_search = threading.Event()
        self.api_key = "dummy-test-key"


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def reply(self, status, body=None):
        data = json.dumps(body).encode() if body is not None else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        target = urlsplit(self.path)
        query = parse_qs(target.query)
        with self.server.state.lock:
            accepted = query.get("appid") == [self.server.state.api_key]
        if not accepted:
            return self.reply(401)
        if target.path == "/geo/1.0/direct":
            assert query["limit"] == ["5"]
            if query["q"] == ["slow"]:
                self.server.state.searching.set()
                self.server.state.continue_search.wait(2)
            if query["q"] == ["unavailable"]:
                return self.reply(503)
            places = {
                "Alicante": [
                    {"name": "Alacant", "local_names": {"es": "Alicante"}, "state": "Comunidad Valenciana",
                     "country": "ES", "lat": 38.3, "lon": -0.4},
                    {"name": "Alicante", "country": "PH", "lat": 10.1, "lon": 122.8},
                ],
                "Elche, ES": [{"name": "Elche", "country": "ES", "lat": 38.2, "lon": -0.7}],
            }
            return self.reply(200, places.get(query["q"][0], []))
        with self.server.state.lock:
            self.server.state.polls.append((target.path, query, time.monotonic()))
            condition = self.server.state.condition
        if condition is None:
            return self.reply(429)
        temp, codes = condition
        self.reply(200, {"main": {"temp": temp}, "weather": [{"id": i} for i in codes],
                         "rain": {"1h": 1}, "dt": 1760000000})

    def do_PUT(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        with self.server.state.lock:
            failed = self.server.state.fail_first_write
            self.server.state.fail_first_write = False
            self.server.state.writes.append((self.path, body, failed))
        self.reply(503 if failed else 204)


def eventually(check, timeout=8):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        result = check()
        if result:
            return result
        time.sleep(0.05)
    raise AssertionError("Expected service behavior was not observed")


def run(executable):
    state = Fixture()
    mock = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    mock.state = state
    worker = threading.Thread(target=mock.serve_forever, daemon=True)
    worker.start()
    with socket.socket() as port_holder:
        port_holder.bind(("127.0.0.1", 0))
        port = port_holder.getsockname()[1]
    upstream = f"http://127.0.0.1:{mock.server_port}"
    base = f"http://127.0.0.1:{port}"
    def request(path, method="GET", body=None, headers=None):
        headers = dict(headers or {})
        if body is not None:
            headers["Content-Type"] = "application/json"
        call = Request(base + path, method=method, headers=headers,
                       data=json.dumps(body).encode() if body is not None else None)
        try:
            with urlopen(call, timeout=1) as reply:
                return reply.status, json.load(reply)
        except HTTPError as error:
            return error.code, json.load(error)
        except (OSError, URLError):
            return 0, {}

    def search(name):
        return request("/api/cities/search?" + urlencode({"q": name}))

    def assign(station, city, method="POST"):
        return request(f"/api/stations/{station}/city", method, {"city": city})[0]

    def snapshot(city="alicante"):
        return request("/weather/" + city)[1]

    def updates(**fields):
        with state.lock:
            return [(path, payload) for path, payload, failed in state.writes
                    if not failed and all(payload.get(key) == value for key, value in fields.items())]

    def delivered_to_both(**fields):
        return {path for path, _ in updates(**fields)} == {
            f"/api/stations/{i}/weather-restriction" for i in (1, 2)
        }

    with tempfile.TemporaryDirectory() as folder:
        database = Path(folder) / "stations.db"
        api_key = Path(folder) / "openweather.key"
        api_key.write_text("dummy-test-key\n")
        output = Path(folder) / "wm-w.log"
        launch = [executable, "--database", str(database), "--port", str(port),
                  "--central-api-url", upstream, "--openweather-api-url", upstream,
                  "--openweather-api-key-file", str(api_key)]
        environment = {**os.environ, "WM_W_SETTINGS_TOKEN": "fixture-settings-token", "WM_W_LOCAL_SETTINGS": "0"}
        with socket.socket() as occupied:
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                occupied.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            occupied.bind(("0.0.0.0", port))
            occupied.listen()
            failed = subprocess.run(launch, env=environment, capture_output=True, timeout=5)
            assert failed.returncode != 0, "WM_W should reject a port that is already occupied"
        with state.lock:
            assert not state.polls and not state.writes
        with output.open("w") as log:
            process = subprocess.Popen(launch, env=environment,
                                       stdout=log, stderr=subprocess.STDOUT)
            try:
                eventually(lambda: process.poll() is not None or request("/health")[0] == 200)
                assert process.poll() is None, "WM_W exited instead of starting the service"
                with urlopen(base + "/") as panel:
                    assert panel.headers.get_content_type() == "text/html"
                    page = panel.read().decode()
                    assert "Añadir seguimiento" in page and "Conexión con Central" in page
                    assert "fixture-settings-token" not in page and "dummy-test-key" not in page
                assert request("/api/dashboard")[1]["stations"] == []
                assert request("/weather/missing")[0] == 404
                assert search("unavailable")[0] == 502
                assert search("Zzz") == (200, {"cities": []})
                with ThreadPoolExecutor(max_workers=1) as pool:
                    pending = pool.submit(search, "slow")
                    try:
                        assert state.searching.wait(1)
                        assert request("/health")[0] == 200
                    finally:
                        state.continue_search.set()
                    assert pending.result() == (200, {"cities": []})
                code, found = search("Alicante")
                assert code == 200 and len(found["cities"]) == 2
                alicante, other_alicante = found["cities"]
                assert alicante["slug"] == "alicante" and alicante["label"].endswith("(ES)")
                assert other_alicante["label"].endswith("(PH)")
                assert assign("01", alicante) == 400
                assert assign("1", {**alicante, "longitude": 181}) == 400
                assert assign("1", alicante, method="PUT") == 404
                assert assign("1", alicante) == 201
                assert assign("1", other_alicante) == 409
                assert assign("2", alicante) == 201
                assert request("/api/dashboard")[1]["cities"] == ["alicante"]
                unavailable = dict(stale=True, temperature_c=None, raining=None,
                                   observed_at=None, fetched_at=None)
                eventually(lambda: delivered_to_both(city="alicante", **unavailable))
                assert request("/weather/alicante")[0] == 503
                for _, payload in updates(city="alicante", **unavailable):
                    assert payload == {"city": "alicante", **unavailable}
                with state.lock:
                    assert len(state.polls) == 1 and state.writes[0][2]
                    assert any(write[:2] == state.writes[0][:2] and not write[2] for write in state.writes)
                    path, query, tick = state.polls[0]
                    assert path == "/data/2.5/weather"
                    assert query["units"] == ["metric"] and query["appid"] == ["dummy-test-key"]
                    assert query["lat"] == ["38.3"] and query["lon"] == ["-0.4"]
                    state.condition = (-0.1, [800])
                eventually(lambda: snapshot().get("restricted") is True)
                first = snapshot()
                assert first["temperature_c"] == -0.1 and not first["raining"] and not first["stale"]
                assert first["observed_at"].endswith("Z") and first["fetched_at"].endswith("Z")
                eventually(lambda: delivered_to_both(
                    city="alicante", active=True, restricted=True, temperature_c=-0.1, raining=False,
                    stale=False, observed_at=first["observed_at"], fetched_at=first["fetched_at"]))
                with state.lock:
                    assert 3.5 <= state.polls[1][2] - tick <= 4.8, "Expected a four-second poll"
                    state.condition = None
                eventually(lambda: snapshot().get("stale") is True)
                eventually(lambda: delivered_to_both(city="alicante", stale=True,
                                                     fetched_at=first["fetched_at"], temperature_c=-0.1))
                for _, payload in updates(stale=True):
                    assert "active" not in payload and "restricted" not in payload
                assert snapshot()["restricted"] and not updates(active=False)
                with state.lock:
                    state.condition = (11, [800, 500])
                eventually(lambda: snapshot().get("raining") is True)
                eventually(lambda: delivered_to_both(city="alicante", active=True, stale=False, raining=True,
                                                     temperature_c=11))
                assert not updates(active=False)
                with state.lock:
                    state.condition = None
                code, found = search("Elche, ES")
                assert code == 200 and len(found["cities"]) == 1
                elche = found["cities"][0]
                assert assign("1", elche, "PUT") == 202
                assert assign("2", elche, "PUT") == 202
                assert request("/weather/elche")[0] == 503
                assert request("/weather/alicante")[0] == 404
                eventually(lambda: delivered_to_both(city="elche", **unavailable))
                for _, payload in updates(city="elche"):
                    assert payload == {"city": "elche", **unavailable}
                with state.lock:
                    state.condition = (0, [800])
                eventually(lambda: snapshot("elche").get("temperature_c") == 0)
                eventually(lambda: delivered_to_both(city="elche", active=False, temperature_c=0,
                                                     raining=False, stale=False))
                assert snapshot("elche")["restricted"] is False
                assert not updates(city="alicante", active=False)

                assert assign("1", "unknown", "PUT") == 400
                assert assign("1", alicante, "PUT") == 202
                eventually(lambda: any(path.endswith("/1/weather-restriction")
                                       for path, _ in updates(city="alicante", active=False)))
                dashboard = request("/api/dashboard")[1]
                assert dashboard["editable"] and dashboard["cities"] == ["alicante", "elche"]
                station = next(item for item in dashboard["stations"] if item["id"] == "1")
                assert station["city"] == "alicante" and station["reading"]["temperature_c"] == 0
                assert station["city_label"] == "Alicante, Comunidad Valenciana (ES)"

                settings = "/api/settings/central"
                new_url = upstream + "/replacement"
                new_settings = {"central_api_url": new_url}
                remote = {"X-Forwarded-For": "192.0.2.1"}
                assert request(settings, "PUT", new_settings, remote)[0] == 403
                assert request(settings, "PUT", {"central_api_url": "file:///central"})[0] == 400
                assert request("/api/dashboard", headers=remote)[1]["central_settings"] == {"access": "token"}
                authorized = {**remote, "Authorization": "Bearer fixture-settings-token"}
                assert request(settings, "PUT", new_settings, authorized) == (200, new_settings)
                assert request("/api/dashboard")[1]["central_settings"] == {"access": "local", **new_settings}
                for station_id in (1, 2):
                    eventually(lambda: any(path == f"/replacement/api/stations/{station_id}/weather-restriction"
                                           for path, _ in updates(active=False)))

                key_settings = "/api/settings/openweather"
                rotated_key = "rotated-test-key"
                key_body = {"api_key": rotated_key}
                assert request(key_settings, "PUT", key_body, remote)[0] == 403
                assert request(key_settings, "PUT", {"api_key": "  "}, authorized)[0] == 400
                assert request(key_settings, headers=authorized)[0] == 405
                with state.lock:
                    prior_polls = len(state.polls)
                    state.api_key = rotated_key
                assert request(key_settings, "PUT", key_body, authorized) == (200, {"configured": True})
                assert search("Alicante")[0] == 200
                def polled_with_new_key():
                    with state.lock:
                        return any(q.get("appid") == [rotated_key] for _, q, _ in state.polls[prior_polls:])
                eventually(polled_with_new_key)
                dashboard = request("/api/dashboard")[1]
                assert dashboard["openweather_configured"]
                assert rotated_key not in json.dumps(dashboard)
                assert rotated_key not in urlopen(base + "/").read().decode()
                if os.name == "posix":
                    assert database.stat().st_mode & 0o077 == 0

                api_key.unlink()
                process.terminate()
                process.wait(timeout=5)
                process = subprocess.Popen(launch, env=environment, stdout=log, stderr=subprocess.STDOUT)
                eventually(lambda: request("/health")[0] == 200)
                restored = request("/api/dashboard")[1]
                saved = restored["stations"]
                assert {item["id"]: item["city"] for item in saved} == {"1": "alicante", "2": "elche"}
                assert restored["central_settings"] == {"access": "local", **new_settings}
                assert restored["openweather_configured"] and search("Alicante")[0] == 200
                assert not (Path(folder) / "cities.json").exists()

                process.terminate()
                process.wait(timeout=5)
                bootstrap = [executable, "--database", str(Path(folder) / "empty.db"),
                             "--port", str(port), "--openweather-api-url", upstream]
                bootstrap_env = {**environment, "OPENWEATHER_API_KEY": "", "OPENWEATHER_API_KEY_FILE": ""}
                process = subprocess.Popen(bootstrap, env=bootstrap_env, stdout=log, stderr=subprocess.STDOUT)
                eventually(lambda: request("/health")[0] == 200)
                assert not request("/api/dashboard")[1]["openweather_configured"]
                assert search("Alicante")[0] == 502
                assert request(key_settings, "PUT", key_body)[0] == 200
                assert search("Alicante")[0] == 200
            except Exception:
                print(output.read_text(encoding="utf-8", errors="replace"))
                raise
            finally:
                process.terminate()
                process.wait(timeout=5)
                mock.shutdown()
                mock.server_close()
        log_contents = output.read_text(encoding="utf-8")
        assert all(secret not in log_contents for secret in ("dummy-test-key", "rotated-test-key", "fixture-settings-token"))


if __name__ == "__main__":
    run(sys.argv[1])
