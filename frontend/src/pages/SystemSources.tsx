// Fork: System → Sources — how each source is doing, the series it fails on,
// and Suwayomi's own health.
import { Fragment, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { EmptyState, ErrorNotice, Spinner } from "../components/common";
import { sourceLabel } from "../sources";
import { SystemPage } from "./System";

export interface SeriesStat {
  series_id: number;
  title: string;
  ok: number;
  failed: number;
  last_error: string;
  last_failed_at: string | null;
  blocked: boolean;
  auto_blocked_at: string | null;
}

interface SourceStat {
  name: string;
  label: string;
  suwayomi: boolean;
  enabled: boolean;
  ok: number;
  failed: number;
  errors: [string, number][];
  refresh_calls: number;
  refresh_timeouts: number;
  refusing: string;
  paused: boolean;
  blocked_series: number;
  failing_series: SeriesStat[];
}

interface Report {
  window_days: number;
  streak: number;
  sources: SourceStat[];
  placeholders?: Record<string, number>;
}

interface SuwayomiHealth {
  enabled: boolean;
  url: string;
  reachable: boolean;
  version: string;
  error: string;
  flaresolverr: { enabled: boolean | null; url: string; checked: boolean; reachable: boolean; detail: string };
  sources: Record<string, { extension: string; version: string; has_update: boolean; obsolete: boolean }>;
}

function pct(ok: number, failed: number): string {
  const total = ok + failed;
  return total ? `${Math.round((ok / total) * 100)}%` : "–";
}

function stateOf(s: SourceStat): { text: string; level: "ok" | "warn" | "bad" | "idle" } {
  if (!s.enabled) return { text: "Off", level: "idle" };
  if (s.refusing) return { text: `Refusing (${s.refusing})`, level: "bad" };
  if (s.paused) return { text: "Paused", level: "warn" };
  const total = s.ok + s.failed;
  if (s.refresh_calls >= 5 && s.refresh_timeouts / s.refresh_calls >= 0.8) return { text: "Slow", level: "warn" };
  if (total >= 5 && s.failed / total >= 0.5) return { text: "Failing", level: "bad" };
  if (total === 0) return { text: "No downloads", level: "idle" };
  return { text: "OK", level: "ok" };
}

const LEVEL_COLOR = { ok: "var(--success)", warn: "var(--warning)", bad: "var(--danger)", idle: "var(--text-faint)" };

export function StateChip({ text, level }: { text: string; level: keyof typeof LEVEL_COLOR }) {
  return (
    <span style={{ color: LEVEL_COLOR[level], fontWeight: 600, whiteSpace: "nowrap" }}>● {text}</span>
  );
}

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "";
}

function SuwayomiPanel({ data, error, isLoading }: { data?: SuwayomiHealth; error: unknown; isLoading: boolean }) {
  if (isLoading) return <Spinner />;
  if (error) return <ErrorNotice error={error} />;
  if (!data || (!data.enabled && !data.url)) return null;
  if (!data.enabled) {
    return (
      <section className="settings-section">
        <h3>Suwayomi</h3>
        <StateChip text="Off in Settings → Suwayomi" level="idle" />
      </section>
    );
  }
  const flare = data.flaresolverr;
  return (
    <section className="settings-section">
      <h3>Suwayomi</h3>
      <div className="form-row">
        <label>Server</label>
        <span>
          {data.reachable
            ? <StateChip text={`Reachable · ${data.version}`} level="ok" />
            : <StateChip text={`Unreachable: ${data.error}`} level="bad" />}
          <span className="health-help"> {data.url}</span>
        </span>
      </div>
      {data.reachable && (
        <div className="form-row">
          <label>FlareSolverr</label>
          <span>
            {flare.enabled === false ? <StateChip text="Off in Suwayomi" level="idle" />
              : flare.enabled == null ? <StateChip text={flare.detail || "Unknown"} level="idle" />
              : flare.reachable ? <StateChip text="Reachable" level="ok" />
              : <StateChip text={flare.detail || "Not reachable"} level="warn" />}
            {flare.url && <span className="health-help"> {flare.url}</span>}
          </span>
        </div>
      )}
    </section>
  );
}

