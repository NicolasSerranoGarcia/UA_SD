#pragma once

#include <cstdint>
#include <filesystem>
#include <map>
#include <optional>
#include <string>
#include <string_view>

namespace weather {
    struct CityCoordinates {
        double latitude;
        double longitude;
        bool operator==(const CityCoordinates &) const = default;
    };

    struct City {
        std::string label;
        CityCoordinates coordinates;
    };

    struct CitySelection {
        std::string slug;
        City city;
    };

    struct CityConfig {
        std::map<std::string, City, std::less<>> cities;
        std::map<std::int64_t, std::string> stations;
    };

    std::optional<std::int64_t> stationId(std::string_view text);
    bool validLocation(const CitySelection &selection);
    CityConfig loadCities(const std::filesystem::path &path);
    void saveStationCity(const std::filesystem::path &path, std::int64_t station, const CitySelection &selection);
    bool validCentralUrl(std::string_view url);
    std::optional<std::string> loadCentralUrl(const std::filesystem::path &path);
    void saveCentralUrl(const std::filesystem::path &path, const std::string &url);
    bool validOpenWeatherKey(std::string_view key);
    std::optional<std::string> loadOpenWeatherKey(const std::filesystem::path &path);
    void saveOpenWeatherKey(const std::filesystem::path &path, const std::string &key);
}
