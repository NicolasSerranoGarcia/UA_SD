#include "http/server.hpp"

#include "dashboard.hpp"
#include "weather/service.hpp"
#include <boost/asio.hpp>
#include <boost/beast.hpp>
#include <boost/json.hpp>
#include <boost/url/parse.hpp>
#include <csignal>
#include <exception>
#include <format>
#include <openssl/crypto.h>
#include <optional>
#include <string_view>
#include <utility>

namespace wm_http {
namespace {
namespace asio = boost::asio;
namespace beast = boost::beast;
namespace http = boost::beast::http;
using asio::ip::tcp;
using namespace std::chrono_literals;

using Reply = http::response<http::string_body>;
using Request = http::request<http::string_body>;

struct SettingsAccess {
    std::string_view token;
    bool allowLocalBridge;
};

Reply textReply(http::status status, unsigned version, std::string body,
            std::string_view contentType = "application/json") {
    Reply response{status, version};
    response.set(http::field::content_type, contentType);
    response.set("X-Content-Type-Options", "nosniff");
    response.set(http::field::cache_control, "no-store");
    response.keep_alive(false);
    response.body() = std::move(body);
    response.prepare_payload();
    return response;
}

Reply reply(http::status status, unsigned version, boost::json::object body) {
    return textReply(status, version, boost::json::serialize(body));
}

bool localSettingsRequest(const Request &request, bool loopback, const SettingsAccess &access) {
    if ((!loopback && !access.allowLocalBridge) || request.count("Forwarded") ||
        request.count("X-Forwarded-For") || request.count("X-Forwarded-Host"))
        return false;
    const auto host = request[http::field::host];
    const auto authority = boost::urls::parse_authority(host);
    if (!authority || authority->has_userinfo() ||
        (authority->encoded_host() != "localhost" && authority->encoded_host() != "127.0.0.1"))
        return false;
    const auto origin = request[http::field::origin];
    return origin.empty() || origin == std::string("http://") + std::string(host);
}

bool validSettingsToken(const Request &request, std::string_view token) {
    const auto header = request[http::field::authorization];
    constexpr std::string_view bearer = "Bearer ";
    return !token.empty() && header.starts_with(bearer) && header.size() == bearer.size() + token.size() &&
           CRYPTO_memcmp(header.data() + bearer.size(), token.data(), token.size()) == 0;
}

enum class Setting { CentralUrl, OpenWeatherKey };

Reply updateSettings(const Request &request, weather::Service &service, bool local, std::string_view token,
                     Setting setting) {
    const auto version = request.version();
    if (!local && !validSettingsToken(request, token))
        return reply(http::status::forbidden, version, {{"error", "Se necesita acceso a la configuración."}});
    if (request.method() != http::verb::put) {
        auto response = reply(http::status::method_not_allowed, version, {{"error", "Usa PUT."}});
        response.set(http::field::allow, "PUT");
        return response;
    }

    boost::system::error_code error;
    const auto body = boost::json::parse(request.body(), error);
    const auto *object = body.if_object();
    const bool central = setting == Setting::CentralUrl;
    const auto *field = !error && object ? object->if_contains(central ? "central_api_url" : "api_key") : nullptr;
    const std::string_view value = field && field->is_string() ? std::string_view{field->as_string()} : "";
    if (central && !weather::validCentralUrl(value))
        return reply(http::status::bad_request, version,
                     {{"error", "Introduce una URL HTTP o HTTPS de Central sin credenciales, consulta ni fragmento."}});
    if (!central && !weather::validOpenWeatherKey(value))
        return reply(http::status::bad_request, version, {{"error", "Introduce una clave de OpenWeather válida, sin espacios."}});
    try {
        if (central) {
            service.setCentralUrl(std::string{value});
            return reply(http::status::ok, version, {{"central_api_url", service.centralUrl()}});
        }
        service.setOpenWeatherKey(std::string{value});
    } catch (const std::exception &) {
        return reply(http::status::service_unavailable, version, {{"error", "No se pudo guardar la configuración."}});
    }
    return reply(http::status::ok, version, {{"configured", true}});
}

boost::json::object reading(std::string_view city, const weather::Snapshot &snapshot) {
    const auto &observation = *snapshot.observation;
    return {
        {"city", boost::json::string(city)}, {"temperature_c", observation.temperatureC},
        {"raining", observation.raining}, {"restricted", observation.restricted()},
        {"observed_at", std::format("{:%FT%TZ}", observation.observedAt)},
        {"fetched_at", std::format("{:%FT%TZ}", observation.fetchedAt)}, {"stale", snapshot.stale}};
}

std::optional<weather::CitySelection> selectedCity(const boost::json::value &value, const weather::Service &service) {
    if (const auto *slug = value.if_string()) {
        const auto config = service.configuration();
        const auto city = config.cities.find(*slug);
        if (city != config.cities.end())
            return weather::CitySelection{city->first, city->second};
        return std::nullopt;
    }
    const auto *city = value.if_object();
    if (!city)
        return std::nullopt;
    const auto *slug = city->if_contains("slug");
    const auto *label = city->if_contains("label");
    const auto *lat = city->if_contains("latitude");
    const auto *lon = city->if_contains("longitude");
    if (!slug || !slug->is_string() || !label || !label->is_string() ||
        !lat || !lat->is_number() || !lon || !lon->is_number())
        return std::nullopt;
    weather::CitySelection selection{std::string{slug->as_string()},
        {std::string{label->as_string()}, {lat->to_number<double>(), lon->to_number<double>()}}};
    return weather::validLocation(selection) ? std::optional{std::move(selection)} : std::nullopt;
}

asio::awaitable<Reply> searchCities(const http::request<http::string_body> &request, weather::Service &service) {
    const auto version = request.version();
    const auto target = boost::urls::parse_origin_form(request.target());
    if (!target)
        co_return reply(http::status::bad_request, version, {{"error", "Búsqueda inválida."}});
    const auto params = target->params();
    const auto query = params.find("q");
    if (query == params.end())
        co_return reply(http::status::bad_request, version, {{"error", "Escribe el nombre de una ciudad."}});
    const auto name = (*query).value;
    if (name.size() < 2 || name.size() > 120 || name.find_first_not_of(" \t\r\n") == std::string::npos)
        co_return reply(http::status::bad_request, version, {{"error", "Escribe el nombre de una ciudad."}});

    const auto results = service.searchCities(name);
    if (!results)
        co_return reply(http::status::bad_gateway, version, {{"error", results.error()}});
    boost::json::array suggestions;
    for (const auto &selection : *results) {
        suggestions.emplace_back(boost::json::object{
            {"slug", selection.slug}, {"label", selection.city.label},
            {"latitude", selection.city.coordinates.latitude}, {"longitude", selection.city.coordinates.longitude}});
    }
    co_return reply(http::status::ok, version, {{"cities", std::move(suggestions)}});
}

Reply route(const Request &request, weather::Service &service, bool loopback, const SettingsAccess &access) {
    const auto version = request.version();
    const auto raw = request.target();
    const std::string_view path{raw.data(), raw.size()};
    const bool localSettings = localSettingsRequest(request, loopback, access);
    if (path == "/api/settings/central")
        return updateSettings(request, service, localSettings, access.token, Setting::CentralUrl);
    if (path == "/api/settings/openweather")
        return updateSettings(request, service, localSettings, access.token, Setting::OpenWeatherKey);

    constexpr std::string_view stationPrefix = "/api/stations/";
    constexpr std::string_view citySuffix = "/city";
    const bool create = request.method() == http::verb::post;
    if (path.starts_with(stationPrefix) && path.ends_with(citySuffix) &&
        path.size() >= stationPrefix.size() + citySuffix.size() && (create || request.method() == http::verb::put)) {
        const auto station = weather::stationId(path.substr(stationPrefix.size(), path.size() - stationPrefix.size() - citySuffix.size()));
        if (!station)
            return reply(http::status::bad_request, version, {{"error", "Introduce un ID de estación válido."}});
        boost::system::error_code error;
        const auto body = boost::json::parse(request.body(), error);
        const auto *object = body.if_object();
        const auto *city = !error && object ? object->if_contains("city") : nullptr;
        auto selection = city ? selectedCity(*city, service) : std::nullopt;
        if (!selection)
            return reply(http::status::bad_request, version, {{"error", "Selecciona una ciudad válida."}});
        try {
            const auto outcome = service.assignCity(*station, std::move(*selection), create);
            if (outcome == weather::AssignmentResult::AlreadyTracked)
                return reply(http::status::conflict, version, {{"error", "La estación ya está en seguimiento. Usa Cambiar ciudad."}});
            if (outcome == weather::AssignmentResult::UnknownStation)
                return reply(http::status::not_found, version, {{"error", "La estación todavía no está en seguimiento."}});
        } catch (const std::exception &) {
            return reply(http::status::service_unavailable, version, {{"error", "No se pudo guardar la asignación."}});
        }
        return reply(create ? http::status::created : http::status::accepted, version, {{"status", "saved"}});
    }

    if (request.method() != http::verb::get) {
        auto response = reply(http::status::method_not_allowed, version, {{"error", "Use GET."}});
        response.set(http::field::allow, "GET");
        return response;
    }

    if (path == "/")
        return textReply(http::status::ok, version, std::string(dashboardPage), "text/html; charset=utf-8");
    if (path == "/health")
        return reply(http::status::ok, version, {{"status", "ok"}});
    if (path == "/api/dashboard") {
        const auto config = service.configuration();
        boost::json::array cities, stations;
        for (const auto &[city, location] : config.cities)
            cities.emplace_back(city);
        for (const auto &[id, city] : config.stations) {
            const auto snapshot = service.snapshot(city);
            stations.emplace_back(boost::json::object{
                {"id", std::to_string(id)}, {"city", city}, {"city_label", config.cities.at(city).label},
                {"reading", snapshot.observation ? boost::json::value(reading(city, snapshot)) : boost::json::value{}}});
        }
        boost::json::object central{{"access", localSettings ? "local" : access.token.empty() ? "unavailable" : "token"}};
        if (localSettings)
            central["central_api_url"] = service.centralUrl();
        return reply(http::status::ok, version, {{"cities", std::move(cities)}, {"stations", std::move(stations)},
                                                {"editable", true}, {"central_settings", std::move(central)},
                                                {"openweather_configured", service.openWeatherConfigured()}});
    }

    constexpr std::string_view prefix = "/weather/";
    if (!path.starts_with(prefix))
        return reply(http::status::not_found, version, {{"error", "Unknown route."}});
    const auto city = path.substr(prefix.size());
    const auto snapshot = service.snapshot(city);
    if (!snapshot.tracked)
        return reply(http::status::not_found, version, {{"error", "City is not tracked."}});
    if (!snapshot.observation)
        return reply(http::status::service_unavailable, version, {{"error", "Waiting for a weather reading."}});

    return reply(http::status::ok, version, reading(city, snapshot));
}

asio::awaitable<void> session(tcp::socket socket, weather::Service &service, asio::thread_pool &geocoding,
                               const SettingsAccess &access) {
    beast::tcp_stream stream{std::move(socket)};
    beast::flat_buffer buffer;
    http::request_parser<http::string_body> parser;
    parser.header_limit(8192);
    parser.body_limit(1024);
    stream.expires_after(5s);
    co_await http::async_read(stream, buffer, parser, asio::use_awaitable);

    const auto &request = parser.get();
    const auto target = request.target();
    Reply response;
    if (request.method() == http::verb::get && (target == "/api/cities/search" || target.starts_with("/api/cities/search?")))
        response = co_await asio::co_spawn(geocoding, searchCities(request, service), asio::use_awaitable);
    else {
        beast::error_code error;
        const auto peer = stream.socket().remote_endpoint(error);
        response = route(request, service, !error && peer.address().is_loopback(), access);
    }
    stream.expires_after(5s);
    co_await http::async_write(stream, response, asio::use_awaitable);
    beast::error_code error;
    stream.socket().shutdown(tcp::socket::shutdown_send, error);
}

asio::awaitable<void> accept(tcp::acceptor &listener, weather::Service &service, asio::thread_pool &geocoding,
                              const SettingsAccess &access) {
    for (;;) {
        auto socket = co_await listener.async_accept(asio::use_awaitable);
        asio::co_spawn(listener.get_executor(), session(std::move(socket), service, geocoding, access), asio::detached);
    }
}
}

void serve(std::uint16_t port, weather::Service &service, std::string_view settingsToken, bool localSettings) {
    const SettingsAccess access{settingsToken, localSettings};
    asio::io_context context{1};
    asio::thread_pool geocoding{1};
    tcp::acceptor listener{context, tcp::endpoint{tcp::v4(), port}};
    asio::signal_set signals{context, SIGINT, SIGTERM};
    signals.async_wait([&](const boost::system::error_code &error, int) {
        if (!error)
            context.stop();
    });
    asio::co_spawn(context, accept(listener, service, geocoding, access), [](const std::exception_ptr &error) {
        if (error)
            std::rethrow_exception(error);
    });
    service.start();
    context.run();
}

} // namespace wm_http
