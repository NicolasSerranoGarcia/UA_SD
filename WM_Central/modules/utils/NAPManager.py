import socket
import modules.utils.DBManager as db
import modules.shared.shared_state as st
import modules.utils.CryptoManager as crypto
import modules.utils.AuditManager as audit
from modules.kafka_clients import send_event

SEPARATOR = "#"
FORMAT = 'utf-8'
NAP_VERSION = "2.0"

def calculate_lrc(msg: str) -> str:
    """Funcion that calculates the LRC of a message"""
    
    lrc = 0
    
    for byte in msg.encode(FORMAT):
        
        lrc ^= byte
        
    return f"{lrc:02X}"

def check_lrc(msg, recieved_lrc) -> bool:
    
    return calculate_lrc(msg) == str(recieved_lrc).upper()

def decrypt_nap_envelope(raw_line: bytes) -> tuple[int, str]:
    """
    Decrypts a single TCP line (AES-256-GCM JSON envelope) and returns
    (station_id, plaintext_nap_frame).
    Propagates MissingKeyError or DecryptionError on key, format, or tag failure.
    """
    station_id, plaintext_bytes = crypto.decrypt_bytes_envelope(
        raw_line,
        db.get_station_symmetric_key,
    )
    try:
        frame = plaintext_bytes.decode(FORMAT)
    except UnicodeDecodeError as e:
        raise crypto.DecryptionError(
            f"Decrypted NAP frame is not valid UTF-8 for WS-{station_id}.",
            station_id=station_id,
        ) from e
    return station_id, frame



def send_nap_msg(client_socket: socket.socket, station_id: int, msg: str) -> bool:
    """
    Computes the LRC, appends #FIN, encrypts the NAP v2.0 frame with the station's
    symmetric key, and sends the single-line JSON envelope terminated by '\\n'.
    """
    key_hex = db.get_station_symmetric_key(station_id)
    if not key_hex:
        print(f"[NAP ERROR] Cannot send encrypted reply to WS-{station_id}: no active symmetric key.")
        
        st.report_comm_error(
            station_id,
            f"Cannot send encrypted NAP reply to WS-{station_id}: no active symmetric key.",
            source=audit.get_station_ip(station_id, default="unknown"),
            module="NAP",
        )
        
        return False

    lrc_val = calculate_lrc(msg)
    plaintext_frame = f"{msg}{SEPARATOR}{lrc_val}{SEPARATOR}FIN"
    envelope_bytes = crypto.encrypt_bytes_envelope(
        station_id,
        key_hex,
        plaintext_frame.encode(FORMAT),
    )
    client_socket.sendall(envelope_bytes + b"\n")
    return True

def alert_operator_serving(station_id: int, reason: str, message: str = None):
    
    operator = db.get_station_serving_operator(station_id)
    
    if operator is None:
        return
    
    msg = {
        
        "operator_id": operator,
        "type": "ALERT",
        "status": "KO",
        "message": message,
        "reason": reason,
    }
    
    send_event(topic="central-notis", msg=msg, key=operator)
    db.set_station_serving_operator(station_id, None)

# Helper that audits a NAP error
def _audit_nap_error(station_id: int, reason: str, details: dict | None = None):
    audit.log_event(
        actor=audit.actor_ws(station_id),
        source=audit.get_station_ip(station_id, default="unknown"),
        module="NAP",
        action="nap_protocol_error",
        result="NACK",
        description=f"NAP protocol error from WS-{station_id}: {reason}",
        station_id=station_id,
        details=details,
    )

