import sys
import os
import argparse
import socket
import threading
import modules.utils.DBManager as db
import modules.utils.NAPManager as nap 
import modules.shared.shared_state as st   
import modules.kafka_clients as kcli
import modules.RegistryClient as registry
import modules.utils.CryptoManager as crypto
import modules.utils.AuditManager as audit
from modules.shared.shared_state import operation_fo_dict as _operation_fo_dict
from modules.shared.shared_state import operation_central_dict as _operation_central_dict
from modules.web.api_central import start_web, dispatch_command

FORMAT = 'utf-8'
BLOCK_TAM = 4096
MAX_NAP_LINE_BYTES = 65536
SEPARATOR = "#"
STATION_POSSIBLE_STATUS = ["Available", "Watering", "Disconnected", "Leak", "Out of service"]
COMMAND_STATUS_TRADUCTION = {
    
    "IRRIGATION": "Watering",
    "BLOCK": "Out of service",
    "ACTIVATE": "Available",
    "STOP": "Available",
}

def _station_lost(station_id: int, reason: str, client_ip: str | None = None):
    print(f"[NAP] Connection lost with station WS-{station_id}: {reason}")
    source_ip = client_ip or audit.get_station_ip(station_id, default="unknown")

    auth_info = db.get_station_auth_info(station_id)
    if auth_info and auth_info["key_revoked"]:
        nap.alert_operator_serving(station_id, "DISCONNECTED")
        st.log(f"[CONNECTION LOST] WS-{station_id} disconnected (key revoked, remains Out of service): {reason}")
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=source_ip,
            module="NAP",
            action="ws_disconnect",
            result="DISCONNECTED",
            description=f"WS-{station_id} disconnected (key revoked, remains Out of service): {reason}",
            station_id=station_id,
            details={"reason": reason, "key_revoked": True, "new_status": "Out of service"},
        )
        return

    current_status = db.get_station_status(station_id)
    if current_status not in (None, "Disconnected", "Leak"):
        db.set_station_previous_status(station_id, current_status)

    db.set_station_status(station_id, "Disconnected")
    nap.alert_operator_serving(station_id, "DISCONNECTED")
    st.log(f"[CONNECTION LOST] WS-{station_id} disconnected: {reason}")
    audit.log_event(
        actor=audit.actor_ws(station_id),
        source=source_ip,
        module="NAP",
        action="ws_disconnect",
        result="DISCONNECTED",
        description=f"Connection lost with WS-{station_id}: {reason}",
        station_id=station_id,
        details={
            "reason": reason,
            "key_revoked": False,
            "previous_status": current_status,
            "new_status": "Disconnected",
        },
    )

