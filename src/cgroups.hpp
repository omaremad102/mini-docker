#pragma once

#include <filesystem>
#include <optional>
#include <string>
#include <string_view>

#include <sys/types.h>

namespace cgroups {

enum class CpuPriority { low = 50, normal = 100, high = 200 };

struct Limits {
    int cpu = 0;
    int memory = 0;
    CpuPriority priority = CpuPriority::normal;
    bool enabled() const { return cpu != 0 || memory != 0; }
    bool needs_workload_group() const { return enabled() || priority != CpuPriority::normal; }
};

struct CpuStats {
    std::optional<int> weight;
    std::optional<unsigned long long> quota_us;
    std::optional<unsigned long long> period_us;
    std::optional<unsigned long long> usage_us;
    std::optional<unsigned long long> periods;
    std::optional<unsigned long long> throttled_periods;
    std::optional<unsigned long long> throttled_us;
};

int cpu_limit(const std::string &value);
int memory_limit(const std::string &value);
CpuPriority parse_cpu_priority(std::string_view value);
std::string_view cpu_priority_name(CpuPriority priority);
std::optional<int> read_cpu_weight(const std::filesystem::path &group, pid_t pid);
std::optional<CpuStats> read_cpu_stats(const std::filesystem::path &group, pid_t pid);
std::filesystem::path delegated_root(const std::string &unit);
std::filesystem::path create_workload(const std::filesystem::path &root, Limits limits);

} // namespace cgroups
