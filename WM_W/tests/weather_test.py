import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit
from urllib.request import Request, urlopen


class Fixture:
    def __init__(self):
        self.lock = threading.Lock()
        self.condition = None
        self.polls = []
        self.writes = []
        self.fail_first_write = True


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
        with self.server.state.lock:
            self.server.state.polls.append((target.path, parse_qs(target.query), time.monotonic()))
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

    def get(path):
        try:
            with urlopen(base + path, timeout=0.4) as reply:
                return reply.status, json.load(reply)
        except HTTPError as error:
            return error.code, json.load(error)
        except (OSError, URLError):
            return 0, {}

    def snapshot(city="alicante"):
        return get("/weather/" + city)[1]

    def updates(**fields):
        with state.lock:
            return [(path, payload) for path, payload, failed in state.writes
                    if not failed and all(payload.get(key) == value for key, value in fields.items())]

    def delivered_to_both(**fields):
        return {path for path, _ in updates(**fields)} == {
            f"/api/stations/{i}/weather-restriction" for i in (1, 2)
        }

    with tempfile.TemporaryDirectory() as folder:
        config = Path(folder) / "cities.json"
        config.write_text(json.dumps({"cities": {"alicante": {"latitude": 38.3, "longitude": -0.4}},
                                      "stations": {"1": "alicante", "2": "alicante"}}), encoding="utf-8")
        output = Path(folder) / "wm-w.log"
        launch = [executable, "--config-file", str(config), "--port", str(port),
                  "--central-api-url", upstream, "--openweather-api-url", upstream]
        environment = {**os.environ, "OPENWEATHER_API_KEY": "dummy-test-key",
                       "WM_W_EDITOR_TOKEN": "fixture-editor-token"}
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
                eventually(lambda: process.poll() is not None or get("/health")[0] == 200)
                assert process.poll() is None, "WM_W exited instead of starting the service"
                with urlopen(base + "/") as panel:
                    assert panel.headers.get_content_type() == "text/html"
                assert get("/api/dashboard")[1]["cities"] == ["alicante"]
                assert get("/weather/missing")[0] == 404
                unavailable = dict(stale=True, temperature_c=None, raining=None,
                                   observed_at=None, fetched_at=None)
                eventually(lambda: delivered_to_both(city="alicante", **unavailable))
                assert get("/weather/alicante")[0] == 503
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
                config.write_text("{", encoding="utf-8")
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
                config.write_text(json.dumps({"cities": {"elche": {"latitude": 38.2, "longitude": -0.7}},
                                              "stations": {"1": "elche", "2": "elche"}}), encoding="utf-8")
                eventually(lambda: get("/weather/elche")[0] == 503)
                assert get("/weather/alicante")[0] == 404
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

                def reassign(city, token=None):
                    headers = {"Content-Type": "application/json"}
                    if token:
                        headers["Authorization"] = "Bearer " + token
                    request = Request(base + "/api/stations/1/city", method="PUT",
                                      data=json.dumps({"city": city}).encode(), headers=headers)
                    try:
                        with urlopen(request, timeout=1) as response:
                            return response.status
                    except HTTPError as error:
                        return error.code

                saved = json.loads(config.read_text())
                saved["cities"]["alicante"] = {"latitude": 38.3, "longitude": -0.4}
                config.write_text(json.dumps(saved))
                assert reassign("alicante") == 401
                assert reassign("unknown", "fixture-editor-token") == 400
                assert reassign("alicante", "fixture-editor-token") == 202
                assert json.loads(config.read_text())["stations"] == {"1": "alicante", "2": "elche"}
                eventually(lambda: any(path.endswith("/1/weather-restriction")
                                       for path, _ in updates(city="alicante", active=False)))
                dashboard = get("/api/dashboard")[1]
                assert dashboard["editable"] and dashboard["cities"] == ["alicante", "elche"]
                station = next(item for item in dashboard["stations"] if item["id"] == "1")
                assert station["city"] == "alicante" and station["reading"]["temperature_c"] == 0
            except Exception:
                print(output.read_text(encoding="utf-8", errors="replace"))
                raise
            finally:
                process.terminate()
                process.wait(timeout=5)
                mock.shutdown()
                mock.server_close()
        log_contents = output.read_text(encoding="utf-8")
        assert "dummy-test-key" not in log_contents and "fixture-editor-token" not in log_contents


if __name__ == "__main__":
    run(sys.argv[1])
