import { useEffect, useRef, useState } from "react";
import { ApiError, request } from "./api";
import { SchedulingTimeline, type Trace } from "./SchedulingTimeline";

type ProcessIdentity = { name: string; pid: number };
type Measurement = number | null;
type Scheduling = ProcessIdentity & {
  instance: string;
  state: string | null;
  state_description: string | null;
  cpu_seconds: Measurement;
  cpu_percent: Measurement;
  priority: Measurement;
  nice: Measurement;
  last_cpu: Measurement;
  policy: Measurement;
  policy_name: string | null;
  voluntary_switches: Measurement;
  nonvoluntary_switches: Measurement;
  thread_runtime_ns: Measurement;
  thread_switches: Measurement;
  trace: Trace | null;
  cgroup: {
    scope: "shared" | "workload";
    cpu_weight: Measurement;
    quota_us: Measurement;
    period_us: Measurement;
    usage_us: Measurement;
    periods: Measurement;
    throttled_periods: Measurement;
    throttled_us: Measurement;
  } | null;
};

type Sample = { time: number; cpu: Measurement };
const sampleLimit = 30;
const identityKey = ({ name, pid }: ProcessIdentity) => `${pid}:${name}`;

function seconds(value: Measurement, unitsPerSecond = 1) {
  return value === null ? null : `${(value / unitsPerSecond).toFixed(3)} s`;
}

function percent(value: Measurement) {
  return value === null ? "Unavailable" : `${value.toFixed(1)}%`;
}

function Measurements({ values }: { values: [string, string | Measurement][] }) {
  return <dl className="monitor-values">
    {values.map(([label, value]) => (
      <div key={label}>
        <dt>{label}</dt>
        <dd>{typeof value === "number" ? value.toLocaleString() : value ?? "Unavailable"}</dd>
      </div>
    ))}
  </dl>;
}

function CpuSamples({ samples, latest }: { samples: Sample[]; latest: Measurement }) {
  const maximum = Math.max(100, ...samples.map(({ cpu }) => cpu ?? 0));
  return (
    <section className="panel monitor-usage" aria-labelledby="monitor-usage-title">
      <div className="panel-heading">
        <h2 id="monitor-usage-title">Sampled CPU usage</h2>
        <strong>{percent(latest)}</strong>
      </div>
      <div className="monitor-content">
        <div className="monitor-chart" role="img"
          aria-label={`Recent CPU usage samples. Most recent: ${percent(latest)}. Scale: 0 to ${percent(maximum)}.`}>
          <div className="monitor-scale" aria-hidden="true"><span>{percent(maximum)}</span><span>0%</span></div>
          <div className="monitor-bars" aria-hidden="true">
            {samples.slice().reverse().map(({ time, cpu }) => (
              <div key={time} className="monitor-sample" title={`${new Date(time).toLocaleTimeString()} · ${percent(cpu)}`}>
                <span className={cpu === null ? "monitor-gap" : ""} style={{ height: cpu === null ? undefined : `${cpu / maximum * 100}%` }} />
              </div>
            ))}
          </div>
        </div>
        <p>Up to 30 recent samples, newest on the right. 100% represents one logical CPU.</p>
      </div>
    </section>
  );
}