def manage_WS(client_socket: socket.socket, addr):
    """Manages a TCP NAP v2.0 encrypted socket connection with a Monitor (WM_WS_M)."""
    buffer = b""
    current_station_id = None
    keep_connection = False
    lost_reason = None

    client_socket.settimeout(3.0)

    try:
        while True:
            try:
                chunk = client_socket.recv(BLOCK_TAM)
                if not chunk:
                    if current_station_id is not None:
                        lost_reason = "connection closed"
                    break

                buffer += chunk
                if len(buffer) > MAX_NAP_LINE_BYTES and b"\n" not in buffer:
                    lost_reason = "frame exceeded max size"
                    break

                while b"\n" in buffer:
                    raw_line, buffer = buffer.split(b"\n", 1)
                    raw_line = raw_line.strip()
                    if not raw_line:
                        continue

                    try:
                        env_station_id, plaintext_frame = nap.decrypt_nap_envelope(raw_line)
                    except (crypto.MissingKeyError, crypto.DecryptionError) as e:
                        sid = e.station_id if e.station_id is not None else current_station_id
                        target = f"WS {sid}" if sid is not None else f"client {addr[0]}"
                        st.report_comm_error(
                            sid,
                            f"Unable to connect to {target}. Unintelligible messages.",
                            source=addr[0],
                            module="NAP",
                        )
                        lost_reason = "decryption or key error"
                        return

                    # Prevent switching station IDs mid-session on an already identified TCP socket
                    if current_station_id is not None and env_station_id != current_station_id:
                        st.report_comm_error(
                            current_station_id,
                            f"Unable to connect to WS {current_station_id}. Station ID mismatch on socket.",
                            source=addr[0],
                            module="NAP",
                        )
                        lost_reason = "station_id mismatch"
                        return

                    if audit.get_station_ip(env_station_id, default=None) is None:
                        audit.register_station_ip(env_station_id, addr[0])
                        
                    st.clear_comm_error(env_station_id, source=addr[0], module="NAP")
                    keep_connection, station_id, should_block_weather = nap.process_nap_frame(
                        client_socket, plaintext_frame, env_station_id
                    )

                    if station_id is not None:
                        current_station_id = station_id

                    if should_block_weather and station_id is not None:
                        st.log(f"[WEATHER ALERT] WS-{station_id} reconnected under active alert -> sending BLOCK")
                        ok, detail = dispatch_command(station_id, "BLOCK")
                        if ok:
                            st.mark_blocked_by_weather(station_id)
                            
                        audit.log_event(
                            actor="WM_W",
                            source="local",
                            module="WM_Central",
                            action="weather_alert",
                            result="BLOCK_SENT" if ok else "BLOCK_FAILED",
                            description=f"WS-{station_id} reconnected under active weather alert -> BLOCK dispatched",
                            station_id=station_id,
                            details={
                                "trigger": "reconnect",
                                **({"reason": str(detail)} if not ok else {}),
                            },
                        )

                    if not keep_connection:
                        return

            except socket.timeout:
                lost_reason = "heartbeat timeout"
                break

    except Exception as e:
        print(f"[Socket Thread Error] {addr}: {e}")
        lost_reason = f"Socket error {e}"

    finally:
        client_socket.close()
        if lost_reason is not None and keep_connection and current_station_id is not None:
            _station_lost(current_station_id, lost_reason, client_ip=addr[0])

def telemetry_handler(data: dict):
    """Updates live irrigation telemetry and forwards plaintext samples to fo-telemetry."""
    station_id = data.get("station_id")
    flux = data.get("flux_l_min")
    operator_id = data.get("operator_id")

    status = db.get_station_status(station_id)

    if status == "Watering":
        st.update_telemetry(station_id, flux)
        print(f"[IRRIGATING] Station {station_id:<6} Flux: {flux}")

        if operator_id is None:
            operator_id = db.get_station_serving_operator(station_id)

        fo_payload = {
            "station_id": station_id,
            "flux_l_min": flux,
            "operator_id": operator_id,
        }
        kcli.send_event(topic="fo-telemetry", msg=fo_payload, key=operator_id)

def _dispatch_fo_to_ws(operator_id: int, station_id: int, command: str, operation_code: int, msg: dict):

    """Registers the FO operation and sends it encrypted to central-ops, notifying KO on failure."""
    _operation_fo_dict[operation_code] = (operator_id, command)
    
    if not kcli.send_event(topic="central-ops", msg=msg, key=station_id):
        
        _operation_fo_dict.pop(operation_code, None)
        reason = f"Cannot send encrypted command to WS-{station_id} (no active symmetric key)"
        st.log(f"FO-{operator_id} {command} on WS-{station_id} FAILED: {reason}")
        
        kcli.send_event(topic="central-notis", key=operator_id, msg={
            "operator_id": operator_id,
            "type": "RESPONSE",
            "operation_code": operation_code,
            "status": "KO",
            "reason": reason,
        })
        
        audit.log_event(
            actor=audit.actor_fo(operator_id),
            source="kafka",
            module="WM_Central",
            action="fo_command",
            result="ERROR",
            description=f"FO-{operator_id} {command} on WS-{station_id} failed: {reason}",
            station_id=station_id,
            operator_id=operator_id,
            details={
                "command": command,
                "operation_code": operation_code,
                "reason": reason,
            },
        )
        
        return

    kcli.send_event(topic="central-notis", key=operator_id, msg={
        "operator_id": operator_id,
        "type": "INFO",
        "operation_code": operation_code,
        "message": f"Request of command {command} for WS-{station_id} sent correctly, waiting for response",
    })
    
    st.log(f"FO-{operator_id} requested {command} on WS-{station_id}")
    
    audit.log_event(
        actor=audit.actor_fo(operator_id),
        source="kafka",
        module="WM_Central",
        action="fo_command",
        result="SENT",
        description=f"FO-{operator_id} requested {command} on WS-{station_id}",
        station_id=station_id,
        operator_id=operator_id,
        details={
            "command": command,
            "operation_code": operation_code,
            **({"duration": msg.get("duration")} if command == "IRRIGATION" else {}),
        },
    )

