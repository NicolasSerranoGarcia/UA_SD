import os
import json
from typing import Callable
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.exceptions import InvalidTag

KEY_BYTES = 32      # AES-256 (64 hex chars)
NONCE_BYTES = 12    # 96 bits (24 hex chars)
TAG_BYTES = 16      # 128 bits (32 hex chars)
FORMAT = "utf-8"


class CryptoError(Exception):
    """Base encryption/decryption error optionally associated with a station ID."""

    def __init__(self, message: str, station_id: int | None = None):
        super().__init__(message)
        self.station_id = station_id


class MissingKeyError(CryptoError):
    """Raised when the station is unauthenticated or its symmetric key was revoked."""


class DecryptionError(CryptoError):
    """Raised on malformed envelopes, invalid GCM tags (InvalidTag), or AAD mismatches."""


def _validate_station_id(value, error_cls: type[CryptoError] = CryptoError) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise error_cls("Invalid 'station_id'.")
    return value


def _parse_key(
    key_hex: str,
    station_id: int,
    error_cls: type[CryptoError] = CryptoError) -> bytes:
    if not isinstance(key_hex, str):
        raise MissingKeyError(f"Invalid symmetric key for WS-{station_id}", station_id=station_id)
    try:
        key = bytes.fromhex(key_hex.strip())
    except ValueError as e:
        raise error_cls(f"Malformed symmetric key hex for WS-{station_id}", station_id=station_id) from e
    if len(key) != KEY_BYTES:
        raise error_cls(f"Invalid symmetric key length for WS-{station_id}", station_id=station_id)
    return key


def encrypt_bytes_envelope(station_id: int, key_hex: str, plaintext: bytes) -> bytes:
    """
    Encrypts plaintext bytes with AES-256-GCM and returns a compact single-line
    UTF-8 JSON envelope (no embedded newlines).
    """
    sid = _validate_station_id(station_id)
    key = _parse_key(key_hex, sid)
    nonce = os.urandom(NONCE_BYTES)
    aad = str(sid).encode(FORMAT)

    # cryptography returns ciphertext || tag (last 16 bytes)
    ct_and_tag = AESGCM(key).encrypt(nonce, plaintext, aad)
    ciphertext, tag = ct_and_tag[:-TAG_BYTES], ct_and_tag[-TAG_BYTES:]

    envelope = {
        "station_id": sid,
        "nonce": nonce.hex(),
        "ciphertext": ciphertext.hex(),
        "tag": tag.hex(),
    }
    return json.dumps(envelope, separators=(",", ":")).encode(FORMAT)


def encrypt_json_envelope(station_id: int, key_hex: str, payload: dict) -> bytes:
    """Encrypts a JSON dictionary inside the AES-256-GCM envelope (used for Kafka)."""
    plaintext = json.dumps(payload, separators=(",", ":")).encode(FORMAT)
    return encrypt_bytes_envelope(station_id, key_hex, plaintext)


