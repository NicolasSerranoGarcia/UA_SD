#include "app/options.hpp"

#include <chrono>
#include <gtest/gtest.h>
#include <sstream>
#include <string>
#include <utility>
#include <vector>

namespace {

std::expected<std::optional<app::Options>, std::string>
parse(std::vector<std::string> arguments, std::ostream &output) {
    std::vector<char *> argv;
    for (auto &argument : arguments)
        argv.push_back(argument.data());
    return app::parseOptions(static_cast<int>(argv.size()), argv.data(), output);
}

std::vector<std::string> validArguments() {
    return {"WM_WS_M",         "--ws-id",        "station-1",
            "--engine-ip",     "127.0.0.1",      "--central-hostname",
            "central.example", "--central-port", "9000"};
}

TEST(MonitorOptions, HelpDoesNotRequireConfiguration) {
    std::ostringstream output;
    const auto result = parse({"WM_WS_M", "--help"}, output);
    ASSERT_TRUE(result.has_value());
    EXPECT_FALSE(result->has_value());
    EXPECT_NE(output.str().find("Allowed options"), std::string::npos);
}

TEST(MonitorOptions, ParsesOwnedConfigurationAndDefaultsWithoutDns) {
    std::ostringstream output;
    const auto result = parse(validArguments(), output);
    ASSERT_TRUE(result.has_value());
    ASSERT_TRUE(result->has_value());
    const auto &options = **result;
    EXPECT_EQ(options.wsId, "station-1");
    EXPECT_EQ(options.centralHostname, "central.example");
    EXPECT_EQ(options.centralPort, 9000);
    EXPECT_EQ(options.engineEndpoint.portHostOrder(), 8080);
    EXPECT_EQ(options.location, "alicante");
    EXPECT_EQ(options.hcpTimeout, std::chrono::milliseconds{2000});
    EXPECT_EQ(options.hcpRetry, std::chrono::milliseconds{1000});
    EXPECT_EQ(options.napInterval, std::chrono::milliseconds{1000});
    EXPECT_EQ(options.napTimeout, std::chrono::milliseconds{2000});
    EXPECT_EQ(options.logFile, "log/wm-ws-monitor.log");
    EXPECT_TRUE(options.registryUrl.empty());
}

TEST(MonitorOptions, RejectsMissingRequiredOptions) {
    std::ostringstream output;
    EXPECT_FALSE(parse({"WM_WS_M"}, output).has_value());
}

TEST(MonitorOptions, RegistryModeOnlyNeedsAStationAndVerifiedHttpsEndpoint) {
    std::ostringstream output;
    const auto defaults = parse({"WM_WS_M", "--ws-id", "1"}, output);
    ASSERT_TRUE(defaults && *defaults);
    EXPECT_EQ((**defaults).registryUrl, "https://uasd-production-752a45b0.up.railway.app");
    const auto result = parse({"WM_WS_M", "--ws-id", "1", "--registry-url", "https://localhost:8443",
                               "--registry-ca-file", "lab-ca.pem"}, output);
    ASSERT_TRUE(result && *result);
    EXPECT_EQ((**result).registryUrl, "https://localhost:8443");
    EXPECT_FALSE(parse({"WM_WS_M", "--ws-id", "1", "--registry-url", "http://localhost:8443"}, output));
    EXPECT_FALSE(parse({"WM_WS_M", "--ws-id", "01", "--registry-url", "https://localhost:8443"}, output));
}

TEST(MonitorOptions, AcceptsEngineHostnameWithoutResolvingDuringParsing) {
    auto arguments = validArguments();
    for (auto &argument : arguments)
        if (argument == "--engine-ip") argument = "--engine-hostname";
    arguments[4] = "engine.example.invalid";
    std::ostringstream output;
    const auto parsed = parse(arguments, output);
    ASSERT_TRUE(parsed) << parsed.error();
    ASSERT_TRUE(*parsed);
    EXPECT_EQ((**parsed).engineHostname, "engine.example.invalid");
    arguments.insert(arguments.end(), {"--engine-ip", "127.0.0.1"});
    EXPECT_FALSE(parse(arguments, output));
}

TEST(MonitorOptions, SecureCentralModeRequiresAnHttpsOriginAndNapAddress) {
    std::ostringstream output;
    std::vector<std::string> arguments{"WM_WS_M", "--ws-id", "1",
        "--central-api-url", "https://central.example/", "--central-hostname", "nap.example",
        "--central-port", "40931", "--central-api-ca-file", "lab-ca.pem"};
    const auto parsed = parse(arguments, output);
    ASSERT_TRUE(parsed) << parsed.error();
    ASSERT_TRUE(*parsed);
    EXPECT_FALSE((**parsed).registryUrl.empty());
    EXPECT_EQ((**parsed).centralApiUrl, "https://central.example");
    EXPECT_EQ((**parsed).centralApiCaFile, "lab-ca.pem");
    arguments[4] = "http://central.example/";
    EXPECT_FALSE(parse(arguments, output));
    arguments[4] = "https://central.example/api/auth";
    EXPECT_FALSE(parse(arguments, output));
    EXPECT_FALSE(parse({"WM_WS_M", "--ws-id", "1", "--central-api-url", "https://central.example"}, output));
}

class InvalidMonitorOption : public testing::TestWithParam<std::pair<std::string, std::string>> {};

TEST_P(InvalidMonitorOption, RejectsInvalidValue) {
    auto arguments = validArguments();
    const auto &[name, value] = GetParam();
    bool replaced = false;
    for (std::size_t i = 1; i + 1 < arguments.size(); i += 2) {
        if (arguments[i] == name) {
            arguments[i + 1] = value;
            replaced = true;
            break;
        }
    }
    if (!replaced) {
        arguments.push_back(name);
        arguments.push_back(value);
    }
    std::ostringstream output;
    EXPECT_FALSE(parse(std::move(arguments), output).has_value());
}

INSTANTIATE_TEST_SUITE_P(
    Validation, InvalidMonitorOption,
    testing::Values(std::pair{"--ws-id", "invalid id"}, std::pair{"--engine-ip", "999.0.0.1"},
                    std::pair{"--engine-port", "0"}, std::pair{"--central-port", "65536"},
                    std::pair{"--central-hostname", ""}, std::pair{"--hcp-timeout-ms", "0"},
                    std::pair{"--hcp-retry-ms", "-1"}, std::pair{"--nap-timeout-ms", "0"},
                    std::pair{"--nap-interval-ms", "-1"},
                    std::pair{"--monitor-location", "invalid#location"},
                    std::pair{"--monitor-location", ""}, std::pair{"--log-file", ""}));

} // namespace
