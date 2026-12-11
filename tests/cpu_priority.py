"""Verify CPU priority against the kernel and measure same-CPU contention."""

import os
from pathlib import Path
import subprocess
import sys
import time

from applications import API_SERVER, ROOT, http_request
from limits import CGROUP, MIB, counters, membership
from phase1 import test_environment, wait_until


BINARY = ROOT / "build/minidocker"


def cli(env, *args, error=None):
    result = subprocess.run([BINARY, *map(str, args)], env=env, capture_output=True,
                            text=True, timeout=8)
    if error is None:
        assert result.returncode == 0, result.stderr
    else:
        assert result.returncode != 0 and error in result.stderr, result
    return result.stdout


def check_without_delegation():
    with test_environment() as (_, env):
        run = ("run", "--name", "test", "--cpu-priority")
        cli(env, *run, "urgent", "--", "/bin/sleep", "60", error="CPU priority must be")
        cli(env, *run, "high", "--", "/bin/sleep", "60", error="requires a delegated manager")
        assert cli(env, "manager-status").strip() == "absent"
        cli(env, *run, "normal", "--", "/bin/sleep", "60")
        assert cli(env, "manager-status").strip() == "legacy"
        cli(env, "run", "--name", "other", "--cpu-priority", "low", "--", "/bin/sleep", "60",
            error="requires a delegated manager")
        assert "cpu_weight\tN/A\n" in cli(env, "inspect", "test")
        cli(env, "stop", "test")
    print("PASS invalid CLI values and non-default priority without delegation are rejected")


def check_priorities(env, parent, port):
    def request(path, body=None, status=200):
        code, data = http_request(port, path, body)
        assert code == status, (path, code, data)
        return data

    def start(name, workload="cpu", **options):
        return request("processes", {"name": name, "workload": workload, **options}, 201)

    def row(name):
        return next(row for row in request("processes")["processes"] if row["name"] == name)

    def check_weight(name, priority, weight, expected_group=None, limits=(0, 0)):
        listed = row(name)
        pid = listed["pid"]
        inspected = request(f"processes/inspect?name={name}&pid={pid}")
        group = membership(pid)
        assert group.parent == parent
        if expected_group is not None:
            assert group == expected_group
        else:
            assert group.name.startswith("workload-")
        assert (group / "cpu.weight").read_text().strip() == str(weight)
        for details in (listed, inspected):
            assert (details["cpu_priority"], details["cpu_weight"]) == (priority, weight), details
            assert (details["cpu_limit"], details["memory_limit"]) == limits
        wire = cli(env, "inspect", name, pid)
        assert f"cpu_priority\t{priority}\n" in wire and f"cpu_weight\t{weight}\n" in wire
        resource_row = next(line.split() for line in cli(env, "ps", "--resources").splitlines()
                            if line.split()[0] == name)
        assert resource_row[-2:] == [priority, str(weight)], resource_row
        return pid, group

    def control(action, name, pid):
        request("processes/" + action, {"name": name, "pid": pid})

    for invalid in ("urgent", "HIGH", "", " high", 200, True, None, [], {}):
        request("processes", {"name": "invalid", "workload": "sleep", "cpuPriority": invalid},
                status=400)
    assert request("processes")["processes"] == []

    start("normal", "sleep")
    normal_pid, _ = check_weight("normal", "normal", 100, parent / "manager")
    start("approved", "timed-task", cpuPriority="high", arguments=["sleep", 60])
    approved_pid, approved_group = check_weight("approved", "high", 200)
    control("stop", "approved", approved_pid)
    assert not approved_group.exists()

    cli(env, "run", "--name", "low", "--cpu-priority", "low", "--", ROOT / "build/cpu_test")
    start("high", cpuPriority="high")
    low_pid, low_group = check_weight("low", "low", 50)
    high_pid, high_group = check_weight("high", "high", 200)
    assert low_group != high_group
    for group in (low_group, high_group):
        assert (group / "cpu.max").read_text().strip() == "max 100000"
        assert (group / "memory.max").read_text().strip() == "max"
    print("PASS Low 50, Normal 100, High 200 in the kernel, CLI listing, API and inspector")

    for name, level, weight, pid, group in (("low", "low", 50, low_pid, low_group),
                                            ("high", "high", 200, high_pid, high_group)):
        control("pause", name, pid)
        assert row(name)["status"] == "Paused"
        assert check_weight(name, level, weight, group)[0] == pid
        control("resume", name, pid)
        assert row(name)["status"] == "Running"
        assert check_weight(name, level, weight, group)[0] == pid
    print("PASS pause and resume preserve PID, cgroup and weight")

    # Modify the test workload's readback briefly to prove it comes from the kernel.
    (low_group / "cpu.weight").write_text("75\n")
    check_weight("low", "low", 75, low_group)
    (low_group / "cpu.weight").write_text("50\n")

    shared_cpus = os.sched_getaffinity(low_pid) & os.sched_getaffinity(high_pid)
    assert shared_cpus, "test workloads have no common allowed logical CPU"
    cpu = max(shared_cpus)
    for pid in (low_pid, high_pid):
        os.sched_setaffinity(pid, {cpu})
        assert os.sched_getaffinity(pid) == {cpu}
    time.sleep(0.4)
    elapsed_at = time.monotonic()
    low_before, high_before = (counters(group)["usage_usec"] for group in (low_group, high_group))
    time.sleep(5)
    low_time = (counters(low_group)["usage_usec"] - low_before) / 1_000_000
    high_time = (counters(high_group)["usage_usec"] - high_before) / 1_000_000
    elapsed = time.monotonic() - elapsed_at
    print(f"CONTENTION CPU {cpu}, {elapsed:.2f}s wall: Low 50 used {low_time:.3f}s, "
          f"High 200 used {high_time:.3f}s")
    assert low_time > 0 and low_time + high_time > elapsed * 0.4, "insufficient CPU activity"
    assert high_time > 1.5 * low_time, "High did not receive a meaningfully larger CPU share"
    print(f"PASS High received {high_time / low_time:.2f}× Low's CPU time under contention")
    for name, pid in (("low", low_pid), ("high", high_pid), ("normal", normal_pid)):
        control("stop", name, pid)
    assert not low_group.exists() and not high_group.exists()

    start("capped", cpuPriority="high", cpu_limit=25, memory_limit=128)
    capped_pid, capped_group = check_weight("capped", "high", 200, limits=(25, 128))
    assert (capped_group / "cpu.max").read_text().strip() == "25000 100000"
    assert (capped_group / "memory.max").read_text().strip() == str(128 * MIB)
    wait_until(lambda: counters(capped_group)["nr_throttled"] > 0, "CPU quota never throttled")
    assert 0 < int((capped_group / "memory.current").read_text()) < 128 * MIB
    control("stop", "capped", capped_pid)
    assert not list(parent.glob("workload-*")) and request("processes")["processes"] == []
    print("PASS High remains compatible with CPU throttling, memory caps, and cgroup cleanup")


