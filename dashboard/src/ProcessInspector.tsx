import { type ReactNode, useEffect, useRef, useState } from "react";
import { ApiError, type CpuPriority, priorityLabels, request } from "./api";

type Identity = { name: string; pid: number };

type Inspection = Identity & {
  state: string | null;
  state_description: string | null;
  ppid: number | null;
  priority: number | null;
  nice: number | null;
  threads: number | null;
  rss_kib: number | null;
  virtual_kib: number | null;
  cpu_percent: number | null;
  cpu_limit: number;
  memory_limit: number;
  cpu_priority: CpuPriority;
  cpu_weight: number | null;
  voluntary_switches: number | null;
  nonvoluntary_switches: number | null;
  fds: { number: number; target: string | null }[] | null;
  fds_truncated: boolean | null;
};

function Section({ title, info, children }: { title: string; info?: string; children: ReactNode }) {
  return (
    <section className="pcb-section" aria-label={title}>
      <h3>{title}</h3>
      <div className="pcb-section-content">{children}</div>
      {info && <details className="pcb-info">
        <summary aria-label={`About ${title.toLowerCase()}`}>ⓘ</summary>
        <p>{info}</p>
      </details>}
    </section>
  );
}

function Fields({ values }: { values: [string, number | string | null][] }) {
  return (
    <dl className="pcb-fields">
      {values.map(([label, value]) => (
        <div key={label}><dt>{label}</dt><dd>{value ?? "Unavailable"}</dd></div>
      ))}
    </dl>
  );
}

function memory(kib: number | null) {
  return kib === null ? null : `${(kib / 1024).toFixed(1)} MiB`;
}

export function ProcessInspector({ process, missing, onClose }: {
  process: Identity; missing: boolean; onClose: () => void;
}) {
  const { name, pid } = process;
  const [details, setDetails] = useState<Inspection | null>(null);
  const [error, setError] = useState("");
  const heading = useRef<HTMLHeadingElement>(null);

  useEffect(() => {
    heading.current?.focus();
  }, []);

  useEffect(() => {
    if (missing) return;
    const controller = new AbortController();
    const query = new URLSearchParams({ name, pid: String(pid) });
    let timer: number | undefined;
    async function poll() {
      try {
        const result = await request<Inspection>(`/processes/inspect?${query}`, undefined, controller.signal);
        if (controller.signal.aborted) return;
        setDetails(result);
        setError("");
      } catch (failure) {
        if (controller.signal.aborted) return;
        setDetails(null);
        setError(failure instanceof Error ? failure.message : "Cannot inspect the process.");
        if (failure instanceof ApiError && (failure.status === 404 || failure.status === 409)) return;
      }
      timer = window.setTimeout(poll, 1000);
    }
    void poll();
    return () => {
      controller.abort();
      window.clearTimeout(timer);
    };
  }, [name, pid, missing]);

  const feedback = error || (missing ? "This process is no longer in the managed list." : "");

  return (
    <section className="panel inspector" id="process-inspector" aria-labelledby="inspector-heading">
      <div className="panel-heading">
        <div className="inspector-title">
          <h2 id="inspector-heading" tabIndex={-1} ref={heading}>Process Inspector</h2>
          <p>{name}</p>
        </div>
        <button type="button" className="inspector-close" onClick={onClose}>Close</button>
      </div>
      {feedback ? <p className="inspector-feedback error" role="alert">{feedback}</p>
        : !details ? <p className="inspector-feedback" role="status">Reading Linux process information…</p>
        : <div className="pcb">
          <Section title="PROCESS STATE">
            <Fields values={[["Linux state", details.state &&
              `${details.state} · ${details.state_description ?? "Unknown Linux state"}`]]} />
          </Section>
          <Section title="PROCESS NUMBER">
            <Fields values={[["PID", details.pid], ["PPID", details.ppid]]} />
          </Section>
          <Section title="PROGRAM COUNTER" info="The program counter is a CPU register that identifies the next instruction for a thread.">
            <p>Not exposed by standard /proc inspection.</p>
          </Section>
          <Section title="CPU REGISTERS" info="Reading a thread’s saved register values requires a debugging interface and permission to use it.">
            <p>Requires debugging access.</p>
          </Section>
          <Section title="MEMORY INFORMATION">
            <Fields values={[["Resident RAM (VmRSS)", memory(details.rss_kib)],
              ["Virtual memory (VmSize)", memory(details.virtual_kib)]]} />
          </Section>
          <Section title="LIST OF OPEN FILES">
            {details.fds === null ? <p>Unavailable</p> : details.fds.length === 0 ? <p>No open descriptors.</p> :
              <dl className="pcb-descriptors">
                {details.fds.map(({ number, target }) => (
                  <div key={number}><dt>FD {number}</dt><dd>{target ?? "Target unavailable"}</dd></div>
                ))}
              </dl>}
            {details.fds_truncated && <p className="pcb-truncation">Showing {details.fds?.length} descriptors. More are open.</p>}
          </Section>
          <Section title="ADDITIONAL PROCESS INFORMATION">
            <Fields values={[
              ["Linux scheduler priority", details.priority], ["Linux nice value", details.nice],
              ["Thread count", details.threads],
              ["CPU usage", details.cpu_percent === null ? null : `${details.cpu_percent.toFixed(1)}%`],
              ["Voluntary context switches", details.voluntary_switches],
              ["Nonvoluntary context switches", details.nonvoluntary_switches],
            ]} />
            <div className="pcb-limits">
              <h4>Configured cgroup limits</h4>
              <Fields values={[["CPU limit", details.cpu_limit ? `${details.cpu_limit}% of one logical CPU` : "Unlimited"],
                ["RAM limit", details.memory_limit ? `${details.memory_limit} MiB` : "Unlimited"]]} />
            </div>
            <div className="pcb-limits">
              <h4>Cgroup CPU sharing</h4>
              <Fields values={[
                ["Cgroup CPU priority", priorityLabels[details.cpu_priority ?? "normal"]],
                ["Actual cpu.weight", details.cpu_weight],
              ]} />
            </div>
          </Section>
        </div>}
    </section>
  );
}
