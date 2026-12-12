#pragma once

#include "app/options.hpp"
#include "app/status.hpp"
#include "nap/session_key.hpp"

#include <stop_token>

namespace app {

// Runs until a fatal startup error or stop request. Returns a process exit status.
[[nodiscard]] int run(const Options &options, std::stop_token stop = {},
                      StatusObserver observer = {}, std::optional<nap::SessionKey> sessionKey = std::nullopt);

// Terminal frontend; the backend and Qt frontend share the same monitoring logic.
[[nodiscard]] int runTerminal(const Options &options);

} // namespace app
