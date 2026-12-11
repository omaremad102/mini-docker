#pragma once

#include <optional>
#include <string>
#include <vector>

#include <sys/types.h>

namespace proc_info {

struct Stat {
    char state;
    pid_t ppid;
    unsigned long long cpu_ticks;
    long priority;
    long nice;
    long threads;
    std::optional<int> last_cpu;
    std::optional<int> policy;
};

struct Status {
    std::optional<unsigned long long> rss_kib;
    std::optional<unsigned long long> virtual_kib;
    std::optional<unsigned long long> voluntary_switches;
    std::optional<unsigned long long> nonvoluntary_switches;
};

struct SchedulerStats {
    std::optional<unsigned long long> thread_runtime_ns;
    std::optional<unsigned long long> thread_switches;
};

struct Descriptor {
    int number;
    std::optional<std::string> target;
};

struct Descriptors {
    std::vector<Descriptor> entries;
    bool truncated = false;
};

std::optional<Stat> read_stat(pid_t pid, bool include_scheduling = false);
Status read_status(pid_t pid);
SchedulerStats read_scheduler_stats(pid_t pid);
std::optional<Descriptors> read_descriptors(pid_t pid);
const char *state_description(char state);
const char *policy_name(int policy);

} // namespace proc_info
