#include "cgroups.hpp"
#include "proc_info.hpp"
#include "scheduling_trace.hpp"

#include <algorithm>
#include <cerrno>
#include <chrono>
#include <csignal>
#include <cstring>
#include <filesystem>
#include <iomanip>
#include <iostream>
#include <map>
#include <optional>
#include <sstream>
#include <stdexcept>
#include <string>
#include <system_error>
#include <thread>
#include <vector>

#include <fcntl.h>
#include <poll.h>
#include <sys/file.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/un.h>
#include <sys/wait.h>
#include <unistd.h>

extern char **environ;

namespace {

constexpr std::size_t max_request_size = 1024 * 1024;

class FileDescriptor {
public:
    explicit FileDescriptor(int fd) : fd_(fd) {}
    ~FileDescriptor() { close(); }
    FileDescriptor(const FileDescriptor &) = delete;
    FileDescriptor &operator=(const FileDescriptor &) = delete;

    int get() const { return fd_; }
    void reset(int fd) {
        close();
        fd_ = fd;
    }
    void close() {
        if (fd_ >= 0) {
            ::close(fd_);
            fd_ = -1;
        }
    }

private:
    int fd_;
};

[[noreturn]] void system_error(const std::string &operation) {
    throw std::system_error(errno, std::generic_category(), operation);
}

int checked(int result, const std::string &operation) {
    if (result == -1) {
        system_error(operation);
    }
    return result;
}

std::string receive(int socket, std::size_t limit = std::string::npos) {
    std::string message;
    char buffer[4096];
    for (;;) {
        const ssize_t count = recv(socket, buffer, sizeof(buffer), 0);
        if (count == 0) {
            return message;
        }
        if (count == -1 && errno == EINTR) {
            continue;
        }
        if (count == -1) {
            system_error("read from Unix socket");
        }
        if (static_cast<std::size_t>(count) > limit - message.size()) {
            throw std::runtime_error("request is too large");
        }
        message.append(buffer, count);
    }
}

void send_all(int socket, const std::string &message) {
    std::size_t sent = 0;
    while (sent < message.size()) {
        const ssize_t count = send(socket, message.data() + sent,
                                   message.size() - sent, MSG_NOSIGNAL);
        if (count == -1 && errno == EINTR) {
            continue;
        }
        if (count == -1) {
            system_error("write to Unix socket");
        }
        sent += count;
    }
}

using Clock = std::chrono::steady_clock;

struct CpuSample {
    unsigned long long ticks;
    Clock::time_point time;
};

struct Process {
    pid_t pid;
    std::string instance;
    std::optional<CpuSample> previous_cpu;
    std::optional<double> cpu_percent;
    cgroups::Limits limits;
    std::filesystem::path group;
};

using Processes = std::map<std::string, Process>;

struct Manager {
    std::filesystem::path delegated_root;
    Processes processes;
    std::vector<std::filesystem::path> pending_groups;
    std::optional<SchedulingTrace> trace;
};

void sample_cpu(Processes &processes, long ticks_per_second) {
    if (ticks_per_second <= 0) {
        return;
    }
    for (auto &[name, process] : processes) {
        const auto &previous = process.previous_cpu;
        if (previous && Clock::now() - previous->time < std::chrono::seconds(1)) {
            continue;
        }
        const auto stat = proc_info::read_stat(process.pid);
        const auto now = Clock::now();
        process.cpu_percent.reset();
        if (!stat) {
            process.previous_cpu.reset();
            continue;
        }
        if (previous && stat->cpu_ticks >= previous->ticks) {
            const double elapsed = std::chrono::duration<double>(now - previous->time).count();
            const double cpu_seconds = static_cast<double>(stat->cpu_ticks - previous->ticks) /
                                       ticks_per_second;
            process.cpu_percent = 100.0 * cpu_seconds / elapsed;
        }
        process.previous_cpu = CpuSample{stat->cpu_ticks, now};
    }
}

std::filesystem::path process_group(const Manager &manager, const Process &process) {
    if (!process.group.empty()) return process.group;
    if (!manager.delegated_root.empty()) return manager.delegated_root / "manager";
    return {};
}

std::optional<int> process_weight(const Manager &manager, const Process &process) {
    return cgroups::read_cpu_weight(process_group(manager, process), process.pid);
}

enum class ProcessColumns { basic, limits, resources };

std::optional<ProcessColumns> table_columns(const std::string &command) {
    if (command == "ps" || command == "stats") return ProcessColumns::basic;
    if (command == "ps-limits") return ProcessColumns::limits;
    if (command == "ps-resources") return ProcessColumns::resources;
    return std::nullopt;
}

std::string process_table(const Manager &manager, ProcessColumns columns) {
    const auto &processes = manager.processes;
    int name_width = 12;
    for (const auto &[name, process] : processes) {
        name_width = std::max(name_width, static_cast<int>(name.size()) + 2);
    }

    std::ostringstream output;
    output << std::left << std::setw(name_width) << "NAME" << std::setw(10) << "PID"
           << std::setw(11) << "STATUS" << std::setw(10) << "CPU" << "RAM";
    if (columns != ProcessColumns::basic) {
        output << "       CPU_LIMIT  RAM_LIMIT";
    }
    if (columns == ProcessColumns::resources) {
        output << "  CPU_PRIORITY  CPU_WEIGHT";
    }
    output << '\n';
    for (const auto &[name, process] : processes) {
        const auto stat = proc_info::read_stat(process.pid);
        if (!stat) {
            continue;
        }
        std::ostringstream cpu;
        if (process.cpu_percent) {
            cpu << std::fixed << std::setprecision(1) << *process.cpu_percent << '%';
        } else {
            cpu << "N/A";
        }
        output << std::setw(name_width) << name << std::setw(10) << process.pid
               << std::setw(11) << (stat->state == 'T' ? "Paused" : "Running")
               << std::setw(10) << cpu.str();
        const auto ram = proc_info::read_status(process.pid).rss_kib;
        if (ram) {
            output << std::fixed << std::setprecision(1) << *ram / 1024.0 << " MB";
        } else {
            output << "N/A";
        }
        if (columns != ProcessColumns::basic) {
            output << '\t' << process.limits.cpu << '\t' << process.limits.memory;
        }
        if (columns == ProcessColumns::resources) {
            const auto weight = process_weight(manager, process);
            output << '\t' << cgroups::cpu_priority_name(process.limits.priority)
                   << '\t' << (weight ? std::to_string(*weight) : "N/A");
        }
        output << '\n';
    }
    return output.str();
}

pid_t wait_for(pid_t pid, int options) {
    pid_t result;
    do {
        result = waitpid(pid, nullptr, options);
    } while (result == -1 && errno == EINTR);
    return result;
}

bool remove_group(const std::filesystem::path &group) {
    return rmdir(group.c_str()) == 0 || errno == ENOENT;
}

Processes::iterator forget_process(Manager &manager, Processes::iterator process) {
    if (manager.trace && manager.trace->pid() == process->second.pid) {
        manager.trace.reset();
    }
    auto &group = process->second.group;
    if (!group.empty() && !remove_group(group)) {
        // A descendant can outlive its parent. Retry once the group is empty.
        manager.pending_groups.push_back(std::move(group));
    }
    return manager.processes.erase(process);
}

void reap_children(Manager &manager) {
    auto &processes = manager.processes;
    for (auto process = processes.begin(); process != processes.end();) {
        const pid_t result = wait_for(process->second.pid, WNOHANG);
        if (result > 0 || (result == -1 && errno == ECHILD)) {
            process = forget_process(manager, process);
        } else {
            ++process;
        }
    }
    auto &groups = manager.pending_groups;
    groups.erase(std::remove_if(groups.begin(), groups.end(), remove_group), groups.end());
}

struct LaunchError {
    int number;
    bool joining_group;
};

void validate_name(const std::string &name) {
    if (name.empty() || name.find_first_not_of(
            "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-") !=
            std::string::npos) {
        throw std::runtime_error("names may contain letters, digits, dots, underscores and hyphens");
    }
}

bool pause_or_resume(const std::string &command) {
    return command == "pause" || command == "resume";
}

bool named_process_command(const std::string &command) {
    return command == "stop" || pause_or_resume(command) || command == "inspect" || command == "sched";
}

// The write end closes automatically when exec succeeds. A failed launch
// writes errno before exiting so that run can report the error to the caller.
[[noreturn]] void launch_child(int error_pipe, const char *directory,
                              char **arguments, char **environment, bool direct, int group_fd) {
    bool joining_failed = false;
    if (group_fd >= 0) {
        ssize_t count;
        do {
            // Zero means the calling process. Join before any workload code runs.
            count = write(group_fd, "0\n", 2);
        } while (count == -1 && errno == EINTR);
        joining_failed = count != 2;
        if (count >= 0 && joining_failed) {
            errno = EIO;
        }
    }
    if (!joining_failed && chdir(directory) == 0) {
        if (direct) {
            execve(arguments[0], arguments, environment);
        } else {
            environ = environment;
            execvp(arguments[0], arguments);
        }
    }
    const LaunchError error{errno, joining_failed};
    ssize_t written;
    do {
        written = write(error_pipe, &error, sizeof(error));
    } while (written == -1 && errno == EINTR);
    _exit(127);
}

bool limited_request(const std::string &command) {
    return command == "run-limited" || command == "run-direct-limited";
}

bool weighted_request(const std::string &command) {
    return command == "run-weighted" || command == "run-direct-weighted";
}

std::string run_process(Manager &manager, std::vector<std::string> &fields) {
    // A run request carries the name and working directory, then the caller's
    // environment, an empty separator, and the command with its arguments.
    const bool weighted = weighted_request(fields[0]);
    const bool with_resources = weighted || limited_request(fields[0]);
    const int directory_index = weighted ? 5 : with_resources ? 4 : 2;
    if (fields.size() < static_cast<std::size_t>(directory_index + 3)) {
        throw std::runtime_error("invalid run request");
    }
    cgroups::Limits limits = with_resources ?
        cgroups::Limits{cgroups::cpu_limit(fields[2]), cgroups::memory_limit(fields[3])} :
        cgroups::Limits{};
    if (weighted) {
        limits.priority = cgroups::parse_cpu_priority(fields[4]);
    }
    if (limits.priority != cgroups::CpuPriority::normal && manager.delegated_root.empty()) {
        throw std::runtime_error("CPU priority requires a delegated manager. Run ./start.sh.");
    }
    if (limits.enabled() && manager.delegated_root.empty()) {
        throw std::runtime_error("resource limits require a delegated manager. See README.md.");
    }
    const auto separator = std::find(fields.begin() + directory_index + 1, fields.end(), "");
    if (separator == fields.end() || separator + 1 == fields.end() ||
        (separator + 1)->empty()) {
        throw std::runtime_error("missing executable");
    }
    const bool direct = fields[0] == "run-direct" || fields[0] == "run-direct-limited" ||
                        fields[0] == "run-direct-weighted";
    if (direct && (separator + 1)->front() != '/') {
        throw std::runtime_error("direct launch requires an absolute executable path");
    }
    const std::string &name = fields[1];
    validate_name(name);
    auto &processes = manager.processes;
    if (processes.count(name) != 0) {
        throw std::runtime_error("process name already exists: " + name);
    }

    std::vector<char *> environment;
    for (auto field = fields.begin() + directory_index + 1; field != separator; ++field) {
        environment.push_back(field->data());
    }
    environment.push_back(nullptr);
    std::vector<char *> arguments;
    for (auto field = separator + 1; field != fields.end(); ++field) {
        arguments.push_back(field->data());
    }
    arguments.push_back(nullptr);

    int pipe_ends[2];
    checked(pipe2(pipe_ends, O_CLOEXEC), "create launch pipe");
    FileDescriptor read_end(pipe_ends[0]);
    FileDescriptor write_end(pipe_ends[1]);

    auto process = processes.emplace(name, Process{}).first;
    process->second.instance = std::to_string(
        std::chrono::duration_cast<std::chrono::nanoseconds>(Clock::now().time_since_epoch()).count());
    process->second.limits = limits;
    FileDescriptor group_fd(-1);
    try {
        if (limits.needs_workload_group()) {
            process->second.group = cgroups::create_workload(manager.delegated_root, limits);
            group_fd.reset(checked(open((process->second.group / "cgroup.procs").c_str(),
                                        O_WRONLY | O_CLOEXEC), "open workload cgroup"));
        }
    } catch (...) {
        forget_process(manager, process);
        throw;
    }
    const pid_t pid = fork();
    if (pid == -1) {
        const int error = errno;
        forget_process(manager, process);
        throw std::system_error(error, std::generic_category(), "fork managed process");
    }
    if (pid == 0) {
        read_end.close();
        launch_child(write_end.get(), fields[directory_index].c_str(), arguments.data(),
                     environment.data(), direct, group_fd.get());
    }

    process->second.pid = pid;
    write_end.close();
    LaunchError error{};
    ssize_t count;
    do {
        count = read(read_end.get(), &error, sizeof(error));
    } while (count == -1 && errno == EINTR);
    if (count != 0) {
        if (count == -1) {
            system_error("read launch result");
        }
        wait_for(pid, 0);
        forget_process(manager, process);
        if (count != sizeof(error)) {
            throw std::runtime_error("incomplete launch result");
        }
        throw std::system_error(error.number, std::generic_category(), error.joining_group ?
                                "join workload cgroup" : "launch " + std::string(arguments[0]));
    }
    return "Started " + name + " (PID " + std::to_string(pid) + ")\n";
}

Processes::iterator find_process(Processes &processes, const std::string &name,
                                 const std::string *expected_pid) {
    const auto process = processes.find(name);
    if (process == processes.end()) {
        throw std::runtime_error("no running process named " + name);
    }

    // Only the manager reaps its children. Until waitpid reaps this child,
    // Linux cannot recycle its PID for an unrelated process.
    const pid_t pid = process->second.pid;
    if (expected_pid && *expected_pid != std::to_string(pid)) {
        throw std::runtime_error("process changed: " + name + ". Wait for the list to refresh.");
    }
    return process;
}

void write_descriptor_target(std::ostream &output, const std::string &target) {
    constexpr char hex[] = "0123456789ABCDEF";
    if (target == "N/A") {
        output << "%4E/A";
        return;
    }
    for (unsigned char byte : target) {
        // Percent escapes protect the tab-delimited record and the terminal.
        if (byte <= 0x20 || byte >= 0x7f || byte == '%') {
            output << '%' << hex[byte / 16] << hex[byte % 16];
        } else {
            output << static_cast<char>(byte);
        }
    }
}

void confirm_process_alive(Manager &manager, Processes::iterator entry) {
    const auto waited = wait_for(entry->second.pid, WNOHANG);
    if (waited > 0 || (waited == -1 && errno == ECHILD)) {
        const std::string name = entry->first;
        forget_process(manager, entry);
        throw std::runtime_error("process exited: " + name);
    }
    checked(waited, "check inspected process");
}

template <typename T>
void write_field(std::ostream &output, const char *key, const std::optional<T> &value) {
    output << key << '\t';
    if (value) {
        output << *value;
    } else {
        output << "N/A";
    }
    output << '\n';
}

void write_identity(std::ostream &output, const std::string &name, pid_t pid,
                    const std::optional<proc_info::Stat> &stat) {
    output << "name\t" << name << "\npid\t" << pid
           << "\nstate\t" << (stat ? std::string(1, stat->state) : "N/A")
           << "\nstate_description\t" << (stat ? proc_info::state_description(stat->state) : "N/A")
           << '\n';
}

std::string inspect_process(Manager &manager, const std::string &name,
                            const std::string *expected_pid) {
    validate_name(name);
    const auto entry = find_process(manager.processes, name, expected_pid);
    const auto &process = entry->second;
    const auto stat = proc_info::read_stat(process.pid);
    const auto status = proc_info::read_status(process.pid);
    const auto descriptors = proc_info::read_descriptors(process.pid);
    confirm_process_alive(manager, entry);

    std::ostringstream output;
    write_identity(output, name, process.pid, stat);
    output << "cpu_limit\t" << process.limits.cpu << "\nmemory_limit\t" << process.limits.memory
           << "\ncpu_priority\t" << cgroups::cpu_priority_name(process.limits.priority)
           << '\n';
    write_field(output, "ppid", stat ? std::optional{stat->ppid} : std::nullopt);
    write_field(output, "priority", stat ? std::optional{stat->priority} : std::nullopt);
    write_field(output, "nice", stat ? std::optional{stat->nice} : std::nullopt);
    write_field(output, "threads", stat ? std::optional{stat->threads} : std::nullopt);
    write_field(output, "rss_kib", status.rss_kib);
    write_field(output, "virtual_kib", status.virtual_kib);
    write_field(output, "voluntary_switches", status.voluntary_switches);
    write_field(output, "nonvoluntary_switches", status.nonvoluntary_switches);
    output << std::fixed << std::setprecision(1);
    write_field(output, "cpu_percent", process.cpu_percent);
    write_field(output, "cpu_weight", process_weight(manager, process));
    write_field(output, "fds_truncated", descriptors ? std::optional{descriptors->truncated} : std::nullopt);
    if (descriptors) {
        for (const auto &descriptor : descriptors->entries) {
            output << "fd\t" << descriptor.number << '\t';
            if (descriptor.target) {
                write_descriptor_target(output, *descriptor.target);
            } else {
                output << "N/A";
            }
            output << '\n';
        }
    }
    return output.str();
}

void verify_instance(const Process &process, const std::string &name, const std::string &instance) {
    if (process.instance != instance) {
        throw std::runtime_error("process changed: " + name + ". Select the process again.");
    }
}

std::string process_schedule(Manager &manager, const std::string &name,
                             const std::string *expected_pid, const std::string *instance) {
    validate_name(name);
    const auto entry = find_process(manager.processes, name, expected_pid);
    const auto &process = entry->second;
    if (instance) verify_instance(process, name, *instance);
    const auto stat = proc_info::read_stat(process.pid, true);
    const auto status = proc_info::read_status(process.pid);
    const auto scheduler = proc_info::read_scheduler_stats(process.pid);
    const auto group = cgroups::read_cpu_stats(process_group(manager, process), process.pid);
    confirm_process_alive(manager, entry);

    static const long ticks_per_second = sysconf(_SC_CLK_TCK);
    const auto policy = stat ? stat->policy : std::nullopt;
    std::ostringstream output;
    write_identity(output, name, process.pid, stat);
    output << "instance\t" << process.instance << '\n';
    output << std::fixed << std::setprecision(6);
    write_field(output, "cpu_seconds", stat && ticks_per_second > 0
        ? std::optional{static_cast<double>(stat->cpu_ticks) / ticks_per_second} : std::nullopt);
    write_field(output, "cpu_percent", process.cpu_percent);
    write_field(output, "priority", stat ? std::optional{stat->priority} : std::nullopt);
    write_field(output, "nice", stat ? std::optional{stat->nice} : std::nullopt);
    write_field(output, "last_cpu", stat ? stat->last_cpu : std::nullopt);
    write_field(output, "policy", policy);
    write_field(output, "policy_name", policy ? std::optional{proc_info::policy_name(*policy)} : std::nullopt);
    write_field(output, "voluntary_switches", status.voluntary_switches);
    write_field(output, "nonvoluntary_switches", status.nonvoluntary_switches);
    write_field(output, "thread_runtime_ns", scheduler.thread_runtime_ns);
    write_field(output, "thread_switches", scheduler.thread_switches);
    write_field(output, "cgroup_scope", group
        ? std::optional{process.group.empty() ? "shared" : "workload"} : std::nullopt);
    if (group) {
        write_field(output, "cpu_weight", group->weight);
        write_field(output, "quota_us", group->quota_us);
        write_field(output, "period_us", group->period_us);
        write_field(output, "usage_us", group->usage_us);
        write_field(output, "periods", group->periods);
        write_field(output, "throttled_periods", group->throttled_periods);
        write_field(output, "throttled_us", group->throttled_us);
    }
    if (manager.trace && manager.trace->pid() == process.pid) {
        auto &trace = *manager.trace;
        trace.poll();
        output << "trace_active\t" << trace.active() << "\ntrace_elapsed_ns\t" << trace.elapsed_ns()
               << "\ntrace_runtime_ns\t" << trace.runtime_ns() << "\ntrace_lost\t" << trace.lost()
               << "\ntrace_gaps\t" << trace.gaps() << "\ntrace_partial\t" << trace.partial()
               << "\ntrace_trimmed\t" << trace.trimmed() << "\ntrace_switch_ins\t" << trace.switch_ins()
               << "\ntrace_switch_outs\t" << trace.switch_outs() << '\n';
        for (const auto &interval : trace.intervals()) {
            output << "interval\t" << interval.start_ns << '\t' << interval.end_ns << '\t'
                   << interval.cpu << '\t';
            if (interval.migrated_from) output << *interval.migrated_from;
            else output << "N/A";
            output << '\n';
        }
    }
    return output.str();
}

std::string control_trace(Manager &manager, const std::string &name, const std::string &pid,
                          const std::string &instance, const std::string &action) {
    validate_name(name);
    const auto entry = find_process(manager.processes, name, &pid);
    verify_instance(entry->second, name, instance);
    confirm_process_alive(manager, entry);
    const auto target = entry->second.pid;
    if (manager.trace) manager.trace->poll();
    if (action == "start") {
        if (manager.trace && manager.trace->active()) {
            throw std::runtime_error("recording already active");
        }
        manager.trace.emplace(target);
        return "Started scheduling recording\n";
    }
    if (action == "stop") {
        if (!manager.trace || manager.trace->pid() != target) {
            throw std::runtime_error("no recording for this process");
        }
        manager.trace->stop();
        return "Stopped scheduling recording\n";
    }
    throw std::runtime_error("invalid recording action");
}

std::string change_process_state(Manager &manager, const std::string &name,
                                 const std::string *expected_pid, bool pause) {
    validate_name(name);
    const auto process = find_process(manager.processes, name, expected_pid);
    const pid_t pid = process->second.pid;
    auto stat = proc_info::read_stat(pid);
    if (!stat) {
        throw std::runtime_error("cannot read state for process: " + name);
    }
    if ((stat->state == 'T') == pause) {
        throw std::runtime_error(pause ? "process is already paused: " + name
                                      : "process is not paused: " + name);
    }
    checked(kill(pid, pause ? SIGSTOP : SIGCONT), pause ? "send SIGSTOP" : "send SIGCONT");

    // Signal delivery can precede the state change. Confirm it before replying.
    const auto deadline = Clock::now() + std::chrono::seconds(1);
    do {
        stat = proc_info::read_stat(pid);
        if (!stat) {
            throw std::runtime_error("cannot read state for process: " + name);
        }
        if ((stat->state == 'T') == pause) {
            return (pause ? "Paused " : "Resumed ") + name + "\n";
        }
        std::this_thread::sleep_for(std::chrono::milliseconds(10));
    } while (Clock::now() < deadline);
    throw std::runtime_error("timed out waiting for process state to change: " + name);
}

std::string stop_process(Manager &manager, const std::string &name,
                         const std::string *expected_pid) {
    const auto process = find_process(manager.processes, name, expected_pid);
    const pid_t pid = process->second.pid;
    const auto stat = proc_info::read_stat(pid);
    if (kill(pid, SIGTERM) == -1 && errno != ESRCH) {
        system_error("send SIGTERM");
    }
    // A paused child needs to continue before it can handle SIGTERM.
    if (stat && stat->state == 'T' && kill(pid, SIGCONT) == -1 && errno != ESRCH) {
        system_error("send SIGCONT");
    }
    const auto deadline = std::chrono::steady_clock::now() + std::chrono::seconds(2);
    pid_t result;
    while ((result = wait_for(pid, WNOHANG)) == 0 &&
           std::chrono::steady_clock::now() < deadline) {
        std::this_thread::sleep_for(std::chrono::milliseconds(20));
    }
    if (result == 0) {
        if (kill(pid, SIGKILL) == -1 && errno != ESRCH) {
            system_error("send SIGKILL");
        }
        result = wait_for(pid, 0);
    }
    if (result == -1 && errno != ECHILD) {
        system_error("wait for stopped process");
    }
    forget_process(manager, process);
    return "Stopped " + name + "\n";
}

std::string handle_request(Manager &manager, const std::string &request) {
    std::vector<std::string> fields;
    std::size_t start = 0;
    while (start < request.size()) {
        const std::size_t end = request.find('\0', start);
        if (end == std::string::npos) {
            throw std::runtime_error("incomplete request");
        }
        fields.push_back(request.substr(start, end - start));
        start = end + 1;
    }
    if (!fields.empty() && (fields[0] == "run" || fields[0] == "run-direct" ||
                            limited_request(fields[0]) || weighted_request(fields[0]))) {
        return run_process(manager, fields);
    }
    if (fields.size() == 5 && fields[0] == "trace") {
        return control_trace(manager, fields[1], fields[2], fields[3], fields[4]);
    }
    if ((fields.size() == 2 || fields.size() == 3 || fields.size() == 4) && fields[0] == "sched") {
        return process_schedule(manager, fields[1], fields.size() >= 3 ? &fields[2] : nullptr,
                                fields.size() == 4 ? &fields[3] : nullptr);
    }
    if (fields.size() == 2 || fields.size() == 3) {
        const auto expected_pid = fields.size() == 3 ? &fields[2] : nullptr;
        if (fields[0] == "stop") {
            return stop_process(manager, fields[1], expected_pid);
        }
        if (pause_or_resume(fields[0])) {
            return change_process_state(manager, fields[1], expected_pid, fields[0] == "pause");
        }
        if (fields[0] == "inspect") {
            return inspect_process(manager, fields[1], expected_pid);
        }
    }
    if (fields.size() == 1) {
        if (const auto columns = table_columns(fields[0])) {
            return process_table(manager, *columns);
        }
    }
    if (fields.size() == 1 && fields[0] == "manager-status") {
        return manager.delegated_root.empty() ? "legacy\n" : "delegated\n";
    }
    throw std::runtime_error("invalid request");
}

void serve(int listener, const std::filesystem::path &root = {}) {
    Manager manager{root, {}, {}, {}};
    const long ticks_per_second = sysconf(_SC_CLK_TCK);
    for (;;) {
        reap_children(manager);
        if (manager.trace) manager.trace->poll();
        sample_cpu(manager.processes, ticks_per_second);
        pollfd event{listener, POLLIN, 0};
        const bool idle = manager.processes.empty() && manager.pending_groups.empty();
        const int ready = poll(&event, 1, idle ? -1 : 100);
        if (ready == 0 || (ready == -1 && errno == EINTR)) {
            continue;
        }
        checked(ready, "poll manager socket");
        FileDescriptor client(accept4(listener, nullptr, nullptr, SOCK_CLOEXEC));
        if (client.get() == -1 && (errno == EINTR || errno == ECONNABORTED)) {
            continue;
        }
        checked(client.get(), "accept connection");
        try {
            const timeval timeout{2, 0};
            checked(setsockopt(client.get(), SOL_SOCKET, SO_RCVTIMEO, &timeout,
                               sizeof(timeout)), "set socket read timeout");
            checked(setsockopt(client.get(), SOL_SOCKET, SO_SNDTIMEO, &timeout,
                               sizeof(timeout)), "set socket write timeout");
            std::string reply;
            try {
                const std::string request = receive(client.get(), max_request_size);
                reap_children(manager);
                reply = '0' + handle_request(manager, request);
            } catch (const std::exception &error) {
                reply = std::string("1") + error.what() + '\n';
            }
            send_all(client.get(), reply);
        } catch (const std::system_error &) {
            // A client can disconnect without affecting the managed children.
        }
    }
}

void bind_listener(int listener, const sockaddr_un &address) {
    checked(bind(listener, reinterpret_cast<const sockaddr *>(&address),
                 sizeof(address)), "bind manager socket");
    checked(listen(listener, 16), "listen on manager socket");
}

void start_manager(const sockaddr_un &address, FileDescriptor &lock) {
    FileDescriptor listener(checked(socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0),
                                    "create listener"));
    bind_listener(listener.get(), address);

