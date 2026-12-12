#include "station_envelope.hpp"

#include <boost/json.hpp>
#include <openssl/evp.h>
#include <openssl/rand.h>

#include <charconv>
#include <limits>
#include <memory>
#include <span>
#include <vector>

namespace station_envelope {
namespace {

using Nonce = std::array<unsigned char, 12>;
using Tag = std::array<unsigned char, 16>;
using CipherContext = std::unique_ptr<EVP_CIPHER_CTX, decltype(&EVP_CIPHER_CTX_free)>;

constexpr std::size_t maxCipherInput = std::numeric_limits<int>::max();

CipherContext makeCipher(const station_key::Key &key, const Nonce &nonce, bool encrypt) {
    CipherContext ctx{EVP_CIPHER_CTX_new(), EVP_CIPHER_CTX_free};
    if (!ctx || EVP_CipherInit_ex(ctx.get(), EVP_aes_256_gcm(), nullptr, nullptr, nullptr, encrypt) != 1 ||
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_SET_IVLEN, nonce.size(), nullptr) != 1 ||
        EVP_CipherInit_ex(ctx.get(), nullptr, nullptr, key.data(), nonce.data(), encrypt) != 1)
        ctx.reset();
    return ctx;
}

const unsigned char *bytes(std::string_view text) {
    return reinterpret_cast<const unsigned char *>(text.data());
}

std::string toHex(std::span<const unsigned char> input) {
    constexpr char digits[] = "0123456789abcdef";
    std::string hex(input.size() * 2, '\0');
    for (std::size_t i = 0; i < input.size(); ++i) {
        hex[2 * i] = digits[input[i] >> 4];
        hex[2 * i + 1] = digits[input[i] & 0x0f];
    }
    return hex;
}

bool fromHex(std::string_view hex, std::span<unsigned char> output) {
    if (hex.size() % 2 != 0 || hex.size() / 2 != output.size())
        return false;
    for (auto &byte : output) {
        const auto end = hex.data() + 2;
        const auto [last, error] = std::from_chars(hex.data(), end, byte, 16);
        if (error != std::errc{} || last != end)
            return false;
        hex.remove_prefix(2);
    }
    return true;
}

const boost::json::string *stringField(const boost::json::object &object, std::string_view name) {
    const auto *value = object.if_contains(name);
    return value ? value->if_string() : nullptr;
}

} // namespace

std::expected<std::string, std::string> encryptPayload(
    std::uint64_t stationId, std::string_view plaintext, const station_key::Key &key) {
    if (stationId == 0)
        return std::unexpected("Station ID must be positive");
    if (plaintext.size() > maxCipherInput)
        return std::unexpected("Station payload is too large to encrypt");

    Nonce nonce;
    if (RAND_bytes(nonce.data(), nonce.size()) != 1)
        return std::unexpected("Cannot generate a station encryption nonce");

    auto ctx = makeCipher(key, nonce, true);
    const auto aad = std::to_string(stationId);
    std::vector<unsigned char> ciphertext(plaintext.size() + EVP_MAX_BLOCK_LENGTH);
    Tag tag;
    int aadLength = 0, ciphertextLength = 0, finalLength = 0;
    if (!ctx || EVP_EncryptUpdate(ctx.get(), nullptr, &aadLength, bytes(aad), static_cast<int>(aad.size())) != 1 ||
        EVP_EncryptUpdate(ctx.get(), ciphertext.data(), &ciphertextLength,
                          bytes(plaintext), static_cast<int>(plaintext.size())) != 1 ||
        EVP_EncryptFinal_ex(ctx.get(), ciphertext.data() + ciphertextLength, &finalLength) != 1 ||
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_GET_TAG, tag.size(), tag.data()) != 1)
        return std::unexpected("Station payload encryption failed");

    ciphertext.resize(static_cast<std::size_t>(ciphertextLength) + finalLength);
    return boost::json::serialize(boost::json::object{
        {"station_id", stationId}, {"nonce", toHex(nonce)},
        {"ciphertext", toHex(ciphertext)}, {"tag", toHex(tag)}});
}

std::expected<std::optional<std::string>, std::string> decryptPayload(
    std::string_view envelope, std::uint64_t expectedStationId, const station_key::Key &key) {
    if (expectedStationId == 0)
        return std::unexpected("Station ID must be positive");

    boost::system::error_code parseError;
    const auto document = boost::json::parse(envelope, parseError);
    if (parseError || !document.is_object())
        return std::unexpected("Invalid station encryption envelope");

    const auto &object = document.as_object();
    const auto *id = object.if_contains("station_id");
    if (!id || (!id->is_uint64() && (!id->is_int64() || id->as_int64() <= 0)))
        return std::unexpected("Invalid station ID in station encryption envelope");
    const auto stationId = id->to_number<std::uint64_t>();
    if (stationId == 0)
        return std::unexpected("Invalid station ID in station encryption envelope");
    if (stationId != expectedStationId)
        return std::nullopt;

    Nonce nonce;
    Tag tag;
    const auto *nonceHex = stringField(object, "nonce");
    const auto *tagHex = stringField(object, "tag");
    const auto *ciphertextHex = stringField(object, "ciphertext");
    if (!nonceHex || !tagHex || !ciphertextHex || !fromHex(*nonceHex, nonce) || !fromHex(*tagHex, tag) ||
        ciphertextHex->size() % 2 != 0 || ciphertextHex->size() / 2 > maxCipherInput)
        return std::unexpected("Invalid station encryption envelope fields");

    std::vector<unsigned char> ciphertext(ciphertextHex->size() / 2);
    if (!fromHex(*ciphertextHex, ciphertext))
        return std::unexpected("Invalid station encryption envelope ciphertext");

    auto ctx = makeCipher(key, nonce, false);
    const auto aad = std::to_string(stationId);
    std::string plaintext(ciphertext.size() + EVP_MAX_BLOCK_LENGTH, '\0');
    auto *output = reinterpret_cast<unsigned char *>(plaintext.data());
    int aadLength = 0, plaintextLength = 0, finalLength = 0;
    if (!ctx || EVP_DecryptUpdate(ctx.get(), nullptr, &aadLength, bytes(aad), static_cast<int>(aad.size())) != 1 ||
        EVP_DecryptUpdate(ctx.get(), output, &plaintextLength,
                          ciphertext.data(), static_cast<int>(ciphertext.size())) != 1 ||
        EVP_CIPHER_CTX_ctrl(ctx.get(), EVP_CTRL_GCM_SET_TAG, tag.size(), tag.data()) != 1)
        return std::unexpected("Station payload decryption failed");
    if (EVP_DecryptFinal_ex(ctx.get(), output + plaintextLength, &finalLength) != 1)
        return std::unexpected("Station payload authentication failed");

    plaintext.resize(static_cast<std::size_t>(plaintextLength) + finalLength);
    return plaintext;
}

} // namespace station_envelope
