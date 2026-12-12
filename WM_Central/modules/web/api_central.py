import uuid
import secrets
import threading
from datetime import datetime, timezone
from flask import Flask, jsonify, request, send_from_directory
from werkzeug.middleware.proxy_fix import ProxyFix

import modules.utils.DBManager as db
import modules.RegistryClient as registry
import modules.shared.shared_state as st
from modules.kafka_clients import send_event

ALGORITHM = "AES-256-GCM"
MAX_SQLITE_INT = (1 << 63) - 1

app = Flask(__name__, static_folder="static")
# Allows you to obtain the client's real IP address from behind Railway's HTTPS proxy.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)

# States from which each command is permitted
ALLOWED = {
    "IRRIGATION": ["Available"],
    "BLOCK": ["Available", "Watering"],
    "ACTIVATE": ["Out of service"],
    "STOP": ["Watering"],
}


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _json_no_store(payload: dict, status_code: int):
    response = jsonify(payload)
    response.headers["Cache-Control"] = "no-store"
    return response, status_code

def _valid_station_id(value) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 0 < value <= MAX_SQLITE_INT

def _valid_duration(duration) -> bool:
    """None = indefinite irrigation. Otherwise it must be a positive integer."""
    if duration is None:
        return True
    return isinstance(duration, int) and not isinstance(duration, bool) and duration > 0

def _dispatch(station_id, cmd, duration=None):
    status = db.get_station_status(station_id)
    if status not in ALLOWED[cmd]:
        return False, f"Cannot {cmd} a station in status '{status}'"
    code = uuid.uuid4().int
    msg = {"operator_id": None, "station_id": station_id, "type": cmd, "operation_code": code}
    if cmd == "IRRIGATION":
        msg["duration"] = duration           # None -> null in the JSON (indefinite)
    st.operation_central_dict[code] = cmd      # it is recorded BEFORE sending
    kcli_send(msg, station_id)
    if cmd == "IRRIGATION":
        st.log(f"Central sent {cmd} command to WS-{station_id} "
               f"({'indefinite duration' if duration is None else f'duration {duration}'})")
    else:
        st.log(f"Central sent {cmd} command to WS-{station_id}")
    return True, code

def kcli_send(msg, station_id):
    send_event(topic="central-ops", msg=msg, key=station_id)

@app.post("/api/auth")
def authenticate_station():
    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _json_no_store({"error": "Invalid JSON body."}, 400)

    station_id = body.get("station_id")
    raw_credential = body.get("credential")

    if not _valid_station_id(station_id) or not isinstance(raw_credential, str) or not raw_credential.strip():
        return _json_no_store({"error": "Missing or invalid 'station_id' or 'credential'."}, 400)

    credential = raw_credential.strip()

    # Always consult WM_Registry first.
    reg_res = registry.verify_station_credential(station_id, credential)

    if reg_res.ok:
        symmetric_key = secrets.token_hex(32)
        issued_at = _utc_now_iso()

        saved = db.upsert_station_auth(
            station_id=reg_res.station_id,
            city=reg_res.city,
            symmetric_key=symmetric_key,
            issued_at=issued_at,
            credential=credential,
            expires_at=reg_res.expires_at,
        )
        if not saved:
            return _json_no_store({"error": "Central database unavailable."}, 503)

        st.log(f"WS-{reg_res.station_id} ({reg_res.city}) authenticated via WM_Registry from {request.remote_addr}")
        return _json_no_store(
            {
                "station_id": reg_res.station_id,
                "city": reg_res.city,
                "algorithm": ALGORITHM,
                "symmetric_key": symmetric_key,
                "issued_at": issued_at,
            },
            200,
        )

    if reg_res.status == "UNAUTHORIZED":
        # Clear the local cache to prevent a revoked station from subsequently gaining access via fallback.
        db.purge_cached_credential(station_id)
        st.log(f"Authentication DENIED for WS-{station_id} from {request.remote_addr} (invalid/revoked credential)")
        return _json_no_store({"error": "Invalid or revoked station credential."}, 401)

    if reg_res.status == "BAD_REQUEST":
        return _json_no_store({"error": reg_res.error or "Invalid authentication request."}, 400)

    if reg_res.status == "TLS_ERROR":
        # Never trigger a fallback in the event of a TLS certificate error
        st.log(f"TLS verification error with WM_Registry while authenticating WS-{station_id}")
        return _json_no_store({"error": "Secure connection to WM_Registry failed."}, 503)

    # Local fallback in SQLite ONLY if WM_Registry is not responding
    if reg_res.should_fallback:
        cached = db.verify_cached_credential(station_id, credential)
        cache_status = cached["status"]

        if cache_status == "VALID":
            symmetric_key = secrets.token_hex(32)
            issued_at = _utc_now_iso()

            # We do not pass `credential` or `expires_at` so as to keep the original cache intact.
            saved = db.upsert_station_auth(
                station_id=station_id,
                city=cached["city"],
                symmetric_key=symmetric_key,
                issued_at=issued_at,
            )
            if not saved:
                return _json_no_store({"error": "Central database unavailable."}, 503)

            st.log(f"WS-{station_id} ({cached['city']}) authenticated via local fallback (WM_Registry unavailable)")
            return _json_no_store(
                {
                    "station_id": station_id,
                    "city": cached["city"],
                    "algorithm": ALGORITHM,
                    "symmetric_key": symmetric_key,
                    "issued_at": issued_at,
                },
                200,
            )

        if cache_status == "EXPIRED":
            db.purge_cached_credential(station_id)
            st.log(f"Authentication DENIED for WS-{station_id} (WM_Registry down and cached credential expired)")
            return _json_no_store({"error": "Cached station credential has expired."}, 401)

        if cache_status == "INVALID":
            st.log(f"Authentication DENIED for WS-{station_id} from {request.remote_addr} (invalid credential in fallback)")
            return _json_no_store({"error": "Invalid or revoked station credential."}, 401)

    st.log(f"WM_Registry is not responding while authenticating WS-{station_id}")
    return _json_no_store({"error": "WM_Registry is not responding."}, 503)


