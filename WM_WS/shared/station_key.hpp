#pragma once

#include "private_file.hpp"

#include <array>
#include <filesystem>
#include <optional>
#include <string_view>

namespace station_key {

using Key = std::array<unsigned char, 32>;

std::optional<Key> read(const std::filesystem::path &path, std::string_view stationId);

class Writer {
public:
    Writer(const std::filesystem::path &path, std::string_view stationId, const Key &key);
    ~Writer();

private:
    const std::filesystem::path path_;
    private_file::Lock lock_;
};

} // namespace station_key
