cmake_minimum_required(VERSION 3.16)
project(minidocker LANGUAGES CXX)

add_executable(minidocker src/main.cpp src/cgroups.cpp src/proc_info.cpp src/scheduling_trace.cpp)
set_target_properties(minidocker PROPERTIES
    CXX_STANDARD 17
    CXX_STANDARD_REQUIRED YES
    CXX_EXTENSIONS NO
)
target_compile_options(minidocker PRIVATE -Wall -Wextra -Wpedantic)

add_executable(cpu_test workloads/cpu_test.cpp)
set_target_properties(cpu_test PROPERTIES
    CXX_STANDARD 17
    CXX_STANDARD_REQUIRED YES
    CXX_EXTENSIONS NO
)
