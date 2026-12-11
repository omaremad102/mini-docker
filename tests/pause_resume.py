"""Exercise pause and resume against real processes and cgroups."""

import os
from pathlib import Path
import signal
import subprocess
import sys

from applications import API_SERVER, ROOT, http_request
from limits import MIB, cpu_ticks, membership
from phase1 import test_environment, wait_until


def linux_state(pid):
    return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0]


def main():
    with test_environment() as (temp, env):
        binary = ROOT / "build" / "minidocker"

        def cli(*args, error=None):
            result = subprocess.run([binary, *map(str, args)], env=env,
                                    capture_output=True, text=True, timeout=8)
            if error is not None:
                assert result.returncode != 0 and error in result.stderr, result
            else:
                assert result.returncode == 0, result.stderr
            return result.stdout

        for action in ("pause", "resume"):
            cli(action, "missing", error="no running process named")
            cli(action, "bad/name", error="names may contain")
        assert cli("manager-status").strip() == "absent"

        unit = f"minidocker-manager-pause-test-{os.getpid()}.service"
        subprocess.run(
            ["systemd-run", "--user", "--collect", f"--unit={unit}", "--property=Type=exec",
             "--property=Delegate=cpu memory", "--property=DelegateSubgroup=manager",
             "--property=RuntimeMaxSec=60s", f"--setenv=TMPDIR={temp}",
             binary, "serve-delegated", unit], check=True, timeout=10)
        try:
            wait_until(lambda: cli("manager-status").strip() == "delegated",
                       "delegated manager did not start")
            with (subprocess.Popen([sys.executable, "-c", API_SERVER, ROOT / "dashboard/api.py"],
                                   env=env, stdout=subprocess.PIPE, text=True) as api,
                  subprocess.Popen(["/bin/sleep", "60"]) as unrelated):
                try:
                    port = int(api.stdout.readline())
                    check_processes(temp, unrelated.pid, cli, port)
                finally:
                    api.terminate()
                    unrelated.terminate()
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=10)


