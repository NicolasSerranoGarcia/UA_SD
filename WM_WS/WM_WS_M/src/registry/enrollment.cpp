#include "registry/enrollment.hpp"

#include "app/options.hpp"
#include "logging.hpp"
#include "private_file.hpp"
#include <algorithm>
#include <array>
#include <boost/json.hpp>
#include <charconv>
#include <curl/curl.h>
#include <memory>
#include <optional>
#include <openssl/sha.h>
#include <stdexcept>
#include <string_view>

namespace registry {
namespace {
constexpr std::size_t MAX_BODY = 4096;

bool validSecret(std::string_view secret) {
    return secret.size() == 43 && std::ranges::all_of(secret, [](char c) {
        return (c >= 'a' && c <= 'z') || (c >= 'A' && c <= 'Z') ||
               (c >= '0' && c <= '9') || c == '-' || c == '_';
    });
}

struct Response {
    long status{};
    std::string body;
};

struct CurlSession {
    CurlSession() {
        if (curl_global_init(CURL_GLOBAL_DEFAULT) != CURLE_OK)
            throw std::runtime_error("Cannot initialize the Registry HTTPS client.");
    }
    ~CurlSession() { curl_global_cleanup(); }
};

std::size_t collect(char *data, std::size_t size, std::size_t count, void *context) noexcept {
    auto &body = *static_cast<std::string *>(context);
    const auto length = size * count;
    if (length > MAX_BODY - body.size())
        return 0;
    try {
        body.append(data, length);
        return length;
    } catch (...) {
        return 0;
    }
}

Response request(const std::string &url, const std::string &caFile, const char *method,
                 std::string_view token, const std::string &body = {}, std::string_view service = "Registry") {
    static const CurlSession session;
    Response response;
    const auto authorization = "Authorization: Bearer " + std::string{token};
    std::unique_ptr<curl_slist, decltype(&curl_slist_free_all)> headers(
        token.empty() ? nullptr : curl_slist_append(nullptr, authorization.c_str()), curl_slist_free_all);
    const auto failure = std::string{service} + " request could not be initialized.";
    if (!token.empty() && !headers)
        throw std::runtime_error(failure);
    if (!body.empty()) {
        auto *extended = curl_slist_append(headers.get(), "Content-Type: application/json");
        if (!extended)
            throw std::runtime_error(failure);
        (void)headers.release();
        headers.reset(extended);
    }

    std::unique_ptr<CURL, decltype(&curl_easy_cleanup)> handle(curl_easy_init(), curl_easy_cleanup);
    if (!handle)
        throw std::runtime_error(failure);
    auto *curl = handle.get();
    curl_easy_setopt(curl, CURLOPT_URL, url.c_str());
    curl_easy_setopt(curl, CURLOPT_PROTOCOLS_STR, "https");
    curl_easy_setopt(curl, CURLOPT_SSL_VERIFYPEER, 1L);
    curl_easy_setopt(curl, CURLOPT_SSL_VERIFYHOST, 2L);
    if (!caFile.empty())
        curl_easy_setopt(curl, CURLOPT_CAINFO, caFile.c_str());
    curl_easy_setopt(curl, CURLOPT_CONNECTTIMEOUT_MS, 1500L);
    curl_easy_setopt(curl, CURLOPT_TIMEOUT_MS, 4000L);
    curl_easy_setopt(curl, CURLOPT_NOSIGNAL, 1L);
    curl_easy_setopt(curl, CURLOPT_HTTPHEADER, headers.get());
    curl_easy_setopt(curl, CURLOPT_CUSTOMREQUEST, method);
    curl_easy_setopt(curl, CURLOPT_WRITEFUNCTION, collect);
    curl_easy_setopt(curl, CURLOPT_WRITEDATA, &response.body);
    if (!body.empty()) {
        curl_easy_setopt(curl, CURLOPT_POSTFIELDSIZE_LARGE, static_cast<curl_off_t>(body.size()));
        curl_easy_setopt(curl, CURLOPT_POSTFIELDS, body.c_str());
    }
    if (const auto result = curl_easy_perform(curl); result != CURLE_OK) {
        logging::record() << '[' << service << "][HTTPS] " << method << " failed: "
                          << curl_easy_strerror(result) << std::endl;
        throw std::runtime_error("Could not complete the request to " + std::string{service} + ". See the activity log.");
    }
    curl_easy_getinfo(curl, CURLINFO_RESPONSE_CODE, &response.status);
    if (response.status < 200 || response.status >= 300)
        logging::record() << '[' << service << "][HTTPS] " << method << " returned HTTP " << response.status << std::endl;
    return response;
}

boost::json::object object(const std::string &body) {
    boost::system::error_code error;
    auto json = boost::json::parse(body, error);
    if (error || !json.is_object())
        throw std::runtime_error("Registry returned invalid enrollment data.");
    return std::move(json.as_object());
}

std::string field(const boost::json::object &body, std::string_view name) {
    const auto *value = body.if_contains(name);
    if (!value || !value->is_string())
        throw std::runtime_error("Registry enrollment data is incomplete.");
    const auto &str = value->as_string();
    return {str.data(), str.size()};
}

std::optional<std::string> optionalField(const boost::json::object &body, std::string_view name) {
    if (!body.contains(name))
        return std::nullopt;
    return field(body, name);
}

void verifyId(const boost::json::object &body, std::int64_t expected) {
    const auto *id = body.if_contains("station_id");
    if (!id || !id->is_int64() || id->as_int64() != expected)
        throw std::runtime_error("Registry enrollment data is for a different station.");
}

struct Credentials {
    std::string access;
    std::optional<std::string> refresh;
    std::optional<std::string> expiresAt;

