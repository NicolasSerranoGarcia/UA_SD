#include "logging.hpp"
#include "kafka/service.hpp"

#include "station_envelope.hpp"
#include "kafka/station.hpp"
#include "kafka/journal.hpp"
#include <iostream>
#include <atomic>
#include <future>
#include <librdkafka/rdkafkacpp.h>
#include <librdkafka/rdkafka.h>
#include <map>
#include <mutex>
#include <stdexcept>
#include <stop_token>
#include <syncstream>
#include <thread>

namespace kafka {
namespace {

void configure(RdKafka::Conf &configuration, const std::string &name, const std::string &value) {
    std::string error;
    if (configuration.set(name, value, error) != RdKafka::Conf::CONF_OK)
        throw std::runtime_error(error);
}

} // namespace

struct Service::Impl : RdKafka::DeliveryReportCb, RdKafka::EventCb {
    struct MetadataResult {
        RdKafka::ErrorCode error;
        std::unique_ptr<RdKafka::Metadata> value;
    };

    Engine &engine;
    std::string endpoint;
    Journal journal;
    const bool encrypted;
    std::mutex mutex;
    std::unique_ptr<Station> station;
    std::uint64_t stationId = 0;
    std::string stationRoutingKey;
    std::unique_ptr<RdKafka::Producer> producer;
    std::unique_ptr<RdKafka::KafkaConsumer> consumer;
    std::map<std::string, int> partitions;
    int commandPartition = -1;
    bool inFlight = false;
    std::optional<station_key::Key> inFlightKey;
    bool failed = false;
    std::string failureMessage;
    std::atomic<bool> brokerFatal = false;
    std::mutex brokerErrorMutex;
    std::string brokerError;
    std::optional<bool> delivered;
    RdKafka::ErrorCode lastProduceError = RdKafka::ERR_NO_ERROR;
    std::chrono::steady_clock::time_point nextMetadata{};
    std::chrono::steady_clock::time_point nextCheckpoint{};
    std::future<MetadataResult> metadataRequest;
    std::jthread worker;

    Impl(Engine &engine, std::string endpoint, std::string stateFile, bool encrypted)
        : engine(engine), endpoint(std::move(endpoint)), journal(std::move(stateFile)),
          encrypted(encrypted), worker([this](std::stop_token stop) { run(stop); }) {}

    ~Impl() {
        worker.request_stop();
        worker.join();
        if (metadataRequest.valid())
            metadataRequest.wait();
        if (producer)
            (void)producer->purge(RdKafka::Producer::PURGE_QUEUE | RdKafka::Producer::PURGE_INFLIGHT);
        if (consumer)
            (void)consumer->close();
    }

    void dr_cb(RdKafka::Message &message) override {
        delivered = message.err() == RdKafka::ERR_NO_ERROR;
        logging::record() << "[Engine][Kafka][DELIVERY] ws=" << engine.wsId()
                          << " topic=" << message.topic_name() << " partition=" << message.partition()
                          << " offset=" << message.offset() << " key=" << (message.key() ? *message.key() : "<none>")
                          << " status=" << (*delivered ? "delivered" : "retry")
                          << " result=" << message.errstr() << std::endl;
    }

    void event_cb(RdKafka::Event &event) override {
        logging::record() << "[Engine][Kafka][" << event.fac() << "] " << event.str() << std::endl;
        if (event.type() == RdKafka::Event::EVENT_ERROR && event.fatal()) {
            std::lock_guard lock(brokerErrorMutex);
            brokerError = "Kafka error " + std::to_string(static_cast<int>(event.err())) + ": " + event.str();
            brokerFatal.store(true);
        }
    }

    void configureLogging(RdKafka::Conf &configuration) {
        std::string error;
        if (configuration.set("event_cb", static_cast<RdKafka::EventCb *>(this), error) != RdKafka::Conf::CONF_OK)
            throw std::runtime_error(error);
    }

    void save() {
        const auto sample = engine.sampleMeter();
        journal.save(station->checkpoint(sample.reading));
        engine.commitMeter(sample);
        nextCheckpoint = std::chrono::steady_clock::now() + std::chrono::milliseconds{100};
    }

