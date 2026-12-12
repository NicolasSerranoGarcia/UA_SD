#pragma once

#include "nap/session_key.hpp"

#include <cstdint>
#include <expected>
#include <filesystem>
#include <string>

namespace app { struct Options; }

namespace registry {

enum class Action { Verify, Register, Renew, Deregister };

class Enrollment {
public:
    explicit Enrollment(const app::Options &options);
    std::string perform(Action action) const;
    std::expected<nap::SessionKey, std::string> authenticate(bool registerFirst = false) const;

private:
    std::expected<std::string, std::string> registerStation() const;

    std::string origin_;
    std::string url_;
    std::string city_;
    std::string caFile_;
    std::int64_t stationId_;
    std::filesystem::path path_;
    std::string centralApiUrl_;
    std::string centralApiCaFile_;
};

} // namespace registry