def process_nap_frame(
    client_socket: socket.socket,
    plaintext_frame: str,
    envelope_station_id: int,) -> tuple[bool, int | None, bool]:
    """
    Processes a decrypted NAP v2.0 frame.
    Returns (keep_connection, station_id, should_block_weather).
    """
    try:
        fin_suffix = f"{SEPARATOR}FIN"
        if not plaintext_frame.endswith(fin_suffix):
            send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#0#4#0#{envelope_station_id}")
            _audit_nap_error(envelope_station_id, "missing #FIN terminator")
            return False, envelope_station_id, False

        body = plaintext_frame[: -len(fin_suffix)]
        fields = body.split(SEPARATOR)

        # Minimum frame: NAP#2.0#<ack>#<pc>...#<lrc>
        if len(fields) < 5 or fields[0] != "NAP":
            send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#0#4#0#{envelope_station_id}")
            _audit_nap_error(envelope_station_id, "malformed NAP frame header")
            return False, envelope_station_id, False

        # Validate LRC over the plaintext frame excluding the LRC field
        payload_without_lrc = SEPARATOR.join(fields[:-1])
        received_lrc = fields[-1]
        if not check_lrc(payload_without_lrc, received_lrc):
            ack_str = fields[2] if fields[2].isdigit() else "0"
            send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#{ack_str}#4#0#{envelope_station_id}")
            _audit_nap_error(envelope_station_id, "invalid LRC checksum", {"received_lrc": received_lrc})
            return True, envelope_station_id, False

        version = fields[1]
        ack_code = int(fields[2])
        prot_code = int(fields[3])

        if version != NAP_VERSION:
            send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#{ack_code}#4#0#{envelope_station_id}")
            _audit_nap_error(
                envelope_station_id,
                "unsupported NAP version",
                {"received_version": version, "expected_version": NAP_VERSION},
            )
            return False, envelope_station_id, False

        # HEALTHCHECKS / STATUS (NAP-PC = 2)
        if prot_code == 2:
            if len(fields) != 7:  # NAP, 2.0, ack, 2, station_id, status, lrc
                send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#{ack_code}#4#0#{envelope_station_id}")
                _audit_nap_error(
                    envelope_station_id,
                    "invalid field count for healthcheck frame",
                    {"field_count": len(fields)},
                )
                return True, envelope_station_id, False

            station_id = int(fields[4])
            status_msg = str(fields[5])

            if station_id != envelope_station_id or status_msg not in ("OK", "KO"):
                send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#{ack_code}#4#4#{envelope_station_id}")
                _audit_nap_error(
                    envelope_station_id,
                    "station_id mismatch or invalid status",
                    {"inner_station_id": station_id, "status_msg": status_msg},
                )
                return False, envelope_station_id, False

            if not db.check_station(station_id):
                send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#{ack_code}#4#4#{envelope_station_id}")
                _audit_nap_error(station_id, "unknown station in database")
                return False, station_id, False

            current_status = db.get_station_status(station_id)
            should_block_weather = False

            if status_msg == "KO":
                if current_status != "Leak":
                    if current_status != "Disconnected":
                        db.set_station_previous_status(station_id, current_status or "Available")
                    db.set_station_status(station_id, "Leak")
                    print(f"[NAP] Leak detected in station {station_id}.")
                    st.log(f"WS-{station_id} leak detected")
                    alert_operator_serving(station_id, "LEAK")
                    
                    audit.log_event(
                        actor=audit.actor_ws(station_id),
                        source=audit.get_station_ip(station_id, default="unknown"),
                        module="NAP",
                        action="leak_detected",
                        result="OK",
                        description=f"Leak detected on WS-{station_id}",
                        station_id=station_id,
                        details={"previous_status": current_status, "new_status": "Leak"},
                    )

                send_nap_msg(client_socket, station_id, f"NAP#{NAP_VERSION}#{ack_code}#3#{station_id}")
                return True, station_id, False

            # status_msg == "OK"
            previous_status = db.get_station_previous_status(station_id) or "Available"

            if current_status == "Disconnected":
                restored_status = "Available" if previous_status == "Watering" else previous_status
                db.set_station_status(station_id, restored_status, sync=True)
                print(f"[NAP] Station {station_id} connected. Status set to '{restored_status}'")
                st.log(f"WS-{station_id} connected. Status: '{restored_status}'")
                
                audit.log_event(
                    actor=audit.actor_ws(station_id),
                    source=audit.get_station_ip(station_id, default="unknown"),
                    module="NAP",
                    action="ws_connect",
                    result="OK",
                    description=f"Station WS-{station_id} connected via NAP",
                    station_id=station_id,
                    details={"previous_status": "Disconnected", "new_status": restored_status},
                )

                # Block immediately if WM_W reported an active weather alert while disconnected
                if restored_status == "Available" and st.is_weather_restricted(station_id):
                    should_block_weather = True

            elif current_status == "Leak":
                restored_status = "Available" if previous_status == "Watering" else previous_status
                db.set_station_status(station_id, restored_status, sync=True)
                print(f"[NAP] Station {station_id} recovered from Leak. Restored to status '{restored_status}'")
                st.log(f"WS-{station_id} recovered from leak. Restored to status '{restored_status}'")
                
                audit.log_event(
                    actor=audit.actor_ws(station_id),
                    source=audit.get_station_ip(station_id, default="unknown"),
                    module="NAP",
                    action="leak_recovered",
                    result="OK",
                    description=f"Station WS-{station_id} recovered from leak",
                    station_id=station_id,
                    details={"previous_status": "Leak", "new_status": restored_status},
                )

                if restored_status == "Available" and st.is_weather_restricted(station_id):
                    should_block_weather = True

            send_nap_msg(client_socket, station_id, f"NAP#{NAP_VERSION}#{ack_code}#3#{station_id}")
            return True, station_id, should_block_weather

        if prot_code in (3, 4):
            # Central does not expect ACK/NACK frames from a Monitor; ignore safely
            return True, envelope_station_id, False

        # Deprecated codes (0, 1) or unknown NAP-PC -> NACK error 3
        send_nap_msg(client_socket, envelope_station_id, f"NAP#{NAP_VERSION}#{ack_code}#4#3#{envelope_station_id}")
        _audit_nap_error(envelope_station_id, "deprecated or unknown NAP-PC", {"prot_code": prot_code})
        return True, envelope_station_id, False

    except Exception as e:
        print(f"[NAP ERROR] Error processing NAP v2.0 frame for WS-{envelope_station_id}: {e}")
        _audit_nap_error(envelope_station_id, f"unexpected exception: {e}")
        return False, envelope_station_id, False
    
    