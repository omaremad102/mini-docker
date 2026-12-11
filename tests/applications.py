"""Exercise approved applications through the real local API and process manager."""

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from phase1 import children, test_environment, wait_until


ROOT = Path(__file__).resolve().parents[1]
API_SERVER = """
from importlib.util import module_from_spec, spec_from_file_location
import sys

spec = spec_from_file_location("test_api", sys.argv[1])
api = module_from_spec(spec)
spec.loader.exec_module(api)
with api.ThreadingHTTPServer(("127.0.0.1", 0), api.Handler) as server:
    port = server.server_port
    api.HOST = f"127.0.0.1:{port}"
    api.ORIGINS.add(f"http://{api.HOST}")
    print(port, flush=True)
    server.serve_forever()
"""


def http_request(port, path, body=None):
    payload = json.dumps(body).encode() if body is not None else None
    query = Request(f"http://127.0.0.1:{port}/api/{path}", data=payload,
                    headers={"Content-Type": "application/json"})
    try:
        response = urlopen(query, timeout=3)
    except HTTPError as error:
        response = error
    with response:
        return response.code, json.load(response)


def main():
    with test_environment() as (temp, env):
        # Use a private project copy for extra approval entries and broken executables.
        project = Path(temp) / "project"
        (project / "dashboard").mkdir(parents=True)
        apps = project / "workloads" / "apps"
        apps.mkdir(parents=True)
        (project / "build").symlink_to(ROOT / "build")
        shutil.copy2(ROOT / "dashboard/api.py", project / "dashboard/api.py")
        shutil.copy2(ROOT / "workloads/apps/timed_task.py", apps)
        shutil.copy2("/bin/sleep", apps / "local_sleep")
        (apps / "linked").symlink_to("/bin/sleep")
        (apps / "broken").write_bytes(b"\x7fELF not an executable\n")
        (apps / "broken").chmod(0o755)
        (apps / "shell").write_text("#!/bin/sh\nexit 0\n")
        (apps / "shell").chmod(0o755)
        (apps / "disabled").write_text("#!/usr/bin/python3\n")
        catalog = json.loads((ROOT / "workloads/applications.json").read_text())
        catalog.update({name: {"label": name, "file": name, "arguments": []}
                        for name in ("linked", "broken", "shell", "disabled")})
        catalog["local-sleep"] = {
            "label": "Local native sleep", "file": "local_sleep",
            "arguments": [{"label": "Seconds", "min": 1, "max": 90}],
        }
        catalog_file = apps.parent / "applications.json"
        catalog_file.write_text(json.dumps(catalog))

        def request(path, body=None):
            return http_request(port, path, body)

        def start(name, workload, args):
            return request("processes", {"name": name, "workload": workload, "arguments": args})

        def rows():
            status, data = request("processes")
            assert status == 200, data
            return {row["name"]: row for row in data["processes"]}

        def cli(*args):
            return subprocess.check_output([ROOT / "build/minidocker", *args], env=env, text=True)

        with subprocess.Popen([sys.executable, "-c", API_SERVER, project / "dashboard/api.py"],
                              env=env, stdout=subprocess.PIPE, text=True) as api:
            try:
                port = int(api.stdout.readline())
                status, listed = request("workloads")
                assert status == 200
                assert {item["id"] for item in listed["applications"]} == set(catalog)
                assert all("file" not in item for item in listed["applications"])

                for args in (["sleep"], ["sleep", True], ["sleep", 301], ["sleep", "5"],
                             ["sleep; echo invalid", 1], ["sleep", 1, "extra"]):
                    assert start("invalid", "timed-task", args)[0] == 400, args
                assert start("invalid", "/bin/sh", [])[0] == 400
                assert request("processes", {"name": "invalid", "workload": "timed-task",
                                             "path": "/bin/sh"})[0] == 400
                for workload in ("linked", "shell", "disabled"):
                    status, data = start("invalid", workload, [])
                    assert status == 400 and "executable" in data["error"], data

                catalog["bad-path"] = {"label": "Outside", "file": "../local_sleep", "arguments": []}
                catalog_file.write_text(json.dumps(catalog))
                status, data = start("invalid", "bad-path", [])
                assert status == 503 and "approval list" in data["error"], data
                del catalog["bad-path"]
                catalog_file.write_text(json.dumps(catalog))
                print("PASS only approved IDs, path types, argument counts, and typed values are accepted")

                status, data = start("broken-app", "broken", [])
                assert status == 503 and "Exec format error" in data["error"], data
                manager = next(pid for pid in children(os.getpid()) if pid != api.pid)
                assert children(manager) == [] and rows() == {}
                plain = project / "plain_executable"
                marker = project / "shell-fallback"
                plain.write_text(f"echo ran > '{marker}'\n")
                plain.chmod(0o755)
                result = subprocess.run([ROOT / "build/minidocker", "run", "--name", "plain",
                                         "--direct", "--", plain], env=env,
                                        capture_output=True, text=True, timeout=3)
                assert result.returncode != 0 and "Exec format error" in result.stderr
                assert not marker.exists() and children(manager) == []
                print("PASS kernel launch failure is reaped and direct launch has no shell fallback")

                assert start("instant", "timed-task", ["sleep", 0])[0] == 201
                wait_until(lambda: children(manager) == [] and "instant" not in rows(),
                           "immediate exit was not reaped")
                print("PASS approved Python application exits immediately and is reaped")

                assert start("long-app", "local-sleep", [60])[0] == 201
                assert start("cpu-app", "timed-task", ["cpu", 30])[0] == 201
                assert start("long-app", "local-sleep", [1])[0] == 409

                def sampled():
                    active = rows()
                    return all(active[name]["cpu"] is not None and active[name]["ram"] is not None
                               for name in ("long-app", "cpu-app"))

                wait_until(sampled, "approved workloads did not have CPU and RAM samples")
                active = rows()
                assert active["long-app"]["cpu"] < 5
                assert active["cpu-app"]["cpu"] > active["long-app"]["cpu"] + 10
                assert active["cpu-app"]["ram"] > 0
                assert "long-app" in cli("ps") and "cpu-app" in cli("ps")
                for name, expected in (("long-app", b"60"), ("cpu-app", b"30")):
                    pid = active[name]["pid"]
                    assert Path(f"/proc/{pid}/cmdline").read_bytes().rstrip(b"\0").split(b"\0")[-1] == expected
                    assert request("processes/stop", {"name": name, "pid": pid})[0] == 200
                    assert not Path(f"/proc/{pid}").exists()
                assert rows() == {} and children(manager) == []
                print("PASS native sleep and Python CPU task run together, report real stats, and stop cleanly")
            finally:
                if api.poll() is None:
                    api.terminate()


if __name__ == "__main__":
    main()