    if (checked(fork(), "fork manager") == 0) {
        lock.close();
        try {
            checked(setsid(), "detach manager");
            checked(chdir("/"), "change manager directory");
            if (signal(SIGCHLD, SIG_DFL) == SIG_ERR) {
                system_error("reset SIGCHLD");
            }
            FileDescriptor null(checked(open("/dev/null", O_RDWR | O_CLOEXEC),
                                        "open /dev/null"));
            for (int fd : {STDIN_FILENO, STDOUT_FILENO, STDERR_FILENO}) {
                checked(dup2(null.get(), fd), "redirect manager output");
            }
            null.close();
            serve(listener.get());
        } catch (const std::exception &) {
            _exit(1);
        }
    }
}

std::filesystem::path runtime_directory() {
    const auto directory = std::filesystem::temp_directory_path() /
                           ("minidocker-" + std::to_string(geteuid()));
    if (mkdir(directory.c_str(), 0700) == -1 && errno != EEXIST) {
        system_error("create manager directory");
    }
    struct stat info{};
    checked(lstat(directory.c_str(), &info), "check manager directory");
    if (!S_ISDIR(info.st_mode) || info.st_uid != geteuid() || (info.st_mode & 077) != 0) {
        throw std::runtime_error("manager directory must be private and owned by the current user");
    }
    return directory;
}

