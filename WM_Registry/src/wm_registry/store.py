import hashlib
import hmac
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path


MAX_STATION_ID = (1 << 63) - 1
TOKEN_LIFETIME_SECONDS = 30


@dataclass(frozen=True)
class IssuedToken:
    city: str
    credential: str
    issued_at: float
    refresh_credential: str | None = None

    @property
    def expires_at(self):
        return self.issued_at + TOKEN_LIFETIME_SECONDS


def database_path():
    return Path(os.getenv("DB_DIR", "./data")) / "stations.db"


def valid_station_id(station_id):
    return 1 <= station_id <= MAX_STATION_ID


def valid_city(city):
    return isinstance(city, str) and re.fullmatch(r"[a-z0-9-]{1,64}", city) is not None


def _digest(secret):
    if not isinstance(secret, str) or not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
        return None
    return hashlib.sha256(secret.encode("ascii")).digest()


def _matches(stored, candidate):
    return stored is not None and candidate is not None and hmac.compare_digest(stored, candidate)


@contextmanager
def _connection(path, *, write=False):
    db = sqlite3.connect(path, timeout=2)
    db.row_factory = sqlite3.Row
    try:
        with db:
            if write:
                db.execute("BEGIN IMMEDIATE")
            yield db
    finally:
        db.close()


def initialize(path):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    with _connection(path) as db:
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("BEGIN IMMEDIATE")
        db.execute("""
            CREATE TABLE IF NOT EXISTS registry_enrollments (
                station_id INTEGER PRIMARY KEY CHECK (station_id > 0),
                city TEXT,
                credential_digest BLOB,
                refresh_digest BLOB,
                issued_at REAL,
                expires_at REAL
            )
        """)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(registry_enrollments)")}
        if "refresh_digest" not in columns:
            db.execute("ALTER TABLE registry_enrollments ADD COLUMN refresh_digest BLOB")
        if "issued_at" not in columns:
            db.execute("ALTER TABLE registry_enrollments ADD COLUMN issued_at REAL")
        if "expires_at" not in columns:
            db.execute("ALTER TABLE registry_enrollments ADD COLUMN expires_at REAL")

        # Legacy credentials can obtain a new token without reopening the station ID.
        db.execute("""
            UPDATE registry_enrollments
            SET refresh_digest = credential_digest, credential_digest = NULL, expires_at = NULL
            WHERE issued_at IS NULL AND refresh_digest IS NULL AND credential_digest IS NOT NULL
        """)


def reset_enrollment(path, station_id):
    if not valid_station_id(station_id):
        raise ValueError("Station ID must be a positive SQLite integer.")
    with _connection(path, write=True) as db:
        return db.execute("DELETE FROM registry_enrollments WHERE station_id=?", (station_id,)).rowcount == 1


def enroll(path, station_id, city):
    with _connection(path, write=True) as db:
        token = IssuedToken(city, secrets.token_urlsafe(32), time.time(), secrets.token_urlsafe(32))
        result = db.execute("""
            INSERT INTO registry_enrollments
                (station_id, city, credential_digest, refresh_digest, issued_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(station_id) DO UPDATE SET
                city = excluded.city,
                credential_digest = excluded.credential_digest,
                refresh_digest = excluded.refresh_digest,
                issued_at = excluded.issued_at,
                expires_at = excluded.expires_at
            WHERE registry_enrollments.credential_digest IS NULL AND registry_enrollments.refresh_digest IS NULL
        """, (station_id, city, _digest(token.credential), _digest(token.refresh_credential),
              token.issued_at, token.expires_at))
        return token if result.rowcount == 1 else None


def registered_stations(path):
    with _connection(path) as db:
        rows = db.execute("""
            SELECT station_id, city FROM registry_enrollments
            WHERE credential_digest IS NOT NULL OR refresh_digest IS NOT NULL
            ORDER BY station_id
        """)
        return [{"station_id": str(row["station_id"]), "city": row["city"]} for row in rows]


def _enrollment(db, station_id):
    return db.execute("""
        SELECT city, credential_digest, refresh_digest, expires_at
        FROM registry_enrollments WHERE station_id = ?
    """, (station_id,)).fetchone()


def _valid_access_token(row, candidate):
    return (row["expires_at"] is not None and time.time() < row["expires_at"]
            and _matches(row["credential_digest"], candidate))


def verify_station(path, station_id, credential) -> tuple[str, float] | None:
    if not valid_station_id(station_id):
        return None
    with _connection(path) as db:
        row = _enrollment(db, station_id)
        if row and _valid_access_token(row, _digest(credential)):
            return row["city"], row["expires_at"]
        return None


def renew(path, station_id, refresh_credential):
    with _connection(path, write=True) as db:
        row = _enrollment(db, station_id)
        if not row or not _matches(row["refresh_digest"], _digest(refresh_credential)):
            return None
        token = IssuedToken(row["city"], secrets.token_urlsafe(32), time.time())
        db.execute("""
            UPDATE registry_enrollments SET credential_digest = ?, issued_at = ?, expires_at = ?
            WHERE station_id = ?
        """, (_digest(token.credential), token.issued_at, token.expires_at, station_id))
        return token


def revoke(path, station_id, credential):
    with _connection(path, write=True) as db:
        row = _enrollment(db, station_id)
        candidate = _digest(credential)
        if not row or not (_matches(row["refresh_digest"], candidate) or _valid_access_token(row, candidate)):
            return False
        db.execute("DELETE FROM registry_enrollments WHERE station_id=?", (station_id,))
        return True
