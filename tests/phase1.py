"""Integration checks for the Phase 1 CLI. Run from the project root."""

import ctypes
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import tempfile
import time


def children(pid):
    return [int(child) for child in
            Path(f"/proc/{pid}/task/{pid}/children").read_text().split()]


def wait_until(condition, description):
    deadline = time.monotonic() + 4
    while not condition():
        if time.monotonic() >= deadline:
            raise AssertionError(description)
        time.sleep(0.02)


@contextmanager
def test_environment():

    # Adopt the detached test manager so this script can reap it during cleanup.
    pr_set_child_subreaper = 36
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(pr_set_child_subreaper, 1, 0, 0, 0) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))

    with tempfile.TemporaryDirectory(prefix="minidocker-test-", dir="/tmp") as temp:
        env = dict(os.environ, TMPDIR=temp)
        try:
            yield temp, env
        finally:
            # Adopt and reap any managed children left when the test manager exits.
            while owned := children(os.getpid()):
                for pid in owned:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)


def main():
    binary = Path(sys.argv[1] if len(sys.argv) > 1 else "build/minidocker").resolve()

    with test_environment() as (temp, env):
        def invoke(*args):
            return subprocess.run([binary, *args], env=env, text=True,
                                  capture_output=True, timeout=8)

        def cli(*args):
            result = invoke(*args)
            assert result.returncode == 0, result.stderr
            return result.stdout

        def reject(args, message):
            result = invoke(*args)
            assert result.returncode != 0, result.stdout
            assert message in result.stderr, result.stderr

        def pid_from(output):
            match = re.search(r"\(PID (\d+)\)", output)
            assert match, output
            return int(match[1])

        def gone(pid):
            return not Path(f"/proc/{pid}").exists()

        assert "run --name" in cli("--help")
        assert cli("ps").split() == ["NAME", "PID", "STATUS", "CPU", "RAM"]
        print("PASS help and empty process list")

        # Leave behind a socket with no listener, as after a manager crash.
        runtime = Path(temp) / f"minidocker-{os.geteuid()}"
        with socket.socket(socket.AF_UNIX) as stale:
            stale.bind(str(runtime / "manager.sock"))

        args = ("run", "--name", "test1", "--", "/bin/sleep", "60")
        with ThreadPoolExecutor(max_workers=2) as pool:
            attempts = [pool.submit(invoke, *args) for _ in range(2)]
            first, second = sorted((attempt.result() for attempt in attempts),
                                   key=lambda result: result.returncode)
        assert first.returncode == 0, first.stderr
        assert second.returncode != 0 and "already exists" in second.stderr, second
        pid = pid_from(first.stdout)
        proc = Path(f"/proc/{pid}")
        assert (proc / "cmdline").read_bytes().split(b"\0")[:2] == [b"/bin/sleep", b"60"]
        manager = int(next(line.split()[1] for line in (proc / "status")
                           .read_text().splitlines() if line.startswith("PPid:")))
        assert manager in children(os.getpid())
        row = cli("ps").splitlines()[1].split()
        assert row[:3] == ["test1", str(pid), "Running"], row
        print("PASS stale socket recovery, concurrent startup, real sleep, and listing")

        reject(("run", "--name", "test1", "--", "/bin/sleep", "60"), "already exists")
        assert children(manager) == [pid]
        reject(("run", "--name", "bad", "--", "/no-such-minidocker-executable"),
               "No such file or directory")
        assert "bad" not in cli("ps").split() and children(manager) == [pid]
        print("PASS duplicate names and invalid executables are rejected")

        with subprocess.Popen(["/bin/sleep", "60"]) as unrelated:
            try:
                cli("stop", "test1")
                assert gone(pid) and "test1" not in cli("ps").split()
                reject(("stop", "test1"), "no running process")
                assert unrelated.poll() is None
            finally:
                if unrelated.poll() is None:
                    unrelated.terminate()
        print("PASS stop reaps the managed process and leaves an unrelated sleep running")

        pid = pid_from(cli("run", "--name", "test1", "--", "/bin/sleep", "0.2"))
        wait_until(lambda: gone(pid), "manager did not reap a naturally exited process")
        assert cli("ps").split() == ["NAME", "PID", "STATUS", "CPU", "RAM"]
        assert children(manager) == []
        print("PASS natural exit, name reuse, and no remaining manager children or zombies")

        stale_pid = pid
        ready = str(Path(temp) / "ready")
        pid = pid_from(cli("run", "--name", "test1", "--", "/bin/sh", "-c",
                           'trap "" TERM; : > "$1"; exec /bin/sleep 60', "sh", ready))
        wait_until(lambda: Path(ready).exists(), "child did not install the SIGTERM ignore")
        reject(("stop", "test1", str(stale_pid)), "process changed")
        assert not gone(pid)
        print("PASS stop with a stale PID leaves the replacement process running")
        cli("stop", "test1", str(pid))
        assert gone(pid) and children(manager) == []
        print("PASS SIGKILL fallback and reaping when SIGTERM is ignored")


if __name__ == "__main__":
    main()