    void initialize(const std::string &id) {
        station = std::make_unique<Station>(engine, id);
        stationId = std::stoull(id);
        stationRoutingKey = std::to_string(stationId);
        engine.enableDurableMetering();
        const auto latest = journal.load();
        if (latest) {
            if (const auto restored = station->restore(*latest); !restored)
                throw std::runtime_error(restored.error());
        }
        save();
        std::string error;
        std::unique_ptr<RdKafka::Conf> configuration{RdKafka::Conf::create(RdKafka::Conf::CONF_GLOBAL)};
        configureLogging(*configuration);
        configure(*configuration, "bootstrap.servers", endpoint);
        configure(*configuration, "client.id", "wm-ws-publisher-" + id);
        configure(*configuration, "enable.idempotence", "true");
        configure(*configuration, "message.timeout.ms", "3000");
        configure(*configuration, "socket.timeout.ms", "1000");
        if (configuration->set("dr_cb", static_cast<RdKafka::DeliveryReportCb *>(this), error) != RdKafka::Conf::CONF_OK)
            throw std::runtime_error(error);
        producer.reset(RdKafka::Producer::create(configuration.get(), error));
        if (!producer)
            throw std::runtime_error(error);
        configuration.reset(RdKafka::Conf::create(RdKafka::Conf::CONF_GLOBAL));
        configureLogging(*configuration);
        configure(*configuration, "bootstrap.servers", endpoint);
        configure(*configuration, "group.id", "wm-ws-" + id);
        configure(*configuration, "client.id", "wm-ws-commands-" + id);
        configure(*configuration, "enable.auto.commit", "false");
        configure(*configuration, "auto.offset.reset", "latest");
        configure(*configuration, "socket.timeout.ms", "1000");
        consumer.reset(RdKafka::KafkaConsumer::create(configuration.get(), error));
        if (!consumer)
            throw std::runtime_error(error);
        logging::record() << "[Engine][Kafka][CONFIG] ws=" << id << " broker=" << endpoint
                          << " group=wm-ws-" << id << " offset_reset=latest"
                          << " metadata_timeout_ms=5000 metadata_mode=async pending="
                          << station->events().size() << std::endl;
    }

    void refreshMetadata(const std::string &id) {
        if (!metadataRequest.valid()) {
            if (std::chrono::steady_clock::now() < nextMetadata)
                return;
            metadataRequest = std::async(std::launch::async, [this] {
                RdKafka::Metadata *metadata = nullptr;
                const auto error = producer->metadata(true, nullptr, &metadata, 5000);
                return MetadataResult{error, std::unique_ptr<RdKafka::Metadata>{metadata}};
            });
            return;
        }
        if (metadataRequest.wait_for(std::chrono::milliseconds{0}) != std::future_status::ready)
            return;
        const auto result = metadataRequest.get();
        nextMetadata = std::chrono::steady_clock::now() + std::chrono::seconds{5};
        if (result.error != RdKafka::ERR_NO_ERROR) {
            logging::record() << "[Engine][Kafka] ws=" << id << " cannot read topic metadata: "
                              << RdKafka::err2str(result.error) << "; queued messages will retry\n";
            return;
        }
        for (const auto *topic : *result.value->topics()) {
            if (topic->err() == RdKafka::ERR_NO_ERROR) {
                const auto count = static_cast<int>(topic->partitions()->size());
                const auto previous = partitions.find(topic->topic());
                if (previous == partitions.end() || previous->second != count)
                    logging::record() << "[Engine][Kafka][METADATA] ws=" << id << " topic="
                                      << topic->topic() << " partitions=" << count << std::endl;
                partitions[topic->topic()] = count;
            } else {
                logging::record() << "[Engine][Kafka][METADATA] ws=" << id << " topic="
                                  << topic->topic() << " error=" << RdKafka::err2str(topic->err()) << std::endl;
            }
        }
        for (const auto *topic : {"central-ops", encrypted ? "ws-telemetry" : "telemetry", "ws-start-conf", "ws-finish-conf"})
            if (!partitions.contains(topic))
                logging::record() << "[Engine][Kafka][METADATA] ws=" << id << " missing topic=" << topic
                                  << "; check that both applications use the same broker and topic names" << std::endl;
        const auto found = partitions.find("central-ops");
        if (found == partitions.end() || found->second <= 0)
            return;
        // Central supplies the canonical station ID as a key to its default partitioner.
        const auto &key = stationRoutingKey;
        const auto desired = rd_kafka_msg_partitioner_consistent(nullptr, key.data(), key.size(),
            found->second, nullptr, nullptr);
        if (desired == commandPartition)
            return;
        std::unique_ptr<RdKafka::TopicPartition> assignment{
            RdKafka::TopicPartition::create("central-ops", desired, RdKafka::Topic::OFFSET_STORED)};
        const auto assigned = consumer->assign({assignment.get()});
        if (assigned == RdKafka::ERR_NO_ERROR) {
            commandPartition = desired;
            logging::record() << "[Engine][Kafka][ASSIGN] ws=" << id << " group=wm-ws-" << id
                              << " central-ops partition=" << commandPartition << " partitions=" << found->second
                              << " key=" << key << " rule=crc32 stored_offset_or=latest" << std::endl;
        } else {
            logging::record() << "[Engine][Kafka][ASSIGN] ws=" << id << " central-ops partition=" << desired
                              << " error=" << RdKafka::err2str(assigned) << std::endl;
        }
    }

