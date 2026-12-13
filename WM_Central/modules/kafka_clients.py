import json
import threading
import modules.utils.DBManager as db
import modules.utils.CryptoManager as crypto
import modules.shared.shared_state as st
import modules.utils.AuditManager as audit
from confluent_kafka import Consumer, Producer, KafkaException, KafkaError
from confluent_kafka.admin import AdminClient

FORMAT = "utf-8"

ENCRYPTED_CONSUME_TOPICS = {"ws-telemetry", "ws-finish-conf", "ws-start-conf"}
ENCRYPTED_PRODUCE_TOPICS = {"central-ops"}

_producer: Producer | None = None
_stop_event: threading.Event | None = None    
_central_notis_partitions = 0
_fo_telemetry_partitions = 0

def _get_topic_partitions(admin: AdminClient, topic_name: str) -> int:
    """Queries the broker and returns the partition count for a required topic."""
    
    metadata = admin.list_topics(topic=topic_name, timeout=5.0)
    topic_metadata = metadata.topics.get(topic_name)
    
    if topic_metadata is None or not topic_metadata.partitions:
        
        raise RuntimeError(f"Kafka topic '{topic_name}' does not exist or has no partitions")
    
    return len(topic_metadata.partitions)

def start_kafka(bootstrap_servers: str, stop_event: threading.Event, topic_handlers: dict):
    
    global _producer, _stop_event, _central_notis_partitions, _fo_telemetry_partitions
    
    _stop_event = stop_event
    
    try:
        
        kafka_config = {
            "bootstrap.servers": bootstrap_servers,
            "socket.timeout.ms": 2000,
            "message.timeout.ms": 15000,
        }
        
        _producer = Producer(kafka_config)
        
        # Get the number of partitions of central-notis
        admin = AdminClient({"bootstrap.servers": bootstrap_servers})

        _central_notis_partitions = _get_topic_partitions(admin, "central-notis")
        _fo_telemetry_partitions = _get_topic_partitions(admin, "fo-telemetry")
        
    except KafkaException as e:
        
        raise Exception(f"Singleton producer could not be initialized: {e}")

    # Launches a consumer thread for each topic, with its respective handling function
    for topic, handler_func in topic_handlers.items():
        
        consumer_thread = threading.Thread(
            target=_generic_consumer,
            args=(bootstrap_servers, topic, stop_event, handler_func),
            daemon=True
        )
        consumer_thread.start()


def _generic_consumer(bootstrap_servers: str, topic: str, stop_event: threading.Event, handleFunc):

    consumer: Consumer | None = None
    is_encrypted = topic in ENCRYPTED_CONSUME_TOPICS

    try:
        
        consumer_config = {
            "bootstrap.servers": bootstrap_servers,
            "group.id": f"group-{topic}",
            "auto.offset.reset": "earliest",
            "enable.auto.commit": True,
            "session.timeout.ms": 6000,
        }
        
        consumer = Consumer(consumer_config)
        consumer.subscribe([topic])
        
        while not stop_event.is_set():
            
            msg = consumer.poll(timeout=1.0)
            
            if _producer: _producer.poll(0)
            
            if msg is None: # First we check if the message is none
                
                continue
            
            if msg.error(): # Then if there has been an error
                
                if msg.error().code() != KafkaError._PARTITION_EOF: # This error just means that the consumer has reached the end of the partition
                    
                    print(f"[KAFKA ERROR] Consumer of topic {topic}: {msg.error()}") # If it is another error, it is printed
                    
                    audit.log_event(
                        actor="CENTRAL",
                        source="kafka",
                        module="Kafka",
                        action="kafka_error",
                        result="ERROR",
                        description=f"Kafka consumer error on topic '{topic}'",
                        details={"topic": topic, "error": str(msg.error())},
                    )
                    
                continue
            
            if msg.value() is None: # And finally, if the value of the message if none
                
                continue
            
            try:
                
                if is_encrypted:
                    station_id, data = crypto.decrypt_json_envelope(
                        msg.value(),
                        db.get_station_symmetric_key,
                    )
                    st.clear_comm_error(station_id, module="Kafka")
                else:
                    data = json.loads(msg.value().decode(FORMAT))   
                    
                handleFunc(data)
                
            except crypto.MissingKeyError as e:
                sid = e.station_id
                st.report_comm_error(
                    sid,
                    f"Unable to connect to WS {sid}. Unintelligible messages (missing or revoked key).",
                    module="Kafka",
                )

            except crypto.DecryptionError as e:
                sid = e.station_id
                target = f"WS {sid}" if sid is not None else f"unknown station ({topic})"
                st.report_comm_error(
                    sid,
                    f"Unable to connect to {target}. Unintelligible messages.",
                    module="Kafka",
                )
                
            except json.JSONDecodeError:
                
                print(f"[KAFKA ERROR] Invalid JSON received from topic {topic}")
                
                audit.log_event(
                    actor="UNKNOWN",
                    source="kafka",
                    module="Kafka",
                    action="kafka_error",
                    result="ERROR",
                    description=f"Invalid JSON received from topic '{topic}'",
                    details={"topic": topic},
                )
            
            except Exception as e:
                
                print(f"[KAFKA ERROR] Error procesing message in topic {topic}: {e}")
                
                audit.log_event(
                    actor="CENTRAL",
                    source="kafka",
                    module="Kafka",
                    action="kafka_error",
                    result="ERROR",
                    description=f"Unexpected error processing message in topic '{topic}'",
                    details={"topic": topic, "error": str(e)},
                )
    
    except Exception as e:
        
        print(f"[KAFKA ERROR] Error in consumer for topic '{topic}': {e}")
        
        audit.log_event(
            actor="CENTRAL",
            source="kafka",
            module="Kafka",
            action="kafka_error",
            result="ERROR",
            description=f"Consumer error for topic '{topic}'",
            details={"topic": topic, "error": str(e)},
        )
    
    finally:
        
        if consumer is not None:
            
            consumer.close()