function FailingSeries({ source, rows, streak }: { source: string; rows: SeriesStat[]; streak: number }) {
  const queryClient = useQueryClient();
  const unblock = useMutation({
    mutationFn: (seriesId: number) =>
      api.post(`/series/${seriesId}/sources/${encodeURIComponent(source)}/unblock`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["source-report"] }),
  });
  if (rows.length === 0) return <p className="section-hint">No failed downloads for any series in this period.</p>;
  return (
    <>
      <ErrorNotice error={unblock.error} />
      <p className="section-hint">
        Series this source failed on. After {streak} failures in a row for one series it is blocked for
        that series only; every other series keeps using it.
      </p>
      <table className="data-table">
        <thead>
          <tr>
            <th>Series</th>
            <th style={{ width: 70 }}>OK</th>
            <th style={{ width: 70 }}>Failed</th>
            <th>Last error</th>
            <th style={{ width: 210 }}>For this series</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.series_id}>
              <td><Link to={`/series/${r.series_id}`}>{r.title}</Link></td>
              <td>{r.ok}</td>
              <td>{r.failed}</td>
              <td className="health-help" title={when(r.last_failed_at)}>{r.last_error}</td>
              <td>
                {r.blocked ? (
                  <>
                    <StateChip text={r.auto_blocked_at ? "Blocked automatically" : "Blocked"} level="warn" />{" "}
                    <button className="btn sm" disabled={unblock.isPending} onClick={() => unblock.mutate(r.series_id)}>
                      Unblock
                    </button>
                  </>
                ) : <span className="health-help">In use</span>}
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

