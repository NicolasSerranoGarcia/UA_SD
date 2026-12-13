#pragma once

#include "app/options.hpp"

namespace app {

struct Endpoints {
    std::string registry;
    std::string centralApi;
    std::string centralHost;
    int centralPort;

    bool operator==(const Endpoints &) const = default;
};

Endpoints currentEndpoints(const Options &options);
void loadEndpoints(Options &options);
std::expected<bool, std::string> saveEndpoints(Options &options, Endpoints endpoints);

} // namespace app
