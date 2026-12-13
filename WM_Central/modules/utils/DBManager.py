import os
import sqlite3
import threading
import queue
import time
import argparse
import hashlib
import hmac
from datetime import datetime, timezone
import modules.utils.AuditManager as audit

DB_DIR = os.getenv("DB_DIR","./data")
DB_PATH = os.path.join(DB_DIR, "stations.db")
FORMAT = "utf-8"

_db_queue = queue.Queue()
_writer_started = False


def _get_db_connection():
    
    os.makedirs(DB_DIR, exist_ok=True) 
    return sqlite3.connect(DB_PATH)

def _hash_credential(credential: str) -> bytes:
    """Returns the SHA-256 hash (32 bytes) of the credential."""
    
    return hashlib.sha256(credential.encode(FORMAT)).digest()

def _parse_utc_iso(value: str | None) -> datetime | None:
    """Parses an ISO-8601 UTC timestamp (accepts a 'Z' or '+00:00' suffix)."""
    
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None
    
def _extract_station_id(op: str, data) -> int | None:
    if op in ("PURGE_CACHED_CREDENTIAL", "REVOKE_STATION_KEY") and isinstance(data, int):
        return data
    if (
        op in (
            "INSERT_STATION",
            "SET_STATION_LOCATION",
            "SET_STATION_STATUS",
            "SET_STATION_PREVIOUS_STATUS",
            "SET_STATION_OPERATOR",
            "UPSERT_STATION_AUTH",
        )
        and isinstance(data, tuple)
        and data
        and isinstance(data[0], int)
    ):
        return data[0]
    return None

def _audit_db_error(operation: str, error: Exception | str, station_id: int | None = None):
    audit.log_event(
        actor="CENTRAL",
        source="local",
        module="DBManager",
        action="db_error",
        result="ERROR",
        description=f"Database error during '{operation}': {error}",
        station_id=station_id,
        details={"operation": operation, "error": str(error)},
    )

def _enqueue_sync(op: str, data, timeout: float = 5.0) -> bool:
    """
    Enqueues a write operation in _db_writer_worker and waits
    for the commit to be confirmed in SQLite.
    """
    
    event = threading.Event()
    reply = {"event": event, "ok": False}
    _db_queue.put((op, data, reply))
    if not event.wait(timeout=timeout):
        print(f"[DB ERROR]: Timeout waiting for sync DB operation '{op}'")
        _audit_db_error(
            op,
            f"Timeout waiting for sync DB operation after {timeout}s",
            station_id=_extract_station_id(op, data),
        )
        return False
    return reply["ok"]

def _extract_station_id(op: str, data) -> int | None:
    if op in ("PURGE_CACHED_CREDENTIAL", "REVOKE_STATION_KEY", "INVALIDATE_STATION_AUTH") and isinstance(data, int):
        return data