@app.delete("/api/stations/<int:station_id>/key")
def revoke_key(station_id: int):
    if not _valid_station_id(station_id) or not db.check_station(station_id):
        return _json_no_store({"error": f"Station {station_id} does not exist."}, 404)

    ok = db.revoke_station_key(station_id)
    if not ok:
        return _json_no_store({"error": "Failed to revoke station key."}, 503)

    st.log(f"Symmetric key revoked for WS-{station_id} from {request.remote_addr} (status -> Out of service)")
    return _json_no_store(
        {
            "station_id": station_id,
            "revoked": True,
            "status": "Out of service",
        },
        200,
    )

@app.get("/")
def index():
    return send_from_directory(app.static_folder, "index.html")

@app.get("/api/stations")
def stations():
    out = []
    for i, loc, status, op in db.read_all_stations_detailed():
        t = st.telemetry.get(i)
        watering = status == "Watering" and t is not None
        out.append({
            "id": i, "location": loc, "status": status,
            "operator": op if status == "Watering" else None,
            "flux": round(t["flux"], 1) if watering else None,
            "volume": round(t["volume"], 1) if watering else None,
        })
    return jsonify(out)

@app.get("/api/events")
def events():
    return jsonify(st.get_events())

@app.post("/api/stations/<int:station_id>/command")
def command(station_id):
    body = request.get_json(silent=True) or {}
    cmd, duration = body.get("command"), body.get("duration")
    if cmd not in ALLOWED:
        return jsonify(error="Invalid command"), 400
    if not db.check_station(station_id):
        return jsonify(error=f"Station {station_id} does not exist"), 404
    if cmd == "IRRIGATION" and not _valid_duration(duration):
        return jsonify(error="duration must be a positive integer or empty"), 400
    ok, res = _dispatch(station_id, cmd, duration)
    return (jsonify(ok=True, operation_code=res), 202) if ok else (jsonify(error=res), 409)

@app.post("/api/command-all")
def command_all():
    body = request.get_json(silent=True) or {}
    cmd, duration = body.get("command"), body.get("duration")
    if cmd not in ALLOWED:
        return jsonify(error="Invalid command"), 400
    if cmd == "IRRIGATION" and not _valid_duration(duration):
        return jsonify(error="duration must be a positive integer or empty"), 400
    sent, skipped = [], []
    for station_id, *_ in db.read_all_stations_detailed():
        ok, _res = _dispatch(station_id, cmd, duration)
        (sent if ok else skipped).append(station_id)
    return jsonify(sent=sent, skipped=skipped), 202

def start_web(port: int):
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False),
        daemon=True,
    ).start()
    print(f"Web UI listening on port {port}")