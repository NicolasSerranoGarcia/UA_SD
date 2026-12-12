#pragma once

#include "station_key.hpp"

#include <cstdint>
#include <expected>
#include <optional>
#include <string>
#include <string_view>

namespace station_envelope {

[[nodiscard]] std::expected<std::string, std::string> encryptPayload(
    std::uint64_t stationId, std::string_view plaintext, const station_key::Key &key);

// An empty optional indicates a record addressed to a different station.
[[nodiscard]] std::expected<std::optional<std::string>, std::string> decryptPayload(
    std::string_view envelope, std::uint64_t expectedStationId, const station_key::Key &key);

} // namespace station_envelope