    void publishNext(const std::optional<station_key::Key> &key) {
        if (inFlight || station->events().empty() || !engine.canPublish())
            return;
        const auto &event = station->events().front();
        const bool stationTelemetry = encrypted && event.topic == "telemetry";
        const std::string topic = stationTelemetry ? "ws-telemetry" : event.topic;
        const auto &recipient = stationTelemetry ? stationRoutingKey : event.recipient;
        const auto found = partitions.find(topic);
        if (found == partitions.end())
            return;
        const auto partition = partitionFor(recipient, found->second);
        if (!partition)
            throw std::runtime_error(partition.error());
        auto value = serializeEvent(event.value);
        if (encrypted && (stationTelemetry || topic == "ws-start-conf")) {
            auto envelope = station_envelope::encryptPayload(stationId, value, key.value());
            if (!envelope)
                throw std::runtime_error(envelope.error());
            value = std::move(*envelope);
        }
        save();
        if (!engine.canPublish())
            return;
        const auto error = producer->produce(topic, *partition, RdKafka::Producer::RK_MSG_COPY,
            value.data(), value.size(), recipient.data(), recipient.size(), 0, nullptr);
        if (error == RdKafka::ERR_NO_ERROR) {
            inFlight = true;
            inFlightKey = key;
            lastProduceError = RdKafka::ERR_NO_ERROR;
            auto log = logging::record();
            log << "[Engine][Kafka][TX] ws=" << engine.wsId() << " topic=" << topic
                << " partition=" << *partition << " partitions=" << found->second
                << " key=" << recipient << " rule=modulo status=queued"
                << " pending=" << station->events().size();
            if (!encrypted)
                log << " payload=" << value;
            log << std::endl;
        } else if (error != lastProduceError) {
            lastProduceError = error;
            logging::record() << "[Engine][Kafka][TX] ws=" << engine.wsId() << " topic=" << topic
                              << " partition=" << *partition << " key=" << recipient
                              << " error=" << RdKafka::err2str(error) << "; retaining record for retry" << std::endl;
        }
    }

    void handleCommand(std::string_view payload) {
        const auto handled = station->handle(payload, [this] { save(); });
        if (!handled)
            logging::record() << "[Engine][Kafka] " << handled.error() << '\n';
        save();
    }

    void receiveNext(const std::string &id, const std::optional<station_key::Key> &key) {
        if (commandPartition < 0)
            return;
        const std::unique_ptr<RdKafka::Message> message{consumer->consume(0)};
        if (message->err() != RdKafka::ERR_NO_ERROR) {
            if (message->err() != RdKafka::ERR__TIMED_OUT && message->err() != RdKafka::ERR__PARTITION_EOF) {
                logging::record() << "[Engine][Kafka][RX] ws=" << id << " central-ops partition="
                                  << commandPartition << " error=" << message->errstr() << std::endl;
            }
            return;
        }

        const std::string_view payload{static_cast<const char *>(message->payload()), message->len()};
        {
            auto log = logging::record();
            log << "[Engine][Kafka][RX] ws=" << id << " topic=" << message->topic_name()
                << " partition=" << message->partition() << " offset=" << message->offset()
                << " key=" << (message->key() ? *message->key() : "<none>");
            if (!encrypted)
                log << " payload=" << payload;
            log << std::endl;
        }
        if (encrypted) {
            const auto plaintext = station_envelope::decryptPayload(payload, stationId, key.value());
            if (!plaintext)
                logging::record() << "[Engine][Kafka][RX] ws=" << id << " rejected record: " << plaintext.error() << '\n';
            else if (*plaintext)
                handleCommand(**plaintext);
        } else {
            handleCommand(payload);
        }

        const auto committed = consumer->commitAsync(message.get());
        if (committed != RdKafka::ERR_NO_ERROR)
            logging::record() << "[Engine][Kafka][OFFSET] ws=" << id << " partition=" << message->partition()
                              << " offset=" << message->offset() << " error=" << RdKafka::err2str(committed) << std::endl;
    }

