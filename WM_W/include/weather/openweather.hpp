#pragma once

#include "weather/config.hpp"
#include "weather/observation.hpp"

#include <expected>
#include <string>
#include <string_view>
#include <vector>

namespace weather {

class OpenWeather {
public:
    OpenWeather(std::string baseUrl, std::string apiKey);
    bool configured() const;
    void setApiKey(std::string apiKey);
    std::expected<Observation, std::string> fetch(const CityCoordinates &city) const;
    std::expected<std::vector<CitySelection>, std::string> search(std::string_view name) const;

private:
    std::string endpoint_;
    std::string geocodingEndpoint_;
    std::string apiKey_;
};

} // namespace weather