def decrypt_bytes_envelope(
    raw: bytes | str,
    get_key_fn: Callable[[int], str | None]) -> tuple[int, bytes]:
    """
    Decrypts a JSON envelope (bytes or str) and returns (station_id, plaintext_bytes).
    Raises MissingKeyError if no active key exists, or DecryptionError on format/tag failure.
    """
    try:
        text = raw.decode(FORMAT) if isinstance(raw, (bytes, bytearray)) else raw
        envelope = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as e:
        raise DecryptionError(f"Malformed JSON envelope: {e}") from e

    if not isinstance(envelope, dict):
        raise DecryptionError("Encrypted envelope must be a JSON object.")

    sid = _validate_station_id(envelope.get("station_id"), error_cls=DecryptionError)

    try:
        nonce_hex = envelope["nonce"]
        ct_hex = envelope["ciphertext"]
        tag_hex = envelope["tag"]
        if not all(isinstance(v, str) for v in (nonce_hex, ct_hex, tag_hex)):
            raise TypeError("Envelope hex fields must be strings.")
        nonce = bytes.fromhex(nonce_hex)
        ciphertext = bytes.fromhex(ct_hex)
        tag = bytes.fromhex(tag_hex)
    except (KeyError, TypeError, ValueError) as e:
        raise DecryptionError(f"Invalid envelope fields for WS-{sid}: {e}", station_id=sid) from e

    if len(nonce) != NONCE_BYTES or len(tag) != TAG_BYTES:
        raise DecryptionError(f"Invalid nonce/tag length for WS-{sid}.", station_id=sid)

    key_hex = get_key_fn(sid)
    if not key_hex:
        raise MissingKeyError(f"No active symmetric key for WS-{sid}.", station_id=sid)

    key = _parse_key(key_hex, sid, error_cls=DecryptionError)
    aad = str(sid).encode(FORMAT)

    try:
        plaintext = AESGCM(key).decrypt(nonce, ciphertext + tag, aad)
    except InvalidTag as e:
        raise DecryptionError(f"AES-GCM tag verification failed for WS-{sid}.", station_id=sid) from e

    return sid, plaintext


def decrypt_json_envelope(
    raw: bytes | str,
    get_key_fn: Callable[[int], str | None]) -> tuple[int, dict]:
    """Decrypts a Kafka JSON envelope and returns (station_id, payload_dict)."""
    sid, plaintext = decrypt_bytes_envelope(raw, get_key_fn)
    try:
        data = json.loads(plaintext.decode(FORMAT))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise DecryptionError(f"Decrypted payload is not valid JSON for WS-{sid}: {e}", station_id=sid) from e

    if not isinstance(data, dict):
        raise DecryptionError(f"Decrypted payload must be a JSON object for WS-{sid}.", station_id=sid)

    # Prevent a station from spoofing another station_id inside an encrypted payload
    inner_sid = data.get("station_id")
    if inner_sid is not None and (isinstance(inner_sid, bool) or not isinstance(inner_sid, int) or inner_sid != sid):
        raise DecryptionError(
            f"Inner station_id ({inner_sid}) does not match envelope station_id ({sid}).",
            station_id=sid,
        )

    return sid, data


if __name__ == "__main__":
    test_key = os.urandom(32).hex()
    wrong_key = os.urandom(32).hex()

    # 1. NAP roundtrip test (plaintext frame)
    nap_raw = b"NAP#2.0#1#2#7#OK#3A#FIN"
    env_nap = encrypt_bytes_envelope(7, test_key, nap_raw)
    sid, out_nap = decrypt_bytes_envelope(env_nap, lambda s: test_key if s == 7 else None)
    assert sid == 7 and out_nap == nap_raw
    print("NAP roundtrip OK:", env_nap.decode())

    # 2. Kafka roundtrip test (JSON payload)
    kafka_msg = {"station_id": 7, "flux_l_min": 14.5, "operator_id": 2}
    env_kafka = encrypt_json_envelope(7, test_key, kafka_msg)
    sid, out_kafka = decrypt_json_envelope(env_kafka, lambda s: test_key if s == 7 else None)
    assert sid == 7 and out_kafka == kafka_msg
    print("Kafka roundtrip OK:", out_kafka)

    # 3. Wrong key rejection test -> DecryptionError
    try:
        decrypt_json_envelope(env_kafka, lambda _: wrong_key)
        raise AssertionError("Should have failed with wrong key")
    except DecryptionError as e:
        print("Wrong key rejected OK:", e)

    # 4. Tampered AAD (station_id) rejection test -> DecryptionError
    tampered = json.loads(env_kafka.decode())
    tampered["station_id"] = 8
    try:
        decrypt_json_envelope(json.dumps(tampered).encode(), lambda _: test_key)
        raise AssertionError("Should have failed with tampered station_id")
    except DecryptionError as e:
        print("Tampered AAD rejected OK:", e)