sockaddr_un manager_address(const std::filesystem::path &directory) {
    const std::string path = (directory / "manager.sock").string();
    sockaddr_un address{};
    address.sun_family = AF_UNIX;
    if (path.size() >= sizeof(address.sun_path)) {
        throw std::runtime_error("manager socket path is too long");
    }
    std::memcpy(address.sun_path, path.c_str(), path.size() + 1);
    return address;
}

// The legacy and systemd managers use the same startup lock and socket.
FileDescriptor lock_startup(const std::filesystem::path &directory) {
    const int fd = checked(open((directory / "startup.lock").c_str(),
                                O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600),
                           "open manager lock");
    if (flock(fd, LOCK_EX) == -1) {
        const int error = errno;
        close(fd);
        throw std::system_error(error, std::generic_category(), "lock manager startup");
    }
    return FileDescriptor(fd);
}

bool connect_existing(int client, const sockaddr_un &address) {
    const auto *socket_address = reinterpret_cast<const sockaddr *>(&address);
    if (connect(client, socket_address, sizeof(address)) == 0) {
        return true;
    }
    if (errno == ENOENT) {
        return false;
    }
    if (errno != ECONNREFUSED) {
        system_error("connect to manager");
    }
    struct stat info{};
    checked(lstat(address.sun_path, &info), "check stale manager socket");
    if (!S_ISSOCK(info.st_mode)) {
        throw std::runtime_error("manager socket path is occupied");
    }
    checked(unlink(address.sun_path), "remove stale manager socket");
    return false;
}

