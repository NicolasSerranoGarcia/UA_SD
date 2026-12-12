#include "station_envelope.hpp"

#include <boost/json.hpp>
#include <gtest/gtest.h>
#include <limits>
#include <numeric>

namespace {

station_key::Key fixtureKey() {
    station_key::Key key;
    std::iota(key.begin(), key.end(), 0);
    return key;
}

constexpr std::string_view fixturePlaintext = R"({"operation_code":340282366920938463463374607431768211455})";

// Generated with Python AESGCM, key bytes 00 through 1f, and AAD b"42".
constexpr std::string_view fixtureEnvelope = R"({
  "station_id": 42,
  "nonce": "000102030405060708090a0b",
  "ciphertext": "3c20b96ba097a36fe42ef9d4d2861c08a1ecb400c049674e0b51d3bc2f593981392498cf9bf721ab439049ddbfb31b09d96f58bf6be797ef0aea",
  "tag": "e0af13058a11b407fd86f30bd9a1c51c"
})";

TEST(KafkaCrypto, DecryptsPythonFixtureWithoutReserializingThePayload) {
    const auto decoded = station_envelope::decryptPayload(fixtureEnvelope, 42, fixtureKey());
    ASSERT_TRUE(decoded) << decoded.error();
    ASSERT_TRUE(decoded->has_value());
    EXPECT_EQ(**decoded, fixturePlaintext);
}

TEST(KafkaCrypto, EncryptsOpaqueBytesWithAFreshNonceForEachRecord) {
    constexpr auto stationId = std::numeric_limits<std::uint64_t>::max();
    const std::string payload{"\0\xff", 2};
    const auto key = fixtureKey();
    const auto first = station_envelope::encryptPayload(stationId, payload, key);
    const auto second = station_envelope::encryptPayload(stationId, payload, key);
    ASSERT_TRUE(first) << first.error();
    ASSERT_TRUE(second) << second.error();
    const auto firstEnvelope = boost::json::parse(*first).as_object();
    const auto secondEnvelope = boost::json::parse(*second).as_object();
    EXPECT_EQ(firstEnvelope.at("station_id").as_uint64(), stationId);
    EXPECT_EQ(firstEnvelope.at("nonce").as_string().size(), 24u);
    EXPECT_EQ(firstEnvelope.at("tag").as_string().size(), 32u);
    EXPECT_EQ(firstEnvelope.at("ciphertext").as_string().size(), payload.size() * 2);
    EXPECT_NE(firstEnvelope.at("nonce"), secondEnvelope.at("nonce"));
    for (const auto *encoded : {&*first, &*second}) {
        const auto decoded = station_envelope::decryptPayload(*encoded, stationId, key);
        ASSERT_TRUE(decoded) << decoded.error();
        ASSERT_TRUE(decoded->has_value());
        EXPECT_EQ(**decoded, payload);
    }
}

TEST(KafkaCrypto, PreservesAnEmptyPayload) {
    const auto key = fixtureKey();
    const auto encoded = station_envelope::encryptPayload(42, {}, key);
    ASSERT_TRUE(encoded) << encoded.error();
    const auto decoded = station_envelope::decryptPayload(*encoded, 42, key);
    ASSERT_TRUE(decoded) << decoded.error();
    ASSERT_TRUE(decoded->has_value());
    EXPECT_TRUE(decoded->value().empty());
}

TEST(KafkaCrypto, SkipsAnotherStationOnTheSamePartition) {
    const auto decoded = station_envelope::decryptPayload(fixtureEnvelope, 43, {});
    ASSERT_TRUE(decoded) << decoded.error();
    EXPECT_FALSE(decoded->has_value());
}

TEST(KafkaCrypto, AuthenticatesTheStationIdAndCiphertext) {
    const auto key = fixtureKey();
    auto otherKey = key;
    otherKey.front() ^= 1;
    EXPECT_FALSE(station_envelope::decryptPayload(fixtureEnvelope, 42, otherKey));

    auto reassigned = boost::json::parse(fixtureEnvelope).as_object();
    reassigned["station_id"] = 43;
    EXPECT_FALSE(station_envelope::decryptPayload(boost::json::serialize(reassigned), 43, key));

    for (const auto *field : {"nonce", "ciphertext", "tag"}) {
        SCOPED_TRACE(field);
        auto tampered = boost::json::parse(fixtureEnvelope).as_object();
        auto &hex = tampered.at(field).as_string();
        hex.front() = hex.front() == '0' ? '1' : '0';
        EXPECT_FALSE(station_envelope::decryptPayload(boost::json::serialize(tampered), 42, key));
    }
}

TEST(KafkaCrypto, RejectsMalformedLocalEnvelopes) {
    const auto key = fixtureKey();
    EXPECT_FALSE(station_envelope::encryptPayload(0, fixturePlaintext, key));
    EXPECT_FALSE(station_envelope::decryptPayload(fixtureEnvelope, 0, key));
    for (const auto *invalid : {"{", "[]", "{}", R"({"station_id":0})", R"({"station_id":-1})",
                                R"({"station_id":"42"})", R"({"station_id":42.0})"}) {
        SCOPED_TRACE(invalid);
        EXPECT_FALSE(station_envelope::decryptPayload(invalid, 42, key));
    }

    auto invalid = boost::json::parse(fixtureEnvelope).as_object();
    invalid.erase("tag");
    EXPECT_FALSE(station_envelope::decryptPayload(boost::json::serialize(invalid), 42, key));
    invalid["tag"] = 123;
    EXPECT_FALSE(station_envelope::decryptPayload(boost::json::serialize(invalid), 42, key));

    for (const auto &[field, value] : {std::pair{"tag", "00"}, {"nonce", ""}, {"ciphertext", "a"},
                                       {"ciphertext", "g0"}, {"ciphertext", " 0"}}) {
        SCOPED_TRACE(field);
        invalid = boost::json::parse(fixtureEnvelope).as_object();
        invalid[field] = value;
        EXPECT_FALSE(station_envelope::decryptPayload(boost::json::serialize(invalid), 42, key));
    }
}

} // namespace
