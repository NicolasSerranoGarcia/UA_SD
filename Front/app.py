import os
from flask import Flask, jsonify, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

DEFAULT_API_CENTRAL_URL = "http://127.0.0.1:8000"
DEFAULT_POLL_INTERVAL_MS = 1000
MIN_POLL_INTERVAL_MS = 500
DEFAULT_PORT = 3000

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


def _get_api_central_url() -> str:
    """Returns the configured API_Central base URL without a trailing slash."""
    raw = os.getenv("API_CENTRAL_URL", DEFAULT_API_CENTRAL_URL).strip()
    return (raw or DEFAULT_API_CENTRAL_URL).rstrip("/")


def _get_poll_interval_ms() -> int:
    """Parses the frontend polling interval (ms) with a safe lower bound."""
    raw = os.getenv("POLL_INTERVAL_MS", str(DEFAULT_POLL_INTERVAL_MS)).strip()
    try:
        value = int(raw)
        return max(value, MIN_POLL_INTERVAL_MS)
    except ValueError:
        return DEFAULT_POLL_INTERVAL_MS


def _get_port() -> int:
    """Reads Railway's PORT first, falling back to FRONT_PORT or DEFAULT_PORT."""
    raw = os.getenv("PORT") or os.getenv("FRONT_PORT") or str(DEFAULT_PORT)
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_PORT


@app.get("/")
def index():
    response = send_from_directory(STATIC_DIR, "index.html")
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.get("/config.json")
def config():
    """Exposes runtime configuration so the browser never needs hardcoded URLs."""
    response = jsonify(
        {
            "api_central_url": _get_api_central_url(),
            "poll_interval_ms": _get_poll_interval_ms(),
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response, 200


@app.get("/health")
def health():
    return jsonify({"service": "WM_Front", "status": "ok"}), 200


if __name__ == "__main__":
    host = os.getenv("HOST", "0.0.0.0")
    port = _get_port()
    print(f"WM_Front listening on http://{host}:{port} -> API_Central: {_get_api_central_url()}")
    app.run(host=host, port=port, threaded=True, use_reloader=False)