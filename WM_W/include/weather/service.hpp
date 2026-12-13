#pragma once

#include "weather/central_client.hpp"
#include "weather/openweather.hpp"

#include <condition_variable>
#include <mutex>
#include <optional>
#include <string_view>
#include <thread>

namespace weather {

struct Snapshot {
    bool tracked;
    std::optional<Observation> observation;
    bool stale;
};

enum class AssignmentResult { Saved, AlreadyTracked, UnknownStation };

class Service {
public:
    Service(std::filesystem::path path, CityConfig configuration, OpenWeather provider, std::string centralUrl);
    ~Service();

    void start();
    Snapshot snapshot(std::string_view city) const;
    CityConfig configuration() const;
    std::expected<std::vector<CitySelection>, std::string> searchCities(std::string_view query) const;
    AssignmentResult assignCity(std::int64_t station, CitySelection selection, bool create);
    std::string centralUrl() const;
    void setCentralUrl(std::string url);
    bool openWeatherConfigured() const;
    void setOpenWeatherKey(std::string key);

private:
    using Clock = std::chrono::steady_clock;

    struct Sample {
        Observation observation;
        Clock::time_point received;
        bool failed;
    };

    struct Delivery {
        std::optional<WeatherUpdate> desired;
        std::optional<WeatherUpdate> acknowledged;
        Clock::time_point retryAt = Clock::time_point::min();
    };

    void poll(std::stop_token stop);
    void update(const std::string &city, const CityCoordinates &coordinates);
    void publish(std::stop_token stop);

    const std::filesystem::path path_;
    mutable std::mutex mutex_;
    std::condition_variable_any wake_;
    OpenWeather provider_;
    std::uint64_t weatherGeneration_ = 0;
    std::string centralUrl_;
    std::uint64_t centralGeneration_ = 0;
    CityConfig configuration_;
    std::map<std::string, Sample, std::less<>> samples_;
    std::map<std::int64_t, Delivery> deliveries_;
    std::jthread poller_;
    std::jthread publisher_;
};

} // namespace weather
