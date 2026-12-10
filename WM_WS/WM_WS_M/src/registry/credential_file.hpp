#pragma once

#include <filesystem>
#include <ninttp/platform_traits.hpp>
#include <optional>
#include <string>

namespace registry {

class CredentialFileLock {
public:
    explicit CredentialFileLock(const std::filesystem::path &path);
    ~CredentialFileLock();
    CredentialFileLock(const CredentialFileLock &) = delete;
    CredentialFileLock &operator=(const CredentialFileLock &) = delete;

private:
#if NINTTP_PLATFORM_WINDOWS == 1
    void *file_;
#else
    int file_;
#endif
};

enum class CredentialWrite { Create, Replace };

std::optional<std::string> readCredential(const std::filesystem::path &path);
void saveCredential(const std::filesystem::path &path, const std::string &value, CredentialWrite mode);
void removeCredential(const std::filesystem::path &path);

} // namespace registry
