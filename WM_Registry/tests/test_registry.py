import hashlib
import logging
import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from wm_registry.app import create_app
from wm_registry.store import reset_enrollment, verify_station


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


class RegistryTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.db = Path(self.directory.name) / "stations.db"
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("CREATE TABLE stations (id INTEGER PRIMARY KEY, location TEXT, status TEXT)")
            db.execute("INSERT INTO stations VALUES (1, 'legacy', 'Disconnected')")
        self.app = create_app(self.db)
        self.path = "/api/registry/stations/1"

    def register(self, client):
        return client.put(self.path, json={"city": "alicante"})

    def test_dashboard_lists_current_enrollments_without_credentials(self):
        client = self.app.test_client()
        listing = "/api/registry/stations"
        self.assertIn("Estaciones registradas", client.get("/").get_data(as_text=True))
        self.assertEqual(client.get(listing).json, {"stations": []})
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("INSERT INTO registry_enrollments (station_id, city) VALUES (9, 'reserved')")
        with patch("time.time", return_value=1_800_000_000):
            enrolled = self.register(client).json
        with patch("time.time", return_value=1_800_000_031):
            response = client.get(listing)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json, {"stations": [{"station_id": "1", "city": "alicante"}]})
            self.assertEqual(client.delete(self.path, headers=bearer(enrolled["refresh_credential"])).status_code, 204)
        self.assertEqual(client.get(listing).json, {"stations": []})

    def test_dashboard_shows_token_lifecycle_and_retains_activity_after_deregistration(self):
        client = self.app.test_client()
        dashboard = "/api/registry/dashboard"
        issued = 1_800_000_000
        self.assertEqual(client.get(dashboard).json, {"stations": [], "activity": []})
        with patch("time.time", return_value=issued):
            enrollment = self.register(client).json
            response = client.get(dashboard)
            self.assertEqual(response.headers["Cache-Control"], "no-store")
            self.assertEqual(response.json["stations"], [{
                "station_id": "1", "city": "alicante", "token_status": "valid",
                "issued_at": enrollment["issued_at"], "expires_at": enrollment["expires_at"],
            }])
        token = bearer(enrollment["credential"])
        refresh = bearer(enrollment["refresh_credential"])
        with patch("time.time", return_value=issued + 30):
            self.assertEqual(client.get(dashboard).json["stations"][0]["token_status"], "expired")
            self.assertEqual(client.get(self.path, headers=token).status_code, 401)
            renewed_response = client.post(f"{self.path}/token", headers=refresh)
            self.assertEqual(renewed_response.status_code, 200)
            renewed = renewed_response.json
            response = client.get(dashboard)
            self.assertEqual(response.json["stations"][0]["token_status"], "valid")
            self.assertEqual(response.json["stations"][0]["expires_at"], renewed["expires_at"])
            for credential in (enrollment["credential"], enrollment["refresh_credential"], renewed["credential"]):
                self.assertNotIn(credential, response.get_data(as_text=True))
            self.assertEqual(client.get(self.path, headers=bearer(renewed["credential"])).status_code, 200)
            self.assertEqual(client.delete(self.path, headers=refresh).status_code, 204)

        restarted = create_app(self.db).test_client()
        snapshot = restarted.get(dashboard).json
        self.assertEqual(snapshot["stations"], [])
        self.assertEqual([(event["action"], event["status"]) for event in snapshot["activity"]],
                         [("revoke", 204), ("verify", 200), ("renew", 200), ("verify", 401), ("enroll", 201)])
        for event in snapshot["activity"]:
            self.assertEqual(set(event), {"timestamp", "station_id", "action", "status"})
            self.assertEqual(event["station_id"], "1")

    def test_dashboard_keeps_recent_activity_for_registered_stations(self):
        client = self.app.test_client()
        dashboard = "/api/registry/dashboard"
        with patch("wm_registry.store.ACTIVITY_LIMIT", 2):
            enrollment = self.register(client).json
            self.assertEqual(self.register(client).status_code, 409)
            self.assertEqual(client.get(self.path, headers=bearer(enrollment["credential"])).status_code, 200)
            self.assertEqual(client.get("/api/registry/stations/2").status_code, 401)
        activity = client.get(dashboard).json["activity"]
        self.assertEqual([(event["station_id"], event["status"]) for event in activity],
                         [("1", 200), ("1", 409)])

    def test_enrollment_uses_only_the_registry_table_and_survives_restart(self):
        client = self.app.test_client()
        self.assertEqual(client.get(self.path).status_code, 401)
        with self.assertLogs("wm_registry.audit", logging.INFO) as audit:
            response = self.register(client)
        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        token = response.json["credential"]
        refresh = response.json["refresh_credential"]
        self.assertEqual(len(token), 43)
        self.assertNotEqual(token, refresh)
        self.assertNotIn(token, audit.output[0])
        self.assertNotIn(refresh, audit.output[0])
        with closing(sqlite3.connect(self.db)) as db, db:
            self.assertEqual(db.execute("SELECT * FROM stations").fetchall(), [(1, "legacy", "Disconnected")])
            digest, refresh_digest = db.execute(
                "SELECT credential_digest, refresh_digest FROM registry_enrollments"
            ).fetchone()
            self.assertEqual(digest, hashlib.sha256(token.encode()).digest())
            self.assertEqual(refresh_digest, hashlib.sha256(refresh.encode()).digest())
        restarted = create_app(self.db).test_client()
        self.assertEqual(restarted.get(self.path, headers=bearer(token)).json,
                         {"station_id": 1, "city": "alicante", "expires_at": response.json["expires_at"]})
        conflict = self.register(restarted)
        self.assertEqual(conflict.status_code, 409)
        self.assertNotIn("credential", conflict.json)

    def test_token_expires_at_thirty_seconds_and_does_not_release_station_id(self):
        client = self.app.test_client()
        issued = 1_800_000_000.25
        with patch("time.time", return_value=issued):
            response = self.register(client)
        headers = bearer(response.json["credential"])
        for field, timestamp in (("issued_at", issued), ("expires_at", issued + 30)):
            self.assertEqual(datetime.fromisoformat(response.json[field]),
                             datetime.fromtimestamp(timestamp, timezone.utc))
        with closing(sqlite3.connect(self.db)) as db:
            self.assertEqual(db.execute("SELECT issued_at, expires_at FROM registry_enrollments").fetchone(),
                             (issued, issued + 30))
        with patch("time.time", return_value=issued + 29.999):
            self.assertEqual(client.get(self.path, headers=headers).status_code, 200)
        with patch("time.time", return_value=issued + 30):
            self.assertEqual(client.get(self.path, headers=headers).status_code, 401)
            self.assertEqual(client.delete(self.path, headers=headers).status_code, 401)
            self.assertEqual(self.register(client).status_code, 409)

    def test_renewal_uses_station_refresh_credential_and_replaces_access_token(self):
        client = self.app.test_client()
        with patch("time.time", return_value=1_800_000_000):
            enrollment = self.register(client).json
        token = bearer(enrollment["credential"])
        refresh = bearer(enrollment["refresh_credential"])
        with patch("time.time", return_value=1_800_000_030):
            self.assertEqual(client.post(f"{self.path}/token", headers=token).status_code, 401)
            self.assertEqual(client.post("/api/registry/stations/2/token", headers=refresh).status_code, 401)
            self.assertEqual(client.get(self.path, headers=refresh).status_code, 401)
            with self.assertLogs("wm_registry.audit", logging.INFO) as audit:
                renewed = client.post(f"{self.path}/token", headers=refresh)
            self.assertEqual(renewed.status_code, 200)
            self.assertEqual(renewed.headers["Cache-Control"], "no-store")
            self.assertEqual(renewed.json["city"], "alicante")
            self.assertEqual(renewed.json["station_id"], 1)
            self.assertNotIn("refresh_credential", renewed.json)
            self.assertIn('"action": "renew"', audit.output[0])
            self.assertNotIn(renewed.json["credential"], audit.output[0])
            renewed_token = bearer(renewed.json["credential"])
            verified = client.get(self.path, headers=renewed_token)
            self.assertEqual(verified.status_code, 200)
            self.assertEqual(verified.json["expires_at"], renewed.json["expires_at"])

            retried = client.post(f"{self.path}/token", headers=refresh)
            self.assertEqual(retried.status_code, 200)
            self.assertEqual(client.get(self.path, headers=renewed_token).status_code, 401)
            self.assertEqual(client.get(self.path, headers=bearer(retried.json["credential"])).status_code, 200)
        with patch("time.time", return_value=1_800_000_060):
            self.assertEqual(client.delete(self.path, headers=refresh).status_code, 204)
            self.assertEqual(client.post(f"{self.path}/token", headers=refresh).status_code, 401)

    def test_parallel_attempts_register_the_id_once(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: self.register(self.app.test_client()).status_code, range(2)))
        self.assertEqual(sorted(results), [201, 409])

    def test_credentials_are_station_bound_and_delete_revokes_access(self):
        client = self.app.test_client()
        token = self.register(client).json["credential"]
        self.assertEqual(client.delete(self.path).status_code, 401)
        for method in ("GET", "DELETE"):
            self.assertEqual(client.open("/api/registry/stations/2", method=method,
                                         headers=bearer(token)).status_code, 401)
        self.assertEqual(client.delete(self.path, headers=bearer(token)).status_code, 204)
        self.assertIsNone(verify_station(self.db, 1, token))
        self.assertEqual(client.get(self.path, headers=bearer(token)).status_code, 401)

    def test_replacement_is_explicit_and_old_credential_stops_working(self):
        client = self.app.test_client()
        token = self.register(client).json["credential"]
        self.assertEqual(self.register(client).status_code, 409)
        self.assertTrue(reset_enrollment(self.db, 1))
        self.assertIsNone(verify_station(self.db, 1, token))
        self.assertEqual(self.register(client).status_code, 201)

    def test_bad_city_does_not_claim_the_id(self):
        client = self.app.test_client()
        bad = client.put(self.path, json={"city": "Alicante Spain"})
        self.assertEqual(bad.status_code, 400)
        self.assertEqual(self.register(client).status_code, 201)

    def test_migration_keeps_legacy_credentials_for_renewal(self):
        legacy_db = Path(self.directory.name) / "legacy.db"
        legacy = "a" * 43
        with closing(sqlite3.connect(legacy_db)) as db, db:
            db.execute("""
                CREATE TABLE registry_enrollments (
                    station_id INTEGER PRIMARY KEY, city TEXT, credential_digest BLOB
                )
            """)
            db.execute("INSERT INTO registry_enrollments (station_id, city, credential_digest) VALUES (2, ?, ?)",
                       ("valencia", hashlib.sha256(legacy.encode()).digest()))
        client = create_app(legacy_db).test_client()
        path = "/api/registry/stations/2"
        self.assertEqual(client.get("/api/registry/dashboard").json["stations"], [{
            "station_id": "2", "city": "valencia", "token_status": "pending",
            "issued_at": None, "expires_at": None,
        }])
        self.assertEqual(client.get(path, headers=bearer(legacy)).status_code, 401)
        self.assertEqual(client.put(path, json={"city": "alicante"}).status_code, 409)
        renewed = client.post(f"{path}/token", headers=bearer(legacy))
        self.assertEqual(renewed.status_code, 200)
        self.assertEqual(renewed.json["city"], "valencia")
        restarted = create_app(legacy_db).test_client()
        self.assertEqual(restarted.get(path, headers=bearer(renewed.json["credential"])).status_code, 200)
        self.assertEqual(restarted.post(f"{path}/token", headers=bearer(legacy)).status_code, 200)

    def test_previously_provisioned_id_can_register_without_a_code(self):
        provisioned = Path(self.directory.name) / "provisioned.db"
        with closing(sqlite3.connect(provisioned)) as db, db:
            db.execute("""
                CREATE TABLE registry_enrollments (
                    station_id INTEGER PRIMARY KEY, city TEXT, credential_digest BLOB,
                    enrollment_digest BLOB, expires_at INTEGER
                )
            """)
            db.execute("INSERT INTO registry_enrollments (station_id, enrollment_digest, expires_at) VALUES (1, X'01', 1)")
        self.assertEqual(self.register(create_app(provisioned).test_client()).status_code, 201)

    def test_busy_database_returns_503_with_no_secrets(self):
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            response = self.register(self.app.test_client())
        self.assertEqual(response.status_code, 503)
        self.assertNotIn("credential", response.json)


if __name__ == "__main__":
    unittest.main()
