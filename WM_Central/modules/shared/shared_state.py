import threading
import time
from collections import deque
import modules.utils.AuditManager as audit
from datetime import datetime, timezone

OPENWEATHER_UNAVAILABLE_MSG = (
    "Unable to access the weather. Connection to OpenWeather not available."
)

operation_fo_dict: dict = {}        # operation_code -> (operator_id, command)
operation_central_dict: dict = {}   # operation_code -> command
telemetry: dict = {}                # station_id -> (flux, volume, ts)

_events = deque(maxlen=100)
_lock = threading.Lock()

_weather_state: dict[int, dict] = {}
_weather_lock = threading.Lock()

_comm_errors: dict[int, dict] = {}
_comm_lock = threading.Lock()

def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

def log(text: str):
    with _lock:
        _events.appendleft(f"{datetime.now():%H:%M:%S} {text}")

def get_events() -> list:
    with _lock:
        return list(_events)
    
def update_telemetry(station_id, flux):
    now = time.time()
    flux = float(flux or 0)
    t = telemetry.get(station_id)
    volume = t["volume"] + flux * (now - t["ts"]) / 60 if t else 0.0
    telemetry[station_id] = {"flux": flux, "volume": volume, "ts": now}

def reset_telemetry(station_id):
    telemetry.pop(station_id, None)


def apply_weather_update(
    station_id: int,
    city: str,
    active: bool | None,
    current_status: str | None,
    weather_data: dict | None = None) -> tuple[str, dict]:
    """
    Updates the weather status of a station in an atomic and idempotent manner. 
    Returns (action, record), where action is:
    - "BLOCK_NOW": station is "Available" -> send "BLOCK" immediately
    - "DEFER_BLOCK": station is "Watering" -> allow it to finish, then block it upon completion
    - "ACTIVATE_NOW": alert cancelled for a station blocked due to weather -> send "ACTIVATE"
    - "NONE": no immediate Kafka command (e.g., only the temperature changed, or the action was already applied)
    """
    weather_data = weather_data if weather_data is not None else {}

    with _weather_lock:
        prev = _weather_state.get(station_id, {})
        prev_active = bool(prev.get("active", False))
        prev_blocked = bool(prev.get("blocked_by_weather", False))
        prev_pending = bool(prev.get("pending_block", False))

        effective_active = prev_active if active is None else active

        if effective_active:
            if current_status == "Available":
                action = "NONE" if (prev_active and prev_blocked) else "BLOCK_NOW"
                blocked_by_weather = True
                pending_block = False
            elif current_status == "Watering":
                action = "NONE" if (prev_active and prev_pending) else "DEFER_BLOCK"
                blocked_by_weather = False
                pending_block = True
            else:
                action = "NONE"
                blocked_by_weather = prev_blocked
                pending_block = False
        else:
            pending_block = False
            if prev_blocked and current_status == "Out of service":
                action = "ACTIVATE_NOW"
                blocked_by_weather = False
            else:
                action = "NONE"
                blocked_by_weather = False

        stale = bool(weather_data.get("stale", False))
        explicit_error = weather_data.get("error")
        if stale:
            error_msg = explicit_error or OPENWEATHER_UNAVAILABLE_MSG
        else:
            error_msg = explicit_error

        record = {
            "station_id": station_id,
            "city": city,
            "active": effective_active,
            "restricted": effective_active,
            "temperature_c": weather_data["temperature_c"] if "temperature_c" in weather_data else prev.get("temperature_c"),
            "raining": weather_data["raining"] if "raining" in weather_data else prev.get("raining"),
            "observed_at": weather_data["observed_at"] if "observed_at" in weather_data else prev.get("observed_at"),
            "fetched_at": weather_data["fetched_at"] if "fetched_at" in weather_data else prev.get("fetched_at"),
            "stale": stale,
            "error": error_msg,
            "pending_block": pending_block,
            "blocked_by_weather": blocked_by_weather,
            "updated_at": _utc_now_iso(),
        }
        _weather_state[station_id] = record
        return action, dict(record)

