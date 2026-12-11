# Mini Docker presentation guide

## Project objective

Mini Docker is a Docker-inspired Linux process manager for demonstrating
operating-system concepts. It launches, observes, and stops named programs
using real Linux processes and live kernel data. Its scope ends at process
management. A full container runtime also provides workload isolation and
container images.

## Technologies

| Component | Role |
| --- | --- |
| C++17 and CMake | Build the command-line client, background manager, and CPU demo |
| Linux and `/proc` | Provide process creation, signals, and resource information |
| Python 3 standard library | Bridge local HTTP requests to CLI commands |
| React, TypeScript, and Vite | Present the process table, controls, and live readings |

## System architecture

```text
Browser → Vite proxy → Python API (127.0.0.1:8765) → minidocker CLI
                                                     ↕ private Unix socket
                                               C++ background manager
                                               ├── owns workload children
                                               └── reads their /proc entries
```

The CLI also works directly from the terminal. When a `run` request arrives
and no manager is listening, the CLI starts one.
The manager keeps the name and PID of each child in memory. It stays alive
across terminal invocations and keeps ownership after the dashboard closes.

The dashboard polls the bridge about once per second. The bridge executes
`minidocker ps` and converts the table to JSON. Start requests select one of
the demos or an application approved in `workloads/applications.json`. The
bridge validates its positional arguments, and the manager launches approved
applications with `execve()`. Stop requests include the name and PID shown in the
row. The manager checks the PID before signaling so an old row cannot stop a
replacement that has taken the same name.

## Operating-systems concepts

| System call | What it does in Mini Docker |
| --- | --- |
| `fork()` | Creates a child. The CLI uses it to create the manager, and the manager uses it to create each workload. |
| `execvp()`, `execve()` | Replace the workload child's program. Approved application launches use a fixed absolute path with `execve()`, which has no shell fallback. |
| `waitpid()` | Collects the child's exit status. The manager uses nonblocking checks for natural exits and removes reaped children from its records. |
| `kill()` | Sends a signal. Stop sends `SIGTERM` first, then sends `SIGKILL` if the child is still running after two seconds. |

An exited child can remain as a zombie until its parent collects its exit
status. Since the manager owns and reaps its children, it can track their
lifecycle across separate CLI calls. Linux reserves an unreaped child's PID,
so the manager can safely signal the child by its tracked PID.

## CPU and RAM measurements

The manager reads user CPU time and system CPU time from fields 14 and 15 of
`/proc/<pid>/stat`. It adds them to get the total CPU ticks for the process.
The manager gets the system tick rate at startup with `sysconf(_SC_CLK_TCK)`
and measures time between samples with a monotonic clock.

```text
CPU seconds = (new total ticks − previous total ticks) / ticks per second
CPU percent = 100 × CPU seconds / elapsed seconds
```

One fully used logical CPU gives about 100%. Multiple active threads can use
more than one logical CPU at a time and exceed 100%. The first reading needs
two samples, so CPU can briefly show as unavailable.

For RAM, the manager reads `VmRSS` in `/proc/<pid>/status`. It measures the
process's resident pages, including shared pages resident in that process.
Linux reports it in KiB. The manager divides by 1024 and displays the result as
MB using binary units. The dashboard sums the available readings for its
overview. Summed RSS can count a shared page once per process.

## Live demonstration

1. In Ubuntu WSL, check that `node -p 'process.platform'` prints `linux`.
   From the project root, run `./start.sh` and open
   [the dashboard](http://127.0.0.1:5173).
2. Start a **Sleep task** named `demo-sleep` and a **CPU-intensive demo**
   named `demo-cpu`. Both should appear in the table. After a second or two,
   compare their CPU and RAM readings. The sleeping process should use little
   CPU, while the CPU demo can keep a logical CPU busy.
3. Run `./build/minidocker ps` in a second WSL terminal. Match the dashboard
   and CLI names and PIDs. Compare measurements taken close together, since CPU
   readings may change between refreshes.
4. Click **Stop** for `demo-cpu`. Confirm that it disappears from both views
   while `demo-sleep` remains if its 60-second timer has not elapsed.
5. Show natural termination by letting `demo-sleep` finish or by running
   `./build/minidocker run --name brief -- /bin/sleep 8`. Watch the row disappear
   after the process exits.
6. Press Ctrl+C in the startup terminal to close the API and frontend.
   Use `./build/minidocker ps` in the second terminal and stop any remaining
   demo workload by name.

## Demonstrate resource limits

Start the CPU demo with a 50% CPU quota and a 128 MiB memory cap. Compare
its working CPU percentage with an unrestricted CPU demo and show their
configured limits in the process table. Systemd delegates a subtree to
Mini Docker, and the manager puts each limited child in its own cgroup
before launch. The kernel throttles CPU time according to `cpu.max` and
accounts memory against `memory.max`. A quota of 100% represents one
logical CPU. The dashboard shows observed RSS separately from the cap.

## Current limitations

- The manager tracks direct children. Descendants are outside monitoring and stop operations.
- The process list is in memory and contains active children. If the manager
  exits unexpectedly, its former children may continue running.
- Workloads run with the user's permissions and share the Linux environment.
  The project has no container isolation, images, or container networking.
  Resource limits require the delegated systemd user manager.
- The API is local, and browser launches are limited to demos and locally
  approved applications. The dashboard displays live measurements and keeps
  no history.
