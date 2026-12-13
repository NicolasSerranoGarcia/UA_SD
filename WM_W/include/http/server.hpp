#pragma once

#include <cstdint>
#include <string_view>

namespace weather { class Service; }

namespace wm_http {

void serve(std::uint16_t port, weather::Service &service, std::string_view settingsToken, bool localSettings);

} // namespace wm_http