    const std::string &renewalBearer() const {
        return refresh ? *refresh : access;
    }
};

Credentials credentialsFrom(const boost::json::object &data, std::optional<std::string> renewalBearer = std::nullopt) {
    Credentials credentials{
        field(data, "credential"),
        renewalBearer ? std::move(renewalBearer) : optionalField(data, "refresh_credential"),
        optionalField(data, "expires_at")
    };
    if (!validSecret(credentials.access) ||
        credentials.refresh.has_value() != credentials.expiresAt.has_value() ||
        (credentials.refresh && (!validSecret(*credentials.refresh) || *credentials.refresh == credentials.access)) ||
        (credentials.expiresAt && credentials.expiresAt->empty()))
        throw std::runtime_error("Invalid Registry credentials.");
    return credentials;
}

void saveCredentials(const std::filesystem::path &path, std::int64_t stationId, const std::string &origin,
                     const Credentials &credentials, private_file::WriteMode mode) {
    boost::json::object data{{"station_id", stationId}, {"registry", origin}, {"credential", credentials.access}};
    if (credentials.refresh) {
        data["refresh_credential"] = *credentials.refresh;
        data["expires_at"] = *credentials.expiresAt;
    }
    private_file::save(path, boost::json::serialize(data), mode);
}

std::optional<Credentials> loadCredentials(const std::filesystem::path &path, std::int64_t stationId,
                                            const std::string &origin) {
    const auto bytes = private_file::read(path);
    if (!bytes)
        return std::nullopt;
    const auto data = object(*bytes);
    verifyId(data, stationId);
    if (field(data, "registry") != origin)
        throw std::runtime_error("Saved credential is for a different Registry. Check the state directory.");
    return credentialsFrom(data);
}

std::filesystem::path credentialPath(const app::Options &options) {
    const auto directory = std::filesystem::path{options.registryStateDir};
    const auto original = directory / (options.wsId + ".credential");
    const auto &origin = options.registryUrl;
    std::array<unsigned char, SHA256_DIGEST_LENGTH> digest{};
    SHA256(reinterpret_cast<const unsigned char *>(origin.data()), origin.size(), digest.data());
    constexpr std::string_view hex = "0123456789abcdef";
    std::string suffix;
    suffix.reserve(2 * digest.size());
    for (const auto byte : digest) {
        suffix += hex[byte >> 4];
        suffix += hex[byte & 15];
    }
    const auto scoped = directory / (options.wsId + "-" + suffix + ".credential");
    try {
        if (std::filesystem::exists(scoped))
            return scoped;
        if (const auto saved = private_file::read(original); saved && field(object(*saved), "registry") != origin)
            return scoped;
    } catch (const std::exception &) {
        // The enrollment operation can report a problem with the existing credential.
    }
    return original;
}

nap::SessionKey decodeKey(std::int64_t stationId, std::string_view hex) {
    nap::SessionKey sessionKey{static_cast<std::uint64_t>(stationId), {}};
    if (hex.size() != sessionKey.key.size() * 2)
        throw std::runtime_error("Invalid key length.");
    for (auto &byte : sessionKey.key) {
        unsigned value{};
        const auto end = hex.data() + 2;
        const auto [last, error] = std::from_chars(hex.data(), end, value, 16);
        if (error != std::errc{} || last != end)
            throw std::runtime_error("Invalid key encoding.");
        byte = static_cast<unsigned char>(value);
        hex.remove_prefix(2);
    }
    return sessionKey;
}
}

Enrollment::Enrollment(const app::Options &options)
    : origin_(options.registryUrl), url_(origin_ + "/api/registry/stations/" + options.wsId),
      city_(options.location), caFile_(options.registryCaFile), stationId_(std::stoll(options.wsId)),
      path_(credentialPath(options)),
      centralApiUrl_(options.centralApiUrl), centralApiCaFile_(options.centralApiCaFile) {}

std::expected<std::string, std::string> Enrollment::registerStation() const {
    if (loadCredentials(path_, stationId_, origin_))
        return std::unexpected("A credential is already saved. Refresh status or deregister before enrolling.");
    const auto body = boost::json::serialize(boost::json::object{{"city", city_}});
    const auto response = request(url_, caFile_, "PUT", {}, body);
    if (response.status == 409)
        return std::unexpected("This station ID is already registered. If you lost its credential, ask the Registry administrator to reset the enrollment.");
    if (response.status != 201)
        return std::unexpected("Registration failed. See the activity log.");
    try {
        const auto enrollment = object(response.body);
        verifyId(enrollment, stationId_);
        if (field(enrollment, "city") != city_)
            throw std::runtime_error("Invalid enrollment details.");
        const auto credentials = credentialsFrom(enrollment);
        saveCredentials(path_, stationId_, origin_, credentials, private_file::WriteMode::Create);
        return credentials.access;
    } catch (const std::exception &) {
        return std::unexpected("Registry accepted registration, but Monitor could not save a valid credential. Ask the Registry administrator to reset the enrollment.");
    }
}

std::string Enrollment::perform(Action action) const {
    try {
        std::optional<private_file::Lock> lock;
        if (action != Action::Verify)
            lock.emplace(path_);

        if (action == Action::Register) {
            const auto registered = registerStation();
            if (!registered)
                return registered.error();
            return centralApiUrl_.empty() ? "Registered. Awaiting secure Central activation." : "Registered.";
        }

        const auto saved = loadCredentials(path_, stationId_, origin_);
        if (!saved)
            return "Not registered. Choose Register to enroll this station.";

        if (action == Action::Renew) {
            const auto response = request(url_ + "/token", caFile_, "POST", saved->renewalBearer());
            if (response.status == 401)
                return "Registry rejected the renewal credential. Deregister or contact the Registry administrator.";
            if (response.status != 200)
                return "Renewal failed. The saved credential was kept. See the activity log.";
            try {
                const auto enrollment = object(response.body);
                verifyId(enrollment, stationId_);
                const auto registeredCity = field(enrollment, "city");
                saveCredentials(path_, stationId_, origin_, credentialsFrom(enrollment, saved->renewalBearer()),
                                private_file::WriteMode::Replace);
                if (registeredCity != city_)
                    return "Registered for a different city. Deregister before changing the station location.";
            } catch (const std::exception &) {
                return "Monitor could not save the renewed token. The saved credential was kept. Try Renew token again.";
            }
            return centralApiUrl_.empty() ? "Token renewed. Awaiting secure Central activation." : "Token renewed.";
        }

        const bool revoke = action == Action::Deregister;
        const auto response = request(url_, caFile_, revoke ? "DELETE" : "GET",
                                      revoke ? saved->renewalBearer() : saved->access);
        if (response.status == 401) {
            if (!revoke)
                return "Access token expired or invalid. Choose Renew token.";
            private_file::remove(path_);
            return "Registry rejected the saved credential. The local credential was removed. "
                   "If the ID is still registered, ask the Registry administrator to reset the enrollment.";
        }
        if (revoke && response.status == 204) {
            private_file::remove(path_);
            return "Deregistered. The local credential was removed.";
        }
        if (!revoke && response.status == 200) {
            const auto enrollment = object(response.body);
            verifyId(enrollment, stationId_);
            if (field(enrollment, "city") != city_)
                return "Registered for a different city. Deregister before changing the station location.";
            return centralApiUrl_.empty() ? "Registered. Awaiting secure Central activation." : "Registered.";
        }
        return "Registry could not complete the request. The saved credential was kept. See the activity log.";
    } catch (const std::exception &error) {
        return error.what();
    }
}

std::expected<nap::SessionKey, std::string> Enrollment::authenticate(bool registerFirst) const {
    if (centralApiUrl_.empty())
        return std::unexpected("Configure --central-api-url to authenticate with Central.");
    try {
        std::string token;
        if (registerFirst) {
            const private_file::Lock lock(path_);
            auto registered = registerStation();
            if (!registered)
                return std::unexpected(std::move(registered.error()));
            token = std::move(*registered);
        } else {
            const auto saved = loadCredentials(path_, stationId_, origin_);
            if (!saved)
                return std::unexpected("Not registered. Choose Register or Register and authenticate.");
            token = saved->access;
        }
        const auto body = boost::json::serialize(boost::json::object{{"station_id", stationId_}, {"credential", token}});
        const auto response = request(centralApiUrl_ + "/api/auth", centralApiCaFile_, "POST", {}, body, "Central");
        if (response.status == 401)
            return std::unexpected("Central rejected the access token. Choose Renew token and authenticate again.");
        if (response.status == 503)
            return std::unexpected("Central authentication is temporarily unavailable. Try again.");
        if (response.status != 200)
            return std::unexpected("Central authentication failed. See the activity log.");
        try {
            const auto data = object(response.body);
            verifyId(data, stationId_);
            // Central can return a cached city updated by the Weather Control Office.
            if (field(data, "city").find_first_not_of(" \t\r\n") == std::string::npos)
                return std::unexpected("Central returned invalid authentication data.");
            const auto issued = field(data, "issued_at");
            if (field(data, "algorithm") != "AES-256-GCM" || (!issued.ends_with('Z') && !issued.ends_with("+00:00")))
                return std::unexpected("Central returned invalid authentication data.");
            return decodeKey(stationId_, field(data, "symmetric_key"));
        } catch (const std::exception &) {
            return std::unexpected("Central returned invalid authentication data.");
        }
    } catch (const std::exception &error) {
        return std::unexpected(std::string{error.what()});
    }
}

} // namespace registry
