#include "weather/config.hpp"

#include <boost/json.hpp>
#include <boost/url/parse.hpp>
#include <sqlite3.h>

#include <algorithm>
#include <charconv>
#include <fstream>
#include <memory>
#include <stdexcept>
#include <string_view>
#include <utility>

namespace {
    bool isCitySlug(std::string_view slug) {
        return !slug.empty() && std::ranges::all_of(slug, [](char c) {
            return (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '-';
        });
    }

    double coordinate(const boost::json::object &city, const char *field, double limit) {
        const auto *value = city.if_contains(field);
        if (value && value->is_number()) {
            const auto number = value->to_number<double>();
            if (number >= -limit && number <= limit)
                return number;
        }
        throw std::runtime_error{std::string{"Invalid "} + field + " in the city configuration."};
    }

    weather::CityConfig loadLegacyCities(const std::filesystem::path &path) {
        std::ifstream input{path, std::ios::binary};
        if (!input)
            throw std::runtime_error{"Could not open the previous city configuration at " + path.string() + "."};

        boost::system::error_code error;
        auto document = boost::json::parse(input, error);
        if (error || !document.is_object())
            throw std::runtime_error{"The previous city configuration must be a valid JSON object."};
        const auto &root = document.as_object();
        const auto *cities = root.if_contains("cities");
        if (!cities || !cities->is_object() || cities->as_object().empty())
            throw std::runtime_error{"The city configuration must define at least one city in the cities object."};

        weather::CityConfig config;
        for (const auto &city : cities->as_object()) {
            const std::string_view slug{city.key().data(), city.key().size()};
            if (!isCitySlug(slug) || !city.value().is_object())
                throw std::runtime_error{"Each city needs a lowercase slug and an object with its coordinates."};
            const auto &coordinates = city.value().as_object();
            config.cities.emplace(slug, weather::City{std::string{slug},
                {coordinate(coordinates, "latitude", 90), coordinate(coordinates, "longitude", 180)}});
        }

        if (const auto *stations = root.if_contains("stations")) {
            if (!stations->is_object())
                throw std::runtime_error{"The stations field must be an object mapping station IDs to cities."};
            for (const auto &station : stations->as_object()) {
                const auto id = weather::stationId({station.key().data(), station.key().size()});
                if (!id)
                    throw std::runtime_error{"The previous city configuration contains an invalid station ID."};
                if (!station.value().is_string())
                    throw std::runtime_error{"Each station must be assigned a city slug."};
                const auto &slug = station.value().as_string();
                std::string city{slug.data(), slug.size()};
                if (!config.cities.contains(city))
                    throw std::runtime_error{"Station " + std::to_string(*id) + " references an unknown city."};
                config.stations.emplace(*id, std::move(city));
            }
        }
        return config;
    }

    using Database = std::unique_ptr<sqlite3, decltype(&sqlite3_close)>;
    using Statement = std::unique_ptr<sqlite3_stmt, decltype(&sqlite3_finalize)>;

    void check(sqlite3 *db, int result, int expected = SQLITE_OK) {
        if (result != expected)
            throw std::runtime_error{std::string{"Weather station database: "} + sqlite3_errmsg(db)};
    }

    Database openDatabase(const std::filesystem::path &path) {
        sqlite3 *raw = nullptr;
        const int result = sqlite3_open_v2(path.string().c_str(), &raw,
                                           SQLITE_OPEN_READWRITE | SQLITE_OPEN_CREATE, nullptr);
        Database db{raw, sqlite3_close};
        if (!db)
            throw std::runtime_error{"Could not open the weather station database."};
        check(db.get(), result);
        check(db.get(), sqlite3_busy_timeout(db.get(), 2000));
        return db;
    }

    void execute(sqlite3 *db, const char *sql) {
        check(db, sqlite3_exec(db, sql, nullptr, nullptr, nullptr));
    }

    Statement prepare(sqlite3 *db, const char *sql) {
        sqlite3_stmt *raw = nullptr;
        const int result = sqlite3_prepare_v2(db, sql, -1, &raw, nullptr);
        Statement statement{raw, sqlite3_finalize};
        check(db, result);
        return statement;
    }

    std::optional<std::string> loadSetting(const std::filesystem::path &path, const char *name) {
        const auto db = openDatabase(path);
        const auto statement = prepare(db.get(), "SELECT value FROM settings WHERE name=?");
        check(db.get(), sqlite3_bind_text(statement.get(), 1, name, -1, SQLITE_STATIC));
        const auto result = sqlite3_step(statement.get());
        if (result == SQLITE_DONE)
            return std::nullopt;
        check(db.get(), result, SQLITE_ROW);
        const auto *value = reinterpret_cast<const char *>(sqlite3_column_text(statement.get(), 0));
        return std::string{value, static_cast<std::size_t>(sqlite3_column_bytes(statement.get(), 0))};
    }

    void saveSetting(const std::filesystem::path &path, const char *name, const std::string &value) {
        const auto db = openDatabase(path);
        const auto statement = prepare(db.get(), R"SQL(
            INSERT INTO settings (name, value) VALUES (?, ?)
            ON CONFLICT(name) DO UPDATE SET value=excluded.value
        )SQL");
        check(db.get(), sqlite3_bind_text(statement.get(), 1, name, -1, SQLITE_STATIC));
        check(db.get(), sqlite3_bind_text(statement.get(), 2, value.c_str(), -1, SQLITE_TRANSIENT));
        check(db.get(), sqlite3_step(statement.get()), SQLITE_DONE);
    }

    void writeAssignment(sqlite3 *db, std::int64_t station, const weather::CitySelection &selection) {
        const auto statement = prepare(db, R"SQL(
            INSERT INTO tracked_stations (station_id, slug, label, latitude, longitude) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(station_id) DO UPDATE SET slug=excluded.slug, label=excluded.label,
                latitude=excluded.latitude, longitude=excluded.longitude
        )SQL");
        auto *row = statement.get();
        check(db, sqlite3_bind_int64(row, 1, station));
        check(db, sqlite3_bind_text(row, 2, selection.slug.c_str(), -1, SQLITE_TRANSIENT));
        check(db, sqlite3_bind_text(row, 3, selection.city.label.c_str(), -1, SQLITE_TRANSIENT));
        check(db, sqlite3_bind_double(row, 4, selection.city.coordinates.latitude));
        check(db, sqlite3_bind_double(row, 5, selection.city.coordinates.longitude));
        check(db, sqlite3_step(row), SQLITE_DONE);
    }

    weather::CityConfig readAssignments(sqlite3 *db) {
        const auto statement = prepare(db, "SELECT station_id, slug, label, latitude, longitude FROM tracked_stations ORDER BY station_id");
        auto *row = statement.get();
        weather::CityConfig config;
        int result;
        while ((result = sqlite3_step(row)) == SQLITE_ROW) {
            const auto *slug = reinterpret_cast<const char *>(sqlite3_column_text(row, 1));
            const auto *label = reinterpret_cast<const char *>(sqlite3_column_text(row, 2));
            config.cities.try_emplace(slug, weather::City{label, {sqlite3_column_double(row, 3), sqlite3_column_double(row, 4)}});
            config.stations.emplace(sqlite3_column_int64(row, 0), slug);
        }
        check(db, result, SQLITE_DONE);
        return config;
    }
}

namespace weather {
    std::optional<std::int64_t> stationId(std::string_view text) {
        if (text.empty() || text.front() < '1' || text.front() > '9')
            return std::nullopt;
        std::int64_t id{};
        const auto end = text.data() + text.size();
        const auto [last, error] = std::from_chars(text.data(), end, id);
        if (error != std::errc{} || last != end)
            return std::nullopt;
        return id;
    }

