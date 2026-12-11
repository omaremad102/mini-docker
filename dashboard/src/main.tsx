import { type FormEvent, useEffect, useRef, useState } from "react";
import { createRoot } from "react-dom/client";
import { type CpuPriority, priorityLabels, request } from "./api";
import { ProcessInspector } from "./ProcessInspector";
import { SchedulingMonitor } from "./SchedulingMonitor";
import "./styles.css";

type Process = {
  name: string;
  pid: number;
  status: "Running" | "Paused";
  cpu: number | null;
  ram: number | null;
  cpu_limit: number;
  memory_limit: number;
  cpu_priority: CpuPriority;
  cpu_weight: number | null;
};

type Connection = "loading" | "connected" | "offline";
type Action = "start" | "stop" | "pause" | "resume";

type WorkloadArgument = { label: string } & ({ choices: string[] } | { min: number; max: number });
type Application = { id: string; label: string; arguments: WorkloadArgument[] };

function usage(value: number | null, unit: string) {
  return value === null ? "—" : value.toFixed(1) + unit;
}

function total(processes: Process[] | null, key: "cpu" | "ram", unit: string) {
  if (!processes) return "—";
  const readings = processes.map((process) => process[key]).filter((value) => value !== null);
  if (!readings.length && processes.length) return "—";
  const value = usage(readings.reduce((sum, reading) => sum + reading, 0), unit);
  return readings.length < processes.length ? value + " sampled" : value;
}

