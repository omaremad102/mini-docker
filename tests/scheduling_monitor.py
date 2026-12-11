"""Test live scheduling data and perf recordings against managed Linux workloads."""

import os
from pathlib import Path
import subprocess
import sys
import time
from urllib.parse import urlencode

from applications import API_SERVER, ROOT, http_request
from limits import counters, membership
from phase1 import test_environment, wait_until


BINARY = ROOT / "build/minidocker"


def cli(env, *args):
    return subprocess.check_output([BINARY, *map(str, args)], env=env, text=True, timeout=8)


def compare_proc(snapshot):
    path = Path(f"/proc/{snapshot['pid']}")
    fields = (path / "stat").read_text().rsplit(")", 1)[1].split()
    for key, index in (("priority", 15), ("nice", 16), ("last_cpu", 36), ("policy", 38)):
        assert snapshot[key] == int(fields[index]), (key, snapshot, fields)
    assert snapshot["state"] == fields[0] == "T"
    cpu_seconds = (int(fields[11]) + int(fields[12])) / os.sysconf("SC_CLK_TCK")
    assert abs(snapshot["cpu_seconds"] - cpu_seconds) < 1e-6
    status = dict(line.split(":", 1) for line in (path / "status").read_text().splitlines())
    assert snapshot["voluntary_switches"] == int(status["voluntary_ctxt_switches"])
    assert snapshot["nonvoluntary_switches"] == int(status["nonvoluntary_ctxt_switches"])
    if (path / "schedstat").is_file():
        assert snapshot["thread_runtime_ns"] == int((path / "schedstat").read_text().split()[0])
    else:
        assert snapshot["thread_runtime_ns"] is None
    if (path / "sched").is_file():
        switches = [line.split(":")[1] for line in (path / "sched").read_text().splitlines()
                    if line.split(":")[0].strip() == "nr_switches"]
        assert snapshot["thread_switches"] == (int(switches[0]) if switches else None)
    else:
        assert snapshot["thread_switches"] is None


