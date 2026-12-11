#include "cgroups.hpp"

#include <cerrno>
#include <cstdlib>
#include <fstream>
#include <initializer_list>
#include <sstream>
#include <stdexcept>
#include <system_error>

#include <fcntl.h>
#include <unistd.h>

namespace cgroups {
namespace {

const std::filesystem::path cgroup_mount = "/sys/fs/cgroup";

int parse_limit(const std::string &value, std::initializer_list<int> choices,
                const char *description) {
    for (int choice : choices) {
        if (value == std::to_string(choice)) {
            return choice;
        }
    }
    throw std::runtime_error(description);
}

void write_control(const std::filesystem::path &path, const std::string &value) {
    const int fd = open(path.c_str(), O_WRONLY | O_CLOEXEC);
    if (fd == -1) {
        throw std::system_error(errno, std::generic_category(), path.string());
    }
    ssize_t count;
    do {
        count = write(fd, value.data(), value.size());
    } while (count == -1 && errno == EINTR);
    const int error = errno;
    close(fd);
    if (count != static_cast<ssize_t>(value.size())) {
        throw std::system_error(count == -1 ? error : EIO, std::generic_category(), path.string());
    }
}

} // namespace

int cpu_limit(const std::string &value) {
    return parse_limit(value, {0, 25, 50, 100}, "CPU limit must be 0, 25, 50, or 100");
}

int memory_limit(const std::string &value) {
    return parse_limit(value, {0, 64, 128, 256}, "memory limit must be 0, 64, 128, or 256 MiB");
}

CpuPriority parse_cpu_priority(std::string_view value) {
    if (value == "low") return CpuPriority::low;
    if (value == "normal") return CpuPriority::normal;
    if (value == "high") return CpuPriority::high;
    throw std::runtime_error("CPU priority must be low, normal, or high");
}

std::string_view cpu_priority_name(CpuPriority priority) {
    switch (priority) {
    case CpuPriority::low: return "low";
    case CpuPriority::normal: return "normal";
    case CpuPriority::high: return "high";
    }
    throw std::logic_error("unknown CPU priority");
}

namespace {

bool contains_process(const std::filesystem::path &group, pid_t pid) {
    if (group.empty()) return false;
    // The process supplies membership for comparison, never a path to open.
    const std::string expected = "0::/" + group.lexically_relative(cgroup_mount).string();
    std::ifstream membership("/proc/" + std::to_string(pid) + "/cgroup");
    std::string line;
    while (std::getline(membership, line)) {
        if (line == expected) return true;
    }
    return false;
}

std::optional<int> read_weight(const std::filesystem::path &group) {
    std::ifstream control(group / "cpu.weight");
    int weight;
    if (control >> weight) return weight;
    return std::nullopt;
}

} // namespace

std::optional<int> read_cpu_weight(const std::filesystem::path &group, pid_t pid) {
    return contains_process(group, pid) ? read_weight(group) : std::nullopt;
}

std::optional<CpuStats> read_cpu_stats(const std::filesystem::path &group, pid_t pid) {
    if (!contains_process(group, pid)) return std::nullopt;
    CpuStats result;
    result.weight = read_weight(group);

    std::ifstream maximum(group / "cpu.max");
    std::string quota;
    unsigned long long value;
    if (maximum >> quota >> value) {
        if (quota == "max") {
            result.period_us = value;
        } else {
            std::istringstream limit(quota);
            unsigned long long amount;
            if (limit >> amount && limit.eof()) {
                result.quota_us = amount;
                result.period_us = value;
            }
        }
    }
    std::ifstream stats(group / "cpu.stat");
    std::string key;
    while (stats >> key >> value) {
        if (key == "usage_usec") result.usage_us = value;
        else if (key == "nr_periods") result.periods = value;
        else if (key == "nr_throttled") result.throttled_periods = value;
        else if (key == "throttled_usec") result.throttled_us = value;
    }
    return result;
}

std::filesystem::path delegated_root(const std::string &unit) {
    std::ifstream membership("/proc/self/cgroup");
    std::string line;
    const std::string uid = std::to_string(geteuid());
    const std::string user_branch = "0::/user.slice/user-" + uid + ".slice/user@" + uid + ".service/";
    while (std::getline(membership, line)) {
        if (line.compare(0, user_branch.size(), user_branch) != 0) {
            continue;
        }
        const auto leaf = cgroup_mount / line.substr(4);
        const auto root = leaf.parent_path();
        if (leaf.filename() != "manager" || root.filename() != unit ||
            unit.compare(0, 19, "minidocker-manager-") != 0) {
            break;
        }
        std::ifstream members(root / "cgroup.procs");
        std::string pid;
        if (!members || (members >> pid) || !members.eof()) {
            throw std::runtime_error("the delegated cgroup parent must be empty");
        }
        write_control(root / "cgroup.subtree_control", "+cpu +memory\n");
        return root;
    }
    throw std::runtime_error("start the manager in a delegated systemd user unit");
}

std::filesystem::path create_workload(const std::filesystem::path &root, Limits limits) {
    std::string path = (root / "workload-XXXXXX").string();
    if (mkdtemp(path.data()) == nullptr) {
        throw std::system_error(errno, std::generic_category(), "create workload cgroup");
    }
    try {
        // With a 100,000 us period, 100% is the equivalent of one logical CPU.
        const std::string quota = limits.cpu ? std::to_string(limits.cpu * 1000) : "max";
        write_control(std::filesystem::path(path) / "cpu.max", quota + " 100000\n");
        const std::string memory = limits.memory ? std::to_string(limits.memory * 1048576LL) : "max";
        write_control(std::filesystem::path(path) / "memory.max", memory + "\n");
        write_control(std::filesystem::path(path) / "cpu.weight",
                      std::to_string(static_cast<int>(limits.priority)) + "\n");
        return path;
    } catch (...) {
        rmdir(path.c_str());
        throw;
    }
}

} // namespace cgroups
