import { useState } from "react";
import { request } from "./api";

export type Trace = {
  active: boolean;
  elapsed_ns: number;
  runtime_ns: number;
  lost: number;
  gaps: number;
  partial: number;
  trimmed: number;
  switch_ins: number;
  switch_outs: number;
  intervals: { start_ns: number; end_ns: number; cpu: number; migrated_from: number | null }[];
};

const cpuColors = ["#345fa6", "#087266", "#8253a0", "#805718", "#0e6885", "#ac445f"];
const milliseconds = (ns: number) => `${(ns / 1e6).toFixed(3)} ms`;

export function SchedulingTimeline({ trace, name, pid, instance, onChange }: {
  trace: Trace | null; name: string; pid: number; instance: string; onChange: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  async function record() {
    setPending(true);
    setError("");
    try {
      await request("/processes/trace", { name, pid, instance, action: trace?.active ? "stop" : "start" });
      onChange();
    } catch (failure) {
      setError(failure instanceof Error ? failure.message : "Cannot record scheduling events.");
    } finally {
      setPending(false);
    }
  }

  const windowStart = trace?.trimmed ? trace.intervals[0].start_ns : 0;
  const windowEnd = trace ? Math.max(trace.elapsed_ns, trace.intervals.at(-1)?.end_ns ?? 0) : 0;
  const span = Math.max(1, windowEnd - windowStart);
  const cpus = [...new Set(trace?.intervals.map(({ cpu }) => cpu))].sort((a, b) => a - b);

  return (
    <section className="panel" aria-labelledby="monitor-events-title">
      <div className="panel-heading">
        <h2 id="monitor-events-title">Execution timeline</h2>
        <button type="button" className="monitor-record" disabled={pending} onClick={() => void record()}>
          {trace?.active ? "Stop recording" : "Start recording"}
        </button>
      </div>
      <div className="monitor-content">
        <p>Records switch events for the selected main thread for up to 10 seconds. Each bar shows a completed interval on a logical CPU.</p>
        {error && <p className="message error" role="alert">{error}</p>}
        {trace && <>
          <p role="status">{trace.active ? "Recording…" : "Recording ended."} {trace.switch_ins} switch-ins · {trace.switch_outs} switch-outs · {milliseconds(trace.runtime_ns)} paired CPU time.</p>
          {(trace.lost > 0 || trace.gaps > 0 || trace.partial > 0 || trace.trimmed > 0) && (
            <p>Incomplete timeline. {trace.lost} reported lost events, {trace.gaps} recording gaps, {trace.partial} unpaired intervals, {trace.trimmed} older intervals omitted.</p>
          )}
          {trace.intervals.length ? <>
            <div className="monitor-cpu-timeline" role="img"
              aria-label={`Recorded main-thread CPU intervals from ${milliseconds(windowStart)} to ${milliseconds(windowEnd)} after capture started.`}>
              {trace.intervals.map((interval) => (
                <span key={interval.start_ns}
                  title={`CPU ${interval.cpu} · ${milliseconds(interval.start_ns)} to ${milliseconds(interval.end_ns)}`}
                  style={{ left: `${(interval.start_ns - windowStart) / span * 100}%`,
                    width: `${(interval.end_ns - interval.start_ns) / span * 100}%`,
                    backgroundColor: cpuColors[interval.cpu % cpuColors.length] }} />
              ))}
            </div>
            <div className="monitor-timeline-axis"><span>{milliseconds(windowStart)}</span><span>{milliseconds(windowEnd)}</span></div>
            <ul className="monitor-cpu-legend" aria-label="Logical CPUs in the recording">
              {cpus.map((cpu) => <li key={cpu}>
                <span aria-hidden="true" style={{ backgroundColor: cpuColors[cpu % cpuColors.length] }} />CPU {cpu}
              </li>)}
            </ul>
            <details>
              <summary>Recorded CPU intervals</summary>
              <div className="table-scroll monitor-interval-table">
                <table>
                  <thead><tr><th scope="col">CPU</th><th scope="col">Start</th><th scope="col">End</th><th scope="col">Migrated from</th></tr></thead>
                  <tbody>{trace.intervals.map(({ start_ns, end_ns, cpu, migrated_from }) => (
                    <tr key={start_ns}><td>{cpu}</td><td>{milliseconds(start_ns)}</td><td>{milliseconds(end_ns)}</td>
                      <td>{migrated_from === null ? "—" : `CPU ${migrated_from}`}</td></tr>
                  ))}</tbody>
                </table>
              </div>
            </details>
          </> : <p>No complete paired interval has been recorded.</p>}
        </>}
      </div>
    </section>
  );
}
