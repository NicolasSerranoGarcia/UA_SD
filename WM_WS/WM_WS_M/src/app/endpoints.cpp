#include "app/endpoints.hpp"

#include "logging.hpp"
#include "private_file.hpp"
#include <algorithm>
#include <boost/json.hpp>
#include <filesystem>
#include <stdexcept>
#include <utility>

namespace app {
namespace {

std::filesystem::path settingsPath(const Options &options) {
    return std::filesystem::path{options.registryStateDir} / (options.wsId + ".endpoints.json");
}

std::expected<void, std::string> validate(Endpoints &endpoints) {
    if (endpoints.registry.size() > 512 || !normalizeHttpsOrigin(endpoints.registry))
        return std::unexpected("Enter an HTTPS origin for Registry without a path or credentials.");
    if (endpoints.centralApi.size() > 512 ||
        (!endpoints.centralApi.empty() && !normalizeHttpsOrigin(endpoints.centralApi)))
        return std::unexpected("Enter an HTTPS origin for Central without a path or credentials.");
    const auto &host = endpoints.centralHost;
    if ((!endpoints.centralApi.empty() && host.empty()) || host.size() > 253 ||
        !std::ranges::all_of(host, [](char c) {
            return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
                   (c >= '0' && c <= '9') || c == '.' || c == '-';
        }))
        return std::unexpected("Enter a hostname or IPv4 address for Central NAP.");
    if (endpoints.centralPort < 1 || endpoints.centralPort > 65535)
        return std::unexpected("Enter a Central NAP port from 1 to 65535.");
    return {};
}

void apply(Options &options, Endpoints endpoints) {
    options.registryUrl = std::move(endpoints.registry);
    options.centralApiUrl = std::move(endpoints.centralApi);
    options.centralHostname = std::move(endpoints.centralHost);
    options.centralPort = static_cast<std::uint16_t>(endpoints.centralPort);
}

} // namespace

Endpoints currentEndpoints(const Options &options) {
    return {options.registryUrl, options.centralApiUrl, options.centralHostname, options.centralPort};
}

void loadEndpoints(Options &options) {
    try {
        const auto bytes = private_file::read(settingsPath(options));
        if (!bytes)
            return;
        const auto data = boost::json::parse(*bytes).as_object();
        const auto port = data.at("nap_port").as_int64();
        Endpoints endpoints{std::string{data.at("registry_url").as_string()},
                            std::string{data.at("central_api_url").as_string()},
                            std::string{data.at("nap_host").as_string()},
                            port >= 1 && port <= 65535 ? static_cast<int>(port) : 0};
        if (const auto valid = validate(endpoints); !valid)
            throw std::runtime_error(valid.error());
        apply(options, std::move(endpoints));
    } catch (const std::exception &) {
        logging::record() << "[Monitor] Could not load saved endpoints. Using startup options." << std::endl;
    }
}

std::expected<bool, std::string> saveEndpoints(Options &options, Endpoints endpoints) {
    if (const auto valid = validate(endpoints); !valid)
        return std::unexpected(valid.error());
    if (endpoints == currentEndpoints(options))
        return false;
    try {
        const auto path = settingsPath(options);
        const private_file::Lock lock(path);
        const boost::json::object data{{"registry_url", endpoints.registry}, {"central_api_url", endpoints.centralApi},
                                      {"nap_host", endpoints.centralHost}, {"nap_port", endpoints.centralPort}};
        private_file::save(path, boost::json::serialize(data), private_file::WriteMode::Replace);
    } catch (const std::exception &) {
        logging::record() << "[Monitor] Could not persist endpoint settings." << std::endl;
        return std::unexpected("Could not save the endpoints. See the activity log.");
    }
    apply(options, std::move(endpoints));
    return true;
}

} // namespace app
