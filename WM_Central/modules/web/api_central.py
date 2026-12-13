import uuid
import secrets
import threading
from datetime import datetime, timezone
from flask import Flask, jsonify, request
from flask_cors import CORS
from werkzeug.middleware.proxy_fix import ProxyFix

import modules.utils.DBManager as db
import modules.RegistryClient as registry
import modules.shared.shared_state as st
import modules.utils.NAPManager as nap
import modules.utils.AuditManager as audit
from modules.kafka_clients import send_event

ALGORITHM = "AES-256-GCM"
MAX_SQLITE_INT = (1 << 63) - 1

app = Flask(__name__, static_folder="static")
CORS(app)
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


def _json_no_store(payload: dict | list, status_code: int):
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

def dispatch_command(station_id, cmd, duration=None):
    status = db.get_station_status(station_id)
    if status not in ALLOWED[cmd]:
        return False, f"Cannot {cmd} a station in status '{status}'"

    if cmd in ("IRRIGATION", "ACTIVATE") and st.is_weather_restricted(station_id):
        return False, f"Station WS-{station_id} has an active weather restriction"

    if cmd == "ACTIVATE":
        auth_info = db.get_station_auth_info(station_id)
        if auth_info and auth_info["key_revoked"]:
            return False, f"Station WS-{station_id} key is revoked; monitor must re-authenticate"

    code = uuid.uuid4().int
    msg = {"operator_id": None, "station_id": station_id, "type": cmd, "operation_code": code}
    if cmd == "IRRIGATION":
        msg["duration"] = duration           # None -> null in the JSON (indefinite)
    st.operation_central_dict[code] = cmd      # it is recorded BEFORE sending
    
    # Abort and clean up pending operation if encryption/sending fails
    if not kcli_send(msg, station_id):
        st.operation_central_dict.pop(code, None)
        return False, f"Cannot send encrypted command to WS-{station_id} (no active symmetric key)"
    
    if cmd == "IRRIGATION":
        st.log(
            f"Central sent {cmd} command to WS-{station_id} "
            f"({'indefinite duration' if duration is None else f'duration {duration}'})"
        )
    else:
        st.log(f"Central sent {cmd} command to WS-{station_id}")
    return True, code

def kcli_send(msg, station_id):
    return send_event(topic="central-ops", msg=msg, key=station_id)

def _disconnect_expired_station(station_id: int, reason_msg: str):
    """Invalidates an expired or revoked station's active session and marks it Disconnected."""
    nap.alert_operator_serving(
        station_id,
        reason="DISCONNECTED",
        message=reason_msg,
    )
    st.reset_telemetry(station_id)
    db.invalidate_station_auth(station_id)