    bool validLocation(const CitySelection &selection) {
        const auto &city = selection.city;
        return isCitySlug(selection.slug) && selection.slug.size() <= 64 &&
               !city.label.empty() && city.label.size() <= 240 && city.label.find('\0') == std::string::npos &&
               city.coordinates.latitude >= -90 && city.coordinates.latitude <= 90 &&
               city.coordinates.longitude >= -180 && city.coordinates.longitude <= 180;
    }

    CityConfig loadCities(const std::filesystem::path &path) {
        if (path.has_parent_path())
            std::filesystem::create_directories(path.parent_path());
        const auto db = openDatabase(path);
        execute(db.get(), R"SQL(
            CREATE TABLE IF NOT EXISTS tracked_stations (
                station_id INTEGER PRIMARY KEY CHECK(station_id > 0),
                slug TEXT NOT NULL, label TEXT NOT NULL,
                latitude REAL NOT NULL, longitude REAL NOT NULL
            )
        )SQL");
        execute(db.get(), "CREATE TABLE IF NOT EXISTS settings (name TEXT PRIMARY KEY, value TEXT NOT NULL)");

        auto config = readAssignments(db.get());
        const auto previous = path.parent_path() / "cities.json";
        if (!config.stations.empty() || !std::filesystem::exists(previous))
            return config;

        // Existing installations can retain their assignments when creating the database.
        const auto legacy = loadLegacyCities(previous);
        execute(db.get(), "BEGIN IMMEDIATE");
        for (const auto &[id, city] : legacy.stations)
            writeAssignment(db.get(), id, {city, legacy.cities.at(city)});
        execute(db.get(), "COMMIT");
        return readAssignments(db.get());
    }

    void saveStationCity(const std::filesystem::path &path, std::int64_t station, const CitySelection &selection) {
        const auto db = openDatabase(path);
        writeAssignment(db.get(), station, selection);
    }

    bool validCentralUrl(std::string_view text) {
        const auto url = boost::urls::parse_uri(text);
        return text.size() <= 512 && url &&
               (url->scheme_id() == boost::urls::scheme::http || url->scheme_id() == boost::urls::scheme::https) &&
               !url->encoded_host().empty() && (!url->has_port() || url->port_number() != 0) &&
               !url->has_userinfo() && !url->has_query() && !url->has_fragment();
    }

    std::optional<std::string> loadCentralUrl(const std::filesystem::path &path) {
        return loadSetting(path, "central_api_url");
    }

    void saveCentralUrl(const std::filesystem::path &path, const std::string &url) {
        saveSetting(path, "central_api_url", url);
    }

    bool validOpenWeatherKey(std::string_view key) {
        return !key.empty() && key.size() <= 512 && std::ranges::all_of(key, [](unsigned char ch) {
            return ch >= '!' && ch <= '~';
        });
    }

    std::optional<std::string> loadOpenWeatherKey(const std::filesystem::path &path) {
        return loadSetting(path, "openweather_api_key");
    }

    void saveOpenWeatherKey(const std::filesystem::path &path, const std::string &key) {
        // The SQLite volume also contains the provider credential after this write.
        using std::filesystem::perms;
        std::filesystem::permissions(path, perms::owner_read | perms::owner_write);
        saveSetting(path, "openweather_api_key", key);
    }
}
