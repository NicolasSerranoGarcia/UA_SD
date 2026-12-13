"""Exercise the Linux Monitor CLI with local HTTPS, encrypted NAP 2.0, and HCP peers.

Run with Python 3, cryptography and OpenSSL 3 available on PATH:
    python3 WM_WS/WM_WS_M/tests/central_auth_integration.py /path/to/cli/WM_WS_M

Add --gui-driver /path/to/monitor_registry_gui_driver to check Qt offscreen.
"""

import argparse
import json
import os
import selectors
import socket
import ssl
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from functools import reduce
from http.server import BaseHTTPRequestHandler, HTTPServer
from operator import xor
from pathlib import Path

from cryptography.hazmat.primitives.ciphers.aead import AESGCM


LOOPBACK = "127.0.0.1"
STATION_PATH = "/api/registry/stations/1"
ACCESS = "a" * 43
REFRESH = "r" * 43
RENEWED = "n" * 43
KEY_HEX = bytes(range(32)).hex()
MALFORMED_KEY_HEX = KEY_HEX[:-1] + "x"
SECRETS = (ACCESS, REFRESH, RENEWED, KEY_HEX, KEY_HEX.upper(), MALFORMED_KEY_HEX)
TIMEOUT = 10


def now():
    return datetime.now(timezone.utc)


class ApiFixture:
    def __init__(self):
        self.requests = []
        self.auth_status = 200
        self.auth_key = KEY_HEX

    @contextmanager
    def serve(self, cert, key):
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_):
                pass

            def handle_request(self):
                length = int(self.headers.get("Content-Length", 0))
                body = json.loads(self.rfile.read(length)) if length else None
                route = (self.command, self.path)
                fixture.requests.append((*route, self.headers.get("Authorization"), body))
                station = {"station_id": 1, "city": "alicante"}
                expiry = (now() + timedelta(days=1)).isoformat()
                if route == ("PUT", STATION_PATH):
                    status = 201
                    payload = {**station, "credential": ACCESS, "refresh_credential": REFRESH, "expires_at": expiry}
                elif route == ("GET", STATION_PATH):
                    status, payload = 200, station
                elif route == ("POST", STATION_PATH + "/token"):
                    status, payload = 200, {**station, "credential": RENEWED, "expires_at": expiry}
                elif route == ("POST", "/api/auth"):
                    status = fixture.auth_status
                    if status == 200:
                        # Central can return the city set by WM_W when using its cached station data.
                        payload = {**station, "city": "elche", "algorithm": "AES-256-GCM", "symmetric_key": fixture.auth_key,
                                   "issued_at": now().isoformat()}
                    else:
                        payload = {"error": "Invalid access token"}
                else:
                    status, payload = 404, {}

                data = json.dumps(payload).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            do_GET = do_PUT = do_POST = handle_request

        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(cert, key)
        with HTTPServer((LOOPBACK, 0), Handler) as server:
            server.socket = context.wrap_socket(server.socket, server_side=True)
            worker = threading.Thread(target=server.serve_forever, daemon=True)
            worker.start()
            try:
                yield f"https://{LOOPBACK}:{server.server_port}"
            finally:
                server.shutdown()
                worker.join()

    def expect_requests(self, expected):
        requests = self.requests[:]
        self.requests.clear()
        for method, path, _, body in requests:
            if (method, path) == ("POST", "/api/auth"):
                assert isinstance(body, dict) and type(body.get("station_id")) is int, (
                    "Central authentication must send a numeric station ID"
                )
        writes = [request for request in requests if request[:2] != ("GET", STATION_PATH)]
        assert writes == expected, "Unexpected API request order, payload, or authorization header"


@contextmanager
def child(command, env=None):
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT, env=env) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.wait()


def read_until(stream, marker, source="OpenSSL"):
    data = bytearray()
    deadline = time.monotonic() + TIMEOUT
    with selectors.DefaultSelector() as selector:
        selector.register(stream, selectors.EVENT_READ)
        while not data.endswith(marker):
            remaining = deadline - time.monotonic()
            assert remaining > 0 and selector.select(remaining), f"Timed out waiting for {marker!r} from {source}"
            byte = os.read(stream.fileno(), 1)
            if not byte:
                output = data.decode(errors="replace") if source == "Monitor" else ""
                assert_no_secrets(output)
                raise AssertionError(f"{source} stopped before sending {marker!r}\n{output}")
            data.extend(byte)
    return bytes(data)


def nap_frame(body):
    checksum = reduce(xor, body, 0)
    return body + f"#{checksum:02X}#FIN".encode()