def _audit_fo_denied(operator_id, station_id, command, operation_code, reason: str):
    audit.log_event(
        actor=audit.actor_fo(operator_id),
        source="kafka",
        module="WM_Central",
        action="fo_command",
        result="DENIED",
        description=f"FO-{operator_id} {command} on WS-{station_id} denied: {reason}",
        station_id=station_id,
        operator_id=operator_id,
        details={
            "command": command,
            "operation_code": operation_code,
            "reason": reason,
        },
    )

def fo_req_handler(data: dict):
    operator_id = data.get("operator_id")
    station_id = data.get("station_id")
    command = data.get("command_type")
    operation_code = data.get("operation_code")

    # Store operator in DB if it does not exist yet
    if not db.check_operator(operator_id):
        db.store_operator(operator_id)

    # Notify FO if the target station does not exist
    if command != "GET-STATIONS" and not db.check_station(station_id):
        msg = {
            "operator_id": operator_id,
            "type": "RESPONSE",
            "operation_code": operation_code,
            "status": "KO",
            "reason": f"Station {station_id} does not exist in the DB",
        }
        
        kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
        _audit_fo_denied(operator_id, station_id, command, operation_code, msg["reason"])
        return

    match command:
        case "IRRIGATION":
            station_served = db.get_operator_station_served(operator_id)

            # Prevent an operator from serving two stations at the same time
            if station_served is not None and station_served != station_id:
                msg = {
                    "operator_id": operator_id,
                    "type": "RESPONSE",
                    "operation_code": operation_code,
                    "status": "KO",
                    "reason": f"You cannot serve another station, you are currently serving station WS-{station_served}",
                }
                st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: operator is already serving a station")
                kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
                _audit_fo_denied(operator_id, station_id, command, operation_code, msg["reason"])
                return

            station_status = db.get_station_status(station_id)

            if station_status == "Available":
                if st.is_weather_restricted(station_id):
                    reason = f"Station WS-{station_id} cannot irrigate due to an active weather restriction"
                    st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                    kcli.send_event(topic="central-notis", key=operator_id, msg={
                        "operator_id": operator_id,
                        "type": "RESPONSE",
                        "operation_code": operation_code,
                        "status": "KO",
                        "reason": reason,
                    })
                    _audit_fo_denied(operator_id, station_id, command, operation_code, reason)
                    
                    return

                msg = {
                    "operator_id": operator_id,
                    "station_id": station_id,
                    "type": command,
                    "operation_code": operation_code,
                    "duration": data.get("duration"),
                }
                _dispatch_fo_to_ws(operator_id, station_id, command, operation_code, msg)
                return

            elif station_status in STATION_POSSIBLE_STATUS:
                reason = (
                    f"Station WS-{station_id} is already irrigating"
                    if station_status == "Watering"
                    else f"Station WS-{station_id} is in status {station_status} so it cannot start an irrigation"
                )
                msg = {
                    "operator_id": operator_id,
                    "type": "RESPONSE",
                    "operation_code": operation_code,
                    "status": "KO",
                    "reason": reason,
                }
                st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
                _audit_fo_denied(operator_id, station_id, command, operation_code, reason)

            else:
                print(f"[STATUS ERROR] Unexpected status of station {station_id} in DB: {station_status}")
                st.log(f"[STATUS ERROR] Unexpected status of station WS-{station_id} in DB: {station_status}")
                _audit_fo_denied(operator_id, station_id, command, operation_code, f"Unexpected station status in DB: {station_status}")

        case "BLOCK":
            station_status = db.get_station_status(station_id)

            if station_status in ("Available", "Watering"):
                msg = {
                    "operator_id": operator_id,
                    "station_id": station_id,
                    "type": command,
                    "operation_code": operation_code,
                }
                _dispatch_fo_to_ws(operator_id, station_id, command, operation_code, msg)
                return

            elif station_status in STATION_POSSIBLE_STATUS:
                reason = (
                    f"Station WS-{station_id} is already blocked"
                    if station_status == "Out of service"
                    else f"Station WS-{station_id} is in status {station_status} so it cannot be blocked"
                )
                msg = {
                    "operator_id": operator_id,
                    "type": "RESPONSE",
                    "operation_code": operation_code,
                    "status": "KO",
                    "reason": reason,
                }
                st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
                _audit_fo_denied(operator_id, station_id, command, operation_code, reason)

            else:
                print(f"[STATUS ERROR] Unexpected status of station {station_id} in DB: {station_status}")
                _audit_fo_denied(operator_id, station_id, command, operation_code, f"Unexpected station status in DB: {station_status}")

        case "ACTIVATE":
            station_status = db.get_station_status(station_id)

            if station_status == "Out of service":
                auth_info = db.get_station_auth_info(station_id)
                if st.is_weather_restricted(station_id):
                    reason = f"Station WS-{station_id} cannot be activated while a weather restriction is active"
                    st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                    kcli.send_event(topic="central-notis", key=operator_id, msg={
                        "operator_id": operator_id,
                        "type": "RESPONSE",
                        "operation_code": operation_code,
                        "status": "KO",
                        "reason": reason,
                    })
                    _audit_fo_denied(operator_id, station_id, command, operation_code, reason)
                    return

                if auth_info and auth_info["key_revoked"]:
                    reason = f"Station WS-{station_id} key is revoked; monitor must re-authenticate"
                    st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                    kcli.send_event(topic="central-notis", key=operator_id, msg={
                        "operator_id": operator_id,
                        "type": "RESPONSE",
                        "operation_code": operation_code,
                        "status": "KO",
                        "reason": reason,
                    })
                    _audit_fo_denied(operator_id, station_id, command, operation_code, reason)
                    return

                msg = {
                    "operator_id": operator_id,
                    "station_id": station_id,
                    "type": command,
                    "operation_code": operation_code,
                }
                _dispatch_fo_to_ws(operator_id, station_id, command, operation_code, msg)
                return

            elif station_status in STATION_POSSIBLE_STATUS:
                reason = (
                    f"Station WS-{station_id} is already activated"
                    + (" and watering" if station_status == "Watering" else "")
                    if station_status in ("Available", "Watering")
                    else f"Station WS-{station_id} is in status {station_status} so it cannot be activated"
                )
                msg = {
                    "operator_id": operator_id,
                    "type": "RESPONSE",
                    "operation_code": operation_code,
                    "status": "KO",
                    "reason": reason,
                }
                st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
                _audit_fo_denied(operator_id, station_id, command, operation_code, reason)

            else:
                print(f"[STATUS ERROR] Unexpected status of station {station_id} in DB: {station_status}")
                st.log(f"[STATUS ERROR] Unexpected status of station WS-{station_id} in DB: {station_status}")
                _audit_fo_denied(operator_id, station_id, command, operation_code, f"Unexpected station status in DB: {station_status}")

        case "STOP":
            station_status = db.get_station_status(station_id)

            if station_status == "Watering":
                msg = {
                    "operator_id": operator_id,
                    "station_id": station_id,
                    "type": command,
                    "operation_code": operation_code,
                }
                _dispatch_fo_to_ws(operator_id, station_id, command, operation_code, msg)
                return

            elif station_status in STATION_POSSIBLE_STATUS:
                reason = f"Stations can only be stopped when they are watering. Station {station_id} is currently in status {station_status}"
                msg = {
                    "operator_id": operator_id,
                    "type": "RESPONSE",
                    "operation_code": operation_code,
                    "status": "KO",
                    "reason": reason,
                }
                st.log(f"FO-{operator_id} {command} on WS-{station_id} DENIED: {reason}")
                kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
                _audit_fo_denied(operator_id, station_id, command, operation_code, reason)

            else:
                print(f"[STATUS ERROR] Unexpected status of station {station_id} in DB: {station_status}")
                st.log(f"[STATUS ERROR] Unexpected status of station WS-{station_id} in DB: {station_status}")
                _audit_fo_denied(operator_id, station_id, command, operation_code, f"Unexpected station status in DB: {station_status}")

        case "GET-STATIONS":
            stations: list = db.read_all_stations()
            msg = {
                "operator_id": operator_id,
                "type": "RESPONSE",
                "operation_code": operation_code,
                "status": "OK",
                "stations": stations,
            }
            kcli.send_event(topic="central-notis", msg=msg, key=operator_id)

        case _:
            print("[FO ERROR] Invalid operation received")
            st.log(f"[FO ERROR] Invalid operation received from operator FO-{operator_id}")
            _audit_fo_denied(operator_id, station_id, command, operation_code, "Invalid operation received")

