// Fork (PERF-08): System → Performance. Read-only numbers Mangarr already
// collects: how long checks and tasks take, web requests per site, and how
// much disk the saved data uses.
import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import { EmptyState, ErrorNotice, formatBytes, Spinner } from "../components/common";
import { SystemPage } from "./System";

interface Site {
  site: string;
  name: string;
  requests: number;
  repeated: number;
  rate_limited: number;
  errors: number;
  failed: number;
  avg_ms: number;
  slowest_ms: number;
  by_reason: Record<string, number>;
}
interface RequestWindow { since: number; minutes: number; requests: number; by_reason: Record<string, number>; sites: Site[] }
interface Performance {
  monitor: { series: number; seconds: number; series_partial: number; series_full: number;
    queries_skipped: number; recent_days: number | null; at: string } | null;
  catalog: { series: number; calculated: number; seconds: number; full: boolean; at: string } | null;
  tasks: { id: string; name: string; runs: number; running: boolean; last: number; average: number; longest: number }[];
  requests: { this_hour: RequestWindow; last_hour: RequestWindow | null; since_start: RequestWindow };
  storage: { files: { name: string; label: string; bytes: number }[]; free_bytes: number | null; total_bytes: number | null };
  activity: Record<"day" | "week" | "month", { grabbed: number; imported: number; failed: number; released: number }>;
  sources: { source: string; name: string; imported: number; failed: number; calls: number; timeouts: number;
    pauses: number; paused_minutes: number; paused_now: boolean }[];
}

const ACTIVITY_ROWS = [
  ["released", "Released", "Chapters with a release date in that time, from any series Mangarr knows"],
  ["grabbed", "Grabbed", "Sent to download"],
  ["imported", "Imported", "Landed in your library"],
  ["failed", "Failed", "Downloads that failed"],
] as const;

const WINDOWS = [["this_hour", "This hour"], ["last_hour", "Last hour"], ["since_start", "Since start"]] as const;

// readable names for the reasons requests are counted under
const REASONS: Record<string, string> = {
  monitor: "new-chapter check", direct_queue: "downloads", manual: "pages and buttons",
  import_lists: "import lists", identity_check: "identity check", kavita_scans: "Kavita scans",
  qbt_sync: "qBittorrent", suwayomi_updates: "extension updates", other: "other",
};

function took(seconds: number | null | undefined): string {
  if (seconds == null) return "—";
  if (seconds < 1) return `${Math.round(seconds * 1000)} ms`;
  if (seconds < 120) return `${seconds.toFixed(seconds < 10 ? 1 : 0)} s`;
  if (seconds < 7200) return `${Math.round(seconds / 60)} min`;
  return `${(seconds / 3600).toFixed(1)} h`;
}

function ms(value: number): string {
  return value < 1000 ? `${value} ms` : `${(value / 1000).toFixed(1)} s`;
}

function at(iso: string | undefined): string {
  return iso ? new Date(iso).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }) : "";
}

const warn = (n: number) => (n > 0 ? { color: "var(--warning)" } : undefined);

