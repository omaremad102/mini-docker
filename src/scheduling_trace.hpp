#pragma once

#include <cstddef>
#include <cstdint>
#include <deque>
#include <optional>

#include <sys/types.h>

struct perf_event_mmap_page;

class SchedulingTrace {
public:
    struct Interval {
        std::uint64_t start_ns;
        std::uint64_t end_ns;
        unsigned cpu;
        std::optional<unsigned> migrated_from;
    };

    explicit SchedulingTrace(pid_t pid);
    ~SchedulingTrace();
    SchedulingTrace(const SchedulingTrace &) = delete;
    SchedulingTrace &operator=(const SchedulingTrace &) = delete;

    pid_t pid() const { return pid_; }
    bool active() const { return fd_ >= 0; }
    void poll();
    void stop();
    std::uint64_t elapsed_ns() const;
    const std::deque<Interval> &intervals() const { return intervals_; }
    std::uint64_t runtime_ns() const { return runtime_ns_; }
    std::uint64_t lost() const { return lost_; }
    unsigned gaps() const { return gaps_; }
    unsigned partial() const { return partial_ + static_cast<unsigned>(start_.has_value()); }
    unsigned trimmed() const { return trimmed_; }
    unsigned switch_ins() const { return switch_ins_; }
    unsigned switch_outs() const { return switch_outs_; }

private:
    struct Start {
        std::uint64_t relative_ns;
        unsigned cpu;
    };

    void release();
    void drain();
    void gap();
    void switch_event(bool switched_out, std::uint64_t stamp, unsigned cpu);

    pid_t pid_;
    int fd_ = -1;
    perf_event_mmap_page *ring_ = nullptr;
    std::size_t mapping_size_ = 0;
    std::uint64_t origin_ns_ = 0;
    std::uint64_t duration_ns_ = 0;
    std::uint64_t runtime_ns_ = 0;
    std::uint64_t lost_ = 0;
    unsigned gaps_ = 0;
    unsigned partial_ = 0;
    unsigned trimmed_ = 0;
    unsigned switch_ins_ = 0;
    unsigned switch_outs_ = 0;
    std::optional<Start> start_;
    std::optional<unsigned> previous_cpu_;
    std::deque<Interval> intervals_;
};
