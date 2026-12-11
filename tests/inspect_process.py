"""Compare the CLI and local PCB API with real Linux process information."""

import json
import os
from pathlib import Path
import subprocess
import sys
from urllib.parse import urlencode

from applications import API_SERVER, ROOT, http_request
from limits import MIB, membership
from phase1 import test_environment, wait_until


WORKLOAD = """
import ctypes
import os
from pathlib import Path
import sys
from threading import Event, Thread

folder = Path(sys.argv[1])
if sys.argv[2] == "private":
    assert ctypes.CDLL(None).prctl(4, 0, 0, 0, 0) == 0  # PR_SET_DUMPABLE
    (folder / "private-ready").touch()
else:
    ctypes.CDLL(None).prctl(15, b"pcb ) sample", 0, 0, 0)  # PR_SET_NAME
    os.nice(4)
    path = folder / (("<b>literal</b>".replace("/", "_") + "%20-") + "x" * 190 + "\\nfile")
    path.write_text("INSPECTOR_MUST_NOT_READ_THIS_CONTENT")
    files = [os.open(path, os.O_RDONLY) for _ in range(42)]
    (folder / "public-ready").write_text(str(path))
event = Event()
Thread(target=event.wait, daemon=True).start()
event.wait()
"""


def linux_values(pid):
    proc = Path(f"/proc/{pid}")
    stat = (proc / "stat").read_text().rsplit(")", 1)[1].split()
    status = dict(line.split(":", 1) for line in (proc / "status").read_text().splitlines())
    return {
        "state": stat[0], "ppid": int(stat[1]), "priority": int(stat[15]),
        "nice": int(stat[16]), "threads": int(stat[17]),
        "rss_kib": int(status["VmRSS"].split()[0]),
        "virtual_kib": int(status["VmSize"].split()[0]),
        "voluntary_switches": int(status["voluntary_ctxt_switches"]),
        "nonvoluntary_switches": int(status["nonvoluntary_ctxt_switches"]),
    }


