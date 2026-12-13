#include "weather/openweather.hpp"

#include "http/client.hpp"
#include <boost/json.hpp>
#include <boost/url.hpp>
#include <array>
#include <charconv>
#include <cmath>
#include <stdexcept>
#include <utility>

namespace weather {
namespace {
std::string decimal(double value) {
    char buffer[32];
    const auto [last, error] = std::to_chars(buffer, buffer + sizeof buffer, value, std::chars_format::general);
    if (error != std::errc{})
        throw std::runtime_error("Could not format a city coordinate.");
    return {buffer, last};
}

bool includesRain(std::int64_t code) {
    return (code >= 500 && code < 600) || (code >= 200 && code <= 202) ||
           (code >= 310 && code <= 314) || code == 615 || code == 616;
}

std::expected<Observation, std::string> decode(std::string_view body) {
    boost::system::error_code error;
    const auto json = boost::json::parse(body, error);
    if (error || !json.is_object())
        return std::unexpected("Invalid JSON from OpenWeather.");

    const auto &root = json.as_object();
    const auto *main = root.if_contains("main");
    const auto *temp = main && main->is_object() ? main->as_object().if_contains("temp") : nullptr;
    const auto *conditions = root.if_contains("weather");
    const auto *timestamp = root.if_contains("dt");
    if (!temp || !temp->is_number() || !std::isfinite(temp->to_number<double>()) ||
        !conditions || !conditions->is_array() || conditions->as_array().empty() ||
        !timestamp || !timestamp->is_int64() || timestamp->as_int64() <= 0 ||
        timestamp->as_int64() > 253402300799)
        return std::unexpected("OpenWeather returned an incomplete observation.");

    bool raining = false;
    for (const auto &condition : conditions->as_array()) {
        const auto *code = condition.is_object() ? condition.as_object().if_contains("id") : nullptr;
        if (!code || !code->is_int64() || code->as_int64() < 200 || code->as_int64() >= 900)
            return std::unexpected("OpenWeather returned an invalid condition code.");
        raining = raining || includesRain(code->as_int64());
    }
    using namespace std::chrono;
    return Observation{temp->to_number<double>(), raining, sys_seconds{seconds{timestamp->as_int64()}},
                       floor<seconds>(system_clock::now())};
}

std::string textField(const boost::json::object &item, std::string_view field) {
    const auto *value = item.if_contains(field);
    return value && value->is_string() ? std::string{value->as_string()} : std::string{};
}

std::string citySlug(std::string_view name) {
    constexpr std::array<std::string_view, 7> accents{
        "ÀÁÂÃÄÅàáâãäå", "ÈÉÊËèéêë", "ÌÍÎÏìíîï", "ÒÓÔÕÖòóôõö", "ÙÚÛÜùúûü", "Ññ", "Çç"};
    constexpr std::string_view letters = "aeiounc";
    std::string slug;
    for (std::size_t i = 0; i < name.size() && slug.size() < 54; ++i) {
        char letter = name[i];
        if (static_cast<unsigned char>(letter) == 0xc3 && i + 1 < name.size()) {
            const auto code = name.substr(i++, 2);
            for (std::size_t index = 0; index < accents.size(); ++index) {
                if (accents[index].find(code) != std::string_view::npos) {
                    letter = letters[index];
                    break;
                }
            }
        }
        if (letter >= 'A' && letter <= 'Z')
            letter = static_cast<char>(letter + ('a' - 'A'));
        if ((letter >= 'a' && letter <= 'z') || (letter >= '0' && letter <= '9'))
            slug += letter;
        else if (!slug.empty() && slug.back() != '-')
            slug += '-';
    }
    if (!slug.empty() && slug.back() == '-')
        slug.pop_back();
    return slug.empty() ? "ciudad" : slug;
}
}

OpenWeather::OpenWeather(std::string baseUrl, std::string apiKey)
    : endpoint_(wm_http::endpoint(baseUrl, "/data/2.5/weather")),
      geocodingEndpoint_(wm_http::endpoint(baseUrl, "/geo/1.0/direct")), apiKey_(std::move(apiKey)) {}

bool OpenWeather::configured() const {
    return !apiKey_.empty();
}

void OpenWeather::setApiKey(std::string apiKey) {
    apiKey_ = std::move(apiKey);
}

std::expected<Observation, std::string> OpenWeather::fetch(const CityCoordinates &city) const {
    if (!configured())
        return std::unexpected("Set the OpenWeather API key in the settings panel.");
    boost::urls::url url{endpoint_};
    auto query = url.params();
    query.append({"lat", decimal(city.latitude)});
    query.append({"lon", decimal(city.longitude)});
    query.append({"units", "metric"});
    query.append({"appid", apiKey_});

    const auto reply = wm_http::request(std::string{url.buffer()});
    if (!reply)
        return std::unexpected(reply.error());
    if (reply->status != 200)
        return std::unexpected("OpenWeather returned HTTP " + std::to_string(reply->status) + ".");
    return decode(reply->body);
}

std::expected<std::vector<CitySelection>, std::string> OpenWeather::search(std::string_view name) const {
    if (!configured())
        return std::unexpected("Configura la clave de OpenWeather para buscar ciudades.");
    boost::urls::url url{geocodingEndpoint_};
    auto query = url.params();
    query.append({"q", name});
    query.append({"limit", "5"});
    query.append({"appid", apiKey_});

    const auto reply = wm_http::request(std::string{url.buffer()});
    if (!reply || reply->status != 200)
        return std::unexpected("No se pudo consultar el buscador de OpenWeather.");

    boost::system::error_code error;
    const auto body = boost::json::parse(reply->body, error);
    if (error || !body.is_array())
        return std::unexpected("El buscador de OpenWeather devolvió una respuesta inválida.");

    std::vector<CitySelection> results;
    for (const auto &entry : body.as_array()) {
        const auto *item = entry.if_object();
        if (!item)
            continue;
        auto city = textField(*item, "name");
        if (const auto *names = item->if_contains("local_names"); names && names->is_object()) {
            auto spanish = textField(names->as_object(), "es");
            if (!spanish.empty())
                city = std::move(spanish);
        }
        const auto *lat = item->if_contains("lat");
        const auto *lon = item->if_contains("lon");
        if (city.empty() || !lat || !lon || !lat->is_number() || !lon->is_number())
            continue;
        auto label = city;
        if (const auto region = textField(*item, "state"); !region.empty())
            label += ", " + region;
        if (const auto country = textField(*item, "country"); !country.empty())
            label += " (" + country + ')';
        CitySelection selection{citySlug(city), {std::move(label), {lat->to_number<double>(), lon->to_number<double>()}}};
        if (validLocation(selection))
            results.push_back(std::move(selection));
    }
    return results;
}

} // namespace weather
