#include "nap/psk.hpp"

#include <algorithm>
#include <chrono>
#include <optional>
#include <thread>
#include <utility>

#include <openssl/err.h>
#include <openssl/ssl.h>

namespace nap::detail {
namespace {

struct BioSocket {
    void* socket;
    std::optional<ninttp::SocketError> error;
};

// Let ninttp handle platform socket errors and SIGPIPE for OpenSSL's encrypted I/O.
template<class Socket, class Buffer, class Operation>
int transferBio(BIO* bio, Buffer buffer, Operation operation, int retryDirection) noexcept {
    BIO_clear_retry_flags(bio);
    auto& io = *static_cast<BioSocket*>(BIO_get_data(bio));
    auto result = (static_cast<Socket*>(io.socket)->*operation)(buffer);
    if (result) return static_cast<int>(*result);

    switch (result.error().category()) {
        case ninttp::SocketErrorCategory::Blocks:
        case ninttp::SocketErrorCategory::Interrupted:
            BIO_set_flags(bio, retryDirection | BIO_FLAGS_SHOULD_RETRY);
            break;
        default:
            io.error = result.error();
            break;
    }
    return -1;
}

template<class Socket>
const BIO_METHOD* socketBioMethod() noexcept {
    static const auto method = [] {
        std::unique_ptr<BIO_METHOD, decltype(&BIO_meth_free)> method{
            BIO_meth_new(BIO_get_new_index() | BIO_TYPE_SOURCE_SINK, "ninttp stream"), BIO_meth_free};
        if (!method ||
            !BIO_meth_set_write(method.get(), [](BIO* bio, const char* data, int length) {
                return transferBio<Socket>(bio, std::span{data, static_cast<std::size_t>(length)},
                                           &Socket::send, BIO_FLAGS_WRITE);
            }) ||
            !BIO_meth_set_read(method.get(), [](BIO* bio, char* data, int length) {
                return transferBio<Socket>(bio, std::span{data, static_cast<std::size_t>(length)},
                                           &Socket::receive, BIO_FLAGS_READ);
            }) ||
            !BIO_meth_set_ctrl(method.get(), [](BIO*, int command, long, void*) -> long {
                return command == BIO_CTRL_FLUSH ? 1 : 0;
            }))
            method.reset();
        return method;
    }();
    return method.get();
}

int selectPsk(SSL* ssl, const EVP_MD* digest, const unsigned char** identity,
              std::size_t* identityLength, SSL_SESSION** session) noexcept {
    const auto* psk = static_cast<const Psk*>(SSL_get_app_data(ssl));
    // Both offered ciphersuites use the SHA-256 digest expected by Central's PSK callback.
    constexpr unsigned char aes128GcmSha256[] = {0x13, 0x01};
    const auto* cipher = SSL_CIPHER_find(ssl, aes128GcmSha256);
    if (!psk || psk->identity.empty() || !cipher || (digest && EVP_MD_type(digest) != NID_sha256)) return 0;

    std::unique_ptr<SSL_SESSION, decltype(&SSL_SESSION_free)> configured{SSL_SESSION_new(), SSL_SESSION_free};
    if (!configured ||
        !SSL_SESSION_set1_master_key(configured.get(), psk->key.data(), psk->key.size()) ||
        !SSL_SESSION_set_cipher(configured.get(), cipher) ||
        !SSL_SESSION_set_protocol_version(configured.get(), TLS1_3_VERSION))
        return 0;

    *identity = reinterpret_cast<const unsigned char*>(psk->identity.data());
    *identityLength = psk->identity.size();
    *session = configured.release();
    return 1;
}

template<class Operation>
std::expected<void, TlsError> runTls(SSL* ssl, void* socket, hcp::Deadline deadline,
                                    const char* description, Operation operation) noexcept {
    auto* bio = SSL_get_rbio(ssl);
    while (std::chrono::steady_clock::now() < deadline) {
        BioSocket io{socket, std::nullopt};
        BIO_set_data(bio, &io);
        ERR_clear_error();
        const auto result = operation();
        const auto error = result == 1 ? SSL_ERROR_NONE : SSL_get_error(ssl, result);
        BIO_set_data(bio, nullptr);
        if (error == SSL_ERROR_NONE) return {};
        if (error == SSL_ERROR_WANT_READ || error == SSL_ERROR_WANT_WRITE) {
            std::this_thread::sleep_until(std::min(deadline,
                std::chrono::steady_clock::now() + std::chrono::milliseconds{10}));
            continue;
        }

        const auto opensslError = ERR_peek_last_error();
        bool closed = error == SSL_ERROR_ZERO_RETURN ||
                      (error == SSL_ERROR_SYSCALL && !opensslError && !io.error);
#ifdef SSL_R_UNEXPECTED_EOF_WHILE_READING
        closed = closed || (ERR_GET_LIB(opensslError) == ERR_LIB_SSL &&
                            ERR_GET_REASON(opensslError) == SSL_R_UNEXPECTED_EOF_WHILE_READING);
#endif
        return std::unexpected{TlsError{{closed ? hcp::IoFailure::Closed : hcp::IoFailure::Socket, io.error},
                                        description, opensslError}};
    }
    return std::unexpected{TlsError{{hcp::IoFailure::Timeout}, description}};
}

} // namespace

std::string TlsError::message() const {
    std::string result{description};
    if (io.cause) {
        result += ": ";
        result += io.cause->what();
    } else if (opensslError) {
        std::array<char, 256> text{};
        ERR_error_string_n(opensslError, text.data(), text.size());
        result += ": ";
        result += text.data();
    }
    return result;
}

void PskStream::SessionDeleter::operator()(ssl_st* ssl) const noexcept { SSL_free(ssl); }

template<class Socket>
std::expected<void, TlsError> PskStream::openSocket(Socket& socket, const Psk& psk,
                                                  hcp::Deadline deadline) noexcept {
    constexpr auto configurationError = "Cannot configure NAP TLS-PSK";
    ERR_clear_error();
    std::unique_ptr<SSL_CTX, decltype(&SSL_CTX_free)> context{SSL_CTX_new(TLS_client_method()), SSL_CTX_free};
    if (!context ||
        !SSL_CTX_set_min_proto_version(context.get(), TLS1_3_VERSION) ||
        !SSL_CTX_set_max_proto_version(context.get(), TLS1_3_VERSION) ||
        !SSL_CTX_set_ciphersuites(context.get(), "TLS_AES_128_GCM_SHA256:TLS_CHACHA20_POLY1305_SHA256"))
        return std::unexpected{TlsError{{hcp::IoFailure::Socket}, configurationError, ERR_peek_last_error()}};

    SSL_CTX_set_verify(context.get(), SSL_VERIFY_PEER, nullptr);
    SSL_CTX_set_psk_use_session_callback(context.get(), selectPsk);
    Session session{SSL_new(context.get())};
    const auto* method = socketBioMethod<Socket>();
    auto* bio = session && method && SSL_set_app_data(session.get(), const_cast<Psk*>(&psk))
        ? BIO_new(method) : nullptr;
    if (!bio)
        return std::unexpected{TlsError{{hcp::IoFailure::Socket}, configurationError, ERR_peek_last_error()}};

    BIO_set_init(bio, 1);
    SSL_set_bio(session.get(), bio, bio);
    auto connected = runTls(session.get(), &socket, deadline, "NAP TLS-PSK handshake failed",
                            [&] { return SSL_connect(session.get()); });
    if (!connected) return connected;
    if (!SSL_session_reused(session.get()))
        return std::unexpected{TlsError{{hcp::IoFailure::Socket}, "Central did not authenticate with NAP TLS-PSK"}};

    SSL_set_app_data(session.get(), nullptr);
    ssl_ = std::move(session);
    return {};
}

std::expected<void, TlsError> PskStream::open(ninttp::StreamSocket<ninttp::IPv4Endpoint>& socket,
                                            const Psk& psk, hcp::Deadline deadline) noexcept {
    return openSocket(socket, psk, deadline);
}

std::expected<void, TlsError> PskStream::open(ninttp::StreamSocket<ninttp::IPv6Endpoint>& socket,
                                            const Psk& psk, hcp::Deadline deadline) noexcept {
    return openSocket(socket, psk, deadline);
}

std::expected<void, TlsError> PskStream::send(void* socket, std::string_view message,
                                            hcp::Deadline deadline) noexcept {
    if (!ssl_) return std::unexpected{TlsError{{hcp::IoFailure::Closed}, "NAP TLS-PSK connection closed"}};
    std::size_t sent = 0;
    // SSL_write_ex sends the full buffer on success unless partial writes are enabled.
    return runTls(ssl_.get(), socket, deadline, "Cannot send NAP frame over TLS-PSK",
                  [&] { return SSL_write_ex(ssl_.get(), message.data(), message.size(), &sent); });
}

std::expected<void, TlsError> PskStream::receive(void* socket, std::span<char> buffer,
                                               hcp::Deadline deadline) noexcept {
    if (!ssl_) return std::unexpected{TlsError{{hcp::IoFailure::Closed}, "NAP TLS-PSK connection closed"}};
    while (!buffer.empty()) {
        std::size_t received = 0;
        auto result = runTls(ssl_.get(), socket, deadline, "Cannot read NAP response over TLS-PSK",
                             [&] { return SSL_read_ex(ssl_.get(), buffer.data(), buffer.size(), &received); });
        if (!result) return result;
        buffer = buffer.subspan(received);
    }
    return {};
}

} // namespace nap::detail
