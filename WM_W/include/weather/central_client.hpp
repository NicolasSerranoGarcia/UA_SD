#pragma once

#include "weather/observation.hpp"

#include <cstdint>
#include <expected>
#include <optional>
#include <string>

namespace weather {

struct WeatherUpdate {
    std::string city;
    std::optional<Observation> observation;
    bool stale;
    bool operator==(const WeatherUpdate &) const = default;
};

class CentralClient {
public:
    explicit CentralClient(std::string baseUrl);
    std::expected<void, std::string> setRestriction(std::int64_t stationId, const WeatherUpdate &update) const;

private:
    std::string baseUrl_;
};

} // namespace weather