def send_event(topic: str, msg: dict, key: str | int | None = None) -> bool:
    """
    Sends a message to a Kafka topic:
    - Encrypted topics (central-ops) wrap the payload using the station's symmetric key.
    - central-notis and fo-telemetry route explicitly to operator_id % num_partitions.
    """
    if _producer is None:
        print("[KAFKA ERROR] Producer was not initialized. Command ignored")
        return False

    try:
        if topic in ENCRYPTED_PRODUCE_TOPICS:
            raw_station_id = key if key is not None else msg.get("station_id")
            if raw_station_id is None:
                raise ValueError(f"Encrypted topic '{topic}' requires a station_id")

            station_id = int(raw_station_id)
            key_hex = db.get_station_symmetric_key(station_id)
            if not key_hex:
                st.report_comm_error(
                    station_id,
                    f"Cannot send encrypted message to WS {station_id}: no active symmetric key.",
                    module="Kafka",
                )
                return False

            msg_bytes = crypto.encrypt_json_envelope(station_id, key_hex, msg)
            key_bytes = str(station_id).encode(FORMAT)
            _producer.produce(topic=topic, value=msg_bytes, key=key_bytes)

        elif topic == "central-notis":
            if key is None:
                raise ValueError("Messages to 'central-notis' must include an operator ID key")

            operator_id = int(key)
            if operator_id < 0:
                raise ValueError("Operator ID cannot be negative")

            msg_bytes = json.dumps(msg).encode(FORMAT)
            partition = operator_id % _central_notis_partitions
            _producer.produce(
                topic=topic,
                partition=partition,
                value=msg_bytes,
                key=str(operator_id).encode(FORMAT),
            )

        elif topic == "fo-telemetry":
            msg_bytes = json.dumps(msg).encode(FORMAT)
            if key is not None:
                operator_id = int(key)
                partition = operator_id % _fo_telemetry_partitions
                _producer.produce(
                    topic=topic,
                    partition=partition,
                    value=msg_bytes,
                    key=str(operator_id).encode(FORMAT),
                )
            else:
                _producer.produce(topic=topic, value=msg_bytes)

        else:
            msg_bytes = json.dumps(msg).encode(FORMAT)
            key_bytes = str(key).encode(FORMAT) if key is not None else None
            _producer.produce(topic=topic, value=msg_bytes, key=key_bytes)

        _producer.poll(0)
        return True

    except Exception as e:
        st.log(f"[KAFKA ERROR] Producer unable to send message to {topic}: {e}")
        
        audit.log_event(
            actor="CENTRAL",
            source="kafka",
            module="Kafka",
            action="kafka_error",
            result="ERROR",
            description=f"Producer unable to send message to topic '{topic}': {e}",
            details={"topic": topic, "error": str(e)},
        )
        
        return False

def stop_kafka():
    """Function that clears all the pending messages before exiting the program"""
    
    if _stop_event:
        
        _stop_event.set()
    
    if _producer:
        
        _producer.flush(timeout=3)



