"""Run the Monitor menus against a temporary HTTPS Registry."""

import argparse
import json
import os
import sqlite3
import ssl
import subprocess
import tempfile
import threading
from contextlib import closing
from pathlib import Path

from flask import request
from werkzeug.serving import make_server

from wm_registry.app import create_app
from wm_registry.store import reset_enrollment


def run(cli, gui):
    with tempfile.TemporaryDirectory() as directory:
        root = Path(directory)
        cert, key = root / "registry.crt", root / "registry.key"
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                        "-subj", "/CN=localhost", "-addext", "subjectAltName=DNS:localhost,IP:127.0.0.1",
                        "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True)
        db = root / "test.db"
        app = create_app(db)
        issued = []
        verified = []
        drop = set()
        pause_renewal = threading.Event()
        renewal_committed = threading.Event()
        resume_renewal = threading.Event()

        def expire(station):
            with closing(sqlite3.connect(db)) as connection, connection:
                connection.execute("UPDATE registry_enrollments SET expires_at = 0 WHERE station_id = ?", (station,))

        @app.after_request
        def lose_reply(response):
            if request.method == "GET":
                verified.append(request.view_args["station_id"])
            if response.status_code == 201 or (request.method == "POST" and response.status_code == 200):
                payload = response.json
                issued.extend(payload[key] for key in ("credential", "refresh_credential") if key in payload)
                if payload["station_id"] == 2 and response.status_code == 201:
                    expire(2)
                if payload["station_id"] == 3 and response.status_code == 201:
                    # Mimic a Monitor file saved before Registry introduced expiring tokens.
                    with closing(sqlite3.connect(db)) as connection, connection:
                        connection.execute("""
                            UPDATE registry_enrollments
                            SET refresh_digest = credential_digest, credential_digest = NULL,
                                issued_at = NULL, expires_at = NULL WHERE station_id = 3
                        """)
                    response.set_data(app.json.dumps({key: payload[key] for key in ("station_id", "city", "credential")}))
            if request.method == "POST" and response.status_code == 200 and pause_renewal.is_set():
                renewal_committed.set()
                resume_renewal.wait(4)
            if request.method in drop and response.status_code in (200, 201, 204):
                return app.response_class(status=503)
            return response

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        server = make_server("127.0.0.1", 0, app, threaded=True, ssl_context=context)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()

        def params(station, trust=True):
            args = ["--registry-url", f"https://127.0.0.1:{server.server_port}", "--ws-id", str(station),
                    "--log-file", str(root / "monitor.log"), "--registry-state-dir", str(root / "state")]
            return args + (["--registry-ca-file", str(cert)] if trust else [])

        def terminal(commands, expected, trust=True, station=1, city="alicante"):
            result = subprocess.run([str(cli), *params(station, trust), "--monitor-location", city],
                                    input=commands.encode(),
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=15)
            output = result.stdout.decode(errors="replace")
            assert result.returncode == 0 and expected in output, output
            assert all(secret not in output for secret in issued)
            return output

        saved = root / "state" / "1.credential"
        try:
            output = terminal("r\nq\n", "Could not complete the request to Registry.", trust=False)
            assert "SSL certificate problem" not in output
            assert "[Registry][HTTPS] PUT failed:" in (root / "monitor.log").read_text()
            assert not saved.exists()
            terminal("r\nq\n", "Registered. Awaiting secure Central activation.")
            assert saved.is_file()
            original = saved.read_bytes()
            if os.name == "nt":
                assert all(secret.encode() not in original for secret in issued)
            else:
                assert not (saved.stat().st_mode & 0o077)
                assert {"credential", "refresh_credential", "expires_at"} <= json.loads(original).keys()
            terminal("q\n", "Registered. Awaiting secure Central activation.")
            expire(1)
            checks = verified.count(1)
            terminal("p\nq\n", "Access token expired or invalid. Choose Renew token.")
            assert verified.count(1) == checks + 2
            assert saved.read_bytes() == original
            drop.add("POST")
            terminal("n\nq\n", "The saved credential was kept")
            assert saved.read_bytes() == original
            drop.clear()
            terminal("renew\nq\n", "Token renewed.")
            assert saved.read_bytes() != original
            if os.name != "nt":
                assert not (saved.stat().st_mode & 0o077)
            terminal("q\n", "Registered. Awaiting secure Central activation.")
            terminal("n\nq\n", "Registered for a different city.", city="valencia")
            terminal("q\n", "Registered. Awaiting secure Central activation.")
            pause_renewal.set()
            with subprocess.Popen([str(cli), *params(1)], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT) as renewing:
                # A previous process can leave its temporary file behind if stopped during a save.
                stale = saved.with_name(f"{saved.name}.tmp.{renewing.pid}")
                stale.touch(mode=0o600)
                try:
                    renewing.stdin.write(b"n\nq\n")
                    renewing.stdin.flush()
                    assert renewal_committed.wait(5)
                    terminal("d\nq\n", "Another Monitor is updating this station's credentials.")
                finally:
                    resume_renewal.set()
                output, _ = renewing.communicate(timeout=10)
                assert renewing.returncode == 0 and b"Token renewed." in output, output
                assert all(secret.encode() not in output for secret in issued)
                assert not stale.exists()
            pause_renewal.clear()
            terminal("q\n", "Registered. Awaiting secure Central activation.")
            expire(1)
            drop.add("DELETE")
            terminal("d\nq\n", "The saved credential was kept")
            assert saved.is_file()
            drop.clear()
            terminal("p\nn\nq\n", "Registry rejected the renewal credential.")
            assert saved.is_file()
            terminal("d\nq\n", "The local credential was removed.")
            assert not saved.exists()

            drop.add("PUT")
            output = terminal("r\nq\n", "Registration failed. See the activity log.")
            assert "HTTP 503" not in output
            assert "[Registry][HTTPS] PUT returned HTTP 503" in (root / "monitor.log").read_text()
            assert not saved.exists()
            drop.clear()
            terminal("r\nq\n", "This station ID is already registered.")
            assert reset_enrollment(db, 1)
            terminal("r\nd\nq\n", "Deregistered. The local credential was removed.")
            assert not saved.exists()

            terminal("r\nq\n", "Registered. Awaiting secure Central activation.", station=3)
            terminal("q\n", "Access token expired or invalid. Choose Renew token.", station=3)
            terminal("n\nq\n", "Token renewed.", station=3)
            terminal("p\nq\n", "Registered. Awaiting secure Central activation.", station=3)
            expire(3)
            terminal("d\nq\n", "Deregistered. The local credential was removed.", station=3)
            assert not (root / "state" / "3.credential").exists()

            if gui is not None:
                result = subprocess.run([str(gui), *params(2)], timeout=25, capture_output=True,
                                        env={**os.environ, "QT_QPA_PLATFORM": "offscreen"})
                assert result.returncode == 0, result.stdout + result.stderr
                assert not (root / "state" / "2.credential").exists()
                if os.name != "nt":
                    settings = json.loads((root / "state" / "2.endpoints.json").read_text())
                    assert settings["nap_port"] == 40932
                assert all(secret.encode() not in result.stdout + result.stderr for secret in issued)
            assert all(secret not in (root / "monitor.log").read_text() for secret in issued)
        finally:
            server.shutdown()
            server.server_close()
            worker.join()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("cli", type=lambda path: Path(path).resolve())
    parser.add_argument("--gui-driver", type=lambda path: Path(path).resolve())
    arguments = parser.parse_args()
    run(arguments.cli, arguments.gui_driver)
    print("Monitor HTTPS enrollment checks passed.")
