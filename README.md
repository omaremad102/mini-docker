# Mini Docker

Mini Docker is a C++17 command-line project for learning how Linux starts,
signals, reaps, and monitors processes. It manages named Linux processes.

## Run from Ubuntu WSL

You need a C++17 compiler, CMake 3.16 or newer, Python 3.9 or newer, and
Linux Node.js with npm. Check the tools from inside Ubuntu.

```sh
c++ --version
cmake --version
python3 --version
command -v node npm
node -p 'process.platform'
node --version
npm --version
```

The Node platform should be `linux`. If `node` is missing or `npm` resolves to
a Windows installation under `/mnt/c`, install Node inside WSL.

1. Open the [official Node.js download page](https://nodejs.org/en/download).
   Select Linux and nvm, then follow the nvm installation instructions from
   your Ubuntu shell. Open a new Ubuntu terminal when the installer finishes.
2. In that terminal, install and select Node.js 24, which includes npm.

   ```sh
   nvm install 24
   nvm use 24
   node -p 'process.platform'
   npm --version
   ```

Once the tools are available, start the project from its root directory.

```sh
./start.sh
```

Open http://127.0.0.1:5173. The script builds incrementally, installs the
dashboard's project dependencies when needed, and launches the API and Vite.
On a fresh runtime, it also starts the C++ manager in a delegated systemd
user unit. Ctrl+C shuts down the API and Vite. The manager and its workloads
remain available through the CLI.

## Build and run the CLI

On Ubuntu or Ubuntu on WSL 2, run these commands from the project directory.

```sh
cmake -S . -B build
cmake --build build

./build/minidocker --help
./build/minidocker run --name test1 -- /bin/sleep 60
./build/minidocker run --name busy -- ./build/cpu_test
./build/minidocker ps
./build/minidocker pause busy
./build/minidocker ps
./build/minidocker inspect busy
./build/minidocker resume busy
./build/minidocker stats
# Press Ctrl+C to leave stats, then stop the workloads.
./build/minidocker stop test1
./build/minidocker stop busy
```

Run `ps`, `pause`, `resume`, and `stop` from any terminal in the same Linux
environment with the same user and temporary directory. `ps` shows each
managed process's name, PID, status, CPU percentage, and resident RAM. A name
can be reused after its process exits. Names can contain letters, digits,
periods, underscores, and hyphens.

## Pause and resume a workload

`pause NAME` sends `SIGSTOP` to a managed process. Linux suspends its execution
and reports state `T` in `/proc/<pid>/stat`. Mini Docker shows that state as
**Paused**. The workload stays in the list with its original PID and cgroup.
Its resident RAM remains visible, and its CPU usage approaches zero as the
monitor collects new samples.

`resume NAME` sends `SIGCONT`. Linux allows the same process to run again,
and Mini Docker shows it as **Running**. The CLI rejects a second pause and
rejects a resume when the process is already running. Both commands accept
an optional PID after the name to check that the row still identifies the
same process.

## Start the dashboard manually

Build the C++ project using the commands above. In one terminal at the project
root, start the API with Python 3.

```sh
python3 dashboard/api.py
```

In a second terminal, use Linux Node.js 22.12 or newer and npm to start Vite.

```sh
cd dashboard
npm ci
npm run dev
```

Open http://127.0.0.1:5173 in a browser. The dashboard refreshes about once per
second. **Create application** offers the 60-second sleep, the CPU demo, and
locally approved applications. In **Process manager**, a **Running** row has
**Pause** and **Stop**. A **Paused** row has **Resume** and **Stop**.
Terminated processes leave the list.

Vite forwards `/api` requests to the Python bridge at `127.0.0.1:8765`. The
bridge calls the `minidocker ps`, `run`, `pause`, `resume`, and `stop` commands with
argument lists and returns JSON. Workload identifiers map to approved
executable paths and validated arguments. Pause, Resume, and Stop requests
from the dashboard include the selected PID so the manager can reject a stale
row if its name has been reused. Start the bridge as the same Linux user and
with the same temporary directory as your CLI to see the same processes.

Use `npm run build` to type-check and build the dashboard and `npm run preview`
to view the build at http://127.0.0.1:4173 with the API still running.

## Inspect a process

In **Process manager**, click **Inspect** on a running or paused workload.
The PCB-style panel refreshes about once a second while open. You can also
use `./build/minidocker inspect NAME`. Add the expected PID after the name
to make the CLI reject a replacement process. The dashboard always sends
both values to `GET /api/processes/inspect`.

In operating-systems terminology, a Process Control Block (PCB) is the
kernel's record for managing a process. It includes information needed to
schedule and identify the process and to save or restore execution context.
Linux keeps this information in internal kernel structures, including
`task_struct` and the memory and file-descriptor structures it references.
The inspector arranges selected, read-only Linux data in the lecture's PCB
layout. It presents a snapshot of information the kernel makes available
through `/proc`, plus Mini Docker's CPU sample and workload limits.

- `/proc/<PID>/stat` provides the Linux state letter, parent PID, scheduling
  priority, nice value, thread count, and the CPU tick counters used by the
  dashboard's sampler. A process paused by Mini Docker reports state `T`.
  See [proc_pid_stat(5)](https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html).
- `/proc/<PID>/status` provides labeled fields. The inspector uses `VmRSS`
  for resident memory, `VmSize` for virtual memory, and the voluntary and
  nonvoluntary context-switch counters. It displays memory in MiB.
  See [proc_pid_status(5)](https://man7.org/linux/man-pages/man5/proc_pid_status.5.html).
- `/proc/<PID>/fd` provides descriptor numbers and symlink targets. The
  inspector lists up to 32 descriptors and marks unavailable targets. It
  reads the symlink text without opening the target. See
  [proc_pid_fd(5)](https://man7.org/linux/man-pages/man5/proc_pid_fd.5.html).

The program counter and CPU registers are execution context for a thread.
Reading their saved values requires debugging access. The inspector leaves
those sections informational. Reads from different `/proc` files happen
separately, so fields may reflect slightly different instants. The configured
cgroup limits are shown separately from the Linux process fields.

## CPU and RAM limits

In **Create application**, select an approved application or demo and choose a
CPU quota and RAM cap. CPU choices are Unlimited, 25%, 50%, and 100% of one
logical CPU. RAM choices are Unlimited, 64, 128, and 256 MiB. The process
table displays configured limits alongside actual usage. You can also launch
and inspect a limited process from a terminal after running `./start.sh`.

```sh
./build/minidocker run --name capped --cpu 50 --memory 128 -- ./build/cpu_test
./build/minidocker ps --limits
./build/minidocker stop capped
```

The user systemd manager delegates CPU and memory control to the Mini Docker
unit. The C++ manager runs in its own child cgroup, leaving the parent empty.
Each limited launch configures `cpu.max` and `memory.max` in a separate child
cgroup. The workload joins that cgroup before `exec`. A cgroup setup error
fails the launch. The manager removes the workload cgroup when it is empty.
If descendants outlive a managed process, they stay limited until they exit.

`memory.max` is a budget for all memory charged to a workload's cgroup. The
dashboard's RAM column still displays the direct process's RSS. If a workload
exits after reaching its cap, it is reaped and leaves the active process
table like any other exited workload.

## CPU priority

In **Create application**, choose **Low**, **Normal**, or **High** under
**CPU Priority**. The default is Normal. The local launch API accepts
`low`, `normal`, or `high` in the `cpuPriority` field. The process
table shows the configured level and the weight read from the kernel.
The PCB inspector shows these under **Cgroup CPU sharing**, separately
from the Linux scheduler priority and nice value.

| Level | Linux `cpu.weight` |
| --- | ---: |
| Low | 50 |
| Normal | 100 |
| High | 200 |

`cpu.weight` distributes CPU time among runnable sibling cgroups that
compete for the same CPU. `cpu.max` caps how much CPU time a cgroup can
consume per period, even when the CPU is otherwise idle. A workload can
have both a weight and a quota. A higher weight can give it a larger
share during contention, while its quota still caps consumption. See the
[Linux cgroup v2 CPU documentation](https://docs.kernel.org/admin-guide/cgroup-v2.html#cpu).

The CPU Scheduling lecture's strict priority algorithm chooses a runnable
task from the highest-priority class first. Linux's fair scheduler uses
weight to divide available CPU time among competing groups, so lower-weight
groups can still make progress. Weights express relative shares, with no
guaranteed percentage. A workload on an otherwise idle logical CPU can
use the available time up to its quota.

The delegated service has an empty parent cgroup with CPU and memory
controllers enabled for its children. Unlimited Normal workloads stay in
the shared `manager` subgroup. Limited workloads and those launched with
Low or High get dedicated `workload-*` sibling cgroups. Mini Docker writes
their CPU weight, CPU quota, and memory limit before the workload executes.
Low and High require working CPU delegation and fail if Mini Docker cannot
apply the setting. With a standalone manager, unlimited Normal launches
still work and the weight is reported as unavailable.

To demonstrate contention, run `./start.sh`, then use a second terminal in
the same runtime and pin the two demo workloads to the same logical CPU.

```sh
demo_cpu=$(python3 -c 'import os; print(max(os.sched_getaffinity(0)))')
./build/minidocker run --name demo-low --cpu-priority low -- taskset -c "$demo_cpu" ./build/cpu_test
./build/minidocker run --name demo-high --cpu-priority high -- taskset -c "$demo_cpu" ./build/cpu_test
./build/minidocker ps --resources
./build/minidocker inspect demo-high
# Compare the readings over several dashboard refreshes, then stop the demos.
./build/minidocker stop demo-low
./build/minidocker stop demo-high
```

Pinning is only for the demonstration and the automated contention test.
WSL 2 schedules Linux virtual CPUs on the Windows host. Host load, other
Linux workloads, quotas, and the available affinity mask can change the
observed shares. The test compares CPU time from each group's `cpu.stat`
over a sustained interval and checks for separation between the two weights.

## CPU Scheduling Monitor

Start a workload and open **CPU Scheduling Monitor** in the sidebar. Select
a managed process to see live measurements and its cgroup settings. The
dashboard refreshes about once a second. At the terminal, use
`./build/minidocker sched NAME [PID]`. The API requires the name and expected
PID for both statistics and recording controls. After the first reading,
the dashboard also checks the manager's launch identity, including when a
replacement could reuse both the process name and numeric PID.

| Scope | Measurement | Source |
| --- | --- | --- |
| Process, all threads | Cumulative user and system CPU time, plus the dashboard's sampled percentage | `/proc/<PID>/stat` |
| Main thread | Linux state, policy, scheduler priority, nice value, and last-used logical CPU | `/proc/<PID>/stat` |
| Main thread | Voluntary and involuntary context-switch totals | `/proc/<PID>/status` |
| Main thread | Scheduler runtime and switch count, where available | `/proc/<PID>/schedstat` and `/proc/<PID>/sched` |
| Cgroup | CPU quota and period, CPU weight, usage, and throttling counters | `/proc/<PID>/cgroup`, `cpu.max`, `cpu.weight`, and `cpu.stat` |

The last-used CPU describes where the main thread last ran. A voluntary
context switch usually follows a wait for I/O or another event. An
involuntary switch occurs when the scheduler takes the CPU away from a
runnable thread. Kernel counters are sampled separately and can reflect
slightly different instants. Unreadable or absent measurements appear as
**Unavailable**. The shared manager cgroup includes other workloads and
the manager, while a dedicated workload cgroup includes its members and
their descendant cgroups. Quota caps CPU time per period. Weight affects
relative sharing among competing sibling cgroups. See
[Linux process statistics](https://man7.org/linux/man-pages/man5/proc_pid_stat.5.html)
and [cgroup CPU controls](https://docs.kernel.org/admin-guide/cgroup-v2.html#cpu).

Linux schedules real threads according to their scheduling class, runnable
state, and available CPUs. Ordinary workloads typically use the fair
scheduler. Textbook FCFS, SJF, and priority examples illustrate simplified
selection rules. The monitor observes the scheduling decisions Linux made.

### Record actual execution intervals

Click **Start recording** for the selected process and **Stop recording** to
finish early. Mini Docker opens a per-task `perf_event_open` switch-event
buffer for that process's main thread. It pairs kernel switch-in and
switch-out timestamps to draw intervals by logical CPU. The interval list
shows the CPU, start and end relative to capture, and a migration when
consecutive observed intervals use different CPUs. The CPU usage chart
above it shows sampled percentages.

The manager supports one recording at a time, with a 10-second capture
window and the latest 128 paired intervals. It labels dropped events,
unpaired edges, recording gaps, and older intervals omitted from the
display. Paired CPU time can differ from the change in scheduler runtime
because the recording window and counter reads differ and incomplete
intervals have unknown duration. Recordings are kept in memory while the
workload is tracked. Starting another recording replaces the previous one.
See [perf switch records](https://man7.org/linux/man-pages/man2/perf_event_open.2.html).

On the tested WSL 2 Ubuntu installation, tracefs was mounted but its
`sched_switch` and `sched_wakeup` event files were inaccessible to the current
user. The CPU-wide perf probe was denied. The per-task perf syscall
worked without root or an installed `perf` executable. On systems that deny
per-task perf, the dashboard reports the recording error and continues
showing readable counters.

### When an older manager is already running

`./build/minidocker manager-status` reports `legacy`, `delegated`, or
`absent`. If it reports `legacy`, the launcher preserves the existing
manager and workloads. Unlimited launches remain available, and limited
launch requests return an error.

To keep the existing workloads running and try limits now, close the old
dashboard launcher with Ctrl+C to free its web ports. Use a fresh runtime
directory in a new terminal and start the dashboard again.

```sh
export TMPDIR="$(mktemp -d /tmp/minidocker-limits.XXXXXX)"
./start.sh
```

Use that same `TMPDIR` for CLI access to the new manager. The old manager
continues serving its original runtime directory. For the default runtime,
use `./start.sh` after your next planned restart of the Ubuntu WSL distro.
Stop any workloads you want to end yourself before restarting WSL.

## Approve a local application

1. Copy a trusted Linux ELF executable or Python script directly into
   `workloads/apps/`. Python scripts must start with `#!/usr/bin/python3`.
   Make the file executable with `chmod +x workloads/apps/FILENAME`.
2. Add an entry to [workloads/applications.json](workloads/applications.json).
   Use a unique ID, a display label, and the filename. Declare positional
   arguments in order. Use `{"label": "Seconds", "min": 0, "max": 300}` for a
   bounded integer or `{"label": "Mode", "choices": ["sleep", "cpu"]}` for a
   fixed set of values. Use `"arguments": []` for a program without arguments.
3. Reload the dashboard, select the application, and submit the form. The
   manager launches the approved file with `execve()`. The form accepts a
   workload ID and typed values, so paths and executable selection stay in the
   local approval list.

The included **Timed Python task** accepts a mode and a duration. Use sleep
with zero seconds to demonstrate an immediate exit, sleep with 60 seconds
to demonstrate stop, or CPU with 15 seconds to see its usage in the table.
Only approve code you trust. These are regular managed Linux processes that
share your environment and run with your permissions.

## How it works

The first `run` starts a detached manager. The CLI sends requests to the manager
over a private Unix socket. The manager keeps each name and PID in memory, and
a file lock makes concurrent invocations share one manager. The socket and lock
live under `/tmp/minidocker-<uid>/` by default. If the socket is left behind
after a manager exit, the next CLI command removes it when it finds that no
manager is listening.

- `fork()` creates a child process. The CLI uses it to start the manager, and
  the manager uses it to launch each requested command.
- `execvp()` replaces the child with the requested program. It searches the
  caller's `PATH` when given a command without a slash. An error pipe lets the
  manager report a failed launch back to the CLI.
- `waitpid()` collects an exited child's status so it does not remain a zombie.
  The manager checks for natural exits and removes their names from `ps`.
- `kill()` sends a signal to a managed child. `stop` sends `SIGTERM`, followed
  by `SIGCONT` for a paused child so it can handle termination. It waits up
  to two seconds before using `SIGKILL`. The manager signals only its own
  unreaped child PIDs, which Linux cannot reuse until they are reaped.

## How monitoring works

The manager reads user time and system time from fields 14 and 15 of
`/proc/<pid>/stat` about once per second. These values count CPU time in clock
ticks. It subtracts the previous total and divides by `sysconf(_SC_CLK_TCK)`
to get CPU seconds. CPU usage is then
`100 × CPU seconds / elapsed wall-clock seconds`, with elapsed time measured
using a monotonic clock. One fully used logical CPU is about 100%. A process
using several logical CPUs can exceed 100%. CPU shows `N/A` until there are
two samples.

For RAM, the manager reads `VmRSS` from `/proc/<pid>/status` when it builds the
table. `VmRSS` measures memory currently resident in RAM. Dividing the Linux
value in KiB by 1024 produces the value displayed under `RAM` (labeled MB,
using binary units). Missing readings show `N/A`.

`stats` refreshes the table about once a second. Ctrl+C ends the display while
the manager and workloads keep running. The demo workload uses a single loop
with integer arithmetic and so can demonstrate usage near 100%.

## Limitations

The manager monitors and controls direct children. A program can start
descendants that outlive it. Programs run in the caller's working directory with the caller's
environment, and their standard input and output streams are connected to
`/dev/null`. The manager stays available after the process list is empty.
If the manager exits unexpectedly, its process list is lost and former
children may continue to run. A restarted manager starts with an empty list.
If a Phase 1 manager is still running after a rebuild, its `ps` continues to
show the old table. Start a fresh manager (for example, after the next WSL
restart) to use Phase 2 monitoring.
Managers started before Phase 4 also need a fresh session to support
PID-checked dashboard stops. The existing `minidocker stop NAME` CLI command
still works with those managers.
Approved application launches, Pause and Resume, Inspect, CPU priority, and
scheduling monitoring require a manager that supports those commands.
A rebuild leaves the active
manager running its original code. After updating, finish any existing workloads
before restarting WSL, or use the fresh runtime directory procedure above
to try the new build.

See the [presentation guide](docs/presentation-guide.md) for a live demo.

## Run the integration tests

```sh
python3 tests/phase1.py
python3 tests/phase2.py
python3 tests/applications.py
python3 tests/limits.py
python3 tests/pause_resume.py
python3 tests/inspect_process.py
python3 tests/cpu_priority.py
python3 tests/scheduling_monitor.py
```

The tests use an isolated temporary directory and clean up the test manager
and its processes at the end. Application tests bind a temporary loopback
port. The limits, pause/resume, inspector, and CPU priority suites start
and stop transient systemd user units and require a working systemd user
session with CPU and memory delegation. The scheduling monitor suite also
uses a transient unit. Set `MINIDOCKER_REQUIRE_TRACE=1` to require the
per-task perf checks on a host where recording is supported.

The browser tests require Playwright and its Chromium browser. With the
dashboard running through `./start.sh` and a delegated manager, run
`node tests/pause_resume_dashboard.cjs` and `node tests/inspect_dashboard.cjs`.
With per-task perf available, also run `node tests/scheduling_dashboard.cjs`.
Use the same `TMPDIR` as the launcher for the inspector test. If Playwright
is installed outside the project, set `NODE_PATH` to that installation's
`node_modules` directory.