function ProcessReadings({ process, present }: { process: ProcessIdentity; present: boolean }) {
  const { name, pid } = process;
  const [details, setDetails] = useState<Scheduling | null>(null);
  const [samples, setSamples] = useState<Sample[]>([]);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const instance = useRef<string | null>(null);

  useEffect(() => {
    if (!present) return;
    const controller = new AbortController();
    let timer: number | undefined;
    async function poll() {
      try {
        const query = new URLSearchParams({ name, pid: String(pid) });
        if (instance.current !== null) query.set("instance", instance.current);
        const data = await request<Scheduling>(`/processes/sched?${query}`, undefined, controller.signal);
        if (controller.signal.aborted) return;
        instance.current = data.instance;
        setDetails(data);
        setSamples((previous) => [...previous.slice(1 - sampleLimit), { time: Date.now(), cpu: data.cpu_percent }]);
        setError("");
      } catch (failure) {
        if (controller.signal.aborted) return;
        setDetails(null);
        setSamples([]);
        setError(failure instanceof Error ? failure.message : "Cannot read scheduling statistics.");
        if (failure instanceof ApiError && (failure.status === 404 || failure.status === 409)) return;
      }
      timer = window.setTimeout(poll, 1000);
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [name, pid, present, refresh]);

  if (!present || error) {
    return <p role="alert" className="message error">{!present ? "The selected process has exited or been replaced." : error}</p>;
  }
  if (!details) return <p role="status" className="monitor-message">Reading scheduling statistics…</p>;
  const group = details.cgroup;
  const quota = group?.period_us == null ? null : group.quota_us === null ? "Unlimited" :
    `${group.quota_us.toLocaleString()} µs per ${group.period_us.toLocaleString()} µs`;

  return <>
    <CpuSamples samples={samples} latest={details.cpu_percent} />
    <SchedulingTimeline trace={details.trace} name={name} pid={pid} instance={details.instance}
      onChange={() => setRefresh((value) => value + 1)} />
    <div className="monitor-grid">
      <section className="panel" aria-labelledby="monitor-process-title">
        <div className="panel-heading"><h2 id="monitor-process-title">Process accounting</h2></div>
        <div className="monitor-content">
          <Measurements values={[["Linux PID", String(pid)], ["Total CPU time, all threads", seconds(details.cpu_seconds)]]} />
        </div>
      </section>
      <section className="panel" aria-labelledby="monitor-thread-title">
        <div className="panel-heading"><h2 id="monitor-thread-title">Main thread scheduling</h2></div>
        <div className="monitor-content">
          <Measurements values={[
            ["Linux state", details.state === null ? null : `${details.state} · ${details.state_description}`],
            ["Scheduling policy", details.policy === null ? null : `${details.policy_name} (${details.policy})`],
            ["Linux scheduler priority", details.priority], ["Linux nice value", details.nice],
            ["Last logical CPU", details.last_cpu], ["Scheduler runtime", seconds(details.thread_runtime_ns, 1e9)],
            ["Voluntary context switches", details.voluntary_switches],
            ["Involuntary context switches", details.nonvoluntary_switches],
            ["Total scheduler switches", details.thread_switches],
          ]} />
          <p>Voluntary switches usually occur when the thread waits. Involuntary switches occur when the scheduler takes the CPU away.</p>
        </div>
      </section>
      <section className="panel" aria-labelledby="monitor-cgroup-title">
        <div className="panel-heading"><h2 id="monitor-cgroup-title">Cgroup CPU controls and accounting</h2></div>
        <div className="monitor-content">
          {group ? <>
            <p>{group.scope === "shared" ? "Shared manager cgroup · These values include the manager and other workloads in this group." :
              "Dedicated workload cgroup · These values include every process in the group and its descendants."}</p>
            <Measurements values={[
              ["CPU quota (cpu.max)", quota], ["CPU weight (cpu.weight)", group.cpu_weight],
              ["Cgroup CPU time", seconds(group.usage_us, 1e6)], ["Bandwidth periods", group.periods],
              ["Throttled periods", group.throttled_periods], ["Throttled time", seconds(group.throttled_us, 1e6)],
            ]} />
            <p>Quota caps CPU time per period. Weight affects how sibling cgroups share CPU time when they compete.</p>
          </> : <p>Cgroup CPU data is unavailable for this process.</p>}
        </div>
      </section>
    </div>
  </>;
}

export function SchedulingMonitor({ processes }: { processes: ProcessIdentity[] | null }) {
  const [selected, setSelected] = useState<ProcessIdentity | null>(null);
  const present = !!selected && !!processes?.some((process) => identityKey(process) === identityKey(selected));
  return (
    <div className="scheduling-monitor">
      <header className="page-heading">
        <div>
          <h1>CPU Scheduling Monitor</h1>
          <p>Observe CPU accounting and scheduler counters for managed Linux processes.</p>
        </div>
      </header>
      <div className="panel monitor-selection">
        <label htmlFor="monitor-process">Managed process</label>
        <select id="monitor-process" value={selected ? identityKey(selected) : ""}
          onChange={(event) => setSelected(processes?.find((process) => identityKey(process) === event.target.value) ?? null)}>
          <option value="">Select a process</option>
          {selected && !present && <option value={identityKey(selected)} disabled>{selected.name} · unavailable</option>}
          {processes?.map((process) => (
            <option key={identityKey(process)} value={identityKey(process)}>{process.name} · PID {process.pid}</option>
          ))}
        </select>
        {processes?.length === 0 && <p>Start a workload in Create application to monitor it here.</p>}
      </div>
      {selected && <ProcessReadings key={identityKey(selected)} process={selected} present={present} />}
    </div>
  );
}
