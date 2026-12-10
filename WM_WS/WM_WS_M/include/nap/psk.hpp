#pragma once

#include "hcp.hpp"

#include <array>
#include <expected>
#include <memory>
#include <span>
#include <string>
#include <string_view>

#include <ninttp/socket/socket.hpp>

struct ssl_st;

namespace nap {

struct Psk {
    std::string identity;
    std::array<unsigned char, 32> key;
};

namespace detail {

struct TlsError {
    hcp::IoError io;
    const char* description;
    unsigned long opensslError = 0;

    std::string message() const;
};

class PskStream {
public:
    std::expected<void, TlsError> open(ninttp::StreamSocket<ninttp::IPv4Endpoint>& socket,
                                       const Psk& psk, hcp::Deadline deadline) noexcept;
    std::expected<void, TlsError> open(ninttp::StreamSocket<ninttp::IPv6Endpoint>& socket,
                                       const Psk& psk, hcp::Deadline deadline) noexcept;

    std::expected<void, TlsError> send(void* socket, std::string_view message,
                                       hcp::Deadline deadline) noexcept;
    std::expected<void, TlsError> receive(void* socket, std::span<char> buffer,
                                          hcp::Deadline deadline) noexcept;
    void close() noexcept { ssl_.reset(); }

private:
    struct SessionDeleter { void operator()(ssl_st* ssl) const noexcept; };
    using Session = std::unique_ptr<ssl_st, SessionDeleter>;

    template<class Socket>
    std::expected<void, TlsError> openSocket(Socket& socket, const Psk& psk,
                                            hcp::Deadline deadline) noexcept;

    Session ssl_;
};

} // namespace detail
} // namespace nap
