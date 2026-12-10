#include "station_key.hpp"

#include <algorithm>
#include <stdexcept>
#include <string>
#include <system_error>

namespace station_key {

std::optional<Key> read(const std::filesystem::path &path, std::string_view stationId) {
    const auto bytes = private_file::read(path);
    if (!bytes)
        return std::nullopt;

    Key key{};
    const auto headerSize = stationId.size() + 1;
    if (stationId.empty() || bytes->size() != headerSize + key.size() ||
        !bytes->starts_with(stationId) || (*bytes)[stationId.size()] != '\n')
        throw std::runtime_error("Invalid private key file for this station.");

    const auto *rawKey = reinterpret_cast<const unsigned char *>(bytes->data() + headerSize);
    std::copy_n(rawKey, key.size(), key.begin());
    return key;
}

Writer::Writer(const std::filesystem::path &path, std::string_view stationId, const Key &key)
    : path_(path), lock_(path_) {
    // Validate any existing file before replacing a key left by a previous session.
    (void)read(path_, stationId);
    std::string bytes{stationId};
    bytes += '\n';
    bytes.append(reinterpret_cast<const char *>(key.data()), key.size());
    private_file::save(path_, bytes, private_file::WriteMode::Replace);
}

Writer::~Writer() {
    std::error_code ignored;
    std::filesystem::remove(path_, ignored);
}

} // namespace station_key