    void exchange(const std::string &id, const std::optional<station_key::Key> &key) {
        const bool authorized = engine.canPublish() && (!encrypted || key.has_value());
        if (inFlight && (!authorized || inFlightKey != key))
            (void)producer->purge(RdKafka::Producer::PURGE_QUEUE | RdKafka::Producer::PURGE_INFLIGHT);
        if (!authorized)
            return;

        refreshMetadata(id);
        receiveNext(id, key);
        publishNext(key);
    }

    bool startLocal() {
        if (!station->startLocal([this] { save(); }))
            return false;
        save();
        logging::record() << "[Engine][Kafka][OUTBOX] ws=" << engine.wsId()
                          << " local irrigation started; confirmation saved for Central; pending="
                          << station->events().size() << std::endl;
        return true;
    }

    void run(std::stop_token stop) {
        try {
            while (!stop.stop_requested()) {
                {
                    std::lock_guard lock(mutex);
                    const auto id = engine.wsId();
                    if (!station && !id.empty()) {
                        if (!partitionFor(id, 1)) {
                            // Legacy nonnumeric HCP IDs remain usable for health-only tests.
                            failed = true;
                            failureMessage = "Kafka routing requires a numeric station ID; received '" + id + "'.";
                            logging::fatal("Engine", "Kafka messaging is disabled for this station.", failureMessage,
                                           "Restart Engine and Monitor with a numeric --ws-id.");
                            return;
                        }
                        initialize(id);
                    }
                    if (station) {
                        producer->poll(0);
                        if (brokerFatal.load()) {
                            std::lock_guard lock(brokerErrorMutex);
                            throw std::runtime_error(brokerError);
                        }
                        if (delivered) {
                            if (*delivered && !station->events().empty())
                                station->events().pop_front();
                            inFlight = false;
                            inFlightKey.reset();
                            delivered.reset();
                            save();
                        }
                        const auto pendingBeforeTick = station->events().size();
                        station->tick();
                        if (pendingBeforeTick != station->events().size() ||
                            (engine.isRunning() && std::chrono::steady_clock::now() >= nextCheckpoint))
                            save();
                        if (encrypted) {
                            engine.withStationKey([&](const std::optional<station_key::Key> &key) { exchange(id, key); });
                        } else {
                            exchange(id, std::nullopt);
                        }
                    }
                }
                std::this_thread::sleep_for(std::chrono::milliseconds{20});
            }
        } catch (const std::exception &error) {
            std::lock_guard lock(mutex);
            failed = true;
            failureMessage = error.what();
            if (producer)
                (void)producer->purge(RdKafka::Producer::PURGE_QUEUE | RdKafka::Producer::PURGE_INFLIGHT);
            engine.injectFault();
            logging::fatal("Engine", "Kafka service stopped; irrigation has been stopped safely.", error.what(),
                           "Check the broker configuration and checkpoint storage, then restart Engine.");
        }
    }
};

Service::Service(Engine &engine, std::string endpoint, std::string stateFile, bool encrypted)
    : impl_(std::make_unique<Impl>(engine, std::move(endpoint), std::move(stateFile), encrypted)) {}

Service::~Service() = default;

bool Service::startLocal() {
    std::lock_guard lock(impl_->mutex);
    try {
        if (impl_->failed || !impl_->station)
            return false;
        if (impl_->encrypted)
            return impl_->engine.withStationKey([this](const std::optional<station_key::Key> &key) {
                return key && impl_->startLocal();
            });
        return impl_->startLocal();
    } catch (...) {
        impl_->engine.injectFault();
        throw;
    }
}

void Service::stopLocal() {
    std::lock_guard lock(impl_->mutex);
    if (impl_->station) {
        impl_->station->stopLocal();
        impl_->save();
    }
}

std::optional<std::string> Service::failureReason() const {
    std::lock_guard lock(impl_->mutex);
    return impl_->failed ? std::optional{impl_->failureMessage} : std::nullopt;
}

} // namespace kafka