def check_monitor(env, port):
    def request(path, body=None, status=200):
        code, data = http_request(port, path, body)
        assert code == status, (path, code, data)
        return data

    def start(name, workload="cpu", **limits):
        request("processes", {"name": name, "workload": workload, **limits}, 201)
        return next(row["pid"] for row in request("processes")["processes"] if row["name"] == name)

    def sample(name, pid, status=200):
        return request("processes/sched?" + urlencode({"name": name, "pid": pid}), status=status)

    def act(action, name, pid):
        request("processes/" + action, {"name": name, "pid": pid})

    pid = start("quota", cpu_limit=50, cpuPriority="high")
    group = membership(pid)
    cpu, *other_cpus = sorted(os.sched_getaffinity(pid))
    os.sched_setaffinity(pid, {cpu})
    wait_until(lambda: sample("quota", pid)["cgroup"]["throttled_periods"] > 0,
               "the workload did not throttle")
    before = sample("quota", pid)
    assert before["trace"] is None
    assert before["cgroup"]["scope"] == "workload"
    assert before["cgroup"]["cpu_weight"] == 200
    assert (before["cgroup"]["quota_us"], before["cgroup"]["period_us"]) == (50000, 100000)
    trace_args = {"name": "quota", "pid": pid, "instance": before["instance"]}
    wrong_instance = str(int(before["instance"]) + 1)
    request(f"processes/sched?name=quota&pid={pid}&instance={wrong_instance}", status=409)
    request("processes/trace", {**trace_args, "instance": wrong_instance, "action": "start"}, 409)
    code, message = http_request(port, "processes/trace", {**trace_args, "action": "start"})
    if code == 503 and any(error in message["error"] for error in
                           ("Permission denied", "Operation not permitted", "Function not implemented",
                            "Operation not supported", "No such device")):
        assert not os.getenv("MINIDOCKER_REQUIRE_TRACE"), message
        print(f"SKIP per-task perf recording: {message['error']}")
        act("pause", "quota", pid)
    else:
        assert code == 200, message
        request("processes/trace", {**trace_args, "action": "start"}, 409)
        wait_until(lambda: len(sample("quota", pid)["trace"]["intervals"]) >= 3,
                   "no paired intervals were recorded")
        if other_cpus:
            act("pause", "quota", pid)
            os.sched_setaffinity(pid, {other_cpus[0]})
            act("resume", "quota", pid)
            wait_until(lambda: any(event["cpu"] == other_cpus[0] and event["migrated_from"] == cpu
                                   for event in sample("quota", pid)["trace"]["intervals"]),
                       "no migration was recorded between paired intervals")
        act("pause", "quota", pid)
        request("processes/trace", {**trace_args, "action": "stop"})
        traced = sample("quota", pid)
        trace = traced["trace"]
        assert trace and not trace["active"]
        events = trace["intervals"]
        assert 3 <= len(events) <= 128
        assert trace["switch_ins"] >= len(events) and trace["switch_outs"] >= len(events)
        assert all(0 <= event["start_ns"] < event["end_ns"] <= trace["elapsed_ns"] for event in events)
        assert all(left["end_ns"] <= right["start_ns"] for left, right in zip(events, events[1:]))
        assert sum(event["end_ns"] - event["start_ns"] for event in events) == trace["runtime_ns"]
        scheduler_delta = (traced["thread_runtime_ns"] - before["thread_runtime_ns"]) / 1e9
        trace_runtime = trace["runtime_ns"] / 1e9
        assert scheduler_delta * 0.50 <= trace_runtime <= scheduler_delta + 0.05, (trace, scheduler_delta)
        print(f"PASS perf paired {len(events)} intervals, {trace_runtime:.3f}s paired versus "
              f"{scheduler_delta:.3f}s schedstat, {trace['lost']} lost, {trace['partial']} partial")

    stopped = sample("quota", pid)
    compare_proc(stopped)
    kernel_group = counters(group)
    assert 0 < stopped["cgroup"]["periods"] <= kernel_group["nr_periods"]
    assert 0 < stopped["cgroup"]["throttled_periods"] <= kernel_group["nr_throttled"]
    assert 0 < stopped["cgroup"]["throttled_us"] <= kernel_group["throttled_usec"]
    assert f"pid\t{pid}\n" in cli(env, "sched", "quota", pid)
    act("resume", "quota", pid)
    wait_until(lambda: sample("quota", pid)["state"] != "T", "resume was not visible")
    act("stop", "quota", pid)
    sample("quota", pid, 404)
    replacement = start("quota", "sleep")
    assert replacement != pid
    sample("quota", pid, 409)
    request("processes/trace", {**trace_args, "action": "start"}, 409)
    shared = sample("quota", replacement)["cgroup"]
    assert shared["scope"] == "shared" and shared["cpu_weight"] == 100 and shared["quota_us"] is None
    act("stop", "quota", replacement)
    for query in ("?name=quota", "?name=quota&pid=0", "?name=bad%2Fname&pid=1"):
        request("processes/sched" + query, status=400)
    sample("unmanaged", os.getpid(), 404)
    request("processes/trace", {"name": "unmanaged", "pid": os.getpid(), "action": "start",
                                "instance": before["instance"]}, 404)
    cli(env, "run", "--name", "natural", "--", "/bin/sleep", "0.6")
    natural = next(row["pid"] for row in request("processes")["processes"] if row["name"] == "natural")
    sample("natural", natural)
    wait_until(lambda: http_request(port, f"processes/sched?name=natural&pid={natural}")[0] == 404,
               "naturally exited process remained available")
    print("PASS proc fields, quota and throttling, pause/resume, exit, shared scope and PID checks")

    if code == 200:
        cli(env, "run", "--name", "periodic", "--", sys.executable, "-c",
            "import time\nwhile True: time.sleep(0.015)")
        periodic = next(row["pid"] for row in request("processes")["processes"] if row["name"] == "periodic")
        instance = sample("periodic", periodic)["instance"]
        request("processes/trace", {"name": "periodic", "pid": periodic, "action": "start", "instance": instance})
        deadline = time.monotonic() + 13
        while (bounded := sample("periodic", periodic)["trace"])["active"] and time.monotonic() < deadline:
            time.sleep(0.2)
        assert not bounded["active"] and bounded["elapsed_ns"] == 10_000_000_000
        assert len(bounded["intervals"]) == 128 and bounded["trimmed"] > 0
        act("stop", "periodic", periodic)
        print(f"PASS recording stopped at 10s, retaining 128 intervals and reporting {bounded['trimmed']} omitted")

    pair = [(name, start(name, cpuPriority=name)) for name in ("low", "high")]
    common = set.intersection(*(os.sched_getaffinity(pid) for _, pid in pair))
    for _, pid in pair:
        os.sched_setaffinity(pid, {max(common)})
    first = [sample(name, pid) for name, pid in pair]
    time.sleep(3)
    last = [sample(name, pid) for name, pid in pair]
    deltas = [end["cpu_seconds"] - start["cpu_seconds"] for start, end in zip(first, last)]
    group_deltas = [(end["cgroup"]["usage_us"] - start["cgroup"]["usage_us"]) / 1e6
                    for start, end in zip(first, last)]
    assert [data["cgroup"]["cpu_weight"] for data in last] == [50, 200]
    assert all(abs(proc - group) < 0.12 for proc, group in zip(deltas, group_deltas))
    assert deltas[0] > 0 and deltas[1] > 1.5 * deltas[0], deltas
    for name, pid in pair:
        act("stop", name, pid)
    print(f"PASS contending processes: Low {deltas[0]:.2f}s, High {deltas[1]:.2f}s CPU time "
          f"against cgroup {group_deltas[0]:.3f}s and {group_deltas[1]:.3f}s")


def main():
    with test_environment() as (_, env):
        cli(env, "run", "--name", "standalone", "--", "/bin/sleep", "60")
        assert "cgroup_scope\tN/A\n" in cli(env, "sched", "standalone")
        cli(env, "stop", "standalone")
        print("PASS missing managed cgroup data is explicitly unavailable")

    with test_environment() as (temp, env):
        unit = f"minidocker-manager-scheduling-test-{os.getpid()}.service"
        subprocess.run(
            ["systemd-run", "--user", "--collect", f"--unit={unit}", "--property=Type=exec",
             "--property=Delegate=cpu memory", "--property=DelegateSubgroup=manager",
             "--property=RuntimeMaxSec=60s", f"--setenv=TMPDIR={temp}", BINARY, "serve-delegated", unit],
            check=True, timeout=10)
        try:
            wait_until(lambda: cli(env, "manager-status").strip() == "delegated", "manager did not start")
            with subprocess.Popen([sys.executable, "-c", API_SERVER, ROOT / "dashboard/api.py"],
                                  env=env, stdout=subprocess.PIPE, text=True) as api:
                try:
                    check_monitor(env, int(api.stdout.readline()))
                finally:
                    api.terminate()
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=10)


if __name__ == "__main__":
    main()