def main():
    check_without_delegation()
    with test_environment() as (temp, env):
        unit = f"minidocker-manager-priority-test-{os.getpid()}.service"
        subprocess.run(
            ["systemd-run", "--user", "--collect", f"--unit={unit}", "--property=Type=exec",
             "--property=Delegate=cpu memory", "--property=DelegateSubgroup=manager",
             "--property=RuntimeMaxSec=60s", f"--setenv=TMPDIR={temp}",
             BINARY, "serve-delegated", unit], check=True, timeout=10)
        try:
            wait_until(lambda: cli(env, "manager-status").strip() == "delegated",
                       "delegated manager did not start")
            path = subprocess.check_output(
                ["systemctl", "--user", "show", unit, "--property=ControlGroup", "--value"],
                text=True, timeout=5).strip()
            parent = CGROUP / path.lstrip("/")
            assert (parent / "cgroup.procs").read_text().strip() == ""
            assert {"cpu", "memory"} <= set((parent / "cgroup.subtree_control").read_text().split())
            with subprocess.Popen([sys.executable, "-c", API_SERVER, ROOT / "dashboard/api.py"],
                                  env=env, stdout=subprocess.PIPE, text=True) as api, \
                    subprocess.Popen(["/bin/sleep", "60"]) as unrelated:
                try:
                    group = membership(unrelated.pid)
                    affinity = os.sched_getaffinity(unrelated.pid)
                    nice = os.getpriority(os.PRIO_PROCESS, unrelated.pid)
                    check_priorities(env, parent, int(api.stdout.readline()))
                    assert unrelated.poll() is None and membership(unrelated.pid) == group
                    assert os.sched_getaffinity(unrelated.pid) == affinity
                    assert os.getpriority(os.PRIO_PROCESS, unrelated.pid) == nice
                    print("PASS unrelated process kept its cgroup, affinity and nice value")
                finally:
                    api.terminate()
                    unrelated.terminate()
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=10)


if __name__ == "__main__":
    main()
