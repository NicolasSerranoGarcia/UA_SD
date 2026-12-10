#pragma once

#include <filesystem>
#include <optional>
#include <string>

namespace private_file {

class Lock {
public:
    explicit Lock(const std::filesystem::path &path);
    ~Lock();
    Lock(const Lock &) = delete;
    Lock &operator=(const Lock &) = delete;

private:
#ifdef _WIN32
    void *file_;
#else
    int file_;
#endif
};

enum class WriteMode { Create, Replace };

std::optional<std::string> read(const std::filesystem::path &path);
void save(const std::filesystem::path &path, const std::string &value, WriteMode mode);
void remove(const std::filesystem::path &path);

} // namespace private_file