@app.post("/api/auth")
def authenticate_station():
    
    body = request.get_json(silent=True)
    source_ip = request.remote_addr or 'unknown'
    
    if not isinstance(body, dict):
        
        audit.log_event(
            actor="WS-UNKNOWN",
            source=source_ip,
            module="API_Central",
            action="auth",
            result="bad_request",
            description="Invalid JSON body in authentication request",
            details={"http_status": 400},
        )
        
        return _json_no_store({"error": "Invalid JSON body."}, 400)

    station_id = body.get("station_id")
    raw_credential = body.get("credential")

    if not _valid_station_id(station_id) or not isinstance(raw_credential, str) or not raw_credential.strip():
        
        valid_sid = station_id if _valid_station_id(station_id) else None
        audit.log_event(
            actor=audit.actor_ws(valid_sid),
            source=source_ip,
            module="API_Central",
            action="auth",
            result="bad_request",
            description="Missing or invalid 'station_id' or 'credential'",
            station_id=valid_sid,
            details={"http_status": 400},
        )
        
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
            
            audit.log_event(
                actor=audit.actor_ws(reg_res.station_id),
                source=source_ip,
                module="API_Central",
                action="auth",
                result="db_error",
                description=f"Central database unavailable while saving auth for WS-{reg_res.station_id}",
                station_id=reg_res.station_id,
                details={"http_status": 503, "city": reg_res.city},
            )
            
            return _json_no_store({"error": "Central database unavailable."}, 503)

        st.log(f"WS-{reg_res.station_id} ({reg_res.city}) authenticated via WM_Registry from {request.remote_addr}")
        
        audit.register_station_ip(reg_res.station_id, source_ip)
        audit.log_event(
            actor=audit.actor_ws(reg_res.station_id),
            source=source_ip,
            module="API_Central",
            action="auth",
            result="ok_registry",
            description=f"Station WS-{reg_res.station_id} authenticated via WM_Registry",
            station_id=reg_res.station_id,
            details={"http_status": 200, "city": reg_res.city},
        )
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
        # Only invalidate an active session if the caller presented this station's cached credential
        session_invalidated = False
        if db.matches_cached_credential(station_id, credential):
            _disconnect_expired_station(
                station_id,
                f"Station WS-{station_id} credential expired or was revoked in WM_Registry",
            )
            session_invalidated = True

        st.log(f"Authentication DENIED for WS-{station_id} from {request.remote_addr} (invalid/expired/revoked credential)")

        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=source_ip,
            module="API_Central",
            action="auth",
            result="denied_registry",
            description=f"Authentication denied for WS-{station_id} by WM_Registry",
            station_id=station_id,
            details={
                "http_status": 401,
                "reason": reg_res.error,
                "session_invalidated": session_invalidated,
            },
        )

        return _json_no_store({"error": "Invalid or revoked station credential."}, 401)

    if reg_res.status == "BAD_REQUEST":
        
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=source_ip,
            module="API_Central",
            action="auth",
            result="bad_request",
            description=f"WM_Registry rejected authentication request for WS-{station_id}",
            station_id=station_id,
            details={"http_status": 400, "reason": reg_res.error},
        )
        
        return _json_no_store({"error": reg_res.error or "Invalid authentication request."}, 400)

    if reg_res.status == "TLS_ERROR":
        # Never trigger a fallback in the event of a TLS certificate error
        st.log(f"TLS verification error with WM_Registry while authenticating WS-{station_id}")
        
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=source_ip,
            module="API_Central",
            action="auth",
            result="tls_error",
            description=f"TLS verification failed with WM_Registry while authenticating WS-{station_id}",
            station_id=station_id,
            details={"http_status": 503, "reason": reg_res.error},
        )
        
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
                
                audit.log_event(
                    actor=audit.actor_ws(station_id),
                    source=source_ip,
                    module="API_Central",
                    action="auth",
                    result="db_error",
                    description=f"Central database unavailable while saving fallback auth for WS-{station_id}",
                    station_id=station_id,
                    details={"http_status": 503, "mode": "fallback"},
                )
                
                return _json_no_store({"error": "Central database unavailable."}, 503)

            st.log(f"WS-{station_id} ({cached['city']}) authenticated via local fallback (WM_Registry unavailable)")
            
            audit.register_station_ip(station_id, source_ip)
            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=source_ip,
                module="API_Central",
                action="auth",
                result="ok_fallback",
                description=f"Station WS-{station_id} authenticated via local fallback (WM_Registry unavailable)",
                station_id=station_id,
                details={"http_status": 200, "city": cached["city"]},
            )
            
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
            _disconnect_expired_station(
                station_id,
                f"Station WS-{station_id} cached credential has expired",
            )
            st.log(f"Authentication DENIED for WS-{station_id} (WM_Registry down and cached credential expired)")

            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=source_ip,
                module="API_Central",
                action="auth",
                result="denied_fallback_expired",
                description=f"Authentication denied for WS-{station_id}: WM_Registry down and cached credential expired",
                station_id=station_id,
                details={"http_status": 401, "session_invalidated": True},
            )

            return _json_no_store({"error": "Cached station credential has expired."}, 401)

        if cache_status == "INVALID":
            st.log(f"Authentication DENIED for WS-{station_id} from {request.remote_addr} (invalid credential in fallback)")
            
            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=source_ip,
                module="API_Central",
                action="auth",
                result="denied_fallback_invalid",
                description=f"Authentication denied for WS-{station_id}: invalid credential in local fallback",
                station_id=station_id,
                details={"http_status": 401},
            )
            
            return _json_no_store({"error": "Invalid or revoked station credential."}, 401)

    st.log(f"WM_Registry is not responding while authenticating WS-{station_id}")
    
    audit.log_event(
        actor=audit.actor_ws(station_id),
        source=source_ip,
        module="API_Central",
        action="auth",
        result="registry_unavailable",
        description=f"WM_Registry is not responding while authenticating WS-{station_id}",
        station_id=station_id,
        details={"http_status": 503, "reason": reg_res.error},
    )
    
    return _json_no_store({"error": "WM_Registry is not responding."}, 503)


