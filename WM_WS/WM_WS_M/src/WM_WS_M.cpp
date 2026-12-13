#include "app/app.hpp"
#include "app/options.hpp"
#include "logging.hpp"

#if BUILD_GUI
#include "gui/run.hpp"
#endif

#include <cstdio>
#include <exception>
#include <iostream>
#include <memory>
#include <ninttp/socket/error/socket_error.hpp>

int main(int argc, char *argv[]) {
    std::unique_ptr<logging::Session> log;
    const auto failed = [&](const char *detail) {
        if (log) {
            logging::record() << "[Monitor][FATAL] " << detail << std::endl;
            std::cout << "Monitor could not continue. See the activity log at " << logging::currentPath << ".\n";
        } else {
            logging::fatal("Monitor", "Monitor could not start.", detail,
                           "Check the log file path and startup configuration, then restart Monitor.");
        }
    };
    try {
        const auto parsed = app::parseOptions(argc, argv, std::cout);
        if (!parsed) {
            logging::fatal("Monitor", "Invalid startup configuration.", parsed.error(),
                           "Run WM_WS_M --help and correct the supplied arguments.");
            return 1;
        }
        if (!*parsed)
            return 0;
        log = std::make_unique<logging::Session>((**parsed).logFile);
        // Socket cleanup can report errors directly through C stderr.
        if (!std::freopen((**parsed).logFile.c_str(), "a", stderr)) {
            failed("Could not redirect library diagnostics to the activity log.");
            return 1;
        }
#if BUILD_GUI
        return gui::run(argc, argv, **parsed);
#else
        return app::runTerminal(**parsed);
#endif
    } catch (const ninttp::SocketError &error) {
        failed(error.what());
    } catch (const std::exception &error) {
        failed(error.what());
    }
    return 1;
}
