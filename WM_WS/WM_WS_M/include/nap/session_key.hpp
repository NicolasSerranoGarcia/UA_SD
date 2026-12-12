#pragma once

#include "station_key.hpp"

#include <cstdint>

namespace nap {

struct SessionKey {
    std::uint64_t stationId;
    station_key::Key key;
};

} // namespace nap