@app.delete("/api/stations/<int:station_id>/key")
def revoke_key(station_id: int):
    
    source_ip = request.remote_addr or "unknown"
    
    if not _valid_station_id(station_id) or not db.check_station(station_id):
        
        audit.log_event(
            actor="CENTRAL",
            source=source_ip,
            module="API_Central",
            action="key_revoke",
            result="not_found",
            description=f"Key revocation failed: station WS-{station_id} does not exist",
            station_id=station_id if _valid_station_id(station_id) else None,
            details={"http_status": 404},
        )
        
        return _json_no_store({"error": f"Station {station_id} does not exist."}, 404)

    nap.alert_operator_serving(
        station_id,
        reason="BLOCK",
        message=f"Symmetric key revoked for station WS-{station_id}",
    )
    st.reset_telemetry(station_id)

    ok = db.revoke_station_key(station_id)
    if not ok:
        
        audit.log_event(
            actor="CENTRAL",
            source=source_ip,
            module="API_Central",
            action="key_revoke",
            result="db_error",
            description=f"Failed to persist key revocation for WS-{station_id}",
            station_id=station_id,
            details={"http_status": 503},
        )
        
        return _json_no_store({"error": "Failed to revoke station key."}, 503)

    st.log(f"Symmetric key revoked for WS-{station_id} from {request.remote_addr} (status -> Out of service)")
    
    audit.log_event(
        actor="CENTRAL",
        source=source_ip,
        module="API_Central",
        action="key_revoke",
        result="revoked",
        description=f"Symmetric key revoked for WS-{station_id}",
        station_id=station_id,
        details={"http_status": 200, "new_status": "Out of service"},
    )
    
    return _json_no_store(
        {
            "station_id": station_id,
            "revoked": True,
            "status": "Out of service",
        },
        200,
    )



