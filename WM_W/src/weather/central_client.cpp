#include "weather/central_client.hpp"

#include "http/client.hpp"
#include <boost/json.hpp>
#include <format>
#include <utility>

namespace weather {

CentralClient::CentralClient(std::string baseUrl) : baseUrl_(std::move(baseUrl)) {}

std::expected<void, std::string> CentralClient::setRestriction(std::int64_t stationId,
                                                               const WeatherUpdate &update) const {
    const auto url = wm_http::endpoint(baseUrl_, "/api/stations/" + std::to_string(stationId) + "/weather-restriction");
    boost::json::object body{{"city", update.city}, {"stale", update.stale},
        {"temperature_c", nullptr}, {"raining", nullptr}, {"observed_at", nullptr}, {"fetched_at", nullptr}};
    if (update.observation) {
        const auto &observation = *update.observation;
        body["temperature_c"] = observation.temperatureC;
        body["raining"] = observation.raining;
        body["observed_at"] = std::format("{:%FT%TZ}", observation.observedAt);
        body["fetched_at"] = std::format("{:%FT%TZ}", observation.fetchedAt);
        // Central preserves its current restriction on stale updates without these fields.
        if (!update.stale) {
            const auto restricted = observation.restricted();
            body["active"] = restricted;
            body["restricted"] = restricted;
        }
    }
    const auto reply = wm_http::request(url, boost::json::serialize(body));
    if (!reply)
        return std::unexpected(reply.error());
    if (reply->status < 200 || reply->status >= 300)
        return std::unexpected("Central returned HTTP " + std::to_string(reply->status) + ".");
    return {};
}

} // namespace weather
