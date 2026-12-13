import json
import logging
import os
import threading
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from typing import Any

DB_DIR = os.getenv("DB_DIR", "./data")
DEFAULT_LOG_FILENAME = "logs.jsonl"
DEFAULT_MAX_BYTES = 5 * 1024 * 1024  # 5 MB per rotated file
DEFAULT_BACKUP_COUNT = 3

# Keys that must never be persisted in plaintext in audit entries
_SENSITIVE_KEYS = {
    "credential",
    "symmetric_key",
    "key",
    "key_hex",
    "token",
    "authorization",
    "password",
    "secret",
}

_logger_lock = threading.Lock()
_audit_logger: logging.Logger | None = None
_active_log_path: str | None = None

_ip_cache_lock = threading.Lock()
_station_ip_cache: dict[int, str] = {}


def _utc_now_iso() -> str:
    """Returns the current UTC timestamp in ISO-8601 format (YYYY-MM-DDTHH:MM:SSZ)."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_bool_env(name: str, default: bool = True) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _sanitize_value(value: Any) -> Any:
    """Recursively redacts sensitive keys and coerces non-JSON values safely."""
    if isinstance(value, dict):
        sanitized: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if key_str.lower() in _SENSITIVE_KEYS:
                sanitized[key_str] = "[REDACTED]"
            else:
                sanitized[key_str] = _sanitize_value(v)
        return sanitized

    if isinstance(value, (list, tuple)):
        return [_sanitize_value(item) for item in value]

    if isinstance(value, (str, int, float, bool)) or value is None:
        return value

    return str(value)


def _resolve_log_path(log_path: str | None = None) -> str:
    if log_path:
        return log_path
    env_path = os.getenv("AUDIT_LOG_FILE")
    if env_path and env_path.strip():
        return env_path.strip()
    log_dir = os.getenv("DB_DIR", DB_DIR)
    return os.path.join(log_dir, DEFAULT_LOG_FILENAME)


def init_audit_logger(
    log_path: str | None = None,
    to_stdout: bool | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    backup_count: int = DEFAULT_BACKUP_COUNT) -> str:
    """
    Initializes (or reconfigures) the thread-safe JSONL audit logger.
    Returns the active path to logs.jsonl.
    """
    global _audit_logger, _active_log_path

    resolved_path = _resolve_log_path(log_path)
    enable_stdout = _parse_bool_env("AUDIT_TO_STDOUT", True) if to_stdout is None else to_stdout

    with _logger_lock:
        logger = logging.getLogger("wm_central.audit")

        # Close existing handlers if reconfiguring (e.g., during tests)
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
            try:
                handler.close()
            except Exception:
                pass

        formatter = logging.Formatter("%(message)s")

        parent_dir = os.path.dirname(os.path.abspath(resolved_path))
        os.makedirs(parent_dir, exist_ok=True)

        file_handler = RotatingFileHandler(
            resolved_path,
            maxBytes=max_bytes,
            backupCount=backup_count,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

        if enable_stdout:
            stream_handler = logging.StreamHandler()
            stream_handler.setFormatter(formatter)
            logger.addHandler(stream_handler)

        logger.setLevel(logging.INFO)
        logger.propagate = False

        _audit_logger = logger
        _active_log_path = resolved_path
        return resolved_path


def _get_logger() -> logging.Logger:
    if _audit_logger is None:
        init_audit_logger()
    assert _audit_logger is not None
    return _audit_logger


def get_log_path() -> str:
    """Returns the currently configured path to logs.jsonl."""
    if _active_log_path is None:
        return _resolve_log_path()
    return _active_log_path


def register_station_ip(station_id: int | None, ip: str | None):
    """Caches the latest known IP address for a watering station (from HTTP or NAP TCP)."""
    if station_id is None or not ip:
        return
    cleaned_ip = str(ip).strip()
    if not cleaned_ip:
        return
    with _ip_cache_lock:
        _station_ip_cache[int(station_id)] = cleaned_ip


def get_station_ip(station_id: int | None, default: str = "kafka") -> str:
    """Returns the last cached IP for a station, or `default` if not seen yet."""
    if station_id is None:
        return default
    with _ip_cache_lock:
        return _station_ip_cache.get(int(station_id), default)


def actor_ws(station_id: int | None) -> str:
    return f"WS-{station_id}" if station_id is not None else "WS-UNKNOWN"


def actor_fo(operator_id: int | None) -> str:
    return f"FO-{operator_id}" if operator_id is not None else "FO-UNKNOWN"


def log_event(
    *,
    actor: str,
    source: str,
    module: str,
    action: str,
    result: str,
    description: str,
    station_id: int | None = None,
    operator_id: int | None = None,
    details: dict[str, Any] | None = None,) -> dict[str, Any]:
    """
    Writes a structured single-line JSON entry to logs.jsonl (and stdout if enabled).
    Never raises on I/O or serialization errors so operational threads stay resilient.
    """
    entry: dict[str, Any] = {
        "timestamp": _utc_now_iso(),
        "actor": str(actor),
        "source": str(source) if source else "unknown",
        "module": str(module),
        "action": str(action),
        "result": str(result),
        "description": str(description),
    }

    if station_id is not None:
        entry["station_id"] = station_id
    if operator_id is not None:
        entry["operator_id"] = operator_id
    if details:
        entry["details"] = _sanitize_value(details)

    try:
        line = json.dumps(entry, ensure_ascii=False, separators=(",", ":"))
        _get_logger().info(line)
    except Exception as e:
        print(f"[AUDIT ERROR] Could not write audit log entry: {e}")

    return entry


def close_audit_logger():
    """Flushes and closes file handlers cleanly on Central shutdown."""
    global _audit_logger

    with _logger_lock:
        if _audit_logger is None:
            return
        for handler in list(_audit_logger.handlers):
            try:
                handler.flush()
                handler.close()
            except Exception:
                pass
            _audit_logger.removeHandler(handler)
        _audit_logger = None


if __name__ == "__main__":
    import tempfile

    with tempfile.TemporaryDirectory() as tmp_dir:
        test_file = os.path.join(tmp_dir, "logs.jsonl")
        init_audit_logger(log_path=test_file, to_stdout=True)

        register_station_ip(1, "203.0.113.10")

        log_event(
            actor=actor_ws(1),
            source=get_station_ip(1),
            module="API_Central",
            action="auth",
            result="ok_registry",
            description="Station WS-1 authenticated via WM_Registry",
            station_id=1,
            details={
                "http_status": 200,
                "city": "alicante",
                "symmetric_key": "should_never_appear",
                "credential": "secret_token",
            },
        )

        log_event(
            actor=actor_fo(13),
            source="kafka",
            module="WM_Central",
            action="fo_command",
            result="SENT",
            description="FO-13 requested IRRIGATION on WS-1",
            station_id=1,
            operator_id=13,
            details={"command": "IRRIGATION", "duration": 60, "operation_code": 1001},
        )

        log_event(
            actor="WM_W",
            source="198.51.100.25",
            module="API_Central",
            action="weather_alert",
            result="BLOCK_SENT",
            description="Weather alert activated for WS-1 (alicante): freezing temperature",
            station_id=1,
            details={"city": "alicante", "temperature_c": -1.5, "deferred": False},
        )

        close_audit_logger()

        with open(test_file, "r", encoding="utf-8") as fh:
            lines = [json.loads(line) for line in fh if line.strip()]

        assert len(lines) == 3
        assert lines[0]["details"]["symmetric_key"] == "[REDACTED]"
        assert lines[0]["details"]["credential"] == "[REDACTED]"
        assert lines[1]["source"] == "kafka"
        assert lines[2]["actor"] == "WM_W"
        print(f"AuditManager self-test OK ({len(lines)} entries verified).")