#include <cstdint>

int main() {
    // Unsigned arithmetic wraps, and volatile keeps the work in the loop.
    volatile std::uint64_t value = 1;
    for (;;) {
        value = value * 1664525 + 1013904223;
    }
}