def check_processes(folder, env, port):
    def cli(*args):
        return subprocess.run([ROOT / "build/minidocker", *map(str, args)], env=env,
                              capture_output=True, text=True, timeout=5)

    def run(*args):
        result = cli(*args)
        assert result.returncode == 0, result.stderr
        return result.stdout

    def request(path, body=None, status=200):
        code, data = http_request(port, path, body)
        assert code == status, (path, code, data)
        return data

    def inspect(name, pid, status=200):
        return request("processes/inspect?" + urlencode({"name": name, "pid": pid}), status=status)

    def pid_for(name):
        return next(row["pid"] for row in request("processes")["processes"] if row["name"] == name)

    run("run", "--name", "pcb", "--cpu", 50, "--memory", 128, "--",
        sys.executable, "-c", WORKLOAD, folder, "public")
    pid = pid_for("pcb")
    marker = folder / "public-ready"
    wait_until(lambda: marker.exists() and linux_values(pid)["threads"] == 2,
               "test workload did not open its descriptors and start its second thread")
    wait_until(lambda: inspect("pcb", pid)["cpu_percent"] is not None, "CPU sample unavailable")
    expected = linux_values(pid)
    inspected = inspect("pcb", pid)
    assert inspected["name"] == "pcb" and inspected["pid"] == pid
    assert f"pid\t{pid}\n" in run("inspect", "pcb")
    assert f"ppid\t{expected['ppid']}\n" in run("inspect", "pcb", pid)
    assert inspected["state_description"] == "Interruptible sleep"
    assert expected["nice"] == 4 and expected["threads"] == 2
    assert expected["rss_kib"] > 0 and expected["virtual_kib"] >= expected["rss_kib"]
    for key, value in expected.items():
        assert inspected[key] == value, (key, value, inspected[key])
    assert (inspected["cpu_limit"], inspected["memory_limit"]) == (50, 128)
    group = membership(pid)
    assert (group / "cpu.max").read_text().strip() == "50000 100000"
    assert (group / "memory.max").read_text().strip() == str(128 * MIB)

    assert inspected["fds_truncated"] is True and len(inspected["fds"]) == 32
    assert len({fd["number"] for fd in inspected["fds"]}) == 32
    descriptors = {fd["number"]: fd["target"] for fd in inspected["fds"]}
    assert descriptors[0] == "/dev/null"
    assert marker.read_text().replace("\n", r"\n") in descriptors.values()
    assert "INSPECTOR_MUST_NOT_READ_THIS_CONTENT" not in json.dumps(inspected)
    print("PASS PID/PPID, state, priority, nice, threads, RSS, VmSize, CPU, cgroups, context switches and 32 bounded FD targets")
    print("LIVE EXAMPLE", json.dumps({key: value for key, value in inspected.items() if key != "fds"}
                                     | {"example_fd": inspected["fds"][0]}))

    request("processes/pause", {"name": "pcb", "pid": pid})
    assert inspect("pcb", pid)["state"] == linux_values(pid)["state"] == "T"
    request("processes/resume", {"name": "pcb", "pid": pid})
    wait_until(lambda: inspect("pcb", pid)["state"] in {"R", "S", "D"},
               "inspection did not update after resume")
    request("processes/stop", {"name": "pcb", "pid": pid})
    inspect("pcb", pid, 404)
    assert cli("inspect", "pcb").returncode != 0
    assert not group.exists()
    print("PASS live inspection of pause, resume, stop and cgroup cleanup")

    run("run", "--name", "pcb", "--", sys.executable, "-c", WORKLOAD, folder, "private")
    wait_until((folder / "private-ready").exists, "private workload did not become ready")
    replacement = pid_for("pcb")
    assert replacement != pid
    inspect("pcb", pid, 409)
    assert "process changed" in cli("inspect", "pcb", pid).stderr
    assert "names may contain" in cli("inspect", "../bad").stderr
    for query in ("", "?name=pcb", "?name=pcb&pid=0", "?name=pcb&pid=2147483648",
                  "?name=pcb&pid=1&pid=2", "?name=pcb&pid=abc", "?name=%00&pid=1"):
        request("processes/inspect" + query, status=400)
    inspect("../bad", replacement, 400)
    inspect(str(os.getpid()), os.getpid(), 404)
    inspect("pcb", os.getpid(), 409)
    private = inspect("pcb", replacement)
    assert private["fds"] is None or all(fd["target"] is None for fd in private["fds"]), private
    wire = run("inspect", "pcb", replacement)
    assert "fds_truncated\tN/A" in wire or all(
        line.endswith("\tN/A") for line in wire.splitlines() if line.startswith("fd\t"))
    request("processes/stop", {"name": "pcb", "pid": replacement})
    run("run", "--name", "brief", "--", "/bin/sleep", "0.2")
    brief = pid_for("brief")
    wait_until(lambda: http_request(port, f"processes/inspect?name=brief&pid={brief}")[0] == 404,
               "naturally exited workload still inspectable")
    print("PASS invalid names and PIDs, unrelated and stale PID rejection, inaccessible FDs and natural exit")


def main():
    with test_environment() as (temp, env):
        unit = f"minidocker-manager-inspect-test-{os.getpid()}.service"
        binary = ROOT / "build/minidocker"
        subprocess.run(
            ["systemd-run", "--user", "--collect", f"--unit={unit}", "--property=Type=exec",
             "--property=Delegate=cpu memory", "--property=DelegateSubgroup=manager",
             "--property=RuntimeMaxSec=60s", f"--setenv=TMPDIR={temp}",
             binary, "serve-delegated", unit], check=True, timeout=10)
        try:
            wait_until(lambda: subprocess.check_output([binary, "manager-status"], env=env,
                                                       text=True).strip() == "delegated",
                       "delegated manager did not start")
            with subprocess.Popen([sys.executable, "-c", API_SERVER, ROOT / "dashboard/api.py"],
                                  env=env, stdout=subprocess.PIPE, text=True) as api:
                try:
                    check_processes(Path(temp), env, int(api.stdout.readline()))
                finally:
                    api.terminate()
        finally:
            subprocess.run(["systemctl", "--user", "stop", unit], check=True, timeout=10)


if __name__ == "__main__":
    main()