@app.put("/api/stations/<int:station_id>/weather-restriction")
def set_weather_restriction(station_id: int):
    
    source_ip = request.remote_addr or "unknown"
    
    # Helper for audit all the error requests from WM_W and return the error + the 400 http code to the client
    def _bad_request(msg: str, detail: str):
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_bad_request",
            result="bad_request",
            description=f"Invalid weather update from WM_W: {detail}",
            station_id=station_id if _valid_station_id(station_id) else None,
            details={"http_status": 400, "reason": detail},
        )
        return _json_no_store({"error": msg}, 400)
    
    if not _valid_station_id(station_id):
        return _bad_request("Invalid station_id.", "Invalid station_id")

    body = request.get_json(silent=True)
    if not isinstance(body, dict):
        return _bad_request("Invalid JSON body.", "Malformed JSON")

    raw_city = body.get("city")
    if not isinstance(raw_city, str) or not raw_city.strip():
        return _bad_request("Field 'city' (non-empty string) is required.", "Missing/invalid city")

    stale = body.get("stale", False)
    if not isinstance(stale, bool):
        return _bad_request("Field 'stale' must be a boolean.", "Invalid stale field")

    # Accepts both 'active' and 'restricted'
    raw_active = body.get("active") if "active" in body else body.get("restricted")
    if raw_active is None:
        if not stale:
            return _bad_request("Boolean field 'active' or 'restricted' is required.", "Missing active/restricted")
    elif not isinstance(raw_active, bool):
        return _bad_request("Field 'active'/'restricted' must be a boolean.", "Invalid active/restricted field")

    # Lightweight validation of optional meteorological fields
    weather_data: dict = {"stale": stale}

    if "temperature_c" in body:
        temp = body["temperature_c"]
        if temp is not None and (isinstance(temp, bool) or not isinstance(temp, (int, float))):
            return _bad_request("Field 'temperature_c' must be a number or null.", "Invalid temperature_c field")
        weather_data["temperature_c"] = float(temp) if temp is not None else None

    if "raining" in body:
        raining = body["raining"]
        if raining is not None and not isinstance(raining, bool):
            return _bad_request("Field 'raining' must be a boolean or null.", "Invalid raining field")
        weather_data["raining"] = raining

    for ts_field in ("observed_at", "fetched_at", "error"):
        if ts_field in body:
            val = body[ts_field]
            if val is not None and not isinstance(val, str):
                return _bad_request(f"Field '{ts_field}' must be a string or null.", f"Invalid {ts_field} field")
            weather_data[ts_field] = val

    city = raw_city.strip()
    station_exists = bool(db.check_station(station_id))
    current_status = db.get_station_status(station_id) if station_exists else None

    # Update the city in SQLite on the fly if the station already exists
    if station_exists:
        db.set_station_location(station_id, city)

    prev_rec = st.get_station_weather(station_id) or {}
    was_stale = bool(prev_rec.get("stale", False))

    action, record = st.apply_weather_update(
        station_id=station_id,
        city=city,
        active=raw_active,
        current_status=current_status,
        weather_data=weather_data,
    )

    prev_city = prev_rec.get("city")
    if prev_city and prev_city.strip().lower() != city.lower():
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_city_change",
            result="OK",
            description=f"Station WS-{station_id} city changed from '{prev_city}' to '{city}'",
            station_id=station_id,
            details={"previous_city": prev_city, "new_city": city},
        )

    if record["stale"] and not was_stale:
        st.log(f"[WEATHER ERROR] WS-{station_id} ({city}): {record['error']}")
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_unavailable",
            result="ERROR",
            description=f"OpenWeather unavailable for WS-{station_id} ({city})",
            station_id=station_id,
            details={"city": city, "error": record["error"]},
        )
    elif not record["stale"] and was_stale:
        st.log(f"[WEATHER RESTORED] WS-{station_id} ({city}): OpenWeather connection restored")
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_restored",
            result="OK",
            description=f"OpenWeather connection restored for WS-{station_id} ({city})",
            station_id=station_id,
            details={"city": city},
        )

    if action == "BLOCK_NOW":
        ok, detail = dispatch_command(station_id, "BLOCK")
        st.log(
            f"[WEATHER ALERT] WS-{station_id} ({city}, temp={record['temperature_c']}C, "
            f"rain={record['raining']}): adverse weather -> BLOCK sent (ok={ok})"
        )
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_alert",
            result="BLOCK_SENT" if ok else "BLOCK_FAILED",
            description=f"Adverse weather alert for WS-{station_id} ({city}): immediate BLOCK",
            station_id=station_id,
            details={
                "city": city,
                "temperature_c": record["temperature_c"],
                "raining": record["raining"],
                "deferred": False,
                **({"reason": str(detail)} if not ok else {}),
            },
        )
    elif action == "DEFER_BLOCK":
        st.log(
            f"[WEATHER ALERT] WS-{station_id} ({city}): watering in progress -> "
            f"will switch to Out of service on finish"
        )
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_alert",
            result="BLOCK_DEFERRED",
            description=f"Adverse weather alert for WS-{station_id} ({city}): BLOCK deferred until watering finishes",
            station_id=station_id,
            details={
                "city": city,
                "temperature_c": record["temperature_c"],
                "raining": record["raining"],
                "deferred": True,
            },
        )
    elif action == "ACTIVATE_NOW":
        ok, detail = dispatch_command(station_id, "ACTIVATE")
        if ok:
            st.log(f"[WEATHER CLEARED] WS-{station_id} ({city}): favorable weather -> ACTIVATE sent")
        else:
            st.log(f"[WEATHER CLEARED] WS-{station_id} ({city}): not reactivated ({detail})")
        audit.log_event(
            actor="WM_W",
            source=source_ip,
            module="API_Central",
            action="weather_clear",
            result="ACTIVATE_SENT" if ok else "ACTIVATE_SKIPPED",
            description=f"Weather alert cleared for WS-{station_id} ({city})",
            station_id=station_id,
            details={
                "city": city,
                "temperature_c": record["temperature_c"],
                "raining": record["raining"],
                **({"reason": str(detail)} if not ok else {}),
            },
        )

    return _json_no_store(
        {
            "station_id": station_id,
            "city": city,
            "active": record["active"],
            "action": action,
            "station_registered": station_exists,
            "weather": record,
        },
        200,
    )