def _db_writer_worker():
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")  # Improves concurrency in SQLite
    
    try:
        while True:
            request = _db_queue.get()

            if request is None:
                _db_queue.task_done()
                break

            if len(request) == 3:
                op, data, reply = request
            else:
                op, data = request
                reply = None

            try:
                
                op_ok = True
                cursor = conn.cursor()

                if op == "INSERT_STATION":
                    station_id, station_location, station_status, previous_status, operator_serving = data
                    cursor.execute(
                        """
                        INSERT INTO stations (id, location, status, previous_status, operator_serving)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (station_id, station_location, station_status, previous_status, operator_serving),
                    )

                elif op == "INSERT_OPERATOR":
                    operator_id = data
                    cursor.execute(
                        """
                        INSERT INTO operators (id) VALUES (?)
                        """,
                        (operator_id,),
                    )
                    
                elif op == "SET_STATION_LOCATION":
                    station_id, location = data
                    cursor.execute(
                        "UPDATE stations SET location = ? WHERE id = ?",
                        (location, station_id),
                    )
                    cursor.execute(
                        "UPDATE station_auth SET city = ? WHERE station_id = ?",
                        (location, station_id),
                    )

                elif op == "SET_STATION_STATUS":
                    station_id, status = data
                    cursor.execute(
                        """
                        UPDATE stations SET status = ? WHERE id = ?
                        """,
                        (status, station_id),
                    )

                elif op == "SET_STATION_PREVIOUS_STATUS":
                    station_id, previous_status = data
                    cursor.execute(
                        """
                        UPDATE stations SET previous_status = ? WHERE id = ?
                        """,
                        (previous_status, station_id),
                    )

                elif op == "SET_STATION_OPERATOR":
                    station_id, operator_id = data
                    cursor.execute(
                        "UPDATE stations SET operator_serving = ? WHERE id = ?",
                        (operator_id, station_id),
                    )

                elif op == "UPSERT_STATION_AUTH":
                    station_id, city, credential_digest, expires_at, symmetric_key, issued_at = data

                    # Check whether the station originated from a key revocation
                    auth_row = cursor.execute(
                        "SELECT key_revoked FROM station_auth WHERE station_id = ?",
                        (station_id,),
                    ).fetchone()
                    was_revoked = bool(auth_row and auth_row[0])

                    # Create or update the station in the `stations` operational table
                    st_row = cursor.execute(
                        "SELECT status FROM stations WHERE id = ?",
                        (station_id,),
                    ).fetchone()

                    # If the station didn´t exist in the 'stations' table, we create it
                    if st_row is None:
                        cursor.execute(
                            """
                            INSERT INTO stations (id, location, status, previous_status, operator_serving)
                            VALUES (?, ?, 'Disconnected', NULL, NULL)
                            """,
                            (station_id, city),
                        )
                    else:
                        current_status = st_row[0]
                        if was_revoked and current_status in ("Out of service", "Disconnected"):
                            cursor.execute(
                                "UPDATE stations SET location = ?, status = 'Disconnected', previous_status = NULL WHERE id = ?",
                                (city, station_id),
                            )
                        else:
                            cursor.execute(
                                "UPDATE stations SET location = ? WHERE id = ?",
                                (city, station_id),
                            )

                    # Save/update cached credentials and symmetric key
                    if credential_digest is not None:
                        cursor.execute(
                            """
                            INSERT INTO station_auth (
                                station_id, city, credential_digest, expires_at,
                                symmetric_key, key_issued_at, key_revoked
                            )
                            VALUES (?, ?, ?, ?, ?, ?, 0)
                            ON CONFLICT(station_id) DO UPDATE SET
                                city = excluded.city,
                                credential_digest = excluded.credential_digest,
                                expires_at = excluded.expires_at,
                                symmetric_key = excluded.symmetric_key,
                                key_issued_at = excluded.key_issued_at,
                                key_revoked = 0
                            """,
                            (station_id, city, credential_digest, expires_at, symmetric_key, issued_at),
                        )
                    else:
                        # Fallback mode: retains the already-cached credential_digest and expires_at
                        cursor.execute(
                            """
                            UPDATE station_auth
                            SET city = ?, symmetric_key = ?, key_issued_at = ?, key_revoked = 0
                            WHERE station_id = ?
                            """,
                            (city, symmetric_key, issued_at, station_id),
                        )

                elif op == "PURGE_CACHED_CREDENTIAL":
                    station_id = data
                    cursor.execute(
                        """
                        UPDATE station_auth
                        SET credential_digest = NULL, expires_at = NULL
                        WHERE station_id = ?
                        """,
                        (station_id,),
                    )

                elif op == "REVOKE_STATION_KEY":
                    station_id = data
                    cursor.execute(
                        """
                        UPDATE station_auth
                        SET symmetric_key = NULL, key_issued_at = NULL, key_revoked = 1
                        WHERE station_id = ?
                        """,
                        (station_id,),
                    )
                    cursor.execute(
                        """
                        UPDATE stations
                        SET status = 'Out of service', operator_serving = NULL
                        WHERE id = ?
                        """,
                        (station_id,),
                    )
                    
                elif op == "INVALIDATE_STATION_AUTH":
                    station_id = data
                    cursor.execute(
                        """
                        UPDATE station_auth
                        SET credential_digest = NULL,
                            expires_at = NULL,
                            symmetric_key = NULL,
                            key_issued_at = NULL
                        WHERE station_id = ?
                        """,
                        (station_id,),
                    )
                    cursor.execute(
                        """
                        UPDATE stations
                        SET status = 'Disconnected',
                            previous_status = NULL,
                            operator_serving = NULL
                        WHERE id = ? AND status != 'Out of service'
                        """,
                        (station_id,),
                    )
                    
                elif op == "DELETE_OPERATOR":
                    operator_id = data
                    cursor.execute(
                        """
                        DELETE FROM operators
                        WHERE id = ?
                          AND NOT EXISTS (
                              SELECT 1 FROM stations WHERE operator_serving = ?
                          )
                        """,
                        (operator_id, operator_id),
                    )
                    op_ok = cursor.rowcount > 0

                conn.commit()
                if reply is not None:
                    reply["ok"] = op_ok

            except Exception as e:
                conn.rollback()
                print("[DB ERROR]: ", e)
                _audit_db_error(op, e, station_id=_extract_station_id(op, data))

            finally:
                if reply is not None:
                    reply["event"].set()
                _db_queue.task_done()

    except Exception as e:
        print("[DB ERROR]: ", e)
        _audit_db_error("writer_worker", e)
        

    finally:
        conn.close()

def init_database():
    
    global _writer_started
    
    
    conn = _get_db_connection()
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                       CREATE TABLE IF NOT EXISTS stations (
                           
                           id INTEGER PRIMARY KEY,
                           location TEXT NOT NULL,
                           status TEXT CHECK (status IN ('Available', 'Watering', 'Leak', 'Out of service', 'Disconnected'))
                       )
                       """)
        cursor.execute("""
                       CREATE TABLE IF NOT EXISTS operators (
                           
                           id INTEGER PRIMARY KEY
                       )
                       """)
    
        cursor.execute("""
                       CREATE TABLE IF NOT EXISTS station_auth (
                           
                            station_id INTEGER PRIMARY KEY,
                            city TEXT NOT NULL,
                            credential_digest BLOB,
                            expires_at TEXT,
                            symmetric_key TEXT,
                            key_issued_at TEXT,
                            key_revoked INTEGER NOT NULL DEFAULT 0
                        )
                        """)
        
        # To not wipe the railway volume, this code just adds the new column "previous_status" if is not created
        try:
            
            cursor.execute("ALTER TABLE stations ADD COLUMN previous_status TEXT CHECK (previous_status IN ('Available', 'Watering', 'Leak', 'Out of service', 'Disconnected'));")
            
        except sqlite3.OperationalError:
            
            pass
        
        # To not wipe the railway volume, this code just adds the new column "operator_serving" if is not created
        try:
            
            cursor.execute("ALTER TABLE stations ADD COLUMN operator_serving INTEGER;")
            
        except sqlite3.OperationalError:
            
            pass
        
        conn.commit()
        
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        _audit_db_error("init_database", e)
        
    finally:
        
        conn.close()
    
    if not _writer_started: # If the writer is not initializated, we initialize it
        
        writer_thread = threading.Thread(target=_db_writer_worker, daemon=True)  
        writer_thread.start()
        _writer_started = True  
 
