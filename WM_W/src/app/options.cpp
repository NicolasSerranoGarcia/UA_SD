#include "app/options.hpp"
#include "weather/config.hpp"

#include <boost/program_options.hpp>
#include <boost/url/parse.hpp>

#include <cstdlib>
#include <fstream>
#include <ostream>
#include <string_view>
#include <vector>

namespace app {
namespace po = boost::program_options;
namespace {
constexpr int WEATHER_PORT = 8080;

std::string environmentOption(const std::string &name) {
    if (name == "CENTRAL_API_URL")
        return "central-api-url";
    if (name == "WM_W_PORT")
        return "port";
    if (name == "PORT") {
        const auto *configured = std::getenv("WM_W_PORT");
        return configured && *configured ? "" : "port";
    }
    if (name == "WM_W_DB_PATH")
        return "database";
    if (name == "OPENWEATHER_API_KEY_FILE")
        return "openweather-api-key-file";
    return {};
}
}

std::expected<std::optional<Options>, std::string>
parseOptions(int argc, char *argv[], std::ostream &output) {
    po::options_description desc("Allowed options");
    desc.add_options()
        ("help", "Show available options and exit")
        ("check-config", "Validate configuration and exit")
        ("central-api-url", po::value<std::string>(),
         "Central HTTP(S) base URL (environment: CENTRAL_API_URL)")
        ("openweather-api-key-file", po::value<std::string>(),
         "File containing the OpenWeather API key (environment: OPENWEATHER_API_KEY_FILE)")
        ("openweather-api-url", po::value<std::string>()->default_value("https://api.openweathermap.org"),
         "OpenWeather base URL (use loopback HTTP for local testing)")
        ("port", po::value<int>()->default_value(WEATHER_PORT),
         "Weather HTTP port (environment: WM_W_PORT or PORT)")
        ("database", po::value<std::string>()->default_value("config/stations.db"),
         "SQLite database for weather station assignments (environment: WM_W_DB_PATH)");

    po::variables_map vm;
    try {
        po::store(po::parse_command_line(argc, argv, desc), vm);
        if (vm.count("help")) {
            output << desc << "\nSet OPENWEATHER_API_KEY or specify its file.\n";
            return std::optional<Options>{};
        }

        auto environment = po::parse_environment(desc, environmentOption);
        std::erase_if(environment.options, [](const auto &option) {
            return option.value.size() == 1 && option.value.front().empty();
        });
        po::store(environment, vm);
        po::notify(vm);
    } catch (const po::error &error) {
        return std::unexpected(std::string{error.what()});
    }

    const auto *rawKey = std::getenv("OPENWEATHER_API_KEY");
    std::string key = rawKey ? rawKey : "";
    if (vm.count("openweather-api-key-file")) {
        std::ifstream input(vm["openweather-api-key-file"].as<std::string>());
        if (!(input >> key) || key.size() > 512)
            return std::unexpected("The OpenWeather API key file is unreadable or empty.");
    }
    if (key.find_first_not_of(" \t\r\n") == std::string_view::npos)
        return std::unexpected("Set OPENWEATHER_API_KEY or OPENWEATHER_API_KEY_FILE before starting WM_W.");

    const auto centralUrl = vm.count("central-api-url") ? vm["central-api-url"].as<std::string>() : "";
    if (!centralUrl.empty() && !weather::validCentralUrl(centralUrl))
        return std::unexpected("CENTRAL_API_URL must be an HTTP or HTTPS base URL with no credentials, query or fragment.");

    const int port = vm["port"].as<int>();
    if (port < 1 || port > 65535)
        return std::unexpected("WM_W_PORT must be a whole number from 1 to 65535 (also applies to --port).");

    const auto providerUrl = vm["openweather-api-url"].as<std::string>();
    const auto provider = boost::urls::parse_uri(providerUrl);
    if (!provider || provider->encoded_host().empty() || provider->has_userinfo() ||
        provider->has_query() || provider->has_fragment() ||
        (provider->has_port() && provider->port_number() == 0) ||
        (provider->scheme_id() != boost::urls::scheme::https &&
         !(provider->scheme_id() == boost::urls::scheme::http && provider->encoded_host() == "127.0.0.1")))
        return std::unexpected("OpenWeather requires an HTTPS base URL or an HTTP URL on 127.0.0.1 for tests.");

    const auto database = vm["database"].as<std::string>();
    if (database.empty() || database == ":memory:")
        return std::unexpected("Supply a persistent database path via WM_W_DB_PATH or --database.");

    const auto *token = std::getenv("WM_W_SETTINGS_TOKEN");
    const auto *local = std::getenv("WM_W_LOCAL_SETTINGS");
    return Options{std::move(key), centralUrl, static_cast<std::uint16_t>(port),
                   std::filesystem::path{database}, providerUrl,
                   vm.count("check-config") != 0, token ? token : "", local && std::string_view{local} == "1"};
}

} // namespace app
