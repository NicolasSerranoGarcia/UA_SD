#pragma once

#include <chrono>
#include <functional>
#include <ninttp/endpoints.hpp>
#include <optional>
#include <string>

namespace app {

enum class Phase { Resolving, Registering, Monitoring, Retrying, Failed, Stopped };
enum class Health { Unknown, Ok, Ko };

struct Status {
    Phase phase = Phase::Resolving;
    Health health = Health::Unknown;
    std::optional<ninttp::IPv4Endpoint> centralEndpoint;
    std::optional<std::chrono::system_clock::time_point> lastHealth;
    std::string lastError;
    bool centralAvailable = false;
    std::string centralError;
};

// These messages are shared by the terminal and Qt enrollment screens.
inline const char *secureMonitoringMessage(const Status &status) {
    if (status.phase == Phase::Failed)
        return "Monitoring stopped. See the activity log and authenticate again.";
    if (status.phase == Phase::Stopped)
        return "Monitoring stopped.";
    if (status.centralAvailable)
        return "Secure NAP connected.";
    if (status.phase == Phase::Retrying || !status.centralError.empty())
        return "Waiting for Engine and Central. Retrying automatically.";
    return "Starting secure monitoring.";
}

// Called synchronously on the monitoring thread; adapters own dispatch to their UI.
using StatusObserver = std::function<void(const Status &)>;

} // namespace app
