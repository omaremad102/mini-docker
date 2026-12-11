"""Verify real resource limits with a temporary systemd user unit."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

from applications import API_SERVER, http_request
from phase1 import test_environment, wait_until


ROOT = Path(__file__).resolve().parents[1]
CGROUP = Path("/sys/fs/cgroup")
MIB = 1024 * 1024


def membership(pid):
    entry = Path(f"/proc/{pid}/cgroup").read_text().strip()
    assert entry.startswith("0::/")
    return CGROUP / entry[4:]


def counters(group):
    return dict((key, int(value)) for key, value in
                (line.split() for line in (group / "cpu.stat").read_text().splitlines()))


def cpu_ticks(pid):
    fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
    return int(fields[11]) + int(fields[12])


def cpu_percent(pid):
    start = time.monotonic()
    before = cpu_ticks(pid)
    time.sleep(4)
    elapsed = time.monotonic() - start
    return (cpu_ticks(pid) - before) * 100 / (os.sysconf("SC_CLK_TCK") * elapsed)


def main():
    with test_environment() as (temp, env):
        def cli(*args):
            return subprocess.run([ROOT / "build/minidocker", *args], env=env,
                                  capture_output=True, text=True, timeout=8, check=True).stdout

        # A limited request must not start an ordinary manager or run the program.
        try:
            cli("run", "--name", "uncapped-error", "--cpu", "50", "--", "/bin/sleep", "60")
        except subprocess.CalledProcessError as error:
            assert "delegated manager" in error.stderr, error.stderr
        else:
            raise AssertionError("limited launch succeeded without delegation")
        assert cli("manager-status").strip() == "absent"
        print("PASS limits fail closed without a delegated manager")

        unit = f"minidocker-manager-test-{os.getpid()}.service"
        command = ["systemd-run", "--user", "--collect", f"--unit={unit}",
                   "--property=Type=exec", "--property=Delegate=cpu memory",
                   "--property=DelegateSubgroup=manager", "--property=RuntimeMaxSec=60s",
                   f"--setenv=TMPDIR={temp}", ROOT / "build/minidocker", "serve-delegated", unit]
        project = Path(temp) / "project"
        (project / "dashboard").mkdir(parents=True)
        apps = project / "workloads" / "apps"
        apps.mkdir(parents=True)
        (project / "build").symlink_to(ROOT / "build")
        shutil.copy2(ROOT / "dashboard/api.py", project / "dashboard/api.py")
        shutil.copy2(ROOT / "workloads/apps/timed_task.py", apps)
        marker = project / "memory-ready"
        memory_app = apps / "memory_sample.py"
        memory_app.write_text(f'''#!/usr/bin/python3
from pathlib import Path
import os
import time

membership = Path("/proc/self/cgroup").read_text().strip()
group = Path("/sys/fs/cgroup") / membership.removeprefix("0::/")
assert (group / "memory.max").read_text().strip() == "{128 * MIB}"
memory = bytearray(48 * 1024 * 1024)
for offset in range(0, len(memory), os.sysconf("SC_PAGE_SIZE")):
    memory[offset] = 1
Path({str(marker)!r}).write_text(str(group))
time.sleep(20)
''')
        memory_app.chmod(0o755)
        catalog = json.loads((ROOT / "workloads/applications.json").read_text())
        catalog["memory-sample"] = {"label": "Memory sample", "file": memory_app.name, "arguments": []}
        (apps.parent / "applications.json").write_text(json.dumps(catalog))

        subprocess.run(command, env=env, check=True, timeout=10)
        try:
            wait_until(lambda: cli("manager-status").strip() == "delegated",
                       "delegated manager did not listen")
            control_group = subprocess.check_output(
                ["systemctl", "--user", "show", unit, "--property=ControlGroup", "--value"],
                text=True, timeout=5).strip()
            parent = CGROUP / control_group.lstrip("/")
            assert (parent / "cgroup.procs").read_text().strip() == ""
            assert {"cpu", "memory"} <= set((parent / "cgroup.subtree_control").read_text().split())
            with subprocess.Popen([sys.executable, "-c", API_SERVER, project / "dashboard/api.py"],
                                  env=env, stdout=subprocess.PIPE, text=True) as api:
                try:
                    port = int(api.stdout.readline())

                    def start(name, workload, cpu=0, memory=0, args=()):
                        return http_request(port, "processes", {
                            "name": name, "workload": workload, "arguments": list(args),
                            "cpu_limit": cpu, "memory_limit": memory,
                        })

                    def rows():
                        status, data = http_request(port, "processes")
                        assert status == 200, data
                        return {row["name"]: row for row in data["processes"]}

                    def stop(name, pid):
                        status, data = http_request(port, "processes/stop", {"name": name, "pid": pid})
                        assert status == 200, data

                    for cpu, memory in ((True, 0), (49, 0), (0, 129), (0, "128")):
                        assert start("bad", "sleep", cpu, memory)[0] == 400
                    assert rows() == {}
                    print("PASS API rejects invalid CPU and memory limits")

                    assert start("baseline", "cpu")[0] == 201
                    baseline = rows()["baseline"]
                    assert baseline["cpu_limit"] == baseline["memory_limit"] == 0
                    assert membership(baseline["pid"]) == parent / "manager"
                    baseline_cpu = cpu_percent(baseline["pid"])
                    stop("baseline", baseline["pid"])

                    assert start("capped", "cpu", cpu=50)[0] == 201
                    capped = rows()["capped"]
                    group = membership(capped["pid"])
                    assert group.parent == parent and group != parent / "manager"
                    assert capped["cpu_limit"] == 50 and capped["memory_limit"] == 0
                    assert (group / "cpu.max").read_text().strip() == "50000 100000"
                    before = counters(group)
                    capped_cpu = cpu_percent(capped["pid"])
                    after = counters(group)
                    throttled = after["nr_throttled"] - before["nr_throttled"]
                    assert baseline_cpu > 80 and 43 <= capped_cpu <= 57 and throttled > 0
                    print(f"PASS real CPU limit: baseline {baseline_cpu:.2f}%, capped {capped_cpu:.2f}%, "
                          f"{throttled} throttled periods")

                    assert start("memory", "memory-sample", memory=128)[0] == 201
                    wait_until(marker.exists, "memory sample did not start in its cgroup")
                    memory = rows()["memory"]
                    memory_group = membership(memory["pid"])
                    assert memory_group == Path(marker.read_text()) and memory_group != group
                    assert memory["memory_limit"] == 128 and memory["cpu_limit"] == 0
                    assert (memory_group / "memory.max").read_text().strip() == str(128 * MIB)
                    readings = []
                    for _ in range(3):
                        readings.append(int((memory_group / "memory.current").read_text()))
                        time.sleep(0.15)
                    assert all(48 * MIB <= value < 128 * MIB for value in readings)
                    print(f"PASS memory limit: {128 * MIB} bytes, memory.current samples {readings}")
                    assert set(rows()) == {"capped", "memory"}
                    assert {"capped", "memory"}.issubset(cli("ps").split())

                    stop("memory", memory["pid"])
                    wait_until(lambda: not memory_group.exists(), "stopped memory cgroup remained")
                    assert "capped" in rows() and group.exists()
                    stop("capped", capped["pid"])
                    wait_until(lambda: not group.exists(), "stopped CPU cgroup remained")
                    print("PASS independent workloads, CLI listing, PID-checked stop, and cgroup cleanup")

                    assert start("brief", "timed-task", cpu=25, args=("sleep", 0))[0] == 201
                    wait_until(lambda: not rows() and not list(parent.glob("workload-*")),
                               "naturally exited workload cgroup remained")
                    try:
                        cli("run", "--name", "missing", "--memory", "64", "--", "/missing-minidocker-app")
                    except subprocess.CalledProcessError as error:
                        assert "No such file" in error.stderr, error.stderr
                    else:
                        raise AssertionError("invalid executable unexpectedly started")
                    wait_until(lambda: not list(parent.glob("workload-*")),
                               "failed launch cgroup remained")
                    print("PASS natural exits and failed execs clean up their cgroups")
                finally:
                    if api.poll() is None:
                        api.terminate()
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=10)
        wait_until(lambda: not parent.exists(), "test unit cgroup was not removed")
        print("PASS temporary delegated unit cleaned up")


if __name__ == "__main__":
    main()