def mark_blocked_by_weather(station_id: int):
    """Marks a station as blocked due to weather after a reconnect-time BLOCK."""
    with _weather_lock:
        rec = _weather_state.get(station_id)
        if rec and rec.get("active"):
            rec["pending_block"] = False
            rec["blocked_by_weather"] = True
            rec["updated_at"] = _utc_now_iso()

def consume_pending_weather_block(station_id: int) -> bool:
    """
    Call upon completion of an irrigation event (ws_finish_conf_handler). 
    If there was a pending weather-based restriction, it consumes it and sets blocked_by_weather=True.
    """
    with _weather_lock:
        rec = _weather_state.get(station_id)
        if rec and rec.get("active") and rec.get("pending_block"):
            rec["pending_block"] = False
            rec["blocked_by_weather"] = True
            rec["updated_at"] = _utc_now_iso()
            return True
        return False


def is_weather_restricted(station_id: int) -> bool:
    with _weather_lock:
        rec = _weather_state.get(station_id)
        return bool(rec and rec.get("active"))


def get_station_weather(station_id: int) -> dict | None:
    with _weather_lock:
        rec = _weather_state.get(station_id)
        return dict(rec) if rec else None


def get_all_weather() -> list[dict]:
    with _weather_lock:
        return [dict(rec) for rec in _weather_state.values()]


def get_weather_by_cities() -> dict[str, dict]:
    """Agrupa las últimas lecturas recibidas por slug de ciudad (en minúsculas)."""
    with _weather_lock:
        cities: dict[str, dict] = {}
        for rec in _weather_state.values():
            slug = rec["city"].strip().lower()
            existing = cities.get(slug)
            if existing is None or rec["updated_at"] >= existing["updated_at"]:
                cities[slug] = {
                    "city": slug,
                    "temperature_c": rec["temperature_c"],
                    "raining": rec["raining"],
                    "restricted": rec["restricted"],
                    "observed_at": rec["observed_at"],
                    "fetched_at": rec["fetched_at"],
                    "stale": rec["stale"],
                    "error": rec["error"],
                    "updated_at": rec["updated_at"],
                }
        return cities


def get_city_weather(city: str) -> dict | None:
    slug = (city or "").strip().lower()
    if not slug:
        return None
    return get_weather_by_cities().get(slug)

def report_comm_error(
    station_id: int | None,
    message: str,
    source: str | None = None,
    module: str = "Central"):
    """Records a communication/decryption incident without duplicating identical log lines."""
    
    if station_id is None:
        log(f"[COMM INCIDENT] {message}")
        audit.log_event(
            actor="UNKNOWN",
            source=source or "unknown",
            module=module,
            action="comm_error",
            result="ERROR",
            description=message)
        return

    with _comm_lock:
        prev = _comm_errors.get(station_id)
        is_new = prev is None or prev.get("message") != message
        _comm_errors[station_id] = {
            "station_id": station_id,
            "message": message,
            "updated_at": _utc_now_iso(),
        }

    if is_new:
        print(f"[COMM INCIDENT] {message}")
        log(f"[COMM INCIDENT] {message}")
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=source or audit.get_station_ip(station_id, default="kafka"),
            module=module,
            action="comm_error",
            result="ERROR",
            description=message,
            station_id=station_id,
        )


def clear_comm_error(
    station_id: int,
    source: str | None = None,
    module: str = "Central"):
    """Clears the active incident as soon as a valid message from that station is decrypted."""
    
    with _comm_lock:
        removed = _comm_errors.pop(station_id, None)

    if removed is not None:
        msg = f"Communication with WS-{station_id} restored."
        print(f"[COMM RESTORED] {msg}")
        log(f"[COMM RESTORED] {msg}")
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=source or audit.get_station_ip(station_id, default="kafka"),
            module=module,
            action="comm_restored",
            result="OK",
            description=msg,
            station_id=station_id,
        )


def get_comm_error(station_id: int) -> str | None:
    """Returns the latest active communication error message for a station, if any."""
    with _comm_lock:
        rec = _comm_errors.get(station_id)
        return rec["message"] if rec else None