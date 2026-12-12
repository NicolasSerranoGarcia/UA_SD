import os
import argparse
from dataclasses import dataclass
import requests

DEFAULT_TIMEOUT = 5.0
DEFAULT_REGISTRY_URL = "https://registry-web.up.railway.app"

@dataclass(frozen=True)
class RegistryResult:
    status: str  # "OK" | "UNAUTHORIZED" | "BAD_REQUEST" | "UNAVAILABLE" | "TLS_ERROR"
    status_code: int | None
    station_id: int | None = None
    city: str | None = None
    expires_at: str | None = None
    error: str | None = None

    @property
    def ok(self) -> bool:
        return self.status == "OK"

    @property
    def should_fallback(self) -> bool:
        return self.status == "UNAVAILABLE"


def _parse_verify_tls(value: str | bool | None) -> bool | str:
    if isinstance(value, bool):
        return value
    if value is None:
        return True
    cleaned = value.strip()
    lowered = cleaned.lower()
    if lowered == "false":
        return False
    if lowered in ("", "true"):
        return True
    return cleaned  # Path to a .pem certificate for local tests

# For security
_registry_base_url: str = (
    os.getenv("REGISTRY_URL", DEFAULT_REGISTRY_URL).strip().rstrip("/")
    or DEFAULT_REGISTRY_URL)
_verify_tls: bool | str = _parse_verify_tls(os.getenv("REGISTRY_CA_CERT", "true"))
_default_timeout: float = float(os.getenv("REGISTRY_TIMEOUT", DEFAULT_TIMEOUT))


def configure_registry(
    base_url: str | None = None,
    ca_cert: str | bool | None = None,
    timeout: float | None = None):
    """Allows configuring the URL, TLS CA, and timeout via the CLI or environment variables."""
    
    global _registry_base_url, _verify_tls, _default_timeout

    if base_url:
        _registry_base_url = base_url.strip().rstrip("/")
    if ca_cert is not None:
        _verify_tls = _parse_verify_tls(ca_cert)
    if timeout is not None and timeout > 0:
        _default_timeout = float(timeout)


def get_registry_url() -> str:
    return _registry_base_url


def verify_station_credential(
    station_id: int,
    credential: str,
    timeout: float | None = None) -> RegistryResult:
    """
    Validate the credential of a WS against WM_Registry: 
    GET /api/registry/stations/{station_id} 
    Authorization: Bearer <credential>
    """
    
    if isinstance(station_id, bool) or not isinstance(station_id, int) or station_id <= 0:
        return RegistryResult(
            status="BAD_REQUEST",
            status_code=400,
            error="Invalid station ID.",
        )

    if not isinstance(credential, str) or not credential.strip():
        return RegistryResult(
            status="UNAUTHORIZED",
            status_code=401,
            error="Missing station credential.",
        )

    url = f"{_registry_base_url}/api/registry/stations/{station_id}"
    headers = {
        "Authorization": f"Bearer {credential.strip()}",
        "Accept": "application/json",
    }
    req_timeout = _default_timeout if timeout is None else timeout

    try:
        response = requests.get(
            url,
            headers=headers,
            timeout=req_timeout,
            verify=_verify_tls,
        )
    except requests.exceptions.SSLError as e:
        return RegistryResult(
            status="TLS_ERROR",
            status_code=None,
            error=f"TLS verification failed with WM_Registry: {e}",
        )
    except requests.exceptions.RequestException as e:
        return RegistryResult(
            status="UNAVAILABLE",
            status_code=None,
            error=f"WM_Registry is not responding: {e}",
        )

    if response.status_code == 200:
        try:
            payload = response.json()
            returned_id = int(payload["station_id"])
            city = str(payload["city"]).strip()
            raw_expires = payload.get("expires_at")
            expires_at = str(raw_expires).strip() if raw_expires is not None else None
            if expires_at == "":
                expires_at = None
        except (ValueError, KeyError, TypeError):
            return RegistryResult(
                status="UNAVAILABLE",
                status_code=200,
                error="Malformed JSON response from WM_Registry.",
            )

        if returned_id != station_id or not city:
            return RegistryResult(
                status="UNAUTHORIZED",
                status_code=401,
                error="Invalid station data returned by WM_Registry.",
            )

        return RegistryResult(
            status="OK",
            status_code=200,
            station_id=returned_id,
            city=city,
            expires_at=expires_at,
        )

    if response.status_code == 401:
        return RegistryResult(
            status="UNAUTHORIZED",
            status_code=401,
            error="Invalid or revoked station credential.",
        )

    if response.status_code == 400:
        return RegistryResult(
            status="BAD_REQUEST",
            status_code=400,
            error="Invalid request sent to WM_Registry.",
        )

    if response.status_code >= 500:
        return RegistryResult(
            status="UNAVAILABLE",
            status_code=response.status_code,
            error=f"WM_Registry service unavailable (HTTP {response.status_code}).",
        )

    return RegistryResult(
        status="UNAVAILABLE",
        status_code=response.status_code,
        error=f"Unexpected response from WM_Registry (HTTP {response.status_code}).",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Standalone test for WM_Registry client")
    parser.add_argument("--url", default=None, help="Override REGISTRY_URL")
    parser.add_argument("--ca-cert", default=None, help="CA cert path, 'true', or 'false'")
    parser.add_argument("--station-id", type=int, required=True, help="Station ID to verify")
    parser.add_argument("--credential", required=True, help="Bearer credential to test")
    args = parser.parse_args()

    configure_registry(base_url=args.url, ca_cert=args.ca_cert)
    print(f"Querying {get_registry_url()} for station {args.station_id}...")
    result = verify_station_credential(args.station_id, args.credential)
    print("Result:", result)