def ws_finish_conf_handler(data: dict):
    
    station_id = data.get("station_id")
    status = data.get("status")
    total_time = data.get("total_time")
    total_liters = data.get("total_liters")
    
    if total_time == 0 or total_time is None:
        
        print(f"[IRRIGATING ERROR] Total watering time cannot be 0. Station WS-{station_id}")
        
        if db.get_station_status(station_id) == "Watering":
        
            db.set_station_status(station_id, "Available")
            
        db.set_station_serving_operator(station_id, None)
        
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=audit.get_station_ip(station_id),
            module="WM_Central",
            action="irrigation_finished",
            result="ERROR",
            description=f"Invalid irrigation finish report from WS-{station_id}: total_time is {total_time}",
            station_id=station_id,
            details={"total_time": total_time, "total_liters": total_liters},
        )
        
        if st.consume_pending_weather_block(station_id):
            st.log(f"[WEATHER ALERT] WS-{station_id} finished watering -> sending deferred BLOCK")
            ok, detail = dispatch_command(station_id, "BLOCK")
            
            audit.log_event(
                actor="WM_W",
                source="local",
                module="WM_Central",
                action="weather_alert",
                result="BLOCK_SENT" if ok else "BLOCK_FAILED",
                description=f"WS-{station_id} finished watering -> deferred BLOCK dispatched",
                station_id=station_id,
                details={
                    "trigger": "irrigation_finished",
                    **({"reason": str(detail)} if not ok else {}),
                },
            )
            
        return
    
    if status == "FINISHED":
        
        if db.get_station_status(station_id) == "Watering":
        
            db.set_station_status(station_id, "Available")
            
        st.log(f"[IRRIGATION FINISHED] WS-{station_id} finished: {total_liters:.2f} L in {total_time:.2f} min. Average flux: {total_liters/total_time:.2f} L/min")
        
        operator_id = data.get("operator_id") or db.get_station_serving_operator(station_id)
        db.set_station_serving_operator(station_id, None)
        
        audit.log_event(
            actor=audit.actor_ws(station_id),
            source=audit.get_station_ip(station_id),
            module="WM_Central",
            action="irrigation_finished",
            result="OK",
            description=f"WS-{station_id} finished watering: {total_liters:.2f} L in {total_time:.2f} min",
            station_id=station_id,
            operator_id=operator_id,
            details={
                "total_time_min": round(total_time, 2),
                "total_liters": round(total_liters, 2),
                "avg_flux_l_min": round(total_liters / total_time, 2),
            },
        )
        
        if operator_id is not None: # Send the operator the summary
            
            target_topic = "central-notis"
            summary = (station_id, round(total_time, 2), round(total_liters, 2))
            
            msg = {
                "operator_id": operator_id,
                "type":"SUMMARY",
                "status":"OK",
                "summary":summary,
            }
            
            kcli.send_event(topic=target_topic, msg=msg, key=operator_id)
            
        if st.consume_pending_weather_block(station_id):
            st.log(f"[WEATHER ALERT] WS-{station_id} finished watering -> sending deferred BLOCK")
            ok, detail = dispatch_command(station_id, "BLOCK")
            
            audit.log_event(
                actor="WM_W",
                source="local",
                module="WM_Central",
                action="weather_alert",
                result="BLOCK_SENT" if ok else "BLOCK_FAILED",
                description=f"WS-{station_id} finished watering -> deferred BLOCK dispatched",
                station_id=station_id,
                details={
                    "trigger": "irrigation_finished",
                    **({"reason": str(detail)} if not ok else {}),
                },
            )
        
