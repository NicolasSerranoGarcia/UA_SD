#pragma once

#include <chrono>
#include <cstdint>
#include <expected>
#include <filesystem>
#include <iosfwd>
#include <optional>
#include <string>

namespace app {

struct Options {
    std::string queueEndpoint;
    std::uint16_t hcpPort;
    std::chrono::milliseconds hcpTimeout;
    std::string stateFile = "state/wm-ws-state.jsonl";
    std::string logFile = "log/wm-ws-engine.log";
    std::filesystem::path stationKeyFile;
};

// An empty optional means --help was printed; an unexpected value is a CLI error.
[[nodiscard]] std::expected<std::optional<Options>, std::string>
parseOptions(int argc, char *argv[], std::ostream &output);

} // namespace app
