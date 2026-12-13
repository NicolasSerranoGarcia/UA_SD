#include "app/options.hpp"
#include "http/client.hpp"
#include "http/server.hpp"
#include "weather/config.hpp"
#include "weather/service.hpp"

#include <cstdlib>
#include <exception>
#include <fstream>
#include <iostream>
#include <utility>

int main(int argc, char *argv[]) {
    try {
        const auto parsed = app::parseOptions(argc, argv, std::cout);
        if (!parsed) {
            std::cerr << "WM_W could not start. " << parsed.error() << '\n';
            return EXIT_FAILURE;
        }
        if (!*parsed)
            return EXIT_SUCCESS;

        const auto &options = **parsed;
        auto cities = weather::loadCities(options.database);
        auto centralUrl = weather::loadCentralUrl(options.database).value_or(options.centralApiUrl);
        const auto savedKey = weather::loadOpenWeatherKey(options.database);
        auto apiKey = savedKey.value_or(options.openWeatherApiKey);
        if (!savedKey && !options.openWeatherKeyFile.empty()) {
            std::ifstream input(options.openWeatherKeyFile);
            if (!(input >> apiKey) || !weather::validOpenWeatherKey(apiKey))
                throw std::runtime_error("The OpenWeather API key file is unreadable, empty or invalid.");
        }
        if (!centralUrl.empty() && !weather::validCentralUrl(centralUrl))
            throw std::runtime_error("The saved Central API URL is invalid.");
        if (options.checkConfig) {
            if (apiKey.empty())
                throw std::runtime_error("Set OPENWEATHER_API_KEY, supply its file or save the key in the panel.");
            if (centralUrl.empty())
                throw std::runtime_error("Set CENTRAL_API_URL, pass --central-api-url or save the endpoint in the panel.");
            std::cout << "WM_W configuration is valid. HTTP port: " << options.port
                      << ". Tracked cities: " << cities.cities.size() << ".\n";
            return EXIT_SUCCESS;
        }

        const wm_http::CurlSession http;
        weather::Service service{options.database, std::move(cities),
                                 weather::OpenWeather{options.openWeatherApiUrl, std::move(apiKey)},
                                 std::move(centralUrl)};
        std::cout << "WM_W starting weather service on port " << options.port << "." << std::endl;
        wm_http::serve(options.port, service, options.settingsToken, options.localSettings);
        return EXIT_SUCCESS;
    } catch (const std::exception &error) {
        std::cerr << "WM_W could not start. " << error.what() << '\n';
        return EXIT_FAILURE;
    }
}