def ws_start_conf_handler(data: dict):
    
    station_id = data.get("station_id")
    
    operation_code = data.get("operation_code")
    
    status = data.get("status")
    
    if operation_code is None: # Irrigation started by the station itself
        
        if status == "OK":
            
            db.set_station_status(station_id, "Watering")
            st.reset_telemetry(station_id)
            print(f"[IRRIGATION STARTED] Station WS-{station_id} started irrigating")
            st.log(f"[IRRIGATION STARTED] WS-{station_id} started irrigating (manual)")
            
            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=audit.get_station_ip(station_id),
                module="WM_Central",
                action="irrigation_started",
                result="OK",
                description=f"Station WS-{station_id} started manual irrigation",
                station_id=station_id,
                details={"origin": "manual", "new_status": "Watering"},
            )
        
    else: # Confirmation of an operation sent by the central or by a field operator
        
        if operation_code in _operation_central_dict: # The operation was sent by central
            
            command = _operation_central_dict.pop(operation_code)
            
            if status == "OK":
                
                print(f"[COMMAND SUCCESS] Success in command {command} sent to station WS-{station_id}")
                db_status = COMMAND_STATUS_TRADUCTION.get(command)
                db.set_station_status(station_id, db_status)
                
                if command == "IRRIGATION":
                    st.reset_telemetry(station_id)
                
                if command in ("BLOCK", "STOP"):
                    nap.alert_operator_serving(station_id, command, message=f"Central bloqued station WS-{station_id}")
                
            elif status == "KO":
                
                print(f"[COMMAND FAILURE] Error in station WS-{station_id} trying command {command}: Reason: {data.get("reason")}")
                
            st.log(f"[WS RESPONSE] Central -> WS-{station_id}. Command: {command}. Response: {status}. " + (f"Reason: {data.get("reason")}" if status == "KO" else ""))
            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=audit.get_station_ip(station_id),
                module="WM_Central",
                action="command_result",
                result=str(status),
                description=f"WS-{station_id} replied {status} to Central command {command}",
                station_id=station_id,
                details={
                    "issuer": "CENTRAL",
                    "command": command,
                    "operation_code": operation_code,
                    **(
                        {"new_status": COMMAND_STATUS_TRADUCTION.get(command)}
                        if status == "OK"
                        else {"reason": data.get("reason")}
                    ),
                },
            )
             
        elif operation_code in _operation_fo_dict: # The operation was sent by a field operator
            
            operator_id, command = _operation_fo_dict.pop(operation_code)
            
            if status == "OK":
                
                print(f"[COMMAND SUCCESS] Success in command {command} sent to station WS-{station_id} by operator FO-{operator_id}")
                db_status = COMMAND_STATUS_TRADUCTION.get(command)
                db.set_station_status(station_id, db_status)
                
                if command == "IRRIGATION":
                    
                    db.set_station_serving_operator(station_id, operator_id)
                    st.reset_telemetry(station_id)
                    
                elif command in ("STOP", "BLOCK"):
                    
                    actual_serving = db.get_station_serving_operator(station_id)
                    if actual_serving is not None and actual_serving != operator_id:
                        
                        nap.alert_operator_serving(station_id, reason=command, message=f"Station serving was {command} by FO-{operator_id}")
                    
                    else:
                        db.set_station_serving_operator(station_id, None)
                
            elif status == "KO":
               
               print(f"[COMMAND FAILURE] Error in station WS-{station_id} trying command {command} by operator FO-{operator_id}: Reason: {data.get("reason")}")
                
            msg = {
                "operator_id": operator_id,
                "type": "RESPONSE",
                "operation_code": operation_code,
                "status": status,
                "reason": data.get("reason"),
            }
        
            kcli.send_event(topic="central-notis", msg=msg, key=operator_id)
            st.log(f"WS-{station_id} {command} by FO-{operator_id}: {status} ." + (f"Reason: {data.get("reason")}" if status == "KO" else ""))
            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=audit.get_station_ip(station_id),
                module="WM_Central",
                action="command_result",
                result=str(status),
                description=f"WS-{station_id} replied {status} to FO-{operator_id} command {command}",
                station_id=station_id,
                operator_id=operator_id,
                details={
                    "issuer": audit.actor_fo(operator_id),
                    "command": command,
                    "operation_code": operation_code,
                    **(
                        {"new_status": COMMAND_STATUS_TRADUCTION.get(command)}
                        if status == "OK"
                        else {"reason": data.get("reason")}
                    ),
                },
            )
 
        else:
            
            print(f"[UNEXPECTED ERROR] Operation code {operation_code} sent by station WS-{station_id} not recognized")
            audit.log_event(
                actor=audit.actor_ws(station_id),
                source=audit.get_station_ip(station_id),
                module="WM_Central",
                action="command_result",
                result="ERROR",
                description=f"Unrecognized operation_code {operation_code} received from WS-{station_id}",
                station_id=station_id,
                details={"operation_code": operation_code, "status": status},
            )
    
