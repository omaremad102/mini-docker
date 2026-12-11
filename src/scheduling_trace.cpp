#include "scheduling_trace.hpp"

#include <algorithm>
#include <cerrno>
#include <cstring>
#include <system_error>

#include <linux/perf_event.h>
#include <sys/ioctl.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>

namespace {

constexpr std::uint64_t duration_limit_ns = 10'000'000'000;
constexpr std::size_t interval_limit = 128;

std::uint64_t monotonic_ns() {
    timespec now{};
    clock_gettime(CLOCK_MONOTONIC, &now);
    return static_cast<std::uint64_t>(now.tv_sec) * 1'000'000'000 + now.tv_nsec;
}

struct SwitchSample {
    std::uint32_t pid;
    std::uint32_t tid;
    std::uint64_t time;
    std::uint32_t cpu;
    std::uint32_t reserved;
};

} // namespace

SchedulingTrace::SchedulingTrace(pid_t pid) : pid_(pid) {
    perf_event_attr event{};
    event.size = sizeof(event);
    event.type = PERF_TYPE_SOFTWARE;
    event.config = PERF_COUNT_SW_DUMMY;
    event.disabled = 1;
    event.context_switch = 1;
    event.exclude_kernel = 1;
    event.exclude_hv = 1;
    event.sample_id_all = 1;
    event.sample_type = PERF_SAMPLE_TID | PERF_SAMPLE_TIME | PERF_SAMPLE_CPU;
    event.use_clockid = 1;
    event.clockid = CLOCK_MONOTONIC;
    fd_ = syscall(SYS_perf_event_open, &event, pid, -1, -1, PERF_FLAG_FD_CLOEXEC);
    if (fd_ < 0) {
        throw std::system_error(errno, std::generic_category(), "open per-task perf switch events");
    }

    const long page = sysconf(_SC_PAGESIZE);
    mapping_size_ = page > 0 ? static_cast<std::size_t>(page) * 9 : 0;
    void *mapping = mmap(nullptr, mapping_size_, PROT_READ | PROT_WRITE, MAP_SHARED, fd_, 0);
    if (mapping == MAP_FAILED) {
        const int error = errno;
        release();
        throw std::system_error(error, std::generic_category(), "map per-task perf events");
    }
    ring_ = static_cast<perf_event_mmap_page *>(mapping);
    if (!ring_->data_size || ring_->data_offset > mapping_size_ ||
        ring_->data_size > mapping_size_ - ring_->data_offset) {
        release();
        throw std::system_error(EPROTO, std::generic_category(), "validate perf event buffer");
    }
    origin_ns_ = monotonic_ns();
    if (ioctl(fd_, PERF_EVENT_IOC_ENABLE, 0) == -1) {
        const int error = errno;
        release();
        throw std::system_error(error, std::generic_category(), "enable per-task perf events");
    }
}

SchedulingTrace::~SchedulingTrace() {
    release();
}

void SchedulingTrace::release() {
    if (ring_) {
        munmap(ring_, mapping_size_);
        ring_ = nullptr;
    }
    if (fd_ >= 0) {
        close(fd_);
        fd_ = -1;
    }
}

std::uint64_t SchedulingTrace::elapsed_ns() const {
    return active() ? std::min(duration_limit_ns, monotonic_ns() - origin_ns_) : duration_ns_;
}

void SchedulingTrace::poll() {
    if (!active()) return;
    if (elapsed_ns() >= duration_limit_ns) stop();
    else drain();
}

void SchedulingTrace::stop() {
    if (!active()) return;
    if (ioctl(fd_, PERF_EVENT_IOC_DISABLE, 0) == -1) gap();
    duration_ns_ = elapsed_ns();
    drain();
    if (start_) ++partial_;
    start_.reset();
    release();
}

void SchedulingTrace::gap() {
    ++gaps_;
    start_.reset();
    previous_cpu_.reset();
}

void SchedulingTrace::switch_event(bool switched_out, std::uint64_t stamp, unsigned cpu) {
    if (stamp < origin_ns_) {
        gap();
        return;
    }
    const auto time = stamp - origin_ns_;
    if (time > duration_limit_ns) return;
    if (!switched_out) {
        ++switch_ins_;
        if (start_) gap();
        start_ = Start{time, cpu};
        return;
    }
    ++switch_outs_;
    if (!start_) {
        ++partial_;
        previous_cpu_.reset();
        return;
    }
    if (start_->cpu != cpu || start_->relative_ns >= time) {
        gap();
        return;
    }
    const auto migration = previous_cpu_ != cpu ? previous_cpu_ : std::nullopt;
    if (intervals_.size() == interval_limit) {
        intervals_.pop_front();
        ++trimmed_;
    }
    intervals_.push_back({start_->relative_ns, time, cpu, migration});
    runtime_ns_ += time - start_->relative_ns;
    previous_cpu_ = cpu;
    start_.reset();
}

void SchedulingTrace::drain() {
    const auto head = __atomic_load_n(&ring_->data_head, __ATOMIC_ACQUIRE);
    auto tail = ring_->data_tail;
    const auto size = ring_->data_size;
    const auto *data = reinterpret_cast<const unsigned char *>(ring_) + ring_->data_offset;
    const auto read = [size, data](auto offset, void *output, std::size_t length) {
        offset %= size;
        const auto first = std::min<std::size_t>(length, size - offset);
        std::memcpy(output, data + offset, first);
        std::memcpy(static_cast<unsigned char *>(output) + first, data, length - first);
    };
    if (head - tail > size) {
        gap();
        tail = head;
    }
    const bool nearly_full = size - (head - tail) < sizeof(perf_event_header) + sizeof(SwitchSample);
    while (tail < head) {
        if (head - tail < sizeof(perf_event_header)) {
            gap();
            break;
        }
        perf_event_header header{};
        read(tail, &header, sizeof(header));
        if (header.size < sizeof(header) || header.size > head - tail) {
            gap();
            break;
        }
        if (header.type == PERF_RECORD_SWITCH && header.size >= sizeof(header) + sizeof(SwitchSample)) {
            SwitchSample sample{};
            read(tail + sizeof(header), &sample, sizeof(sample));
            if (sample.pid == static_cast<unsigned>(pid_) && sample.tid == sample.pid) {
                switch_event((header.misc & PERF_RECORD_MISC_SWITCH_OUT) != 0, sample.time, sample.cpu);
            } else {
                gap();
            }
        } else if (header.type == PERF_RECORD_LOST && header.size >= sizeof(header) + 16) {
            std::uint64_t count;
            read(tail + sizeof(header) + 8, &count, sizeof(count));
            lost_ += count;
            gap();
        } else if (header.type == PERF_RECORD_LOST_SAMPLES && header.size >= sizeof(header) + 8) {
            std::uint64_t count;
            read(tail + sizeof(header), &count, sizeof(count));
            lost_ += count;
            gap();
        } else if (header.type == PERF_RECORD_SWITCH || header.type == PERF_RECORD_LOST ||
                   header.type == PERF_RECORD_LOST_SAMPLES) {
            gap();
        }
        tail += header.size;
    }
    if (nearly_full) gap();
    __atomic_store_n(&ring_->data_tail, head, __ATOMIC_RELEASE);
}