export function SystemSources() {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState<string | null>(null);
  const forget = useMutation({
    mutationFn: (source: string) =>
      api.del(`/system/placeholders?source=${encodeURIComponent(source)}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["source-report"] }),
  });
  const { data, error, isLoading } = useQuery({
    queryKey: ["source-report"],
    queryFn: () => api.get<Report>("/system/sources"),
    refetchInterval: 30000,
  });
  const suwa = useQuery({
    queryKey: ["suwayomi-health"],
    queryFn: () => api.get<SuwayomiHealth>("/suwayomi/health"),
    refetchInterval: 60000,
  });
  const ext = suwa.data?.sources ?? {};
  return (
    <SystemPage>
      <ErrorNotice error={error || forget.error} />
      <SuwayomiPanel data={suwa.data} error={suwa.error} isLoading={suwa.isLoading} />
      {isLoading ? <Spinner /> : !data || data.sources.length === 0 ? (
        <EmptyState icon="check" title="No sources enabled" />
      ) : (
        <section className="settings-section">
          <h3>Sources (last {data.window_days} days)</h3>
          <p className="section-hint">
            Downloads finished or failed per source. Click a row to see the series it fails on.
            Refresh timeouts count list requests that took longer than 90 seconds.
          </p>
          <table className="data-table">
            <thead>
              <tr>
                <th>Source</th>
                <th style={{ width: 150 }}>State</th>
                <th style={{ width: 60 }}>OK</th>
                <th style={{ width: 60 }}>Failed</th>
                <th style={{ width: 60 }}>OK %</th>
                <th>Most common errors</th>
                <th style={{ width: 90 }}>Timeouts</th>
                <th style={{ width: 90 }}>Blocked in</th>
              </tr>
            </thead>
            <tbody>
              {data.sources.map((s) => {
                const state = stateOf(s);
                const e = ext[s.name];
                const isOpen = open === s.name;
                return (
                  <Fragment key={s.name}>
                    <tr onClick={() => setOpen(isOpen ? null : s.name)} style={{ cursor: "pointer" }}
                      className={isOpen ? "selected" : undefined}>
                      <td>
                        <strong>{s.label || sourceLabel(s.name)}</strong>
                        {e && (
                          <div className="health-help">
                            {e.extension} {e.version}
                            {e.has_update && " · update available"}
                            {e.obsolete && " · obsolete"}
                          </div>
                        )}
                        {(data.placeholders?.[s.name] ?? 0) > 0 && (
                          <div className="health-help">
                            {data.placeholders![s.name]} placeholder image(s) refused{" "}
                            <button className="btn sm" disabled={forget.isPending}
                              title="Stop refusing the 'not available' images learned from this source"
                              onClick={(ev) => { ev.stopPropagation(); forget.mutate(s.name); }}>
                              Forget
                            </button>
                          </div>
                        )}
                      </td>
                      <td><StateChip {...state} /></td>
                      <td>{s.ok.toLocaleString()}</td>
                      <td>{s.failed.toLocaleString()}</td>
                      <td>{pct(s.ok, s.failed)}</td>
                      <td className="health-help">
                        {s.errors.map(([kind, n]) => `${kind} (${n.toLocaleString()})`).join(" · ")}
                      </td>
                      <td>{s.refresh_calls ? `${s.refresh_timeouts}/${s.refresh_calls}` : "–"}</td>
                      <td>{s.blocked_series ? `${s.blocked_series} series` : "–"}</td>
                    </tr>
                    {isOpen && (
                      <tr>
                        <td colSpan={8}>
                          <FailingSeries source={s.name} rows={s.failing_series} streak={data.streak} />
                        </td>
                      </tr>
                    )}
                  </Fragment>
                );
              })}
            </tbody>
          </table>
        </section>
      )}
    </SystemPage>
  );
}

interface SeriesSourceRow {
  name: string;
  label: string;
  enabled: boolean;
  linked: boolean;
  ok: number;
  failed: number;
  last_error: string;
  last_failed_at: string | null;
  blocked: boolean;
  auto_blocked_at: string | null;
}

/** Series page: how each linked source has done for this series. */
export function SeriesSourceHealth({ seriesId, onChanged }: { seriesId: number; onChanged?: () => void }) {
  const queryClient = useQueryClient();
  const [open, setOpen] = useState(false);
  const { data, error } = useQuery({
    queryKey: ["series-source-report", seriesId],
    queryFn: () => api.get<{ window_days: number; sources: SeriesSourceRow[] }>(`/series/${seriesId}/source-report`),
    enabled: open,
    refetchInterval: open ? 30000 : false,
  });
  const unblock = useMutation({
    mutationFn: (name: string) => api.post(`/series/${seriesId}/sources/${encodeURIComponent(name)}/unblock`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series-source-report", seriesId] });
      onChanged?.();
    },
  });
  return (
    <details style={{ marginTop: 10 }} onToggle={(e) => setOpen((e.target as HTMLDetailsElement).open)}>
      <summary style={{ cursor: "pointer" }}>Source health</summary>
      <ErrorNotice error={error || unblock.error} />
      {open && !data && !error && <Spinner />}
      {data && (data.sources.length === 0 ? (
        <p className="section-hint">No linked sources.</p>
      ) : (
        <table className="data-table" style={{ marginTop: 6 }}>
          <thead>
            <tr>
              <th>Source</th>
              <th style={{ width: 150 }}>State</th>
              <th style={{ width: 60 }}>OK</th>
              <th style={{ width: 60 }}>Failed</th>
              <th>Last error (last {data.window_days} days)</th>
            </tr>
          </thead>
          <tbody>
            {data.sources.map((s) => (
              <tr key={s.name}>
                <td>{s.label || sourceLabel(s.name)}{!s.linked && <span className="health-help"> · not linked</span>}</td>
                <td>
                  {s.blocked ? (
                    <>
                      <StateChip text={s.auto_blocked_at ? "Blocked automatically" : "Blocked"} level="warn" />{" "}
                      <button className="btn sm" disabled={unblock.isPending} onClick={() => unblock.mutate(s.name)}>
                        Unblock
                      </button>
                    </>
                  ) : !s.enabled ? <StateChip text="Off" level="idle" />
                    : s.failed && !s.ok ? <StateChip text="Failing" level="bad" />
                    : s.failed ? <StateChip text="Some failures" level="warn" />
                    : s.ok ? <StateChip text="OK" level="ok" />
                    : <StateChip text="No downloads" level="idle" />}
                </td>
                <td>{s.ok}</td>
                <td>{s.failed}</td>
                <td className="health-help" title={when(s.last_failed_at)}>{s.last_error}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ))}
    </details>
  );
}