def main():
    
    argparser = argparse.ArgumentParser(description="Central for Water Management Network")
    
    argparser.add_argument("--server-ip", type=str, default=os.getenv("SERVER_IP", "0.0.0.0"), help="Listening ip of the socket server")
    argparser.add_argument("--port", type=int, default=int(os.getenv("WS_PORT", 8080)), help="Listening port of the socket server")
    argparser.add_argument("--web-port", type=int, default=int(os.getenv("WEB_PORT", 8000)), help="Port for the web server")
    argparser.add_argument("--kafka-ip", type=str, default=os.getenv("KAFKA_IP", "iriguchi.proxy.rlwy.net"), help="IP of the kafka bootstrap server")
    argparser.add_argument("--kafka-port", type=int, default=int(os.getenv("KAFKA_PORT", 37040)), help="Port of the kafka bootstrap server")
    argparser.add_argument("--registry-url", type=str, default=str(os.getenv("REGISTRY_URL", "https://registry-web.up.railway.app")).rstrip("/"), help="Override REGISTRY_URL")
    
    args = argparser.parse_args()
    
    server_ip = args.server_ip
    server_port = args.port
    kafka_ip = args.kafka_ip
    kafka_port = args.kafka_port
    
    bootstrap_servers = f"{kafka_ip}:{kafka_port}"
    
    registry.configure_registry(base_url=args.registry_url)
    
    validation_server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    validation_server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1) # Avoids OSError: [Errno 98] Address already in use
    validation_server.bind((server_ip, server_port))
    validation_server.settimeout(1.0)
    validation_server.listen()
    
    print(f"Server listening through {server_ip}:{server_port}")
    
    stop_event = threading.Event()
    topic_handlers = {
        "ws-telemetry": telemetry_handler,
        "fo-req": fo_req_handler,
        "ws-finish-conf": ws_finish_conf_handler,
        "ws-start-conf": ws_start_conf_handler,
    }
    
    try:
        
        kcli.start_kafka(bootstrap_servers, stop_event, topic_handlers)
    
    except Exception as e:
        
        print(f"[KAFKA ERROR] {e}")
        validation_server.close()
        
        audit.log_event(
            actor="CENTRAL",
            source="local",
            module="Kafka",
            action="system_lifecycle",
            result="ERROR",
            description=f"WM_Central could not start kafka module correctly",
            details={"error" : e}   
        )
        
        sys.exit(1)
    
    start_web(args.web_port)
    
    audit.log_event(
        actor="CENTRAL",
        source="local",
        module="WM_Central",
        action="system_lifecycle",
        result="STARTED",
        description=f"WM_Central started (NAP {server_ip}:{server_port}, Web {args.web_port})",
        details={"nap_port": server_port, "web_port": args.web_port, "kafka": bootstrap_servers},
    )
    
    # Sockets management
    try:
    
        while True:
            
            try:
            
                client_socket, client_addr = validation_server.accept()
                
                managing_thread = threading.Thread(target=manage_WS, args=(client_socket, client_addr), daemon=True)
                managing_thread.start()
                
            except socket.timeout:
                
                continue
            
    except KeyboardInterrupt:
        
        print("Interruption forced. Exiting the program...")
    
    except Exception as e:
        
        print("Unexpected error:", e)
        
    finally:
        
        kcli.stop_kafka()
        validation_server.close()
        audit.log_event(
            actor="CENTRAL",
            source="local",
            module="WM_Central",
            action="system_lifecycle",
            result="STOPPED",
            description="WM_Central stopped cleanly",
        )


if __name__ == "__main__":
    
    audit.init_audit_logger(to_stdout=False)
    db.init_database()
    db.reset_stations()
    try:
        main()
    finally:
        db.stop_database()
        audit.close_audit_logger()