void serve_delegated(const std::string &unit) {
    const auto directory = runtime_directory();
    const auto address = manager_address(directory);
    auto lock = lock_startup(directory);
    FileDescriptor probe(checked(socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0),
                                 "create client socket"));
    if (connect_existing(probe.get(), address)) {
        throw std::runtime_error("a Mini Docker manager is already running");
    }
    probe.close();
    const auto root = cgroups::delegated_root(unit);
    FileDescriptor listener(checked(socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0),
                                    "create listener"));
    bind_listener(listener.get(), address);
    lock.close();
    serve(listener.get(), root);
}

int request_manager(const std::vector<std::string> &fields) {
    std::string request;
    for (const auto &field : fields) {
        request += field + '\0';
    }
    if (request.size() > max_request_size) {
        throw std::runtime_error("request is too large");
    }

    const auto directory = runtime_directory();
    const auto address = manager_address(directory);
    auto lock = lock_startup(directory);
    FileDescriptor client(checked(socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0),
                                  "create client socket"));
    if (!connect_existing(client.get(), address)) {
        if (const auto columns = table_columns(fields[0])) {
            std::cout << process_table({}, *columns);
            return 0;
        }
        if (named_process_command(fields[0]) || fields[0] == "trace") {
            throw std::runtime_error("no running process named " + fields[1]);
        }
        if (fields[0] == "manager-status") {
            std::cout << "absent\n";
            return 0;
        }
        if (limited_request(fields[0])) {
            throw std::runtime_error("resource limits require a delegated manager. Run ./start.sh.");
        }
        if (weighted_request(fields[0])) {
            throw std::runtime_error("CPU priority requires a delegated manager. Run ./start.sh.");
        }
        client.close();
        start_manager(address, lock);
        client.reset(checked(socket(AF_UNIX, SOCK_STREAM | SOCK_CLOEXEC, 0),
                             "create client socket"));
        checked(connect(client.get(), reinterpret_cast<const sockaddr *>(&address),
                        sizeof(address)), "connect to new manager");
    }
    lock.close();

    send_all(client.get(), request);
    checked(shutdown(client.get(), SHUT_WR), "finish sending request");
    const std::string reply = receive(client.get());
    if (reply.empty()) {
        throw std::runtime_error("manager disconnected before replying");
    }
    if (reply.front() == '0') {
        std::cout << reply.substr(1);
        return 0;
    }
    if (fields[0] == "stats" && reply == "1invalid request\n") {
        throw std::runtime_error("the active manager predates stats");
    }
    if (reply == "1invalid request\n") {
        if (fields[0] == "manager-status") {
            std::cout << "legacy\n";
            return 0;
        }
        if (fields[0] == "ps-limits") {
            return request_manager({"ps"});
        }
        if (fields[0] == "ps-resources") {
            return request_manager({"ps-limits"});
        }
        if (limited_request(fields[0])) {
            throw std::runtime_error("resource limits require a delegated manager. See README.md.");
        }
        if (weighted_request(fields[0])) {
            throw std::runtime_error("the active manager predates CPU priority. See README.md.");
        }
        if (pause_or_resume(fields[0])) {
            throw std::runtime_error("the active manager predates pause and resume. See README.md.");
        }
        if (fields[0] == "inspect") {
            throw std::runtime_error("the active manager predates inspection. See README.md.");
        }
        if (fields[0] == "sched" || fields[0] == "trace") {
            throw std::runtime_error("the active manager predates scheduling monitoring. See README.md.");
        }
    }
    std::cerr << "minidocker: " << reply.substr(1);
    return 1;
}