def reset_stations():
    
    conn = _get_db_connection() 
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                        UPDATE stations
                        SET status = 'Disconnected', previous_status = NULL, operator_serving = NULL
                        WHERE id NOT IN (SELECT station_id FROM station_auth WHERE key_revoked = 1)
                       """)
   
        conn.commit()
        return cursor.rowcount
    
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        _audit_db_error("reset_stations", e)
        return 0
    
    finally:
        
        conn.close()
          
def stop_database():
    
    _db_queue.put(None)
    _db_queue.join()

def store_station(station_id: int,
                station_location: str, 
                station_status: str = "Disconnected", 
                previous_status: str | None = None,
                operator_serving: int | None = None):
    
    _db_queue.put(("INSERT_STATION", (station_id, station_location, station_status, previous_status, operator_serving)))

def set_station_location(station_id: int, location: str):
    _db_queue.put(("SET_STATION_LOCATION", (station_id, location)))

def set_station_status(station_id: int, status: str, sync: bool = False):
    if sync:
        _enqueue_sync("SET_STATION_STATUS", (station_id, status))
    else:
        _db_queue.put(("SET_STATION_STATUS", (station_id, status)))
     
def set_station_previous_status(station_id: int, previous_status: str):
    
    _db_queue.put(("SET_STATION_PREVIOUS_STATUS", (station_id, previous_status)))

def set_station_serving_operator(station_id: int, operator: int):
    
    _db_queue.put(("SET_STATION_OPERATOR", (station_id, operator)))
       
def store_operator(operator_id: int):
    
    _db_queue.put(("INSERT_OPERATOR", operator_id))

def delete_operator_if_idle(operator_id: int) -> bool:
    """Deletes an operator only if it is not currently serving any station."""
    return _enqueue_sync("DELETE_OPERATOR", operator_id)

def upsert_station_auth(
                station_id: int,
                city: str,
                symmetric_key: str,
                issued_at: str,
                credential: str | None = None,
                expires_at: str | None = None) -> bool:

    """
    The result of a successful authentication is persisted synchronously:
    - Create/update the station in `stations` with its official `city`. 
    - Store the `symmetric_key` and `issued_at` timestamp. 
    - If it originates from WM_Registry (i.e., a `credential` is provided), 
        also store its SHA-256 hash and the `expires_at` timestamp.
    """

    digest = _hash_credential(credential) if credential is not None else None
    return _enqueue_sync(
        "UPSERT_STATION_AUTH",
        (station_id, city, digest, expires_at, symmetric_key, issued_at),
    )

def purge_cached_credential(station_id: int) -> bool:
    """
    Delete the cached credential hash and its expiration.
    """
    return _enqueue_sync("PURGE_CACHED_CREDENTIAL", station_id)

def matches_cached_credential(station_id: int, candidate_credential: str) -> bool:
    """Checks in constant time whether candidate_credential matches the cached SHA-256 digest."""
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")

    try:
        row = conn.execute(
            "SELECT credential_digest FROM station_auth WHERE station_id = ?",
            (station_id,),
        ).fetchone()

        if not row or row[0] is None:
            return False

        candidate_digest = _hash_credential(candidate_credential)
        return hmac.compare_digest(bytes(row[0]), candidate_digest)

    except Exception as e:
        print("[DB ERROR]: ", e)
        _audit_db_error("matches_cached_credential", e, station_id=station_id)
        return False

    finally:
        conn.close()

def invalidate_station_auth(station_id: int) -> bool:
    """
    Clears cached credentials and the active symmetric key for a station whose
    credential expired or was revoked, moving it to 'Disconnected' unless it is
    already 'Out of service'.
    """
    return _enqueue_sync("INVALIDATE_STATION_AUTH", station_id)

def revoke_station_key(station_id: int) -> bool:
    """
    Revokes a station's symmetric key and sets it to 'Out of service' status.
    """
    return _enqueue_sync("REVOKE_STATION_KEY", station_id)

def verify_cached_credential(station_id: int, candidate_credential: str) -> dict:
    """
    Queries the local credentials cache (ONLY as a fallback when WM_Registry is not responding). 
    Returns: 
    - {"status": "VALID", "station_id": int, "city": str, "expires_at": str} 
    - {"status": "EXPIRED"} 
    - {"status": "INVALID"} 
    - {"status": "NOT_FOUND"}
    """
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")

    try:
        row = conn.execute(
            """
            SELECT city, credential_digest, expires_at
            FROM station_auth
            WHERE station_id = ?
            """,
            (station_id,),
        ).fetchone()

        if not row or row[1] is None:
            return {"status": "NOT_FOUND"}

        city, stored_digest, expires_at = row
        candidate_digest = _hash_credential(candidate_credential)

        if not hmac.compare_digest(bytes(stored_digest), candidate_digest):
            return {"status": "INVALID"}

        expires_dt = _parse_utc_iso(expires_at)
        if expires_dt is None or datetime.now(timezone.utc) >= expires_dt:
            return {"status": "EXPIRED"}

        return {
            "status": "VALID",
            "station_id": station_id,
            "city": city,
            "expires_at": expires_at,
        }

    except Exception as e:
        print("[DB ERROR]: ", e)
        _audit_db_error("verify_cached_credential", e, station_id=station_id)
        return {"status": "NOT_FOUND"}

    finally:
        conn.close()

def get_station_symmetric_key(station_id: int) -> str | None:
    """
    Returns the active symmetric key (64-character hex string) for a station, 
    or None if it does not have one or it has been revoked.
    """
    
    conn = _get_db_connection()
    
    conn.execute("PRAGMA journal_mode=WAL;")

    try:
        row = conn.execute(
            """
            SELECT symmetric_key
            FROM station_auth
            WHERE station_id = ? AND key_revoked = 0 AND symmetric_key IS NOT NULL
            """,
            (station_id,),
        ).fetchone()
        return row[0] if row else None

    except Exception as e:
        print("[DB ERROR]: ", e)
        _audit_db_error("get_station_symmetric_key", e, station_id=station_id)
        return None

    finally:
        conn.close()

def get_station_auth_info(station_id: int) -> dict | None:
    """Returns authentication metadata for a station (without exposing the symmetric key)."""
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")

    try:
        row = conn.execute(
            """
            SELECT station_id, city, expires_at, key_issued_at, key_revoked,
                   (symmetric_key IS NOT NULL) AS has_key
            FROM station_auth
            WHERE station_id = ?
            """,
            (station_id,),
        ).fetchone()

        if not row:
            return None

        return {
            "station_id": row[0],
            "city": row[1],
            "expires_at": row[2],
            "key_issued_at": row[3],
            "key_revoked": bool(row[4]),
            "has_key": bool(row[5]),
        }

    except Exception as e:
        print("[DB ERROR]: ", e)
        return None

    finally:
        conn.close()

def read_station(station_id: int):
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
        
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                       SELECT * FROM stations WHERE id = ?
                       """, (station_id,))
        
        return cursor.fetchall()[0]
        
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return []
        
    finally:
        
        conn.close()

