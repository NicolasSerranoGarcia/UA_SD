#pragma once

#include <chrono>
#include <cstdint>
#include <expected>
#include <mutex>
#include <optional>
#include <string>
#include <utility>

#include "engine/units.hpp"
#include "engine/valve/valve.hpp"
#include "station_key.hpp"

class Engine {
    using seconds = std::uint64_t;

  public:
    enum class ErrorType {
        /// A simulated station fault prevents irrigation. No additional payload.
        Fault,
        /// Requested flow is outside [0, maximum] or non-finite; inspect invalidFlow.
        InvalidFlow,
        /// Central has blocked irrigation. No additional payload.
        BlockedByCentral,
        /// Weather prevents new irrigation. An active irrigation can finish.
        WeatherRestricted,
        /// Monitor is disconnected. No additional payload.
        MonitorDisconnected,
        /// External activation is required. No additional payload.
        NotActivated,
        /// Central is unavailable; existing irrigation may finish, but no new starts.
        CentralUnavailable,
        /// Irrigation is already running. No additional payload.
        AlreadyWatering,
        /// Irrigation was already stopped. No additional payload
        AlreadyStopped
    };

    struct InvalidFlowDetails {
        internal::units::liters_min requested;
        internal::units::liters_min maximum;
    };

    /// Only InvalidFlow carries additional diagnostic details.
    struct Error {
        ErrorType type;
        std::optional<InvalidFlowDetails> invalidFlow = std::nullopt;

        static Error invalidFlowRequest(internal::units::liters_min requested) noexcept {
            return {ErrorType::InvalidFlow,
                    InvalidFlowDetails{requested, internal::Valve::maxFlux}};
        }
    };

    void setWsId(const std::string &id);

    [[nodiscard]] std::string wsId() const;

    /// Losing Monitor stops irrigation and revokes permission to start or publish.
    void setMonitorConnected(bool connected);
    void setStationKey(std::optional<station_key::Key> key);

    /// Only the current, authorized Monitor session can supply a usable key.
    [[nodiscard]] std::optional<station_key::Key> stationKey() const;

    /// Delay key replacement during a Kafka operation. HCP can still revoke authorization.
    template <class Operation>
    decltype(auto) withStationKey(Operation &&operation) const {
        std::lock_guard keyLock(stationKeyUseMutex_);
        return std::forward<Operation>(operation)(stationKey());
    }

    [[nodiscard]] bool isActivated() const;

    [[nodiscard]] bool isMonitorConnected() const;
    void setCentralAvailable(bool available);
    [[nodiscard]] bool isCentralAvailable() const;
    [[nodiscard]] bool isBlocked() const;
    [[nodiscard]] bool isWeatherRestricted() const;
    void setWeatherRestriction(bool active);

    [[nodiscard]] bool canPublish() const;

    struct Reading {
        double flowLitersPerMinute;
        double volumeLiters;
        double elapsedSeconds;
    };

    struct MeterSample {
        Reading reading;
        std::uint64_t generation;
    };

    /// Prospective readings are for persistence only; expose them after commitMeter.
    void enableDurableMetering();
    [[nodiscard]] MeterSample sampleMeter() const;
    void commitMeter(const MeterSample &sample);
    void restoreMeter(Reading reading);

    /// Final totals remain readable after stopping, disconnecting, or detecting a leak.
    [[nodiscard]] Reading reading() const;

    /// NAP/HCP activation cannot remove a deliberate Central block.
    [[nodiscard]] std::expected<void, Error> activateFromMonitor();

    struct Config {
        seconds irrigationTimeoutLimit = 4000;
    };

    Engine();
    explicit Engine(Config config);

    Engine(const Engine &) = delete;
    Engine &operator=(const Engine &) = delete;
    Engine(Engine &&) = delete;
    Engine &operator=(Engine &&) = delete;

    ~Engine();

    /// Input validation precedes permission/activity checks. Success means the
    /// requested valve operation succeeded and the engine entered Watering.
    [[nodiscard]] std::expected<void, Error> start(internal::units::liters_min startFlux = 40);

    /// A null duration is indefinite irrigation, as specified by Central-ops.
    [[nodiscard]] std::expected<void, Error> start(
        internal::units::liters_min startFlux, std::optional<std::chrono::seconds> duration);

    [[nodiscard]] std::chrono::seconds timeToShutdown() const;

    [[nodiscard]] bool isRunning() const;

    /// End irrigation without clearing a fault or changing Central's block.
    [[nodiscard]] std::expected<void, Error> stop();

    using server_token = std::uint32_t;

    /// End watering or acknowledge active idle, without changing activation or blocking.
    [[nodiscard]] std::expected<void, Error> stopFromCentral(server_token /*token*/);

    /// Reject an active fault; blocking must not replace a leak.
    [[nodiscard]] std::expected<void, Error> block(server_token /*token*/);

    /// Restore a previously accepted block without clearing an active fault.
    void restoreBlock();

    [[nodiscard]] std::expected<void, Error> unblock(server_token /*token*/);

    /// Simulate a fault and immediately stop irrigation.
    void injectFault();

    /// Resolving a fault leaves the station idle; a Central block still applies.
    void repair();

    [[nodiscard]] bool isHealthy() const;

    /// Report a pending leak at least once, even if repaired between HCP polls.
    [[nodiscard]] bool checkHealth();

    [[nodiscard]] internal::units::liters_min measureFlow() const;

  private:
    // Caller must hold mutex_.
    void injectFaultUnlocked();
    void stopWateringUnlocked();
    [[nodiscard]] Reading readingUnlocked() const;
    [[nodiscard]] Reading rawReadingUnlocked() const;

    enum class State { Idle, Watering, Fault };

    bool blockedByServer = false;
    bool weatherRestricted_ = false;
    bool monitorConnected_ = false;
    bool centralAvailable_ = false;
    bool activated_ = false;
    bool monitorAuthorized_ = false;
    bool faultPending_ = false;
    bool recoveryRequired_ = false;

    internal::Valve valve;
    Config config;
    std::string wsId_;
    std::optional<station_key::Key> stationKey_;

    // When both are needed, the key-use lock precedes the engine lock.
    mutable std::mutex stationKeyUseMutex_;
    mutable std::mutex mutex_;
    std::chrono::steady_clock::time_point deadline{};
    std::chrono::steady_clock::time_point started_{};
    Reading finalReading_{};
    Reading committedReading_{};
    std::uint64_t meterGeneration_ = 0;
    bool durableMetering_ = false;
    State state = State::Idle;

    struct Registry;
    static Registry &registry();
};