int live_stats() {
    const bool terminal = isatty(STDOUT_FILENO) != 0;
    for (;;) {
        const auto next_refresh = Clock::now() + std::chrono::seconds(1);
        if (terminal) {
            std::cout << "\033[H\033[2J";
        }
        const int result = request_manager({"stats"});
        if (result != 0) {
            return result;
        }
        if (!terminal) {
            std::cout << '\n';
        }
        std::cout << std::flush;
        std::this_thread::sleep_until(next_refresh);
    }
}

int submit_run(int argc, char **argv) {
    bool direct = false;
    cgroups::Limits limits;
    int index = 4;
    for (; index < argc && std::string(argv[index]) != "--"; ++index) {
        const std::string option = argv[index];
        if (option == "--direct") {
            direct = true;
        } else if (option == "--cpu" && index + 1 < argc) {
            limits.cpu = cgroups::cpu_limit(argv[++index]);
        } else if (option == "--memory" && index + 1 < argc) {
            limits.memory = cgroups::memory_limit(argv[++index]);
        } else if (option == "--cpu-priority" && index + 1 < argc) {
            limits.priority = cgroups::parse_cpu_priority(argv[++index]);
        } else {
            throw std::runtime_error("invalid run option (see minidocker --help)");
        }
    }
    if (index + 1 >= argc) {
        throw std::runtime_error("expected -- followed by the executable");
    }
    std::string command = direct ? "run-direct" : "run";
    const bool weighted = limits.priority != cgroups::CpuPriority::normal;
    if (weighted) {
        command += "-weighted";
    } else if (limits.enabled()) {
        command += "-limited";
    }
    std::vector<std::string> fields{command, argv[3]};
    if (limits.needs_workload_group()) {
        fields.push_back(std::to_string(limits.cpu));
        fields.push_back(std::to_string(limits.memory));
    }
    if (weighted) {
        fields.emplace_back(cgroups::cpu_priority_name(limits.priority));
    }
    fields.push_back(std::filesystem::current_path().string());
    for (char **entry = environ; *entry != nullptr; ++entry) {
        fields.emplace_back(*entry);
    }
    fields.emplace_back();
    fields.insert(fields.end(), argv + index + 1, argv + argc);
    return request_manager(fields);
}