@app.get("/api/weather")
def get_weather():
    stations_weather = st.get_all_weather()
    cities_weather = st.get_weather_by_cities()
    global_error = next((rec["error"] for rec in stations_weather if rec.get("error")), None)

    return _json_no_store(
        {
            "error": global_error,
            "cities": cities_weather,
            "stations": stations_weather,
        },
        200,
    )


@app.get("/api/weather/<string:city>")
def get_weather_by_city(city: str):
    reading = st.get_city_weather(city)
    if reading is None:
        return _json_no_store({"error": f"No weather data received yet for city '{city}'."}, 404)
    return _json_no_store(reading, 200)

@app.get("/")
def index():
    return (jsonify(status="Central UP"), 200)


@app.get("/api/stations")
def stations():
    auth_map = db.read_all_station_auth()
    cities_weather = st.get_weather_by_cities()
    out = []

    for i, loc, status, op in db.read_all_stations_detailed():
        t = st.telemetry.get(i)
        watering = status == "Watering" and t is not None

        auth_info = auth_map.get(
            i,
            {
                "registered": False,
                "has_key": False,
                "key_revoked": False,
                "key_issued_at": None,
                "expires_at": None,
            },
        )

        # Prioritize the reading specific to the station; if none exists, use the one for its city.
        w = st.get_station_weather(i)
        if w is None and loc:
            w = cities_weather.get(loc.strip().lower())
        w = w or {}

        out.append(
            {
                "id": i,
                "location": loc,
                "status": status,
                "operator": op if status == "Watering" else None,
                "flux": round(t["flux"], 1) if watering else None,
                "volume": round(t["volume"], 1) if watering else None,
                "comm_error": st.get_comm_error(i),
                "auth": {
                    "registered": auth_info["registered"],
                    "has_key": auth_info["has_key"],
                    "key_revoked": auth_info["key_revoked"],
                    "key_issued_at": auth_info["key_issued_at"],
                    "expires_at": auth_info["expires_at"],
                },
                "weather": {
                    "restricted": bool(w.get("restricted", False)),
                    "pending_block": bool(w.get("pending_block", False)),
                    "blocked_by_weather": bool(w.get("blocked_by_weather", False)),
                    "temperature_c": w.get("temperature_c"),
                    "raining": w.get("raining"),
                    "stale": w.get("stale"),
                    "observed_at": w.get("observed_at"),
                    "fetched_at": w.get("fetched_at"),
                    "error": w.get("error"),
                },
            }
        )

    return _json_no_store(out, 200)