def get_station_status(station_id: int):
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        row = conn.execute("SELECT status FROM stations WHERE id = ?", (station_id,)).fetchone()
        return row[0] if row else None
    
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return None
    
    finally:
        
        conn.close()

def get_station_previous_status(station_id: int):
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        row = conn.execute("SELECT previous_status FROM stations WHERE id = ?", (station_id,)).fetchone()
        return row[0] if row else None
    
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return None
    
    finally:
        
        conn.close()

def get_station_serving_operator(station_id: int):
    """Function that returns the operator that is serving a certain station"""
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        row = conn.execute("SELECT operator_serving FROM stations WHERE id = ?", (station_id,)).fetchone()
        return row[0] if row else None
    
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return None
    
    finally:
        
        conn.close()

def get_operator_station_served(operator_id):
    """Function that returns the station a certain operator is serving"""
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        row = conn.execute("SELECT id FROM stations WHERE operator_serving = ?", (operator_id,)).fetchone()
        return row[0] if row else None
    
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return None
    
    finally:
        
        conn.close()

def read_all_stations():
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                       SELECT id, location, status FROM stations
                       """)
        
        return cursor.fetchall()
        
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return []
        
    finally:
        
        conn.close()

def read_all_operators() -> list[dict]:
    """Returns all registered operators and the station they are serving (if applicable)."""
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")

    try:
        rows = conn.execute(
            """
            SELECT o.id, s.id, s.location, s.status
            FROM operators o
            LEFT JOIN stations s ON s.operator_serving = o.id
            ORDER BY o.id
            """
        ).fetchall()

        return [
            {
                "id": row[0],
                "serving_station": row[1],
                "station_location": row[2],
                "station_status": row[3],
            }
            for row in rows
        ]

    except Exception as e:
        print("[DB ERROR]: ", e)
        return []

    finally:
        conn.close()

def read_all_stations_detailed():
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                       SELECT id, location, status, operator_serving FROM stations
                       """)
        
        return cursor.fetchall()
    
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return []
    
    finally:
        
        conn.close()

