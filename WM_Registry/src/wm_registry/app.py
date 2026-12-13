import json
import logging
import sqlite3
import time
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from werkzeug.exceptions import RequestEntityTooLarge

from . import store


audit = logging.getLogger("wm_registry.audit")
if not audit.handlers:
    audit.addHandler(logging.StreamHandler())
audit.setLevel(logging.INFO)
audit.propagate = False


def _utc_timestamp(timestamp):
    return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()


def _token_response(station_id, token):
    body = {
        "station_id": station_id,
        "city": token.city,
        "credential": token.credential,
        "issued_at": _utc_timestamp(token.issued_at),
        "expires_at": _utc_timestamp(token.expires_at),
    }
    if token.refresh_credential is not None:
        body["refresh_credential"] = token.refresh_credential
    return jsonify(body)


def create_app(path=None):
    app = Flask(__name__)
    path = path if path is not None else store.database_path()
    store.initialize(path)

    @app.after_request
    def protect_and_log(response):
        response.headers["Cache-Control"] = "no-store"
        if request.endpoint in {"dashboard", "dashboard_data", "station_list"}:
            return response
        actions = {"PUT": "enroll", "GET": "verify", "DELETE": "revoke", "POST": "renew"}
        action = actions.get(request.method)
        station_id = (request.view_args or {}).get("station_id")
        timestamp = time.time()
        status = response.status_code
        audit.info(json.dumps({
            "timestamp": _utc_timestamp(timestamp),
            "source_ip": request.remote_addr,
            "station_id": station_id,
            "action": action or "verify",
            "status": status,
        }))
        if (request.endpoint == "station" and action and station_id is not None
                and store.valid_station_id(station_id) and status < 500):
            try:
                store.record_activity(path, timestamp, station_id, action, status)
            except sqlite3.Error:
                app.logger.warning("Registry dashboard activity could not be saved.")
        return response

    @app.errorhandler(RequestEntityTooLarge)
    def too_large(_error):
        return jsonify(error="Registry request is too large."), 400

    @app.get("/")
    def dashboard():
        return app.send_static_file("index.html")

    @app.get("/api/registry/dashboard")
    def dashboard_data():
        try:
            stations, activity = store.dashboard_snapshot(path)
        except sqlite3.Error:
            return jsonify(error="Registry database is unavailable. Try again."), 503

        now = time.time()
        station_data = []
        for row in stations:
            issued_at = row["issued_at"]
            expires_at = row["expires_at"]
            token_status = "pending"
            if row["has_token"] and expires_at is not None:
                token_status = "valid" if now < expires_at else "expired"
            station_data.append({
                "station_id": str(row["station_id"]),
                "city": row["city"],
                "issued_at": _utc_timestamp(issued_at) if issued_at is not None else None,
                "expires_at": _utc_timestamp(expires_at) if expires_at is not None else None,
                "token_status": token_status,
            })
        return jsonify(stations=station_data, activity=[{
            "timestamp": _utc_timestamp(event["timestamp"]),
            "station_id": str(event["station_id"]),
            "action": event["action"],
            "status": event["status"],
        } for event in activity])

    @app.get("/api/registry/stations")
    def station_list():
        try:
            return jsonify(stations=store.registered_stations(path))
        except sqlite3.Error:
            return jsonify(error="Registry database is unavailable. Try again."), 503

    @app.route("/api/registry/stations/<int:station_id>", methods=["PUT", "GET", "DELETE"])
    @app.post("/api/registry/stations/<int:station_id>/token")
    def station(station_id):
        if not store.valid_station_id(station_id):
            return jsonify(error="Station ID must be a positive SQLite integer."), 400
        try:
            if request.method == "PUT":
                request.max_content_length = 4096
                body = request.get_json(silent=True)
                if not isinstance(body, dict) or not store.valid_city(body.get("city")):
                    return jsonify(error="Supply a lowercase city slug."), 400
                token = store.enroll(path, station_id, body["city"])
                if token is None:
                    return jsonify(error="Station ID is already registered."), 409
                return _token_response(station_id, token), 201

            auth = request.authorization
            token = auth.token if auth and auth.type == "bearer" else None
            if not token:
                return jsonify(error="Registry authorization was denied."), 401
            if request.method == "DELETE":
                if store.revoke(path, station_id, token):
                    return "", 204
            elif request.method == "POST":
                renewed = store.renew(path, station_id, token)
                if renewed is not None:
                    return _token_response(station_id, renewed)
            else:
                verified = store.verify_station(path, station_id, token)
                if verified is not None:
                    city, expires_at = verified
                    return jsonify(station_id=station_id, city=city, expires_at=_utc_timestamp(expires_at))
        except sqlite3.Error:
            return jsonify(error="Registry database is unavailable. Try again."), 503
        return jsonify(error="Registry authorization was denied."), 401

    return app