def exchange_nap(listener, request, ack, *, tamper=False, activated=None):
    with listener.accept()[0] as peer, peer.makefile("rb") as stream:
        peer.settimeout(TIMEOUT)
        line = stream.readline(2048)
        assert line.startswith(b"{") and line.endswith(b"\n"), "Expected the NAP 2.0 JSON envelope"
        envelope = json.loads(line)
        assert type(envelope["station_id"]) is int and envelope["station_id"] == 1
        cipher = AESGCM(bytes.fromhex(KEY_HEX))
        nonce = bytes.fromhex(envelope["nonce"])
        frame = cipher.decrypt(nonce, bytes.fromhex(envelope["ciphertext"] + envelope["tag"]), b"1")
        assert frame == nap_frame(request), "Unexpected NAP payload, sequence, or checksum"
        reply_nonce = os.urandom(12)
        reply = cipher.encrypt(reply_nonce, nap_frame(ack), b"1")
        tag = bytearray(reply[-16:])
        if tamper:
            tag[0] ^= 1
        response = dict(station_id=1, nonce=reply_nonce.hex(),
                        ciphertext=reply[:-16].hex(), tag=tag.hex())
        peer.sendall(json.dumps(response).encode() + b"\n")
        if tamper:
            assert stream.read(1) == b"", "Monitor should discard and close an unauthenticated response"
        if activated is not None:
            assert activated.wait(TIMEOUT), "Engine did not receive activation after the encrypted NAP ACK"


def serve_engine(listener, activated, station_key):
    connection, _ = listener.accept()
    with connection, connection.makefile("rb") as stream:
        connection.settimeout(TIMEOUT)
        assert stream.readline() == b"ID 1\n", "Unexpected HCP station identification"
        assert station_key.read_bytes() == b"1\n" + bytes.fromhex(KEY_HEX), "Engine received the wrong key"
        assert not station_key.stat().st_mode & 0o077, "Station key is accessible to other users"
        connection.sendall(b"OK")
        saw_health_check = False
        while command := stream.read(2):
            assert command in (b"HC", b"AC"), "Unexpected HCP command"
            if command == b"HC":
                saw_health_check = True
            connection.sendall(b"OK")
            if command == b"AC":
                assert saw_health_check, "Engine activated before its health check"
                activated.set()


def assert_no_secrets(output):
    assert all(secret not in output for secret in SECRETS), "Monitor exposed a credential or symmetric key"


def check_monitor_output(result, output):
    output = output.decode(errors="replace")
    assert_no_secrets(output)
    assert result == 0, output
    return output


def auth_request(token):
    return ("POST", "/api/auth", None, {"station_id": 1, "credential": token})