def check_processes(temp, unrelated_pid, cli, port):
    def request(path, body=None, status=200):
        code, data = http_request(port, path, body)
        assert code == status, (path, code, data)
        return data

    def control(action, name, pid, status=200):
        return request(f"processes/{action}", {"name": name, "pid": pid}, status)

    def rows():
        return {row["name"]: row for row in request("processes")["processes"]}

    request("processes", {"name": "busy", "workload": "cpu",
                          "cpu_limit": 50, "memory_limit": 128}, 201)
    pid = rows()["busy"]["pid"]
    group = membership(pid)

    def check_limits(row):
        assert row["pid"] == pid and row["ram"] > 0, row
        assert (row["cpu_limit"], row["memory_limit"]) == (50, 128), row
        assert membership(pid) == group
        assert (group / "cpu.max").read_text().strip() == "50000 100000"
        assert (group / "memory.max").read_text().strip() == str(128 * MIB)

    def busy_sample(status, min_cpu, max_cpu):
        row = rows()["busy"]
        return (row["status"] == status and row["cpu"] is not None
                and min_cpu <= row["cpu"] <= max_cpu)

    wait_until(lambda: busy_sample("Running", 35, 65), "CPU demo did not consume CPU")
    before = rows()["busy"]
    check_limits(before)
    cli("resume", "busy", error="process is not paused")
    assert "not paused" in control("resume", "busy", pid, 409)["error"]
    for action in ("pause", "resume"):
        path = f"processes/{action}"
        for body in ({"name": "busy"}, {"pid": pid}, {"name": "bad/name", "pid": pid},
                     *({"name": "busy", "pid": invalid} for invalid in (True, 0, -1, str(pid), 2**31))):
            request(path, body, 400)
        control(action, "missing", unrelated_pid, 404)
        assert "process changed" in control(action, "busy", unrelated_pid, 409)["error"]
    assert linux_state(unrelated_pid) != "T"

    # The name-only CLI and PID-checked API both reach the same manager.
    assert cli("pause", "busy") == "Paused busy\n"
    assert linux_state(pid) == "T"
    paused_ticks = cpu_ticks(pid)
    cli("pause", "busy", error="process is already paused")
    assert "already paused" in control("pause", "busy", pid, 409)["error"]
    wait_until(lambda: busy_sample("Paused", 0, 1), "paused CPU reading did not settle")
    during = rows()["busy"]
    check_limits(during)
    assert cpu_ticks(pid) == paused_ticks
    assert "Paused" in cli("ps", "--limits")

    # The manager also recognizes stops and continues sent outside the CLI.
    request("processes", {"name": "second", "workload": "timed-task",
                          "arguments": ["sleep", 60]}, 201)
    second = rows()["second"]["pid"]
    os.kill(second, signal.SIGSTOP)
    wait_until(lambda: rows()["second"]["status"] == "Paused", "external stop was not reflected")
    assert linux_state(second) == "T" and linux_state(pid) == "T"
    assert control("resume", "busy", pid)["message"] == "Resumed busy."
    wait_until(lambda: busy_sample("Running", 35, 65), "CPU did not recover after resume")
    after = rows()["busy"]
    check_limits(after)
    assert cpu_ticks(pid) > paused_ticks
    assert linux_state(second) == "T" and rows()["second"]["status"] == "Paused"
    assert cli("resume", "second") == "Resumed second\n"
    control("pause", "second", second)
    os.kill(second, signal.SIGCONT)
    wait_until(lambda: rows()["second"]["status"] == "Running", "external continue was not reflected")
    assert linux_state(unrelated_pid) != "T"
    print(f"PASS CPU {before['cpu']:.1f}% → {during['cpu']:.1f}% → {after['cpu']:.1f}%, "
          f"RSS {before['ram']:.1f} → {during['ram']:.1f} → {after['ram']:.1f} MB, "
          f"same PID {pid}, same cgroup and 50% CPU / 128 MiB RAM limits")
    print("PASS CLI and API validation, independent workloads, external signals, and unrelated PID")

    control("pause", "busy", pid)
    control("stop", "busy", pid)
    wait_until(lambda: not group.exists(), "paused workload cgroup remained")
    assert not Path(f"/proc/{pid}").exists() and "busy" not in rows()
    request("processes", {"name": "busy", "workload": "sleep"}, 201)
    replacement = rows()["busy"]["pid"]
    assert replacement != pid
    for action, expected_state in (("pause", "Running"), ("resume", "Paused")):
        if action == "resume":
            control("pause", "busy", replacement)
        assert "process changed" in control(action, "busy", pid, 409)["error"]
        cli(action, "busy", pid, error="process changed")
        assert rows()["busy"]["status"] == expected_state
    control("stop", "busy", replacement)
    control("stop", "second", second)
    print("PASS stopping a paused workload reaps it and removes its cgroup; stale PIDs are rejected")

    marker = Path(temp) / "signal-marker"
    cli("run", "--name", "graceful", "--", sys.executable, "-c", """
from pathlib import Path
import signal
import sys

marker = Path(sys.argv[1])

def terminate(*_):
    marker.write_text("terminated")
    sys.exit(0)

signal.signal(signal.SIGTERM, terminate)
marker.write_text("ready")
while True:
    signal.pause()
""", marker)
    wait_until(lambda: marker.exists() and marker.read_text() == "ready",
               "SIGTERM handler was not installed")
    cli("pause", "graceful")
    cli("stop", "graceful")
    assert marker.read_text() == "terminated" and not rows()

    cli("run", "--name", "ignores-term", "--", "/bin/sh", "-c",
        'trap "" TERM; echo ready > "$1"; exec /bin/sleep 60', "sh", marker)
    wait_until(lambda: marker.read_text().strip() == "ready", "workload did not ignore SIGTERM")
    cli("pause", "ignores-term")
    cli("stop", "ignores-term")
    assert not rows()

    cli("run", "--name", "brief", "--", "/bin/sleep", "1")
    cli("pause", "brief")
    cli("resume", "brief")
    wait_until(lambda: not rows(), "naturally exited workload was not reaped after resume")
    print("PASS graceful SIGTERM and SIGKILL fallback from pause, plus natural exit after resume")


if __name__ == "__main__":
    main()
