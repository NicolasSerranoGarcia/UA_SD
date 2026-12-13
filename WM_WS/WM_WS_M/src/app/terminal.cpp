#include "app/app.hpp"
#include "app/endpoints.hpp"

#include "console.hpp"
#include "logging.hpp"
#include "registry/enrollment.hpp"
#include <atomic>
#include <charconv>
#include <iostream>
#include <mutex>
#include <ninttp/socket/error/socket_error.hpp>
#include <syncstream>
#include <thread>

namespace app {
namespace {

std::expected<bool, std::string> editEndpoints(Options &options) {
    console::Input fields(console::inputEcho(), console::Input::Mode::Field);
    auto endpoints = currentEndpoints(options);
    std::cout << "\nPress Enter to keep a value, or type cancel to discard changes.\n";
    const auto edit = [&](std::string_view label, std::string &value) {
        std::cout << label << " [" << value << "]: " << std::flush;
        for (;;) {
            const auto field = fields.read(std::chrono::milliseconds{100});
            if (!field) {
                logging::record() << "[Monitor][Console] input failed: " << field.error().message() << std::endl;
                return false;
            }
            if (field->kind == console::Kind::Waiting)
                continue;
            if (field->kind != console::Kind::Ready || field->text == "cancel")
                return false;
            if (!field->text.empty())
                value = field->text;
            return true;
        }
    };
    auto port = std::to_string(endpoints.centralPort);
    if (!edit("Registry (HTTPS)", endpoints.registry) || !edit("Central API (HTTPS)", endpoints.centralApi) ||
        !edit("Central NAP host", endpoints.centralHost) || !edit("Central NAP port", port))
        return false;
    const auto [end, error] = std::from_chars(port.data(), port.data() + port.size(), endpoints.centralPort);
    if (error != std::errc{} || end != port.data() + port.size())
        return std::unexpected("Enter a Central NAP port from 1 to 65535.");
    return saveEndpoints(options, std::move(endpoints));
}

int runEnrollment(Options options) {
    loadEndpoints(options);
    console::Input input(console::inputEcho());
    const auto perform = [&](registry::Action action) { return registry::Enrollment(options).perform(action); };
    auto message = perform(registry::Action::Verify);
    std::atomic<const char *> monitoringMessage{"Authenticate to start monitoring."};
    std::jthread monitoring;
    for (;;) {
        const bool secure = !options.centralApiUrl.empty();
        std::osyncstream output(std::cout);
        output << "\nStation " << options.wsId << " | " << options.location << '\n' << message;
        if (secure)
            output << "\nMonitoring: " << monitoringMessage.load();
        output << "\nActivity log: " << options.logFile
               << "\n[R] Register  [D] Deregister  [P] Refresh status  [N] Renew token";
        if (secure)
            output << "\n[A] Authenticate  [B] Register and authenticate";
        output << "  [C] Connections  [Q] Quit\n> " << std::flush;
        output.emit();
        for (;;) {
            const auto command = input.read(std::chrono::milliseconds{100});
            if (!command) {
                logging::record() << "[Monitor][Console] input failed: " << command.error().message() << std::endl;
                std::cout << "\nMonitor could not read input. See the activity log.\n";
                return 1;
            }
            if (command->kind == console::Kind::Closed)
                return 0;
            if (command->kind == console::Kind::Waiting)
                continue;
            const auto &key = command->text;
            if (key == "q" || key == "quit")
                return 0;
            if (key == "c" || key == "connections") {
                const auto changed = editEndpoints(options);
                if (!changed) {
                    message = changed.error();
                } else if (*changed) {
                    monitoring = std::jthread{};
                    monitoringMessage.store("Authenticate to start monitoring.");
                    message = "Connections saved. " + perform(registry::Action::Verify);
                } else {
                    message = "Connections unchanged.";
                }
            } else if (key == "r" || key == "register") {
                message = perform(registry::Action::Register);
            } else if (key == "d" || key == "deregister") {
                monitoring = std::jthread{};
                monitoringMessage.store("Authenticate to start monitoring.");
                message = perform(registry::Action::Deregister);
            } else if (key == "p" || key == "status") {
                message = perform(registry::Action::Verify);
            } else if (key == "n" || key == "renew") {
                message = perform(registry::Action::Renew);
            } else if (secure && (key == "a" || key == "authenticate" || key == "b" || key == "register and authenticate")) {
                auto result = registry::Enrollment(options).authenticate(key == "b" || key == "register and authenticate");
                if (!result) {
                    message = std::move(result.error());
                } else {
                    monitoring = std::jthread{};
                    message = "Authenticated with Central. Starting secure monitoring.";
                    monitoringMessage.store(secureMonitoringMessage(Status{}));
                    monitoring = std::jthread([options, &monitoringMessage,
                                               sessionKey = std::move(*result)](std::stop_token stop) mutable {
                        const auto publish = [&](const Status &status) {
                            monitoringMessage.store(secureMonitoringMessage(status));
                        };
                        const auto fail = [&](const char *detail) {
                            logging::record() << "[Monitor][NAP] monitoring stopped: " << detail << std::endl;
                            Status failed;
                            failed.phase = Phase::Failed;
                            publish(failed);
                        };
                        try {
                            (void)run(options, stop, publish, std::move(sessionKey));
                        } catch (const ninttp::SocketError &error) {
                            fail(error.what());
                        } catch (const std::exception &error) {
                            fail(error.what());
                        }
                    });
                }
            } else {
                message = "Choose an action from the menu.";
            }
            break;
        }
    }
}

std::string_view phaseName(Phase phase) {
    switch (phase) {
    case Phase::Resolving: return "Looking up Central's network address";
    case Phase::Registering: return "Registering this station with Central";
    case Phase::Monitoring: return "Checking Engine and reporting its health to Central";
    case Phase::Retrying: return "Engine is unavailable. Trying to reconnect.";
    case Phase::Failed: return "Monitor could not continue. See the activity log.";
    case Phase::Stopped: return "Monitor has stopped";
    }
    return "Waiting for a status update";
}

void show(const Options &options, const Status &status) {
    std::osyncstream output(std::cout);
    const auto address = options.engineEndpoint.addressHostOrder();
    output << "\n========== Watering station | Monitor ==========\n"
           << "Station: " << options.wsId << " | Location: " << options.location
           << "\nState: " << phaseName(status.phase)
           << "\nEngine health: " << (status.health == Health::Ok ? "Healthy" : status.health == Health::Ko ? "Fault detected - repair is needed" : "Waiting for a health response")
           << "\nEngine: ";
    if (options.engineHostname.empty())
        output << ((address >> 24) & 0xff) << '.' << ((address >> 16) & 0xff)
               << '.' << ((address >> 8) & 0xff) << '.' << (address & 0xff);
    else
        output << options.engineHostname;
    output << ':' << options.engineEndpoint.portHostOrder()
           << "\nCentral: " << options.centralHostname << ':' << options.centralPort
           << "\nCentral connection: " << (status.centralAvailable ? "Available" : "Unavailable - retrying automatically")
           << "\nActivity log: " << options.logFile;
    if (!status.centralAvailable)
        output << "\nNew irrigation must wait for Central. Existing watering can finish while Monitor stays connected.";
    if (!status.centralError.empty())
        output << "\nCentral could not complete the exchange. Check its address, service, and the activity log.";
    if (!status.lastError.empty())
        output << "\nA connection problem was recorded. See the activity log for details.";
    output << "\n\n  [P / 1] Status of this station"
           << "\n  [H]     Help / show this menu"
           << "\n  [Q / 0] Quit Monitor"
           << "\n\nChoose a letter or number and press Enter."
           << "\nYou can also type: status, help, quit."
           << "\nUse the Engine menu to start or stop watering, simulate a fault, or repair it."
           << "\nWhen attached to Docker, press Ctrl+P then Ctrl+Q to leave Monitor running.\n> " << std::flush;
}

} // namespace

int runTerminal(const Options &options) {
    if (!options.registryUrl.empty())
        return runEnrollment(options);
    std::mutex mutex;
    Status latest;
    std::atomic<bool> finished = false;
    int result = 0;
    bool consoleFailed = false;
    show(options, latest);
    std::jthread worker([&](std::stop_token stop) {
        const auto publish = [&](const Status &status) {
            std::lock_guard lock(mutex);
            latest = status;
        };
        const auto fatal = [&](const char *reason) {
            logging::record() << "[Monitor][FATAL] monitoring stopped: " << reason << std::endl;
            result = 1;
        };
        try {
            result = run(options, stop, publish);
        } catch (const ninttp::SocketError &error) {
            fatal(error.what());
        } catch (const std::exception &error) {
            fatal(error.what());
        }
        finished.store(true);
    });
    console::Input input(console::inputEcho());
    bool inputOpen = true;
    while (!finished.load()) {
        if (!inputOpen) {
            std::this_thread::sleep_for(std::chrono::milliseconds{100});
            continue;
        }
        const auto command = input.read(std::chrono::milliseconds{100});
        if (!command) {
            logging::record() << "[Monitor][Console] input failed: " << command.error().message() << std::endl;
            consoleFailed = true;
            break;
        }
        if (command->kind == console::Kind::Closed) {
            inputOpen = false;
            logging::record() << "[Monitor][Console] input closed; monitoring continues" << std::endl;
            continue;
        }
        if (command->kind == console::Kind::Waiting)
            continue;
        const auto &key = command->text;
        if (key == "q" || key == "0" || key == "quit") {
            std::osyncstream(std::cout) << "Stopping Monitor. Engine will stop watering when it detects that Monitor has disconnected.\n" << std::flush;
            break;
        }
        if (command->kind == console::Kind::Invalid ||
            (key != "p" && key != "1" && key != "status" && key != "h" && key != "help"))
            std::osyncstream(std::cout) << "Unknown or invalid option. Choose one of the commands below.\n";
        Status snapshot;
        {
            std::lock_guard lock(mutex);
            snapshot = latest;
        }
        show(options, snapshot);
    }
    worker.request_stop();
    worker.join();
    if (consoleFailed || result != 0)
        std::cout << "\nMonitor could not continue. See the activity log at " << options.logFile << ".\n";
    return consoleFailed ? 1 : result;
}

} // namespace app