def run(executable, root, gui=False):
    cert, key = root / "https.crt", root / "https.key"
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                    "-subj", "/CN=localhost", "-addext", f"subjectAltName=IP:{LOOPBACK}",
                    "-keyout", str(key), "-out", str(cert)], check=True, capture_output=True, timeout=TIMEOUT)
    api = ApiFixture()
    log = root / "monitor.log"
    credential = root / "state" / "1.credential"
    station_key = root / "station" / "key"
    with api.serve(cert, key) as origin:
        def command(central_port, engine_port):
            return [str(executable), "--ws-id", "1", "--monitor-location", "alicante", "--registry-url", origin,
                    "--registry-ca-file", str(cert), "--registry-state-dir", str(credential.parent),
                    "--central-api-url", origin, "--central-api-ca-file", str(cert),
                    "--central-hostname", LOOPBACK, "--central-port", str(central_port),
                    "--engine-ip", LOOPBACK, "--engine-port", str(engine_port), "--log-file", str(log),
                    "--station-key-file", str(station_key),
                    "--nap-interval-ms", "500"]

        with socket.create_server((LOOPBACK, 0)) as central, socket.create_server((LOOPBACK, 0)) as engine:
            central.settimeout(TIMEOUT)
            central_port = central.getsockname()[1]
            engine.settimeout(TIMEOUT)
            activated = threading.Event()
            args = command(central_port, engine.getsockname()[1])
            env = {**os.environ, "QT_QPA_PLATFORM": "offscreen"} if gui else None
            with ThreadPoolExecutor(max_workers=1) as pool, child(args, env) as monitor:
                if not gui:
                    prompt = read_until(monitor.stdout, b"\n> ", "Monitor")
                    assert_no_secrets(prompt.decode(errors="replace"))
                    monitor.stdin.write(b"b\n")
                    monitor.stdin.flush()
                    result = read_until(monitor.stdout, b"\n> ", "Monitor").decode(errors="replace")
                    assert_no_secrets(result)
                    assert "Authenticated with Central. Starting secure monitoring." in result, result
                worker = pool.submit(serve_engine, engine, activated, station_key)
                if not gui:
                    exchange_nap(central, b"NAP#2.0#1#2#1#OK", b"NAP#2.0#1#3#1", tamper=True)
                    assert not activated.is_set(), "A forged ACK must not activate Engine"
                exchange_nap(central, b"NAP#2.0#1#2#1#OK", b"NAP#2.0#1#3#1", activated=activated)
                if not gui:
                    deadline = time.monotonic() + 2
                    while True:
                        monitor.stdin.write(b"p\n")
                        monitor.stdin.flush()
                        view = read_until(monitor.stdout, b"\n> ", "Monitor").decode(errors="replace")
                        assert_no_secrets(view)
                        assert view.startswith("\nStation "), view
                        assert "Invalid or unauthenticated NAP" not in view, view
                        if "Monitoring: Secure NAP connected." in view:
                            break
                        assert time.monotonic() < deadline, view
                        time.sleep(.05)
                output, _ = monitor.communicate(input=None if gui else b"q\n", timeout=TIMEOUT)
                output = check_monitor_output(monitor.returncode, output)
                if not gui:
                    assert not output, output
                    assert "reporting failed: Invalid or unauthenticated NAP" in log.read_text()
                worker.result(timeout=TIMEOUT)

        api.expect_requests([("PUT", STATION_PATH, None, {"city": "alicante"}), auth_request(ACCESS)])
        original = credential.read_bytes()
        assert KEY_HEX.encode() not in original, "Monitor persisted the Central symmetric key"
        assert not station_key.exists(), "Stopping Monitor left its key file behind"
        if gui:
            return

        # A listening socket exposes any attempted TCP connection, even if TLS fails.
        with socket.create_server((LOOPBACK, 0)) as central, socket.create_server((LOOPBACK, 0)) as engine:
            args = command(central.getsockname()[1], engine.getsockname()[1])

            def terminal(commands):
                result = subprocess.run(args, input=commands, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                        timeout=TIMEOUT)
                output = check_monitor_output(result.returncode, result.stdout)
                for listener in (central, engine):
                    listener.setblocking(False)
                    try:
                        connection, _ = listener.accept()
                    except BlockingIOError:
                        continue
                    connection.close()
                    raise AssertionError("Rejected authentication started a NAP or HCP connection")
                return output

            api.auth_status = 401
            output = terminal(b"a\nq\n")
            assert "Central rejected the access token. Choose Renew token" in output, output
            api.expect_requests([auth_request(ACCESS)])
            assert credential.read_bytes() == original, "Central rejected auth and Monitor changed the credential"

            api.auth_status = 404
            output = terminal(b"a\nq\n")
            assert "Central authentication failed. See the activity log." in output, output
            assert "HTTP 404" not in output, output
            assert "[Central][HTTPS] POST returned HTTP 404" in log.read_text()
            api.expect_requests([auth_request(ACCESS)])

            api.auth_status = 200
            api.auth_key = MALFORMED_KEY_HEX
            output = terminal(b"n\nauthenticate\nq\n")
            assert "Token renewed." in output, output
            assert "Central returned invalid authentication data." in output, output
            api.expect_requests([("POST", STATION_PATH + "/token", f"Bearer {REFRESH}", None), auth_request(RENEWED)])
            assert credential.read_bytes() != original, "Registry renewal failed to update the saved credential"
            assert not station_key.exists(), "Rejected authentication created a key file"

            second = ApiFixture()
            second.auth_status = 404
            with second.serve(cert, key) as new_origin:
                previous = credential.read_bytes()
                switch = f"c\n{new_origin}\n{new_origin}\n\n\n".encode()
                output = terminal(switch + b"r\na\nq\n")
                assert "Connections saved. Not registered." in output, output
                assert "Central authentication failed." in output, output
                second.expect_requests([("PUT", STATION_PATH, None, {"city": "alicante"}), auth_request(ACCESS)])
                api.expect_requests([])
                assert credential.read_bytes() == previous
                assert "Registered." in terminal(b"q\n")
                assert (second.requests[-1][0], second.requests[-1][1]) == ("GET", STATION_PATH)
                output = terminal(f"c\n{origin}\n{origin}\n\n\na\nq\n".encode())
                assert "Connections saved. Registered." in output, output
                api.expect_requests([auth_request(RENEWED)])

    assert_no_secrets(log.read_text())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cli", type=lambda path: Path(path).resolve())
    parser.add_argument("--gui-driver", type=lambda path: Path(path).resolve())
    arguments = parser.parse_args()
    with tempfile.TemporaryDirectory() as directory:
        run(arguments.cli, Path(directory))
    if arguments.gui_driver:
        with tempfile.TemporaryDirectory() as directory:
            run(arguments.gui_driver, Path(directory), gui=True)
    print("Monitor Central authentication checks passed.")