def read_all_station_auth() -> dict[int, dict]:
    """Returns a map of station_id to authentication metadata (without exposing the symmetric key)."""
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")

    try:
        rows = conn.execute(
            """
            SELECT station_id, city, expires_at, key_issued_at, key_revoked,
                   (symmetric_key IS NOT NULL) AS has_key
            FROM station_auth
            """
        ).fetchall()

        return {
            row[0]: {
                "registered": True,
                "city": row[1],
                "expires_at": row[2],
                "key_issued_at": row[3],
                "key_revoked": bool(row[4]),
                "has_key": bool(row[5]),
            }
            for row in rows
        }

    except Exception as e:
        print("[DB ERROR]: ", e)
        return {}

    finally:
        conn.close()
     
def check_station(station_id: int) -> bool:
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                       SELECT EXISTS(SELECT 1 FROM stations WHERE id = ?)
                       """, (station_id,))
        
        return bool(cursor.fetchone()[0])
        
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return False
        
    finally:
        
        conn.close()    
        
def check_operator(operator_id: int) -> bool:
    
    conn = _get_db_connection()
    conn.execute("PRAGMA journal_mode=WAL;")
    
    try:
        
        cursor = conn.cursor()
        cursor.execute("""
                       SELECT EXISTS(SELECT 1 FROM operators WHERE id = ?)
                       """, (operator_id,))
        
        return bool(cursor.fetchone()[0])
        
    except Exception as e:
        
        print("[DB ERROR]: ", e)
        return False
        
    finally:
        
        conn.close()
    
def _erase_db():
    """
    THIS IS A PRIVATE FUNCTION THAT SHOULD NOT BE USED UNLESS YOU WANT TO DELETE ALL YOUR DB
    
    """
    conn = _get_db_connection()

    try:
        
        cursor = conn.cursor()
        cursor.execute("DELETE FROM stations")
        cursor.execute("DELETE FROM operators")
        cursor.execute("DELETE FROM station_auth")
        conn.commit()
        
    except Exception as e:
        
        return None
    
    finally:
        
        conn.close()


if __name__ == "__main__":
    
    argparser = argparse.ArgumentParser(description="Parser for DB Manager")
    argparser.add_argument("-d", "--delete", action="store_true", help="If activated, it deletes de DB")
    
    args = argparser.parse_args()
    
    init_database()
    
    if args.delete:
        _erase_db()
        exit()
    
    # Test for the auth logic
    ok = upsert_station_auth(
        station_id=99,
        city="alicante",
        symmetric_key="a" * 64,
        issued_at="2026-12-11T18:00:00Z",
        credential="token_de_prueba_123",
        expires_at="2099-01-01T00:00:00Z",
    )
    print("Auth upsert:", ok)
    print("Key activa:", get_station_symmetric_key(99))
    print("Fallback válido:", verify_cached_credential(99, "token_de_prueba_123"))
    print("Fallback inválido:", verify_cached_credential(99, "token_malo"))
    revoke_station_key(99)
    print("Tras revocar -> Key:", get_station_symmetric_key(99), "| Status:", get_station_status(99))

    stop_database()
    
    
    