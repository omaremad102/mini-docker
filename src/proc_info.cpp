#include "proc_info.hpp"

#include <algorithm>
#include <cerrno>
#include <charconv>
#include <fstream>
#include <memory>
#include <sstream>
#include <string_view>

#include <dirent.h>
#include <unistd.h>

namespace proc_info {
namespace {

std::string proc_path(pid_t pid, const char *leaf) {
    return "/proc/" + std::to_string(pid) + "/" + leaf;
}

} // namespace

std::optional<Stat> read_stat(pid_t pid, bool include_scheduling) {
    std::ifstream stat(proc_path(pid, "stat"));
    std::string record;
    if (!std::getline(stat, record, '\0')) {
        return std::nullopt;
    }
    // Field 2 (the command name) can contain spaces, newlines and parentheses.
    const auto command_end = record.rfind(')');
    if (command_end == std::string::npos) {
        return std::nullopt;
    }
    std::istringstream fields(record.substr(command_end + 1));
    Stat result{};
    if (!(fields >> result.state >> result.ppid) ||
        result.state == 'Z' || result.state == 'X' || result.state == 'x') {
        return std::nullopt;
    }
    std::string ignored;
    for (int field = 5; field <= 13; ++field) {
        fields >> ignored;
    }
    unsigned long long user_ticks;
    unsigned long long system_ticks;
    if (!(fields >> user_ticks >> system_ticks >> ignored >> ignored
                 >> result.priority >> result.nice >> result.threads)) {
        return std::nullopt;
    }
    result.cpu_ticks = user_ticks + system_ticks;
    if (include_scheduling) {
        for (int field = 21; field <= 38; ++field) {
            fields >> ignored;
        }
        int number;
        if (fields >> number) { // Field 39 is the last logical CPU.
            if (number >= 0) result.last_cpu = number;
        }
        if (fields >> ignored >> number) { // Fields 40 and 41 are RT priority and policy.
            result.policy = number;
        }
    }
    return result;
}

Status read_status(pid_t pid) {
    std::ifstream status(proc_path(pid, "status"));
    Status result;
    std::string line;
    while (std::getline(status, line)) {
        const auto colon = line.find(':');
        if (colon == std::string::npos) {
            continue;
        }
        const auto key = std::string_view(line).substr(0, colon);
        std::optional<unsigned long long> *destination = nullptr;
        if (key == "VmRSS") {
            destination = &result.rss_kib;
        } else if (key == "VmSize") {
            destination = &result.virtual_kib;
        } else if (key == "voluntary_ctxt_switches") {
            destination = &result.voluntary_switches;
        } else if (key == "nonvoluntary_ctxt_switches") {
            destination = &result.nonvoluntary_switches;
        }
        if (destination) {
            std::istringstream field(line.substr(colon + 1));
            unsigned long long value;
            if (field >> value) {
                *destination = value;
            }
        }
    }
    return result;
}

SchedulerStats read_scheduler_stats(pid_t pid) {
    SchedulerStats result;
    std::ifstream schedstat(proc_path(pid, "schedstat"));
    unsigned long long value;
    if (schedstat >> value) {
        result.thread_runtime_ns = value;
    }
    std::ifstream sched(proc_path(pid, "sched"));
    std::string line;
    while (std::getline(sched, line)) {
        const auto colon = line.find(':');
        if (colon == std::string::npos) continue;
        std::istringstream key(line.substr(0, colon));
        std::string name;
        if (key >> name && name == "nr_switches") {
            std::istringstream field(line.substr(colon + 1));
            if (field >> value) result.thread_switches = value;
            break;
        }
    }
    return result;
}

std::optional<Descriptors> read_descriptors(pid_t pid) {
    constexpr std::size_t max_descriptors = 32;
    std::unique_ptr<DIR, int (*)(DIR *)> directory(opendir(proc_path(pid, "fd").c_str()), closedir);
    if (!directory) {
        return std::nullopt;
    }
    Descriptors result;
    for (;;) {
        errno = 0;
        const auto *entry = readdir(directory.get());
        if (!entry) {
            if (errno != 0) {
                return std::nullopt;
            }
            break;
        }
        const std::string_view name(entry->d_name);
        int number;
        const auto parsed = std::from_chars(name.begin(), name.end(), number);
        if (parsed.ec != std::errc{} || parsed.ptr != name.end() || number < 0) {
            continue;
        }
        if (result.entries.size() == max_descriptors) {
            result.truncated = true;
            break;
        }
        Descriptor descriptor{number, std::nullopt};
        // Read the symlink text only. The target may be missing or inaccessible.
        char target[4096];
        const auto length = readlinkat(dirfd(directory.get()), entry->d_name, target, sizeof(target));
        if (length >= 0 && static_cast<std::size_t>(length) < sizeof(target)) {
            descriptor.target.emplace(target, length);
        }
        result.entries.push_back(std::move(descriptor));
    }
    std::sort(result.entries.begin(), result.entries.end(), [](const auto &left, const auto &right) {
        return left.number < right.number;
    });
    return result;
}

const char *state_description(char state) {
    switch (state) {
    case 'R': return "Running or runnable";
    case 'S': return "Interruptible sleep";
    case 'D': return "Uninterruptible sleep";
    case 'T': return "Stopped";
    case 't': return "Tracing stop";
    case 'I': return "Idle";
    case 'P': return "Parked";
    case 'K': return "Wakekill";
    case 'W': return "Waking or paging";
    default: return "Unknown Linux state";
    }
}

const char *policy_name(int policy) {
    switch (policy) {
    case 0: return "SCHED_OTHER";
    case 1: return "SCHED_FIFO";
    case 2: return "SCHED_RR";
    case 3: return "SCHED_BATCH";
    case 5: return "SCHED_IDLE";
    case 6: return "SCHED_DEADLINE";
    case 7: return "SCHED_EXT";
    default: return "Unknown policy";
    }
}

} // namespace proc_info