function App() {
  const [monitor, setMonitor] = useState(() => window.location.hash === "#cpu-scheduling");
  const [processes, setProcesses] = useState<Process[] | null>(null);
  const [connection, setConnection] = useState<Connection>("loading");
  const [connectionError, setConnectionError] = useState("");
  const [name, setName] = useState("");
  const [workload, setWorkload] = useState("sleep");
  const [cpuLimit, setCpuLimit] = useState(0);
  const [memoryLimit, setMemoryLimit] = useState(0);
  const [cpuPriority, setCpuPriority] = useState<CpuPriority>("normal");
  const [applications, setApplications] = useState<Application[]>([]);
  const [catalogError, setCatalogError] = useState("");
  const [argumentValues, setArgumentValues] = useState<Record<number, string>>({});
  const [pending, setPending] = useState<{ name: string; kind: Action } | null>(null);
  const [notice, setNotice] = useState<{ text: string; error: boolean } | null>(null);
  const [inspected, setInspected] = useState<Pick<Process, "name" | "pid"> | null>(null);
  const inspectButton = useRef<HTMLButtonElement>(null);
  const connected = connection === "connected";
  const application = applications.find((item) => item.id === workload);

  useEffect(() => {
    function navigate() {
      setMonitor(window.location.hash === "#cpu-scheduling");
    }
    window.addEventListener("hashchange", navigate);
    return () => window.removeEventListener("hashchange", navigate);
  }, []);

  useEffect(() => {
    const target = window.location.hash.slice(1);
    if (target) document.getElementById(target)?.scrollIntoView();
  }, [monitor]);

  useEffect(() => {
    let active = true;
    let timer: number;
    async function poll() {
      const started = performance.now();
      try {
        const result = await request<{ processes: Process[] }>();
        if (!active) return;
        if (!Array.isArray(result.processes)) {
          throw new Error("The local API returned an unexpected process list.");
        }
        setProcesses(result.processes);
        setConnection("connected");
        setConnectionError("");
      } catch (error) {
        if (!active) return;
        setConnection("offline");
        setConnectionError(error instanceof Error ? error.message : "Connection failed.");
      }
      timer = window.setTimeout(poll, Math.max(0, 1000 - (performance.now() - started)));
    }
    void poll();
    return () => {
      active = false;
      window.clearTimeout(timer);
    };
  }, []);

  useEffect(() => {
    if (!connected) return;
    let active = true;
    request<{ applications: Application[] }>("/workloads").then((result) => {
      if (!active) return;
      setApplications(result.applications);
      setCatalogError("");
      setWorkload((current) => current === "sleep" || current === "cpu" ||
        result.applications.some((item) => item.id === current) ? current : "sleep");
    }).catch((error: Error) => {
      if (active) setCatalogError(error.message);
    });
    return () => { active = false; };
  }, [connected]);

  async function act(kind: Action, processName: string,
    details: { pid: number } | { workload: string; arguments?: (number | string)[];
      cpu_limit: number; memory_limit: number; cpuPriority: CpuPriority }) {
    setPending({ name: processName, kind });
    setNotice(null);
    try {
      const result = await request<{ message: string }>(
        kind === "start" ? "/processes" : `/processes/${kind}`,
        { name: processName, ...details },
      );
      setNotice({ text: result.message, error: false });
      if (kind === "start") setName("");
    } catch (error) {
      setNotice({ text: error instanceof Error ? error.message : "Request failed.", error: true });
    } finally {
      setPending(null);
    }
  }

  function argumentValue(argument: WorkloadArgument, index: number) {
    return argumentValues[index] ?? ("choices" in argument ? argument.choices[0] : String(argument.min));
  }

  function startProcess(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const args = application?.arguments.map((argument, index) => {
      const value = argumentValue(argument, index);
      return "choices" in argument ? value : Number(value);
    });
    void act("start", name, {
      workload, arguments: args, cpu_limit: cpuLimit, memory_limit: memoryLimit, cpuPriority,
    });
  }

  const cards = [
    ["Managed processes", processes?.length ?? "—"],
    ["Running processes", processes?.filter((item) => item.status === "Running").length ?? "—"],
    ["Total CPU", total(processes, "cpu", "%")],
    ["Total RAM", total(processes, "ram", " MB")],
  ];

  return (
    <div className="shell">
      <aside className="sidebar">
        <a className="brand" href="#overview">
          <span className="brand-mark" aria-hidden="true"><i /><i /><i /><i /></span>
          Mini Docker
        </a>
        <nav aria-label="Dashboard">
          <a href="#overview">Overview</a>
          <a href="#processes">Process manager</a>
          <a href="#start">Create application</a>
          <a href="#cpu-scheduling" aria-current={monitor ? "page" : undefined}>CPU Scheduling Monitor</a>
        </nav>
      </aside>

      <main id={monitor ? "cpu-scheduling" : "overview"}>
        {monitor ? <>
          {connection === "offline" && <p className="message error" role="alert">{connectionError}</p>}
          <SchedulingMonitor processes={processes} />
        </> : <>
        <header className="page-heading">
          <div>
            <h1>Dashboard</h1>
            <p>Monitor and manage your local Linux processes.</p>
          </div>
          <span className={`pill ${connection}`} role="status">
            {connected ? "API connected" : connection === "offline" ? "API unavailable" : "Connecting"}
          </span>
        </header>

        {connection === "offline" && (
          <p className="message error" role="alert">
            {connectionError}{processes && " Showing the last successful reading."}
          </p>
        )}

        <div className="metrics" aria-label="Resource overview">
          {cards.map(([label, value]) => (
            <div className="metric" key={label}>
              <span>{label}</span>
              <strong>{value}</strong>
            </div>
          ))}
        </div>

        {notice && (
          <p className={`message ${notice.error ? "error" : "success"}`}
            role={notice.error ? "alert" : "status"}>{notice.text}</p>
        )}

        <div className="workspace">
          <div className="process-column">
            <section className="panel" id="processes" aria-labelledby="process-heading">
              <div className="panel-heading">
                <h2 id="process-heading">Process manager</h2>
                <span className="interval">{connected && "Refreshes every second"}</span>
              </div>
              {processes?.length ? (
                <div className="table-scroll" tabIndex={0} aria-label="Managed processes">
                  <table>
                    <thead><tr>
                      <th scope="col">Name</th><th scope="col">Linux PID</th>
                      <th scope="col">Status</th><th scope="col">CPU</th>
                      <th scope="col">RAM</th><th scope="col">Limits</th><th scope="col">Actions</th>
                    </tr></thead>
                    <tbody>
                      {processes.map((process) => {
                        const paused = process.status === "Paused";
                        const action = paused ? "resume" : "pause";
                        const label = paused ? "Resume" : "Pause";
                        return (
                          <tr key={process.pid}>
                            <th scope="row" className="process-name">{process.name}</th>
                            <td className="number">{process.pid}</td>
                            <td><span className={`pill ${paused ? "paused" : "connected"}`}>
                              {process.status}
                            </span></td>
                            <td className="number">{usage(process.cpu, "%")}</td>
                            <td className="number">{usage(process.ram, " MB")}</td>
                            <td className="process-limits">
                              {process.cpu_limit || process.memory_limit ? <>
                                <span>CPU {process.cpu_limit ? `${process.cpu_limit}%` : "unlimited"}</span>
                                <span>RAM {process.memory_limit ? `${process.memory_limit} MiB` : "unlimited"}</span>
                              </> : "Unlimited"}
                              <span>Priority {priorityLabels[process.cpu_priority ?? "normal"]}</span>
                              {process.cpu_weight != null && <span>CPU weight {process.cpu_weight}</span>}
                            </td>
                            <td><div className="process-actions">
                              <button disabled={!connected || pending !== null}
                                aria-label={`${label} ${process.name}`}
                                onClick={() => void act(action, process.name, { pid: process.pid })}>
                                {pending?.kind === action && pending.name === process.name
                                  ? (paused ? "Resuming…" : "Pausing…") : label}
                              </button>
                              <button className="stop" disabled={!connected || pending !== null}
                                aria-label={`Stop ${process.name}`}
                                onClick={() => void act("stop", process.name, { pid: process.pid })}>
                                {pending?.kind === "stop" && pending.name === process.name ? "Stopping…" : "Stop"}
                              </button>
                              <button type="button" disabled={!connected} aria-label={`Inspect ${process.name}`}
                                aria-expanded={inspected?.pid === process.pid && inspected.name === process.name}
                                aria-controls={inspected ? "process-inspector" : undefined}
                                onClick={(event) => {
                                  inspectButton.current = event.currentTarget;
                                  setInspected({ name: process.name, pid: process.pid });
                                }}>Inspect</button>
                            </div></td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="empty">
                  <span className="empty-icon" aria-hidden="true">▤</span>
                  <strong>{connection === "loading" ? "Loading processes…" : processes ?
                    "No managed processes" : "Process list unavailable"}</strong>
                  {connected && <p>Use Create application to launch a workload.</p>}
                </div>
              )}
            </section>
            {inspected && <ProcessInspector key={`${inspected.name}:${inspected.pid}`} process={inspected}
              missing={!!processes && !processes.some(({ name, pid }) => name === inspected.name && pid === inspected.pid)}
              onClose={() => {
                setInspected(null);
                inspectButton.current?.focus({ preventScroll: true });
              }} />}
          </div>

          <section className="panel" id="start" aria-labelledby="start-heading">
            <div className="panel-heading"><h2 id="start-heading">Create application</h2></div>
            <form onSubmit={startProcess}>
              <label htmlFor="name">Application name</label>
              <input id="name" value={name} disabled={pending?.kind === "start"}
                onChange={(event) => setName(event.target.value)}
                placeholder="e.g. demo-sleep" required maxLength={64} pattern={"[A-Za-z0-9._\\-]+"}
                title="Use letters, digits, dots, underscores, or hyphens." />
              <label htmlFor="workload">Workload</label>
              <select id="workload" value={workload} disabled={pending?.kind === "start"}
                onChange={(event) => { setWorkload(event.target.value); setArgumentValues({}); }}>
                <optgroup label="Demos">
                  <option value="sleep">Sleep task</option>
                  <option value="cpu">CPU-intensive demo</option>
                </optgroup>
                {applications.length > 0 && <optgroup label="Approved applications">
                  {applications.map((item) => <option key={item.id} value={item.id}>{item.label}</option>)}
                </optgroup>}
              </select>
              {catalogError && <p className="workload-hint" role="status">{catalogError}</p>}
              {!application && <p className="workload-hint">
                {workload === "sleep" ? "Waits for 60 seconds, then exits." : "Performs calculations until stopped."}
              </p>}
              {application?.arguments.map((argument, index) => {
                const id = `argument-${index}`;
                const props = {
                  id,
                  disabled: pending?.kind === "start",
                  value: argumentValue(argument, index),
                  onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLSelectElement>) => {
                    const value = event.target.value;
                    setArgumentValues((current) => ({ ...current, [index]: value }));
                  },
                };
                return <div className="argument" key={id}>
                  <label htmlFor={id}>{argument.label}</label>
                  {"choices" in argument
                    ? <select {...props}>{argument.choices.map((choice) =>
                      <option key={choice} value={choice}>{choice}</option>)}</select>
                    : <input {...props} type="number" min={argument.min} max={argument.max} step={1} required />}
                </div>;
              })}
              <label htmlFor="cpu-limit">CPU limit</label>
              <select id="cpu-limit" value={cpuLimit} disabled={pending?.kind === "start"}
                onChange={(event) => setCpuLimit(Number(event.target.value))}>
                <option value={0}>Unlimited</option>
                {[25, 50, 100].map((value) =>
                  <option key={value} value={value}>{value}% of one logical CPU</option>)}
              </select>
              <label htmlFor="memory-limit">RAM limit</label>
              <select id="memory-limit" value={memoryLimit} disabled={pending?.kind === "start"}
                onChange={(event) => setMemoryLimit(Number(event.target.value))}>
                <option value={0}>Unlimited</option>
                {[64, 128, 256].map((value) =>
                  <option key={value} value={value}>{value} MiB</option>)}
              </select>
              <label htmlFor="cpu-priority">CPU Priority</label>
              <select id="cpu-priority" value={cpuPriority} disabled={pending?.kind === "start"}
                aria-describedby="cpu-priority-help"
                onChange={(event) => setCpuPriority(event.target.value as CpuPriority)}>
                {Object.entries(priorityLabels).map(([value, label]) =>
                  <option key={value} value={value}>{label}</option>)}
              </select>
              <p id="cpu-priority-help" className="workload-hint">
                CPU priority controls how CPU time is shared when applications compete. It does not guarantee a specific CPU percentage.
              </p>
              <p className="workload-hint">Applications share your Linux environment and run with your user permissions.</p>
              <button className="primary" type="submit"
                disabled={!connected || pending !== null || (!!application && !!catalogError)}>
                {pending?.kind === "start" ? "Starting…" : "Start application"}
              </button>
            </form>
          </section>
        </div>
        </>}
      </main>
    </div>
  );
}

createRoot(document.getElementById("root")!).render(<App />);