void help() {
    std::cout << "Usage:\n"
              << "  minidocker run --name NAME [--direct] [--cpu PERCENT] [--memory MIB]\n"
              << "      [--cpu-priority low|normal|high] -- COMMAND [ARG ...]\n"
              << "  minidocker ps [--limits|--resources]\n"
              << "  minidocker stats\n"
              << "  minidocker pause NAME [PID]\n"
              << "  minidocker resume NAME [PID]\n"
              << "  minidocker inspect NAME [PID]\n"
              << "  minidocker sched NAME [PID [INSTANCE]]\n"
              << "  minidocker trace NAME PID INSTANCE start|stop\n"
              << "  minidocker stop NAME [PID]\n"
              << "  minidocker --help\n";
}

} // namespace

int main(int argc, char **argv) {
    try {
        const std::string command = argc > 1 ? argv[1] : "--help";
        if (command == "--help" && argc <= 2) {
            help();
            return 0;
        }
        if ((command == "ps" && argc == 2) ||
            (named_process_command(command) && (argc == 3 || argc == 4))) {
            if (command != "ps" && command != "stop") {
                validate_name(argv[2]);
            }
            std::vector<std::string> fields(argv + 1, argv + argc);
            return request_manager(fields);
        }
        if (command == "stats" && argc == 2) {
            return live_stats();
        }
        if ((command == "trace" && argc == 6) || (command == "sched" && argc == 5)) {
            validate_name(argv[2]);
            return request_manager(std::vector<std::string>(argv + 1, argv + argc));
        }
        if (command == "ps" && argc == 3) {
            const std::string option(argv[2]);
            if (option == "--limits") return request_manager({"ps-limits"});
            if (option == "--resources") return request_manager({"ps-resources"});
        }
        if (command == "manager-status" && argc == 2) {
            return request_manager({"manager-status"});
        }
        if (command == "serve-delegated" && argc == 3) {
            serve_delegated(argv[2]);
            return 0;
        }
        if (command == "run" && argc >= 6 && std::string(argv[2]) == "--name") {
            return submit_run(argc, argv);
        }
        throw std::runtime_error("invalid arguments (see minidocker --help)");
    } catch (const std::exception &error) {
        std::cerr << "minidocker: " << error.what() << '\n';
        return 1;
    }
}
