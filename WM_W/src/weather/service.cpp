#include "weather/service.hpp"

#include <algorithm>
#include <atomic>
#include <iostream>
#include <stdexcept>
#include <syncstream>
#include <utility>
#include <vector>

namespace weather {
namespace {
using namespace std::chrono_literals;
constexpr auto POLL_INTERVAL = 4s;
constexpr auto MAX_SAMPLE_AGE = 2 * POLL_INTERVAL;
constexpr auto RETRY_INTERVAL = 2s;
constexpr std::size_t MAX_PARALLEL_REQUESTS = 4;
}

Service::Service(std::filesystem::path path, CityConfig configuration, OpenWeather provider, std::string centralUrl)
    : path_(std::move(path)), provider_(std::move(provider)), centralUrl_(std::move(centralUrl)),
      configuration_(std::move(configuration)) {}

Service::~Service() {
    poller_.request_stop();
    publisher_.request_stop();
}

void Service::start() {
    poller_ = std::jthread([this](std::stop_token stop) { poll(stop); });
    publisher_ = std::jthread([this](std::stop_token stop) { publish(stop); });
}

Snapshot Service::snapshot(std::string_view city) const {
    std::scoped_lock lock(mutex_);
    const auto found = samples_.find(city);
    if (found == samples_.end())
        return {configuration_.cities.contains(city), std::nullopt, true};
    const auto &sample = found->second;
    return {true, sample.observation, sample.failed || Clock::now() - sample.received >= MAX_SAMPLE_AGE};
}

CityConfig Service::configuration() const {
    std::scoped_lock lock(mutex_);
    return configuration_;
}

std::string Service::centralUrl() const {
    std::scoped_lock lock(mutex_);
    return centralUrl_;
}

void Service::setCentralUrl(std::string url) {
    std::scoped_lock lock(mutex_);
    if (url == centralUrl_)
        return;
    saveCentralUrl(path_, url);
    centralUrl_ = std::move(url);
    ++centralGeneration_;
    for (auto &[station, delivery] : deliveries_) {
        delivery.acknowledged.reset();
        delivery.retryAt = Clock::time_point::min();
    }
    wake_.notify_all();
}

bool Service::openWeatherConfigured() const {
    std::scoped_lock lock(mutex_);
    return provider_.configured();
}

void Service::setOpenWeatherKey(std::string key) {
    std::scoped_lock lock(mutex_);
    saveOpenWeatherKey(path_, key);
    provider_.setApiKey(std::move(key));
    ++weatherGeneration_;
    wake_.notify_all();
}

std::expected<std::vector<CitySelection>, std::string> Service::searchCities(std::string_view query) const {
    const auto provider = [&] {
        std::scoped_lock lock(mutex_);
        return provider_;
    }();
    return provider.search(query);
}

AssignmentResult Service::assignCity(std::int64_t station, CitySelection selection, bool create) {
    std::scoped_lock lock(mutex_);
    const auto previous = configuration_.stations.find(station);
    const bool tracked = previous != configuration_.stations.end();
    if (create && tracked)
        return AssignmentResult::AlreadyTracked;
    if (!create && !tracked)
        return AssignmentResult::UnknownStation;

    // Keep a stable slug for each set of coordinates, even if names are shared.
    const auto sameLocation = std::ranges::find_if(configuration_.cities, [&](const auto &entry) {
        return entry.second.coordinates == selection.city.coordinates;
    });
    if (sameLocation != configuration_.cities.end()) {
        selection = {sameLocation->first, sameLocation->second};
    } else {
        const auto base = selection.slug.substr(0, 54);
        for (int suffix = 2; configuration_.cities.contains(selection.slug); ++suffix)
            selection.slug = base + '-' + std::to_string(suffix);
    }
    if (tracked && previous->second == selection.slug)
        return AssignmentResult::Saved;

    auto next = configuration_;
    next.cities.try_emplace(selection.slug, selection.city);
    next.stations.insert_or_assign(station, selection.slug);
    if (tracked) {
        const auto &oldCity = previous->second;
        if (std::ranges::none_of(next.stations, [&](const auto &entry) { return entry.second == oldCity; }))
            next.cities.erase(oldCity);
    }

    saveStationCity(path_, station, selection);
    if (const auto delivery = deliveries_.find(station); delivery != deliveries_.end())
        delivery->second.desired.reset();
    std::erase_if(samples_, [&](const auto &entry) { return !next.cities.contains(entry.first); });
    configuration_ = std::move(next);
    return AssignmentResult::Saved;
}

void Service::poll(std::stop_token stop) {
    auto tick = Clock::now();
    while (!stop.stop_requested()) {
        std::vector<std::pair<std::string, CityCoordinates>> cities;
        std::uint64_t generation;
        {
            std::scoped_lock lock(mutex_);
            generation = weatherGeneration_;
            for (const auto &[slug, city] : configuration_.cities)
                cities.emplace_back(slug, city.coordinates);
        }

        {
            std::atomic_size_t next{0};
            std::vector<std::jthread> workers;
            for (std::size_t i = 0; i < std::min(cities.size(), MAX_PARALLEL_REQUESTS); ++i) {
                workers.emplace_back([&] {
                    while (!stop.stop_requested()) {
                        const auto index = next.fetch_add(1, std::memory_order_relaxed);
                        if (index >= cities.size())
                            break;
                        const auto &[city, coordinates] = cities[index];
                        update(city, coordinates);
                    }
                });
            }
        }

        do {
            tick += POLL_INTERVAL;
        } while (tick <= Clock::now());
        std::unique_lock lock(mutex_);
        if (wake_.wait_until(lock, stop, tick, [&] { return weatherGeneration_ != generation; }))
            tick = Clock::now();
    }
}

void Service::update(const std::string &city, const CityCoordinates &coordinates) {
    const auto [provider, generation] = [&] {
        std::scoped_lock lock(mutex_);
        return std::pair{provider_, weatherGeneration_};
    }();
    const auto observed = provider.fetch(coordinates);
    std::scoped_lock lock(mutex_);
    if (generation != weatherGeneration_)
        return;
    const auto location = configuration_.cities.find(city);
    if (location == configuration_.cities.end() || location->second.coordinates != coordinates)
        return;
    if (!observed) {
        if (auto sample = samples_.find(city); sample != samples_.end())
            sample->second.failed = true;
        std::osyncstream(std::cerr) << "[Weather] " << city << ": " << observed.error() << std::endl;
    } else {
        const auto previous = samples_.find(city);
        if (previous == samples_.end() || previous->second.observation.restricted() != observed->restricted())
            std::osyncstream(std::cerr) << "[Weather] " << city << ": "
                                       << (observed->restricted() ? "irrigation restricted." : "conditions suitable.")
                                       << std::endl;
        samples_.insert_or_assign(city, Sample{*observed, Clock::now(), false});
    }

    const auto sample = samples_.find(city);
    const WeatherUpdate desired{city, sample == samples_.end() ? std::nullopt : std::optional{sample->second.observation}, !observed};
    for (const auto &[station, assignedCity] : configuration_.stations) {
        if (assignedCity != city)
            continue;
        auto &delivery = deliveries_[station];
        if (delivery.desired == desired)
            continue;
        if (!delivery.desired || delivery.desired == delivery.acknowledged)
            delivery.retryAt = Clock::now();
        delivery.desired = desired;
    }
    wake_.notify_all();
}

void Service::publish(std::stop_token stop) {
    std::unique_lock lock(mutex_);
    while (!stop.stop_requested()) {
        const auto findReady = [&] {
            const auto now = Clock::now();
            auto ready = deliveries_.end();
            if (centralUrl_.empty())
                return ready;
            for (auto item = deliveries_.begin(); item != deliveries_.end(); ++item) {
                auto &delivery = item->second;
                if (delivery.desired && !delivery.desired->stale &&
                    now - samples_.at(delivery.desired->city).received >= MAX_SAMPLE_AGE)
                    delivery.desired->stale = true;
                if (delivery.desired && delivery.desired != delivery.acknowledged && now >= delivery.retryAt &&
                    (ready == deliveries_.end() || delivery.retryAt < ready->second.retryAt))
                    ready = item;
            }
            return ready;
        };

        wake_.wait_for(lock, stop, RETRY_INTERVAL, [&] { return findReady() != deliveries_.end(); });
        if (stop.stop_requested())
            break;
        const auto ready = findReady();
        if (ready == deliveries_.end())
            continue;

        const auto station = ready->first;
        const auto sent = *ready->second.desired;
        const CentralClient central(centralUrl_);
        const auto generation = centralGeneration_;
        lock.unlock();
        const auto result = central.setRestriction(station, sent);
        lock.lock();
        if (generation != centralGeneration_)
            continue;

        auto &delivery = deliveries_.at(station);
        if (result) {
            const auto &previous = delivery.acknowledged;
            const bool active = sent.observation && sent.observation->restricted();
            const bool wasActive = previous && previous->observation && previous->observation->restricted();
            if (!previous || previous->city != sent.city || previous->stale != sent.stale ||
                wasActive != active)
                std::osyncstream(std::cerr) << "[Central] WS-" << station << " (" << sent.city << "): "
                                           << (sent.stale ? "stale reading acknowledged." :
                                               active ? "restriction acknowledged." : "clearance acknowledged.")
                                           << std::endl;
            delivery.acknowledged = sent;
        } else {
            // A missing reply can mean Central applied the write. Reconcile with the newest state.
            delivery.acknowledged.reset();
            if (delivery.desired == sent)
                delivery.retryAt = Clock::now() + RETRY_INTERVAL;
            std::osyncstream(std::cerr) << "[Central] WS-" << station << ": " << result.error()
                                       << " Will retry." << std::endl;
        }
    }
}

} // namespace weather
