#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <string>
#include <string_view>

namespace weather {
    struct CityCoordinates {
        double latitude;
        double longitude;
        bool operator==(const CityCoordinates &) const = default;
    };

    struct CityConfig {
        std::map<std::string, CityCoordinates> cities;
        std::map<std::int64_t, std::string> stations;
    };

    CityConfig loadCities(const std::filesystem::path &path);
    bool saveStationCity(const std::filesystem::path &path, std::string_view station, std::string_view city);
}
