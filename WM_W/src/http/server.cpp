#include "http/server.hpp"

#include "dashboard.hpp"
#include "weather/service.hpp"
#include <boost/asio.hpp>
#include <boost/beast.hpp>
#include <boost/json.hpp>
#include <csignal>
#include <cstdlib>
#include <exception>
#include <format>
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

boost::json::object reading(std::string_view city, const weather::Snapshot &snapshot) {
    const auto &observation = *snapshot.observation;
    return {
        {"city", boost::json::string(city)}, {"temperature_c", observation.temperatureC},
        {"raining", observation.raining}, {"restricted", observation.restricted()},
        {"observed_at", std::format("{:%FT%TZ}", observation.observedAt)},
        {"fetched_at", std::format("{:%FT%TZ}", observation.fetchedAt)}, {"stale", snapshot.stale}};
}

Reply route(const http::request<http::string_body> &request, weather::Service &service) {
    const auto version = request.version();
    const auto raw = request.target();
    const std::string_view path{raw.data(), raw.size()};
    const auto *token = std::getenv("WM_W_EDITOR_TOKEN");
    const bool editable = token && *token;

    constexpr std::string_view stationPrefix = "/api/stations/";
    constexpr std::string_view citySuffix = "/city";
    if (path.starts_with(stationPrefix) && path.ends_with(citySuffix) &&
        path.size() > stationPrefix.size() + citySuffix.size() && request.method() == http::verb::put) {
        if (!editable)
            return reply(http::status::forbidden, version, {{"error", "La edición está desactivada."}});
        if (request[http::field::authorization] != std::string("Bearer ") + token)
            return reply(http::status::unauthorized, version, {{"error", "La clave de edición no es válida."}});
        boost::system::error_code error;
        const auto body = boost::json::parse(request.body(), error);
        const auto *object = body.if_object();
        const auto *city = !error && object ? object->if_contains("city") : nullptr;
        if (!city || !city->is_string())
            return reply(http::status::bad_request, version, {{"error", "Indica una ciudad válida."}});
        const auto station = path.substr(stationPrefix.size(), path.size() - stationPrefix.size() - citySuffix.size());
        try {
            if (!service.reassignCity(station, city->as_string()))
                return reply(http::status::bad_request, version, {{"error", "Estación o ciudad desconocida."}});
        } catch (const std::exception &) {
            return reply(http::status::conflict, version, {{"error", "No se pudo guardar el archivo de ciudades."}});
        }
        return reply(http::status::accepted, version, {{"status", "scheduled"}});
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
        for (const auto &[city, coordinates] : config.cities)
            cities.emplace_back(city);
        for (const auto &[id, city] : config.stations) {
            const auto snapshot = service.snapshot(city);
            stations.emplace_back(boost::json::object{
                {"id", std::to_string(id)}, {"city", city},
                {"reading", snapshot.observation ? boost::json::value(reading(city, snapshot)) : boost::json::value{}}});
        }
        return reply(http::status::ok, version, {{"cities", std::move(cities)}, {"stations", std::move(stations)},
                                                {"editable", editable}});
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

asio::awaitable<void> session(tcp::socket socket, weather::Service &service) {
    beast::tcp_stream stream{std::move(socket)};
    beast::flat_buffer buffer;
    http::request_parser<http::string_body> parser;
    parser.header_limit(8192);
    parser.body_limit(1024);
    stream.expires_after(5s);
    co_await http::async_read(stream, buffer, parser, asio::use_awaitable);

    auto response = route(parser.get(), service);
    stream.expires_after(5s);
    co_await http::async_write(stream, response, asio::use_awaitable);
    beast::error_code error;
    stream.socket().shutdown(tcp::socket::shutdown_send, error);
}

asio::awaitable<void> accept(tcp::acceptor &listener, weather::Service &service) {
    for (;;) {
        auto socket = co_await listener.async_accept(asio::use_awaitable);
        asio::co_spawn(listener.get_executor(), session(std::move(socket), service), asio::detached);
    }
}
}

void serve(std::uint16_t port, weather::Service &service) {
    asio::io_context context{1};
    tcp::acceptor listener{context, tcp::endpoint{tcp::v4(), port}};
    asio::signal_set signals{context, SIGINT, SIGTERM};
    signals.async_wait([&](const boost::system::error_code &error, int) {
        if (!error)
            context.stop();
    });
    asio::co_spawn(context, accept(listener, service), [](const std::exception_ptr &error) {
        if (error)
            std::rethrow_exception(error);
    });
    service.start();
    context.run();
}

} // namespace wm_http
