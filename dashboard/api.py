"""Local HTTP bridge to the Mini Docker CLI."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
import subprocess
from urllib.parse import parse_qs, unquote


ROOT = Path(__file__).resolve().parents[1]
CLI = ROOT / "build" / "minidocker"
WORKLOADS = {
    "sleep": ("/bin/sleep", "60"),
    "cpu": (str(ROOT / "build" / "cpu_test"),),
}
APPS_DIR = ROOT / "workloads" / "apps"
APP_CATALOG = APPS_DIR.parent / "applications.json"
HOST = "127.0.0.1:8765"
ORIGINS = {f"http://{HOST}", "http://127.0.0.1:5173", "http://127.0.0.1:4173"}
NAME = re.compile(r"[A-Za-z0-9._-]+")
CPU_LIMITS = (0, 25, 50, 100)
MEMORY_LIMITS = (0, 64, 128, 256)
CPU_PRIORITIES = ("low", "normal", "high")


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


def run_cli(*args):
    try:
        result = subprocess.run([CLI, *args], cwd=ROOT, capture_output=True,
                                text=True, timeout=8)
    except OSError as error:
        raise ApiError(503, "Cannot start Mini Docker. Build the C++ project first.") from error
    except subprocess.TimeoutExpired as error:
        raise ApiError(503, "Mini Docker did not respond in time.") from error

    if result.returncode:
        message = result.stderr.strip().removeprefix("minidocker: ") or "Mini Docker failed."
        status = 503
        if (message.startswith("process name already exists:")
                or message.startswith("process changed:")
                or message.startswith("process is already paused:")
                or message.startswith("process is not paused:")
                or message == "recording already active"):
            status = 409
        elif message.startswith(("no running process named", "process exited:", "no recording for this process")):
            status = 404
        elif args[0] == "stop" and len(args) == 3 and message == "invalid request":
            message = "The running manager predates PID-checked stops. Use the CLI to stop its workloads."
        elif args[0] == "run" and "--direct" in args and message == "invalid request":
            message = "The running manager predates approved application launches. Start a fresh WSL session."
        raise ApiError(status, message)
    return result.stdout


def load_applications():
    """Read the local approval list. Browser requests cannot change it."""
    try:
        entries = json.loads(APP_CATALOG.read_text(encoding="utf-8"))
        if not isinstance(entries, dict):
            raise ValueError
        for app_id, app in entries.items():
            if (not NAME.fullmatch(app_id) or app_id in WORKLOADS
                    or not isinstance(app["label"], str) or not app["label"]
                    or not NAME.fullmatch(app["file"]) or app["file"] in (".", "..")
                    or not isinstance(app["arguments"], list)):
                raise ValueError
            for argument in app["arguments"]:
                if not isinstance(argument["label"], str) or not argument["label"]:
                    raise ValueError
                if "choices" in argument:
                    choices = argument["choices"]
                    if (not isinstance(choices, list) or not choices
                            or any(not isinstance(choice, str) or not choice or "\0" in choice
                                   for choice in choices)):
                        raise ValueError
                elif (type(argument["min"]) is not int or type(argument["max"]) is not int
                      or not -9007199254740991 <= argument["min"] <= argument["max"] <= 9007199254740991):
                    raise ValueError
    except (OSError, ValueError, TypeError, KeyError, RecursionError) as error:
        raise ApiError(503, "Check the approval list in workloads/applications.json.") from error
    return entries


def application_command(application, values):
    arguments = application["arguments"]
    if len(values) != len(arguments):
        raise ApiError(400, f"Provide {len(arguments)} argument(s) for this application.")
    for value, argument in zip(values, arguments):
        label = argument["label"]
        if "choices" in argument:
            if not isinstance(value, str) or value not in argument["choices"]:
                raise ApiError(400, f"Choose an approved value for {label}.")
        elif type(value) is not int or not argument["min"] <= value <= argument["max"]:
            raise ApiError(400, f"{label} must be an integer from {argument['min']} to {argument['max']}.")

    path = APPS_DIR / application["file"]
    try:
        if (APPS_DIR.resolve() != APPS_DIR or path.is_symlink()
                or not path.is_file() or not os.access(path, os.X_OK)):
            raise ApiError(400, "The approved file must be executable and inside workloads/apps.")
        with path.open("rb") as file:
            header = file.read(64)
    except (OSError, RuntimeError) as error:
        raise ApiError(400, "Cannot read the approved executable.") from error
    if not (header.startswith(b"\x7fELF") or header.split(b"\n", 1)[0] == b"#!/usr/bin/python3"):
        raise ApiError(400, "Use a Linux ELF executable or a script starting with #!/usr/bin/python3.")
    return [str(path), *map(str, values)]


def list_processes():
    heading, *rows = run_cli("ps", "--resources").splitlines() or [""]
    columns = heading.split()
    basic = ["NAME", "PID", "STATUS", "CPU", "RAM"]
    limits = basic + ["CPU_LIMIT", "RAM_LIMIT"]
    with_priority = columns == limits + ["CPU_PRIORITY", "CPU_WEIGHT"]
    with_limits = columns == limits or with_priority
    if columns != basic and not with_limits:
        raise ApiError(503, "The dashboard needs the Phase 2 or newer Mini Docker manager.")
    processes = []
    for row in rows:
        try:
            cpu_limit = memory_limit = 0
            priority, weight = "normal", None
            if with_priority:
                row, priority, weight_value = row.rsplit(maxsplit=2)
                if priority not in CPU_PRIORITIES:
                    raise ValueError
                weight = None if weight_value == "N/A" else int(weight_value)
            if with_limits:
                row, cpu_value, memory_value = row.rsplit(maxsplit=2)
                cpu_limit, memory_limit = int(cpu_value), int(memory_value)
            name, pid, status, cpu, ram = row.split(maxsplit=4)
            processes.append({
                "name": name,
                "pid": int(pid),
                "status": status,
                "cpu": None if cpu == "N/A" else float(cpu.removesuffix("%")),
                "ram": None if ram == "N/A" else float(ram.removesuffix(" MB")),
                "cpu_limit": cpu_limit,
                "memory_limit": memory_limit,
                "cpu_priority": priority,
                "cpu_weight": weight,
            })
        except ValueError as error:
            raise ApiError(503, "Mini Docker returned an unexpected process list.") from error
    return {"processes": processes}


def validate_name(name):
    if not isinstance(name, str) or not NAME.fullmatch(name):
        raise ApiError(400, "Use letters, digits, dots, underscores, or hyphens in the name.")


def validate_pid(pid):
    if type(pid) is not int or not 0 < pid <= 2_147_483_647:
        raise ApiError(400, "The PID must be a positive Linux process ID.")


def validate_instance(instance):
    if not isinstance(instance, str) or not re.fullmatch(r"[0-9]{1,20}", instance):
        raise ApiError(400, "Provide a valid process instance from the scheduling data.")


def process_identity(query, allow_instance=False):
    try:
        params = parse_qs(query, keep_blank_values=True, strict_parsing=True,
                          max_num_fields=3 if allow_instance else 2)
        if params.keys() != {"name", "pid"} and (not allow_instance or params.keys() != {"name", "pid", "instance"}):
            raise ValueError
        name, = params["name"]
        pid_text, = params["pid"]
        instance, = params.get("instance", [None])
    except ValueError as error:
        raise ApiError(400, "Provide a process name and its expected PID.") from error
    validate_name(name)
    pid = int(pid_text) if re.fullmatch(r"[0-9]{1,10}", pid_text) else 0
    validate_pid(pid)
    if instance is not None:
        validate_instance(instance)
    return name, pid, instance


def inspect_process(query):
    name, pid, _ = process_identity(query)
    output = run_cli("inspect", name, str(pid))
    try:
        values = {}
        descriptors = []
        for line in output.splitlines():
            key, value, *rest = line.split("\t")
            if key == "fd":
                target, = rest
                decoded = "" if target == "N/A" else unquote(target, errors="backslashreplace")
                # Keep control characters visible as escapes without altering normal filenames.
                display = "".join(char if char.isprintable() else ascii(char)[1:-1]
                                  for char in decoded)
                descriptors.append({"number": int(value), "target": display or None})
            else:
                if rest or key in values:
                    raise ValueError
                values[key] = None if value == "N/A" else value
        details = {key: values[key] for key in ("name", "state", "state_description")}
        for key in ("pid", "ppid", "priority", "nice", "threads", "rss_kib", "virtual_kib",
                    "cpu_limit", "memory_limit", "voluntary_switches", "nonvoluntary_switches"):
            details[key] = None if values[key] is None else int(values[key])
        details["cpu_percent"] = None if values["cpu_percent"] is None else float(values["cpu_percent"])
        details["cpu_priority"] = values.get("cpu_priority", "normal")
        weight = values.get("cpu_weight")
        details["cpu_weight"] = None if weight is None else int(weight)
        truncated = values["fds_truncated"]
        if (details["name"] != name or details["pid"] != pid or truncated not in (None, "0", "1")
                or details["cpu_priority"] not in CPU_PRIORITIES):
            raise ValueError
        details["fds"] = descriptors if truncated is not None else None
        details["fds_truncated"] = None if truncated is None else truncated == "1"
    except (KeyError, ValueError) as error:
        raise ApiError(503, "Mini Docker returned unexpected inspection data.") from error
    return details


def process_schedule(query):
    name, pid, instance = process_identity(query, allow_instance=True)
    extra = [instance] if instance is not None else []
    output = run_cli("sched", name, str(pid), *extra)
    try:
        values = {}
        intervals = []
        for line in output.splitlines():
            key, value, *rest = line.split("\t")
            if key == "interval":
                end, cpu, source = rest
                intervals.append({"start_ns": int(value), "end_ns": int(end), "cpu": int(cpu),
                                  "migrated_from": None if source == "N/A" else int(source)})
                continue
            if rest or key in values:
                raise ValueError
            values[key] = None if value == "N/A" else value
        if (values["name"] != name or int(values["pid"]) != pid
                or (instance is not None and values["instance"] != instance)):
            raise ValueError

        def number(key, parse=int):
            value = values[key]
            return None if value is None else parse(value)

        result = {"name": name, "pid": pid, "instance": values["instance"], "cgroup": None, "trace": None}
        for key in ("state", "state_description", "policy_name"):
            result[key] = values[key]
        for key in ("policy", "priority", "nice", "last_cpu", "voluntary_switches",
                    "nonvoluntary_switches", "thread_runtime_ns", "thread_switches"):
            result[key] = number(key)
        for key in ("cpu_seconds", "cpu_percent"):
            result[key] = number(key, float)
        scope = values["cgroup_scope"]
        if scope in ("shared", "workload"):
            result["cgroup"] = {"scope": scope, **{
                key: number(key) for key in ("cpu_weight", "quota_us", "period_us", "usage_us",
                                             "periods", "throttled_periods", "throttled_us")
            }}
        elif scope is not None:
            raise ValueError
        if "trace_active" in values:
            if values["trace_active"] not in ("0", "1"):
                raise ValueError
            result["trace"] = {
                "active": values["trace_active"] == "1",
                "intervals": intervals,
                **{key: int(values[f"trace_{key}"]) for key in (
                    "elapsed_ns", "runtime_ns", "lost", "gaps", "partial", "trimmed",
                    "switch_ins", "switch_outs")},
            }
    except (TypeError, ValueError, KeyError) as error:
        raise ApiError(503, "Mini Docker returned unexpected scheduling data.") from error
    return result


def resource_flags(body):
    cpu = body.get("cpu_limit", 0)
    memory = body.get("memory_limit", 0)
    priority = body.get("cpuPriority", "normal")
    if type(cpu) is not int or cpu not in CPU_LIMITS:
        raise ApiError(400, "CPU limit must be 0 (unlimited), 25, 50, or 100 percent.")
    if type(memory) is not int or memory not in MEMORY_LIMITS:
        raise ApiError(400, "RAM limit must be 0 (unlimited), 64, 128, or 256 MiB.")
    if not isinstance(priority, str) or priority not in CPU_PRIORITIES:
        raise ApiError(400, "CPU priority must be low, normal, or high.")
    flags = ["--cpu-priority", priority]
    if cpu or memory:
        flags.extend(["--cpu", str(cpu), "--memory", str(memory)])
    return flags


class Handler(BaseHTTPRequestHandler):
    def send_json(self, status, data):
        payload = json.dumps(data).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def setup(self):
        super().setup()
        self.connection.settimeout(10)

    def read_body(self, keys, optional=()):
        if self.headers.get_content_type() != "application/json":
            raise ApiError(415, "Use an application/json request body.")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            # Process controls may receive a longer name created with the CLI.
            if not 0 < size <= 132 * 1024:
                raise ValueError
            raw = self.rfile.read(size)
            if len(raw) != size:
                raise ValueError
            body = json.loads(raw)
        except TimeoutError as error:
            raise ApiError(408, "The JSON request body did not arrive in time.") from error
        except (ValueError, RecursionError) as error:
            raise ApiError(400, "Expected a valid JSON request body with at most 132 KiB.") from error
        if not isinstance(body, dict) or not keys <= body.keys() <= keys.union(optional):
            raise ApiError(400, "Unexpected request fields.")
        validate_name(body["name"])
        return body

    def dispatch(self):
        origin = self.headers.get("Origin", f"http://{HOST}")
        if self.headers.get("Host") != HOST or origin not in ORIGINS:
            raise ApiError(403, "The dashboard API accepts local requests only.")
        if self.command == "GET" and self.path == "/api/processes":
            return 200, list_processes()
        path, _, query = self.path.partition("?")
        if self.command == "GET" and path == "/api/processes/inspect":
            return 200, inspect_process(query)
        if self.command == "GET" and path == "/api/processes/sched":
            return 200, process_schedule(query)
        if self.command == "POST" and path == "/api/processes/trace":
            body = self.read_body({"name", "pid", "instance", "action"})
            validate_pid(body["pid"])
            validate_instance(body["instance"])
            if body["action"] not in ("start", "stop"):
                raise ApiError(400, "Choose start or stop recording.")
            run_cli("trace", body["name"], str(body["pid"]), body["instance"], body["action"])
            return 200, {"message": "Recording started." if body["action"] == "start" else "Recording stopped."}
        if self.command == "GET" and self.path == "/api/workloads":
            return 200, {"applications": [
                {"id": app_id, "label": app["label"], "arguments": app["arguments"]}
                for app_id, app in load_applications().items()
            ]}
        if self.command == "POST" and self.path == "/api/processes":
            body = self.read_body({"name", "workload"},
                                  {"arguments", "cpu_limit", "memory_limit", "cpuPriority"})
            resources = resource_flags(body)
            if len(body["name"]) > 64:
                raise ApiError(400, "Use at most 64 characters for the process name.")
            workload = body["workload"]
            values = body.get("arguments", [])
            if not isinstance(workload, str) or not NAME.fullmatch(workload):
                raise ApiError(400, "Choose an approved workload.")
            if not isinstance(values, list):
                raise ApiError(400, "Provide application arguments as a list.")
            if workload in WORKLOADS:
                if values:
                    raise ApiError(400, "This demo uses fixed arguments.")
                run_cli("run", "--name", body["name"], *resources, "--", *WORKLOADS[workload])
            else:
                application = load_applications().get(workload)
                if application is None:
                    raise ApiError(400, "Choose an approved workload.")
                command = application_command(application, values)
                run_cli("run", "--name", body["name"], "--direct", *resources, "--", *command)
            return 201, {"message": f"Started {body['name']}."}
        actions = {
            "/api/processes/stop": ("stop", "Stopped"),
            "/api/processes/pause": ("pause", "Paused"),
            "/api/processes/resume": ("resume", "Resumed"),
        }
        if self.command == "POST" and self.path in actions:
            action, past_tense = actions[self.path]
            body = (self.read_body({"name"}, {"pid"}) if action == "stop"
                    else self.read_body({"name", "pid"}))
            args = [action, body["name"]]
            if "pid" in body:
                pid = body["pid"]
                validate_pid(pid)
                args.append(str(pid))
            run_cli(*args)
            return 200, {"message": f"{past_tense} {body['name']}."}
        raise ApiError(404, "API endpoint not found.")

    def handle_api(self):
        try:
            status, data = self.dispatch()
        except ApiError as error:
            status, data = error.status, {"error": str(error)}
        try:
            self.send_json(status, data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    do_GET = handle_api
    do_POST = handle_api

    def log_request(self, code="-", size="-"):
        if self.command != "GET" or code != 200:
            super().log_request(code, size)


if __name__ == "__main__":
    with ThreadingHTTPServer(("127.0.0.1", 8765), Handler) as server:
        print(f"Mini Docker API listening at http://{HOST}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