export function SystemPerformance() {
  const [windowKey, setWindowKey] = useState<(typeof WINDOWS)[number][0]>("this_hour");
  const { data, isLoading, error } = useQuery({
    queryKey: ["performance"],
    queryFn: () => api.get<Performance>("/system/performance"),
    refetchInterval: 30000,
  });
  const shown = data?.requests[windowKey] ?? null;
  const savedTotal = data?.storage.files.reduce((sum, f) => sum + f.bytes, 0) ?? 0;
  return (
    <SystemPage>
      <ErrorNotice error={error} />
      {isLoading || !data ? <Spinner /> : (
        <>
          <p className="section-hint">Updates every 30 seconds. Chapters, source problems and disk sizes are saved; the rest counts from when Mangarr last started.</p>
          <div className="stat-tiles">
            <div>
              <span>Last new-chapter check</span>
              <strong>{data.monitor ? took(data.monitor.seconds) : "—"}</strong>
              <small>{data.monitor ? `${data.monitor.series.toLocaleString()} series, finished ${at(data.monitor.at)}` : "not finished since start"}</small>
            </div>
            <div>
              <span>Last Catalog check</span>
              <strong>{data.catalog ? took(data.catalog.seconds) : "—"}</strong>
              <small>{data.catalog ? `${data.catalog.calculated.toLocaleString()} of ${data.catalog.series.toLocaleString()} series rechecked` : "not run since start"}</small>
            </div>
            <div>
              <span>Web requests this hour</span>
              <strong>{data.requests.this_hour.requests.toLocaleString()}</strong>
              <small>{data.requests.this_hour.sites.length} sites</small>
            </div>
            <div>
              <span>Free disk space</span>
              <strong>{data.storage.free_bytes == null ? "—" : formatBytes(data.storage.free_bytes)}</strong>
              <small>{data.storage.total_bytes == null ? "" : `of ${formatBytes(data.storage.total_bytes)} · saved data ${formatBytes(savedTotal)}`}</small>
            </div>
          </div>

          <section className="settings-section">
            <h3>Chapters</h3>
            <table className="data-table">
              <thead><tr><th></th><th style={{ width: 150 }}>Last 24 hours</th><th style={{ width: 150 }}>Last 7 days</th><th style={{ width: 150 }}>Last 30 days</th></tr></thead>
              <tbody>
                {ACTIVITY_ROWS.map(([key, label, hint]) => (
                  <tr key={key} title={hint}>
                    <td>{label}</td>
                    {(["day", "week", "month"] as const).map((w) => (
                      <td key={w} style={key === "failed" ? warn(data.activity[w][key]) : undefined}>{data.activity[w][key].toLocaleString()}</td>
                    ))}
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="section-hint">Grabbed, imported and failed come from History, so they only go back as far as History is kept (Settings).</p>
          </section>

          <section className="settings-section">
            <h3>Source problems, last 7 days</h3>
            {data.sources.length === 0 ? <EmptyState icon="check" title="No source activity recorded yet" /> : (
              <table className="data-table">
                <thead><tr>
                  <th>Source</th><th style={{ width: 100 }}>Imported</th><th style={{ width: 100 }}>Failed</th>
                  <th style={{ width: 130 }} title="Chapter-list checks that got no answer in time">Timed out</th>
                  <th style={{ width: 170 }} title="Paused because it kept failing or refusing; Mangarr tries again after the pause">Paused</th>
                </tr></thead>
                <tbody>
                  {data.sources.map((s) => (
                    <tr key={s.source}>
                      <td>{s.name}{s.paused_now && <span className="pill orange" style={{ marginLeft: 6 }}>paused now</span>}</td>
                      <td>{s.imported.toLocaleString()}</td>
                      <td style={warn(s.failed)}>{s.failed.toLocaleString()}</td>
                      <td style={warn(s.timeouts)}>{s.calls ? `${s.timeouts.toLocaleString()} of ${s.calls.toLocaleString()}` : "—"}</td>
                      <td style={warn(s.pauses)}>{s.pauses ? `${s.pauses}× · ${took(s.paused_minutes * 60)}` : "0"}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <p className="section-hint">Saved, so these survive a restart. Sources with the most trouble are listed first.</p>
          </section>

          <section className="settings-section">
            <h3>Web requests by site</h3>
            <div className="system-tabs" style={{ marginBottom: 8 }}>
              {WINDOWS.map(([key, label]) => (
                <button key={key} className={`btn${windowKey === key ? " primary" : ""}`} onClick={() => setWindowKey(key)}>{label}</button>
              ))}
            </div>
            {!shown || shown.sites.length === 0 ? (
              <EmptyState icon="history" title={windowKey === "last_hour" ? "No full hour yet" : "No requests yet"} />
            ) : (
              <>
                <table className="data-table">
                  <thead><tr>
                    <th>Site</th><th style={{ width: 100 }}>Requests</th><th style={{ width: 110 }}>Average time</th>
                    <th style={{ width: 100 }}>Slowest</th><th style={{ width: 150 }} title="Asked for exactly the same thing again in the same hour">Asked twice</th>
                    <th style={{ width: 120 }} title="The site said to slow down (429/503)">Slow down</th><th style={{ width: 90 }} title="Error answers plus no answer at all">Failed</th>
                  </tr></thead>
                  <tbody>
                    {shown.sites.map((s) => (
                      <tr key={s.site} title={Object.entries(s.by_reason).map(([k, v]) => `${REASONS[k] ?? k}: ${v}`).join(", ")}>
                        <td>{s.name ? <>{s.name} <small className="muted">{s.site}</small></> : s.site}</td>
                        <td>{s.requests.toLocaleString()}</td>
                        <td>{ms(s.avg_ms)}</td>
                        <td>{ms(s.slowest_ms)}</td>
                        <td>{windowKey === "since_start" ? "—" : s.repeated.toLocaleString()}</td>
                        <td style={warn(s.rate_limited)}>{s.rate_limited.toLocaleString()}</td>
                        <td style={warn(s.errors + s.failed)}>{(s.errors + s.failed).toLocaleString()}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
                <p className="section-hint">
                  {shown.requests.toLocaleString()} requests in {took(shown.minutes * 60)}:{" "}
                  {Object.entries(shown.by_reason).sort((a, b) => b[1] - a[1])
                    .map(([k, v]) => `${REASONS[k] ?? k} ${v.toLocaleString()}`).join(", ")}.
                  Point at a row to see what asked.
                </p>
              </>
            )}
          </section>

          <section className="settings-section">
            <h3>How long tasks take</h3>
            {data.tasks.length === 0 ? <EmptyState icon="history" title="No task has finished since start" /> : (
              <table className="data-table">
                <thead><tr><th>Task</th><th style={{ width: 90 }}>Runs</th><th style={{ width: 110 }}>Last</th><th style={{ width: 110 }}>Average</th><th style={{ width: 110 }}>Longest</th></tr></thead>
                <tbody>
                  {data.tasks.map((t) => (
                    <tr key={t.id}>
                      <td>{t.name}{t.running && <span className="pill blue" style={{ marginLeft: 6 }}>running</span>}</td>
                      <td>{t.runs}</td>
                      <td>{took(t.last)}</td>
                      <td>{took(t.average)}</td>
                      <td>{took(t.longest)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
            <p className="section-hint">The last 20 runs of each task.</p>
          </section>

          <section className="settings-section">
            <h3>Saved data on disk</h3>
            <table className="data-table">
              <thead><tr><th>What</th><th>File</th><th style={{ width: 120 }}>Size</th></tr></thead>
              <tbody>
                {data.storage.files.map((f) => (
                  <tr key={f.name}><td>{f.label}</td><td><code>{f.name}</code></td><td>{f.bytes ? formatBytes(f.bytes) : "—"}</td></tr>
                ))}
              </tbody>
            </table>
            <p className="section-hint">All in the data folder. The saved results, fingerprints and chapter lists can be deleted at any time; they're rebuilt as needed.</p>
          </section>
        </>
      )}
    </SystemPage>
  );
}
