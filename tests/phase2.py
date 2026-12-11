"""Check CPU, RAM, and live monitoring. Run from the project root."""

import os
from pathlib import Path
import pty
import select
import signal
import subprocess
import sys
import time

from phase1 import children, test_environment, wait_until


def table(output):
    heading, *lines = output.splitlines()
    assert heading.split() == ["NAME", "PID", "STATUS", "CPU", "RAM"], output
    return {parts[0]: parts[1:] for parts in (line.split() for line in lines) if parts}


def rss_mb(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    rss = next(line for line in status.splitlines() if line.startswith("VmRSS:"))
    return int(rss.split()[1]) / 1024


def main():
    build = Path(sys.argv[1] if len(sys.argv) > 1 else "build").resolve()
    binary = build / "minidocker"
    with test_environment() as (_, env):
        def cli(*args):
            result = subprocess.run([binary, *args], env=env, capture_output=True,
                                    text=True, timeout=5)
            assert result.returncode == 0, result.stderr
            return result.stdout

        assert "minidocker stats" in cli("--help")
        cli("run", "--name", "sleeper", "--", "/bin/sleep", "60")
        cli("run", "--name", "busy", "--", str(build / "cpu_test"))

        def sampled():
            rows = table(cli("ps"))
            return all(rows[name][2].endswith("%") for name in ("sleeper", "busy"))

        wait_until(sampled, "CPU values did not appear after the sampling interval")
        rows = table(cli("ps"))
        sleep_cpu, busy_cpu = [float(rows[name][2].rstrip("%"))
                               for name in ("sleeper", "busy")]
        assert sleep_cpu < 5 and busy_cpu > sleep_cpu + 10, rows
        print(f"PASS CPU sampling — sleeper {sleep_cpu:.1f}%, busy {busy_cpu:.1f}%")

        for name, (pid, state, _, ram, unit) in rows.items():
            expected = rss_mb(pid)
            assert state == "Running" and unit == "MB", rows
            assert expected > 0 and abs(float(ram) - expected) <= 0.051, (rows, expected)
            print(f"PASS RAM for {name} — {ram} MB shown, {expected:.3f} MiB from VmRSS")

        # A controlling terminal lets the test send a real Ctrl+C keystroke.
        monitor, terminal = pty.fork()
        if monitor == 0:
            os.execve(binary, [str(binary), "stats"], env)

        screen = ""
        clear_screen = "\x1b[H\x1b[2J"

        def await_frame(predicate):
            nonlocal screen
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                readable, _, _ = select.select([terminal], [], [], deadline - time.monotonic())
                if not readable:
                    break
                screen += os.read(terminal, 8192).decode()
                frames = screen.split(clear_screen)[1:]
                if frames and frames[-1].endswith("\r\n"):
                    rows = table(frames[-1])
                    if predicate(len(frames), rows):
                        return len(frames), time.monotonic()
            raise AssertionError("expected stats frame was not displayed")

        try:
            first, first_time = await_frame(lambda _, frame: set(frame) == {"sleeper", "busy"})
            second, second_time = await_frame(lambda count, _: count > first)
            interval = second_time - first_time
            assert 0.7 <= interval <= 2.0, interval
            print(f"PASS live terminal refresh — {interval:.2f} seconds between frames")

            short_run = cli("run", "--name", "brief", "--", "/bin/sleep", "1.8")
            brief_pid = int(short_run.split()[-1].rstrip(")"))
            seen, _ = await_frame(lambda count, frame: count > second and "brief" in frame)
            await_frame(lambda count, frame: count > seen and "brief" not in frame)
            assert not Path(f"/proc/{brief_pid}").exists()
            assert set(table(cli("ps"))) == {"sleeper", "busy"}
            cli("stop", "sleeper")
            await_frame(lambda _, frame: set(frame) == {"busy"})
            print("PASS manager remains responsive, natural exits are reaped, and live rows update")

            os.write(terminal, b"\x03")
            status = None

            def monitor_exited():
                nonlocal status
                pid, exit_status = os.waitpid(monitor, os.WNOHANG)
                if pid == monitor:
                    status = exit_status
                    return True
                return False

            wait_until(monitor_exited, "stats did not exit after Ctrl+C")
            assert os.WIFSIGNALED(status) and os.WTERMSIG(status) == signal.SIGINT
            busy_pid = rows["busy"][0]
            assert table(cli("ps"))["busy"][0] == busy_pid
            assert Path(f"/proc/{busy_pid}").exists()
            print("PASS terminal Ctrl+C stops monitoring and leaves the workload running")
        finally:
            os.close(terminal)

        cli("stop", "busy")
        assert not table(cli("ps"))
        manager, = children(os.getpid())
        assert children(manager) == []
        print("PASS all managed processes are reaped after monitoring")


if __name__ == "__main__":
    main()