@app.get("/api/operators")
def operators():
    return _json_no_store(db.read_all_operators(), 200)

@app.delete("/api/operators/<int:operator_id>")
def delete_operator(operator_id: int):
    source_ip = request.remote_addr or "unknown"

    if not _valid_station_id(operator_id) or not db.check_operator(operator_id):
        audit.log_event(
            actor="CENTRAL",
            source=source_ip,
            module="API_Central",
            action="operator_delete",
            result="not_found",
            description=f"Operator deletion failed: FO-{operator_id} does not exist",
            operator_id=operator_id if _valid_station_id(operator_id) else None,
            details={"http_status": 404},
        )
        return _json_no_store({"error": f"Operator FO-{operator_id} does not exist."}, 404)

    serving_station = db.get_operator_station_served(operator_id)
    if serving_station is not None:
        audit.log_event(
            actor="CENTRAL",
            source=source_ip,
            module="API_Central",
            action="operator_delete",
            result="conflict",
            description=f"Cannot delete FO-{operator_id}: currently serving WS-{serving_station}",
            station_id=serving_station,
            operator_id=operator_id,
            details={"http_status": 409, "serving_station": serving_station},
        )
        return _json_no_store(
            {"error": f"Cannot delete FO-{operator_id} while it is serving WS-{serving_station}."},
            409,
        )

    ok = db.delete_operator_if_idle(operator_id)
    if not ok:
        current_station = db.get_operator_station_served(operator_id)
        if current_station is not None:
            return _json_no_store(
                {"error": f"Cannot delete FO-{operator_id} while it is serving WS-{current_station}."},
                409,
            )
        audit.log_event(
            actor="CENTRAL",
            source=source_ip,
            module="API_Central",
            action="operator_delete",
            result="db_error",
            description=f"Failed to delete idle operator FO-{operator_id}",
            operator_id=operator_id,
            details={"http_status": 503},
        )
        return _json_no_store({"error": f"Failed to delete operator FO-{operator_id}."}, 503)

    st.log(f"Idle operator FO-{operator_id} deleted from {source_ip}")
    audit.log_event(
        actor="CENTRAL",
        source=source_ip,
        module="API_Central",
        action="operator_delete",
        result="deleted",
        description=f"Idle operator FO-{operator_id} deleted",
        operator_id=operator_id,
        details={"http_status": 200},
    )

    return _json_no_store({"operator_id": operator_id, "deleted": True}, 200)

@app.get("/api/events")
def events():
    return _json_no_store(st.get_events(), 200)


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
    ok, res = dispatch_command(station_id, cmd, duration)
    
    audit.log_event(
        actor="CENTRAL",
        source=request.remote_addr or "unknown",
        module="API_Central",
        action="central_command",
        result="SENT" if ok else "DENIED",
        description=f"Central requested {cmd} on WS-{station_id}",
        station_id=station_id,
        details={
            "command": cmd,
            "duration": duration,
            **({"operation_code": res} if ok else {"reason": res}),
        },
    )
    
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
        ok, _res = dispatch_command(station_id, cmd, duration)
        (sent if ok else skipped).append(station_id)
    
    audit.log_event(
        actor="CENTRAL",
        source=request.remote_addr or "unknown",
        module="API_Central",
        action="central_command",
        result="SENT" if sent else "SKIPPED",
        description=f"Central broadcast command {cmd} to all eligible stations",
        details={
            "command": cmd,
            "duration": duration,
            "scope": "all",
            "sent": sent,
            "skipped": skipped,
        },
    )
    
    return jsonify(sent=sent, skipped=skipped), 202


def start_web(port: int):
    threading.Thread(
        target=lambda: app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False),
        daemon=True,
    ).start()
    print(f"Web UI listening on port {port}")