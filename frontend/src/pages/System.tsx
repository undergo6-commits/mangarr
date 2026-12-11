// Fork: System pages — Status, Tasks, Logs, Blocklist, Statistics (Database
// lives in Database.tsx and shares the tab bar).
import { Fragment, useState, type ReactNode } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link, NavLink } from "react-router-dom";
import { api, apiDownload } from "../api/client";
import type { Blocklist, DiskSpace, HealthCheck, LogEntry, SystemStats as Stats, SystemTask } from "../api/types";
import { chapterLabel, EmptyState, ErrorNotice, formatBytes, Spinner, Toolbar } from "../components/common";
import { Icon } from "../components/Icon";
import { useRangeSelection } from "../selection";
import { sourceLabel } from "../sources";
import { useConfirm } from "../components/Confirm";

const TABS = [
  ["status", "Status"],
  ["tasks", "Tasks"],
  ["logs", "Logs"],
  ["blocklist", "Blocklist"],
  ["sources", "Sources"],
  ["match-check", "Needs Attention"],
  ["stats", "Statistics"],
  ["performance", "Performance"],
  ["cleanup", "Cleanup"],
  ["database", "Database"],
] as const;

export function SystemTabs() {
  return (
    <div className="system-tabs">
      {TABS.map(([path, label]) => (
        <NavLink key={path} to={`/system/${path}`} className={({ isActive }) => `btn${isActive ? " primary" : ""}`}>
          {label}
        </NavLink>
      ))}
    </div>
  );
}

// fork: shared with SystemSources.tsx
export function SystemPage({ children, actions }: { children: ReactNode; actions?: ReactNode }) {
  return <Page actions={actions}>{children}</Page>;
}

function Page({ children, actions }: { children: ReactNode; actions?: ReactNode }) {
  return (
    <>
      <Toolbar title="System">
        <SystemTabs />
        {actions}
      </Toolbar>
      <div className="content system-page">{children}</div>
    </>
  );
}

function when(iso: string | null): string {
  return iso ? new Date(iso).toLocaleString() : "—";
}

function ago(iso: string | null): string {
  if (!iso) return "never";
  const seconds = Math.round((Date.now() - new Date(iso).getTime()) / 1000);
  if (seconds < 60) return `${Math.max(0, seconds)}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)} min ago`;
  if (seconds < 86400) return `${Math.round(seconds / 3600)} h ago`;
  return `${Math.round(seconds / 86400)} d ago`;
}

function duration(seconds: number | null): string {
  if (seconds == null) return "—";
  if (seconds < 1) return "<1s";
  if (seconds < 120) return `${Math.round(seconds)}s`;
  return `${Math.round(seconds / 60)} min`;
}

// ---- Status --------------------------------------------------------------

const LEVEL_PILL: Record<string, string> = { error: "red", warning: "orange", info: "blue" };

export function SystemStatus() {
  const queryClient = useQueryClient();
  const health = useQuery({
    queryKey: ["health"],
    queryFn: () => api.get<HealthCheck[]>("/system/health"),
    refetchInterval: 60000,
  });
  const disks = useQuery({
    queryKey: ["diskspace"],
    queryFn: () => api.get<DiskSpace[]>("/system/diskspace"),
    refetchInterval: 60000,
  });
  const recheck = useMutation({
    mutationFn: () => api.post<HealthCheck[]>("/system/health/recheck"),
    onSuccess: (data) => {
      queryClient.setQueryData(["health"], data);
      void disks.refetch();
    },
  });
  return (
    <Page actions={
      <button className="btn" disabled={recheck.isPending} onClick={() => recheck.mutate()}>
        <Icon name="refresh" /> {recheck.isPending ? "Checking…" : "Check again"}
      </button>
    }>
      <ErrorNotice error={health.error || disks.error || recheck.error} />
      <section className="settings-section">
        <h3>Health</h3>
        {health.isLoading ? <Spinner /> : !health.data || health.data.length === 0 ? (
          <p className="health-ok"><Icon name="check" /> No problems found.</p>
        ) : (
          <div className="health-list">
            {health.data.map((check, i) => (
              <div key={i} className={`health-item ${check.level}`}>
                <span className={`pill ${LEVEL_PILL[check.level] ?? "gray"}`}>{check.source}</span>
                <div>
                  <div>{check.message}</div>
                  {check.help && <div className="health-help">{check.help}</div>}
                </div>
              </div>
            ))}
          </div>
        )}
      </section>
      <KavitaQueue />
      <section className="settings-section">
        <h3>Disk space</h3>
        {disks.isLoading ? <Spinner /> : (
          <table className="data-table">
            <thead>
              <tr><th>Location</th><th style={{ width: 280 }}>Used</th><th style={{ width: 110 }}>Free</th><th style={{ width: 110 }}>Total</th></tr>
            </thead>
            <tbody>
              {(disks.data ?? []).map((d) => {
                const used = d.total ? (d.total - d.free) / d.total : 0;
                const tone = used > 0.97 ? "var(--danger)" : used > 0.9 ? "var(--warning)" : "var(--success)";
                return (
                  <tr key={d.path}>
                    <td>
                      <div>{d.path}</div>
                      <div className="health-help">{d.label}</div>
                    </td>
                    <td>
                      {d.available ? (
                        <div className="disk-bar" title={`${Math.round(used * 100)}% used`}>
                          <div style={{ width: `${Math.round(used * 100)}%`, background: tone }} />
                          <span>{Math.round(used * 100)}%</span>
                        </div>
                      ) : <span style={{ color: "var(--danger)" }}>{d.error}</span>}
                    </td>
                    <td>{d.available ? formatBytes(d.free) : "—"}</td>
                    <td>{d.available ? formatBytes(d.total) : "—"}</td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        )}
        <p className="section-hint">
          Several SMB shares on the same drive show the same numbers: they are one disk.
        </p>
      </section>
    </Page>
  );
}

// ---- Kavita scan queue (fork, Kavita review KR-12) --------------------------

interface KavitaScan {
  series_id: number;
  title: string;
  pending: boolean;
  reason: string;
  attempts: number;
  due_at: string | null;
  last_error: string;
  last_scan_at: string | null;
  last_scan_kind: string;
}

function KavitaQueue() {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: ["kavita-queue"],
    queryFn: () => api.get<{ configured: boolean; items: KavitaScan[] }>("/system/kavita"),
    refetchInterval: 15000,
  });
  const retry = useMutation({
    mutationFn: (id: number) => api.post(`/system/kavita/${id}/retry`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["kavita-queue"] }),
  });
  if (!data || (!data.configured && data.items.length === 0)) return null;
  const failed = data.items.filter((i) => i.last_error);
  const waiting = data.items.filter((i) => i.pending && !i.last_error);
  return (
    <section className="settings-section">
      <h3>Kavita scans</h3>
      <ErrorNotice error={retry.error} />
      {data.items.length === 0 ? (
        <p className="health-ok"><Icon name="check" /> Kavita is up to date.</p>
      ) : (
        <>
          <p className="section-hint">
            {waiting.length} waiting · {failed.length} failing (retried automatically, at most hourly)
          </p>
          <table className="data-table">
            <thead>
              <tr><th>Series</th><th style={{ width: 160 }}>Why</th><th style={{ width: 150 }}>Next try</th><th>Last problem</th><th style={{ width: 90 }}></th></tr>
            </thead>
            <tbody>
              {data.items.map((item) => (
                <tr key={item.series_id}>
                  <td><Link to={`/series/${item.series_id}`}>{item.title}</Link></td>
                  <td className="health-help">{item.reason || "—"}</td>
                  <td className="health-help">{item.pending ? when(item.due_at) : "—"}</td>
                  <td className="health-help">
                    {item.last_error ? `${item.last_error}${item.attempts ? ` (try ${item.attempts})` : ""}` : "—"}
                  </td>
                  <td>
                    <button className="btn sm" disabled={retry.isPending} onClick={() => retry.mutate(item.series_id)}>
                      Retry now
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}

// ---- Tasks ---------------------------------------------------------------

export function SystemTasks() {
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey: ["system-tasks"],
    queryFn: () => api.get<SystemTask[]>("/system/tasks"),
    refetchInterval: 3000,
  });
  const run = useMutation({
    mutationFn: (id: string) => api.post(`/system/tasks/${id}/run`),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["system-tasks"] }),
  });
  return (
    <Page>
      <ErrorNotice error={error || run.error} />
      {isLoading ? <Spinner /> : (
        <table className="data-table">
          <thead>
            <tr>
              <th>Task</th>
              <th style={{ width: 120 }}>Schedule</th>
              <th style={{ width: 130 }}>Last run</th>
              <th style={{ width: 90 }}>Took</th>
              <th style={{ width: 180 }}>Next run</th>
              <th style={{ width: 120 }}></th>
            </tr>
          </thead>
          <tbody>
            {(data ?? []).map((task) => (
              <tr key={task.id}>
                <td>
                  <div>{task.name}</div>
                  {task.last_error && <div className="health-help" style={{ color: "var(--danger)" }}>{task.last_error}</div>}
                </td>
                <td>{task.interval}</td>
                <td title={when(task.last_started)}>{task.running ? <span className="pill blue">running</span> : ago(task.last_finished)}</td>
                <td>{task.running ? "…" : duration(task.last_duration)}</td>
                <td>{task.next_run ? when(task.next_run) : "—"}</td>
                <td>
                  <button
                    className="btn sm"
                    disabled={task.running || (run.isPending && run.variables === task.id)}
                    onClick={() => run.mutate(task.id)}
                  >
                    <Icon name="refresh" size={16} /> Run now
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <p className="section-hint">
        "Last run" counts runs since Mangarr last started. Frequent jobs (queue, qBittorrent)
        run every few seconds, so their numbers change constantly.
      </p>
    </Page>
  );
}

// ---- Logs ----------------------------------------------------------------

export function SystemLogs() {
  const [level, setLevel] = useState("INFO");
  const [text, setText] = useState("");
  const [search, setSearch] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const { data, isLoading, error, refetch, isFetching } = useQuery({
    queryKey: ["logs", level, search],
    queryFn: () => api.get<LogEntry[]>(`/system/logs?level=${level}&q=${encodeURIComponent(search)}&limit=1000`),
    refetchInterval: 10000,
  });
  const download = useMutation({ mutationFn: () => apiDownload("/system/logs/file", "mangarr.log") });
  return (
    <Page actions={
      <button className="btn" onClick={() => download.mutate()} disabled={download.isPending}>
        <Icon name="download" /> Download log file
      </button>
    }>
      <form className="log-filters" onSubmit={(e) => { e.preventDefault(); setSearch(text); }}>
        <select value={level} onChange={(e) => setLevel(e.target.value)}>
          <option value="DEBUG">All</option>
          <option value="INFO">Info and above</option>
          <option value="WARNING">Warnings and errors</option>
          <option value="ERROR">Errors only</option>
        </select>
        <input placeholder="Search messages…" value={text} onChange={(e) => setText(e.target.value)} />
        <button className="btn" type="submit"><Icon name="search" /> Search</button>
        {search && <button className="btn" type="button" onClick={() => { setText(""); setSearch(""); }}>Clear</button>}
        <button className="btn" type="button" onClick={() => void refetch()} disabled={isFetching}>
          <Icon name="refresh" /> Refresh
        </button>
      </form>
      <ErrorNotice error={error || download.error} />
      {isLoading ? <Spinner /> : !data || data.length === 0 ? (
        <EmptyState icon="history" title="No log entries" hint="Only entries since Mangarr last started are kept here; the log file has more." />
      ) : (
        <table className="data-table log-table">
          <thead>
            <tr><th style={{ width: 170 }}>Time</th><th style={{ width: 90 }}>Level</th><th style={{ width: 200 }}>Component</th><th>Message</th></tr>
          </thead>
          <tbody>
            {data.map((entry) => (
              <tr key={entry.id} className={`log-${entry.level.toLowerCase()}`}
                onClick={() => entry.exception && setOpen(open === entry.id ? null : entry.id)}
                style={entry.exception ? { cursor: "pointer" } : undefined}>
                <td>{new Date(entry.time).toLocaleString()}</td>
                <td><span className={`pill ${entry.level === "ERROR" || entry.level === "CRITICAL" ? "red" : entry.level === "WARNING" ? "orange" : "gray"}`}>{entry.level}</span></td>
                <td className="log-logger">{entry.logger.replace(/^mangarr\./, "")}</td>
                <td>
                  <div className="log-message">{entry.message}{entry.exception && <span className="log-more"> (click for details)</span>}</div>
                  {open === entry.id && <pre className="log-exception">{entry.exception}</pre>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Page>
  );
}

// ---- Blocklist -----------------------------------------------------------

export function SystemBlocklist() {
  const queryClient = useQueryClient();
  const { selected, click, replace } = useRangeSelection<number>();
  const { data, isLoading, error } = useQuery({
    queryKey: ["blocklist"],
    queryFn: () => api.get<Blocklist>("/system/blocklist"),
    refetchInterval: 30000,
  });
  const clear = useMutation({
    mutationFn: (ids: number[]) => api.post<{ cleared: number }>("/system/blocklist/clear", { ids }),
    onSuccess: () => {
      replace([]);
      queryClient.invalidateQueries({ queryKey: ["blocklist"] });
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });
  const [confirmBlock, confirmBlockDialog] = useConfirm();
  const clearAll = useMutation({
    mutationFn: (source?: string) =>
      api.post<{ cleared: number }>("/system/blocklist/clear-all", { source_name: source ?? null }),
    onSuccess: () => {
      replace([]);
      queryClient.invalidateQueries({ queryKey: ["blocklist"] });
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });
  const unblockAll = async (source?: string) => {
    const count = source ? data?.by_source[source] ?? 0 : data?.total ?? 0;
    const where = source ? ` from ${sourceLabel(source)}` : "";
    if (await confirmBlock(`Unblock all ${count.toLocaleString()} blocked chapter(s)${where}?\n\nThe next new-chapter check may grab them again.`, "Unblock")) {
      clearAll.mutate(source);
    }
  };
  const retrySource = useMutation({
    mutationFn: (name: string) => api.post(`/system/sources/${encodeURIComponent(name)}/retry`),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["blocklist"] });
      queryClient.invalidateQueries({ queryKey: ["health"] });
    },
  });
  const items = data?.items ?? [];
  const ids = items.map((i) => i.id);
  const selectedVisible = ids.filter((id) => selected.has(id));
  const allSelected = ids.length > 0 && selectedVisible.length === ids.length;
  return (
    <Page>
      <ErrorNotice error={error || clear.error || retrySource.error || clearAll.error} />
      {confirmBlockDialog}
      {data && data.total > 0 && (
        <section className="settings-section">
          <h3>{data.total.toLocaleString()} blocked{data.total > items.length ? ` (showing the newest ${items.length.toLocaleString()})` : ""}</h3>
          <div className="status-chips" style={{ textTransform: "none" }}>
            <button className="btn primary sm" disabled={clearAll.isPending} onClick={() => void unblockAll()}>
              Unblock all
            </button>
            {Object.entries(data.by_source).sort((a, b) => b[1] - a[1]).map(([name, count]) => (
              <button key={name} className="btn sm" disabled={clearAll.isPending} onClick={() => void unblockAll(name)}>
                Unblock {sourceLabel(name)} ({count.toLocaleString()})
              </button>
            ))}
            {clearAll.isPending && <span>Unblocking…</span>}
            {clearAll.data && <span>Unblocked {clearAll.data.cleared.toLocaleString()}.</span>}
          </div>
        </section>
      )}
      <p className="section-hint">
        A chapter that failed on a source isn't retried there until the block expires (2 hours for
        temporary errors, 7 days otherwise); other sources are still tried. Unblocking lets the next
        "Check for new chapters" run try it again.
      </p>
      {data && data.cooldowns.length > 0 && (
        <section className="settings-section">
          <h3>Sources sitting out</h3>
          {data.cooldowns.map((c) => (
            <div key={c.source_name} className="db-actions" style={{ marginBottom: 8 }}>
              <div>
                <button className="btn sm" disabled={retrySource.isPending} onClick={() => retrySource.mutate(c.source_name)}>
                  Retry now
                </button>
                <span><strong>{sourceLabel(c.source_name)}</strong> failed recently and is skipped for another {c.minutes_left} min.</span>
              </div>
            </div>
          ))}
        </section>
      )}
      {isLoading ? <Spinner /> : items.length === 0 ? (
        <EmptyState icon="check" title="Nothing is blocked" />
      ) : (
        <>
          <div className="issue-bulk-actions">
            <button className="btn" onClick={() => replace(allSelected ? [] : ids)}>{allSelected ? "Clear selected" : "Select all"}</button>
            <span>{selectedVisible.length} selected</span>
            <button className="btn primary" disabled={selectedVisible.length === 0 || clear.isPending}
              onClick={() => clear.mutate(selectedVisible)}>
              {clear.isPending ? "Unblocking…" : "Unblock selected"}
            </button>
            <span className="hint">Shift-click to select a range</span>
          </div>
          <table className="data-table queue-table">
            <thead>
              <tr>
                <th style={{ width: 34 }}></th>
                <th>Series / chapter</th>
                <th style={{ width: 120 }}>Source</th>
                <th>Error</th>
                <th style={{ width: 150 }}>Unblocks</th>
              </tr>
            </thead>
            <tbody>
              {items.map((item) => (
                <tr key={item.id} className={selected.has(item.id) ? "selected" : undefined}
                  onClick={(e) => { if (!(e.target as Element).closest("a, input")) click(ids, item.id, e.shiftKey); }}
                  onMouseDown={(e) => { if (e.shiftKey) e.preventDefault(); }}>
                  <td className="cell-select">
                    <input type="checkbox" checked={selected.has(item.id)} onChange={() => {}}
                      onClick={(e) => { e.stopPropagation(); click(ids, item.id, e.shiftKey); }} />
                  </td>
                  <td>
                    {item.series_id ? <Link to={`/series/${item.series_id}`}>{item.series_title}</Link> : item.title}
                    {item.chapter_number != null && <span className="health-help"> · {chapterLabel(item.chapter_number)}</span>}
                  </td>
                  <td>{sourceLabel(item.source_name)}</td>
                  <td className="health-help" style={{ wordBreak: "break-word" }}>
                    {item.transient && <span className="pill gray" style={{ marginRight: 6 }}>temporary</span>}
                    {item.error}
                  </td>
                  <td title={when(item.expires_at)}>{new Date(item.expires_at).toLocaleDateString()} {new Date(item.expires_at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </Page>
  );
}

// ---- Statistics ----------------------------------------------------------

export function SystemStats() {
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey: ["stats"],
    queryFn: () => api.get<Stats>("/system/stats"),
    refetchInterval: (query) => (query.state.data?.sizes_running ? 3000 : 60000),
  });
  const sizes = useMutation({
    mutationFn: () => api.post("/system/stats/sizes"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["stats"] }),
  });
  const pct = (a: number, b: number) => (b ? `${Math.round((a / b) * 100)}%` : "—");
  return (
    <Page actions={
      <button className="btn" disabled={sizes.isPending || data?.sizes_running} onClick={() => sizes.mutate()}>
        <Icon name="scan" /> {data?.sizes_running ? "Measuring…" : "Measure folder sizes"}
      </button>
    }>
      <ErrorNotice error={error || sizes.error} />
      {isLoading || !data ? <Spinner /> : (
        <>
          <div className="stat-tiles">
            <div><span>Series</span><strong>{data.series_total.toLocaleString()}</strong><small>{data.series_monitored.toLocaleString()} monitored</small></div>
            <div><span>Chapters on disk</span><strong>{data.chapters_downloaded.toLocaleString()}</strong><small>{pct(data.chapters_downloaded, data.chapters_total)} of {data.chapters_total.toLocaleString()} known</small></div>
            <div><span>Missing (monitored)</span><strong>{data.chapters_missing_monitored.toLocaleString()}</strong><small><Link to="/wanted">Wanted</Link></small></div>
            <div><span>Imported</span><strong>{data.imported_7d.toLocaleString()}</strong><small>last 7 days · {data.imported_30d.toLocaleString()} in 30</small></div>
          </div>

          <section className="settings-section">
            <h3>Series by status</h3>
            <div className="status-chips">
              {Object.entries(data.series_by_status).sort((a, b) => b[1] - a[1]).map(([status, count]) => (
                <span key={status} className="pill gray">{status.replace(/_/g, " ")}: {count.toLocaleString()}</span>
              ))}
            </div>
          </section>

          <section className="settings-section">
            <h3>Root folders</h3>
            <table className="data-table">
              <thead><tr><th>Folder</th><th style={{ width: 90 }}>Series</th><th style={{ width: 140 }}>Chapters on disk</th><th style={{ width: 110 }}>Files</th><th style={{ width: 110 }}>Size</th></tr></thead>
              <tbody>
                {data.roots.map((root) => (
                  <tr key={root.id}>
                    <td>{root.path}</td>
                    <td>{root.series.toLocaleString()}</td>
                    <td>{root.chapters_downloaded.toLocaleString()}</td>
                    <td>{root.files == null ? "—" : root.files.toLocaleString()}</td>
                    <td>{root.size_bytes == null ? "—" : formatBytes(root.size_bytes)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
            <p className="section-hint">
              {data.sizes_calculated_at
                ? `Sizes measured ${new Date(data.sizes_calculated_at).toLocaleString()}.`
                : "Sizes aren't measured yet: it reads every folder over the network, so it only runs when you click Measure folder sizes."}
            </p>
          </section>

          <section className="settings-section">
            <h3>Sources</h3>
            <table className="data-table">
              <thead><tr><th>Source</th><th style={{ width: 150 }}>Chapters on disk</th><th style={{ width: 150 }}>Imported (30 d)</th><th style={{ width: 140 }}>Failed (30 d)</th></tr></thead>
              <tbody>
                {data.sources.map((s) => (
                  <tr key={s.source_name}>
                    <td>{sourceLabel(s.source_name)}</td>
                    <td>{s.chapters_on_disk.toLocaleString()}</td>
                    <td>{s.imported_30d.toLocaleString()}</td>
                    <td style={s.failed_30d > s.imported_30d && s.failed_30d > 0 ? { color: "var(--warning)" } : undefined}>
                      {s.failed_30d.toLocaleString()}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </section>
        </>
      )}
    </Page>
  );
}

// ---- Chapter cleanup (fork) ----------------------------------------------

interface CleanupFinding {
  series_id: number;
  title: string;
  numbering_source: string;
  removable: { id: number; number: number }[];
  with_files: { id: number; number: number; path: string }[];
  // review M-18: not removed, and why
  kept?: { number: number; reason: string }[];
}

interface CleanupState {
  running: boolean;
  started_at: string | null;
  finished_at: string | null;
  scanned: number;
  total: number;
  skipped: { series_id: number; title: string; reason: string }[];
  findings: CleanupFinding[];
  error: string;
}

function numberList(items: { number: number }[], max = 12): string {
  const shown = items.slice(0, max).map((c) => String(c.number)).join(", ");
  return items.length > max ? `${shown} … (+${items.length - max})` : shown;
}

export function SystemCleanup() {
  const queryClient = useQueryClient();
  const { selected, click, replace } = useRangeSelection<number>();
  const [showSkipped, setShowSkipped] = useState(false);
  const [confirm, confirmDialog] = useConfirm();
  const { data, error } = useQuery({
    queryKey: ["cleanup"],
    queryFn: () => api.get<CleanupState>("/system/cleanup"),
    refetchInterval: (query) => (query.state.data?.running ? 2000 : false),
  });
  const { data: settings } = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.get<Record<string, string>>("/settings"),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["cleanup"] });
  const scan = useMutation({ mutationFn: () => api.post("/system/cleanup/scan"), onSuccess: refresh });
  const remove = useMutation({
    mutationFn: (ids: number[] | null) => api.post<{ removed: number }>("/system/cleanup/remove", { series_ids: ids }),
    onSuccess: () => { replace([]); refresh(); },
  });
  const deleteFiles = useMutation({
    mutationFn: (id: number) => api.post<{ deleted: number }>(`/system/cleanup/series/${id}/delete-files`),
    onSuccess: refresh,
  });
  const findings = data?.findings ?? [];
  const withRemovable = findings.filter((f) => f.removable.length > 0);
  const ids = withRemovable.map((f) => f.series_id);
  const selectedVisible = ids.filter((id) => selected.has(id));
  const totalRemovable = withRemovable.reduce((n, f) => n + f.removable.length, 0);
  const mainMode = settings?.chapter_list_mode === "main";
  return (
    <Page actions={
      <button className="btn primary" disabled={data?.running || scan.isPending} onClick={() => scan.mutate()}>
        <Icon name="scan" /> {data?.running ? `Scanning ${data.scanned}/${data.total}…` : "Scan library"}
      </button>
    }>
      <ErrorNotice error={error || scan.error || remove.error || deleteFiles.error} />
      {settings && !mainMode && (
        <div className="error-banner">
          Settings → Media Management → "New chapters come from" is set to "Any linked source". Switch it to
          "MangaUpdates + each series' top source" first, or chapters removed here come straight back on the
          next refresh. (Series with their own override are scanned per their override.)
        </div>
      )}
      <p className="section-hint">
        Finds chapters a series only has because one source numbered them its own way (split parts like
        154.1/154.2, episode offsets). Each series is compared against MangaUpdates plus its numbering
        source: the linked source listing the most whole chapters. A series is skipped if any of its
        sources didn't answer. Nothing changes until you click Remove or Delete files.
      </p>
      {data?.error && <div className="error-banner">Scan failed: {data.error}</div>}
      {data && !data.running && data.finished_at && (
        <div className="scan-banner">
          <strong>Scan finished {new Date(data.finished_at).toLocaleString()}.</strong>{" "}
          {findings.length} series with extra chapters · {totalRemovable} without files ·{" "}
          {findings.reduce((n, f) => n + f.with_files.length, 0)} with files · {data.skipped.length} skipped
        </div>
      )}
      {findings.length > 0 && (
        <>
          <div className="issue-bulk-actions">
            <button className="btn" onClick={() => replace(selectedVisible.length === ids.length ? [] : ids)}>
              {selectedVisible.length === ids.length && ids.length > 0 ? "Clear selected" : "Select all"}
            </button>
            <span>{selectedVisible.length} selected</span>
            <button className="btn primary" disabled={selectedVisible.length === 0 || remove.isPending || data?.running}
              onClick={() => remove.mutate(selectedVisible)}>
              {remove.isPending ? "Removing…" : "Remove file-less extras of selected"}
            </button>
            <span className="hint">Chapters with files are never removed here; use Delete files per series.</span>
          </div>
          <table className="data-table queue-table">
            <thead>
              <tr>
                <th style={{ width: 34 }}></th>
                <th>Series</th>
                <th style={{ width: 170 }}>Numbering from</th>
                <th>Extra chapters without files</th>
                <th style={{ width: 230 }}>Extra chapters with files</th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f) => (
                <tr key={f.series_id} className={selected.has(f.series_id) ? "selected" : undefined}
                  onClick={(e) => {
                    if (f.removable.length && !(e.target as Element).closest("a, button, input")) click(ids, f.series_id, e.shiftKey);
                  }}
                  onMouseDown={(e) => { if (e.shiftKey) e.preventDefault(); }}>
                  <td className="cell-select">
                    {f.removable.length > 0 && (
                      <input type="checkbox" checked={selected.has(f.series_id)} onChange={() => {}}
                        onClick={(e) => { e.stopPropagation(); click(ids, f.series_id, e.shiftKey); }} />
                    )}
                  </td>
                  <td><Link to={`/series/${f.series_id}`}>{f.title}</Link></td>
                  <td>{f.numbering_source === "MangaUpdates" ? "MangaUpdates" : sourceLabel(f.numbering_source)}</td>
                  <td className="health-help">{f.removable.length ? `${f.removable.length}: ${numberList(f.removable)}` : "—"}</td>
                  <td>
                    {f.with_files.length ? (
                      <>
                        <div className="health-help">{f.with_files.length}: {numberList(f.with_files, 6)}</div>
                        <button className="btn sm danger" disabled={deleteFiles.isPending}
                          onClick={async () => {
                            if (await confirm(`Delete ${f.with_files.length} file(s) of "${f.title}" (chapters ${numberList(f.with_files, 20)}) and remove those chapters?\n\nThe whole chapters are then downloaded from a source that numbers normally.`, "Delete files")) {
                              deleteFiles.mutate(f.series_id);
                            }
                          }}>
                          Delete {f.with_files.length} file{f.with_files.length === 1 ? "" : "s"}
                        </button>
                      </>
                    ) : "—"}
                    {(f.kept?.length ?? 0) > 0 && (
                      <div className="health-help" title={f.kept!.map((k) => `${k.number}: ${k.reason}`).join("\n")}>
                        Kept {f.kept!.length}: {[...new Set(f.kept!.map((k) => k.reason))].join("; ")}
                      </div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {confirmDialog}
      {data && data.skipped.length > 0 && (
        <section className="settings-section">
          <button className="btn sm" onClick={() => setShowSkipped(!showSkipped)}>
            {showSkipped ? "Hide" : "Show"} {data.skipped.length} skipped series
          </button>
          {showSkipped && (
            <table className="data-table" style={{ marginTop: 10 }}>
              <tbody>
                {data.skipped.map((s) => (
                  <tr key={s.series_id}><td><Link to={`/series/${s.series_id}`}>{s.title}</Link></td><td className="health-help">{s.reason}</td></tr>
                ))}
              </tbody>
            </table>
          )}
        </section>
      )}
      <MissingWholeChapters />
      <RenameLibrary />
      <RetiredSources />
    </Page>
  );
}

// ---- Missing whole chapters (fork) -----------------------------------------

interface RepairFinding {
  series_id: number;
  title: string;
  chapters: { number: number; file: string }[];
}

interface RepairState {
  running: boolean;
  applying: boolean;
  finished_at: string | null;
  scanned: number;
  total: number;
  findings: RepairFinding[];
  skipped: { series_id: number; title: string; reason: string }[];
  error: string;
  applied_series: number;
  applied_chapters: number;
  apply_total: number;
  apply_done: number;
}

function MissingWholeChapters() {
  const queryClient = useQueryClient();
  const { selected, click, replace } = useRangeSelection<number>();
  const [showSkipped, setShowSkipped] = useState(false);
  const { data, error } = useQuery({
    queryKey: ["chapter-repair"],
    queryFn: () => api.get<RepairState>("/system/chapter-repair"),
    refetchInterval: (query) => (query.state.data?.running || query.state.data?.applying ? 2000 : false),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["chapter-repair"] });
  const scan = useMutation({ mutationFn: () => api.post("/system/chapter-repair/scan"), onSuccess: refresh });
  const apply = useMutation({
    mutationFn: (ids: number[] | null) => api.post("/system/chapter-repair/apply", { series_ids: ids }),
    onSuccess: () => { replace([]); refresh(); },
  });
  const findings = data?.findings ?? [];
  const ids = findings.map((f) => f.series_id);
  const selectedVisible = ids.filter((id) => selected.has(id));
  const busy = !!(data?.running || data?.applying);
  const totalChapters = findings.reduce((n, f) => n + f.chapters.length, 0);
  return (
    <section className="settings-section">
      <h3>Missing whole chapters</h3>
      <p className="section-hint">
        Finds files named for a whole chapter (for example "Ch. 0010") that can't match because the series'
        chapter list doesn't have that chapter. This happens when a source split a chapter into decimals
        (10.1, 10.2). Only chapters inside the series' existing range are added, and decimals are kept as
        they are. Adding them runs a disk scan on each series, which adds the chapters and matches the files.
        Files on disk are not changed.
      </p>
      <ErrorNotice error={error || scan.error || apply.error} />
      <div className="issue-bulk-actions">
        <button className="btn primary" disabled={busy || scan.isPending} onClick={() => scan.mutate()}>
          <Icon name="scan" /> {data?.running ? `Scanning ${data.scanned}/${data.total}…` : "Find missing whole chapters"}
        </button>
        {data?.applying && <span>Adding… {data.apply_done}/{data.apply_total} series</span>}
      </div>
      {data?.error && <div className="error-banner">Failed: {data.error}</div>}
      {data && !data.running && data.finished_at && (
        <div className="scan-banner">
          <strong>Scan finished {new Date(data.finished_at).toLocaleString()}.</strong>{" "}
          {findings.length} series · {totalChapters} chapters to add · {data.skipped.length} skipped
          {data.applied_series > 0 && <> · added {data.applied_chapters} chapter(s) to {data.applied_series} series</>}
        </div>
      )}
      {findings.length > 0 && (
        <>
          <div className="issue-bulk-actions">
            <button className="btn" onClick={() => replace(selectedVisible.length === ids.length ? [] : ids)}>
              {selectedVisible.length === ids.length && ids.length > 0 ? "Clear selected" : "Select all"}
            </button>
            <span>{selectedVisible.length} selected</span>
            <button className="btn primary" disabled={selectedVisible.length === 0 || busy || apply.isPending}
              onClick={() => apply.mutate(selectedVisible)}>
              Add chapters to selected
            </button>
          </div>
          <table className="data-table queue-table">
            <thead>
              <tr>
                <th style={{ width: 34 }}></th>
                <th>Series</th>
                <th>Chapters to add</th>
                <th>Example file</th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f) => (
                <tr key={f.series_id} className={selected.has(f.series_id) ? "selected" : undefined}
                  onClick={(e) => {
                    if (!(e.target as Element).closest("a, button, input")) click(ids, f.series_id, e.shiftKey);
                  }}
                  onMouseDown={(e) => { if (e.shiftKey) e.preventDefault(); }}>
                  <td className="cell-select">
                    <input type="checkbox" checked={selected.has(f.series_id)} onChange={() => {}}
                      onClick={(e) => { e.stopPropagation(); click(ids, f.series_id, e.shiftKey); }} />
                  </td>
                  <td><Link to={`/series/${f.series_id}`}>{f.title}</Link></td>
                  <td className="health-help" title={f.chapters.map((c) => `${c.number}: ${c.file}`).join("\n")}>
                    {f.chapters.length}: {numberList(f.chapters, 20)}
                  </td>
                  <td className="health-help">{f.chapters[0]?.file}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {data && data.skipped.length > 0 && (
        <div style={{ marginTop: 10 }}>
          <button className="btn sm" onClick={() => setShowSkipped(!showSkipped)}>
            {showSkipped ? "Hide" : "Show"} {data.skipped.length} skipped series
          </button>
          {showSkipped && (
            <table className="data-table" style={{ marginTop: 10 }}>
              <tbody>
                {data.skipped.map((s) => (
                  <tr key={s.series_id}><td><Link to={`/series/${s.series_id}`}>{s.title}</Link></td><td className="health-help">{s.reason}</td></tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </section>
  );
}

// ---- Rename library (fork) -------------------------------------------------

interface RenameFindingRow {
  series_id: number;
  title: string;
  count: number;
  conflicts: number;
  sample: { current: string; new: string }[];
}

interface RenameLibraryState {
  running: boolean;
  applying: boolean;
  finished_at: string | null;
  scanned: number;
  total: number;
  files: number;
  findings: RenameFindingRow[];
  skipped: { series_id: number; title: string; reason: string }[];
  error: string;
  apply_total: number;
  apply_done: number;
  renamed: number;
  failed: number;
  collisions: number;
}

function RenameSeriesDetail({ seriesId }: { seriesId: number }) {
  const { data, error, isLoading } = useQuery({
    queryKey: ["library-rename", "series", seriesId],
    queryFn: () => api.get<{ current: string; new: string; conflict: boolean }[]>(`/system/library-rename/series/${seriesId}`),
  });
  if (isLoading) return <Spinner />;
  if (error) return <ErrorNotice error={error} />;
  return (
    <table className="data-table rename-table">
      <tbody>
        {data?.map((i) => (
          <tr key={i.current}>
            <td className="old">{i.current}</td>
            <td className="arrow"><Icon name="arrow-right" /></td>
            <td className="new">
              {i.new}
              {i.conflict && <span className="tag" style={{ color: "var(--danger)" }}>already exists, skipped</span>}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  );
}

function RenameLibrary() {
  const queryClient = useQueryClient();
  const { selected, click, replace } = useRangeSelection<number>();
  const [open, setOpen] = useState<number | null>(null);
  const [showSkipped, setShowSkipped] = useState(false);
  const [confirm, confirmDialog] = useConfirm();
  const { data, error } = useQuery({
    queryKey: ["library-rename"],
    queryFn: () => api.get<RenameLibraryState>("/system/library-rename"),
    refetchInterval: (query) => (query.state.data?.running || query.state.data?.applying ? 2000 : false),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["library-rename"] });
  const scan = useMutation({ mutationFn: () => api.post("/system/library-rename/scan"), onSuccess: refresh });
  const apply = useMutation({
    mutationFn: (ids: number[]) => api.post("/system/library-rename/apply", { series_ids: ids }),
    onSuccess: () => { replace([]); refresh(); },
  });
  const findings = data?.findings ?? [];
  const ids = findings.map((f) => f.series_id);
  const selectedVisible = ids.filter((id) => selected.has(id));
  const selectedFiles = findings.filter((f) => selected.has(f.series_id)).reduce((n, f) => n + f.count, 0);
  const busy = !!(data?.running || data?.applying);
  return (
    <section className="settings-section">
      <h3>Rename library</h3>
      <p className="section-hint">
        Previews every file whose name doesn't match the naming template (Settings → Media Management, or a root
        folder's own naming). With Chapters only on, this drops "Vol. NN" from chapter file names. Nothing is renamed
        until you click Rename. Files are renamed in place, an existing file is never overwritten, and nothing is
        deleted. Each series is planned again just before its files move, and Kavita rescans the series afterwards.
      </p>
      <ErrorNotice error={error || scan.error || apply.error} />
      <div className="issue-bulk-actions">
        <button className="btn primary" disabled={busy || scan.isPending} onClick={() => scan.mutate()}>
          <Icon name="scan" /> {data?.running ? `Previewing ${data.scanned}/${data.total}…` : "Preview renames"}
        </button>
        {data?.applying && <span>Renaming… {data.apply_done}/{data.apply_total} series · {data.renamed} files</span>}
      </div>
      {data?.error && <div className="error-banner">Failed: {data.error}</div>}
      {data && !data.running && data.finished_at && (
        <div className="scan-banner">
          <strong>Preview finished {new Date(data.finished_at).toLocaleString()}.</strong>{" "}
          {findings.length} series · {data.files} files to rename · {data.skipped.length} skipped
          {(data.renamed > 0 || data.failed > 0) && (
            <> · renamed {data.renamed}{data.collisions ? `, ${data.collisions} skipped (name taken)` : ""}{data.failed ? `, ${data.failed} failed (see the log)` : ""}</>
          )}
        </div>
      )}
      {findings.length > 0 && (
        <>
          <div className="issue-bulk-actions">
            <button className="btn" onClick={() => replace(selectedVisible.length === ids.length ? [] : ids)}>
              {selectedVisible.length === ids.length && ids.length > 0 ? "Clear selected" : "Select all"}
            </button>
            <span>{selectedVisible.length} selected ({selectedFiles} files)</span>
            <button className="btn primary" disabled={selectedVisible.length === 0 || busy || apply.isPending}
              onClick={async () => {
                if (await confirm(`Rename ${selectedFiles} file(s) in ${selectedVisible.length} series?`, "Rename")) {
                  apply.mutate(selectedVisible);
                }
              }}>
              Rename selected
            </button>
          </div>
          <table className="data-table queue-table">
            <thead>
              <tr>
                <th style={{ width: 34 }}></th>
                <th>Series</th>
                <th style={{ width: 90 }}>Files</th>
                <th>Example</th>
                <th style={{ width: 80 }}></th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f) => (
                <Fragment key={f.series_id}>
                  <tr className={selected.has(f.series_id) ? "selected" : undefined}
                    onClick={(e) => {
                      if (!(e.target as Element).closest("a, button, input")) click(ids, f.series_id, e.shiftKey);
                    }}
                    onMouseDown={(e) => { if (e.shiftKey) e.preventDefault(); }}>
                    <td className="cell-select">
                      <input type="checkbox" checked={selected.has(f.series_id)} onChange={() => {}}
                        onClick={(e) => { e.stopPropagation(); click(ids, f.series_id, e.shiftKey); }} />
                    </td>
                    <td><Link to={`/series/${f.series_id}`}>{f.title}</Link></td>
                    <td>{f.count}{f.conflicts ? <span className="tag" style={{ color: "var(--danger)" }}>{f.conflicts} taken</span> : null}</td>
                    <td className="health-help">{f.sample[0] ? `${f.sample[0].current} → ${f.sample[0].new}` : ""}</td>
                    <td>
                      <button className="btn sm" onClick={() => setOpen(open === f.series_id ? null : f.series_id)}>
                        {open === f.series_id ? "Hide" : "Show all"}
                      </button>
                    </td>
                  </tr>
                  {open === f.series_id && (
                    <tr><td colSpan={5}><RenameSeriesDetail seriesId={f.series_id} /></td></tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </>
      )}
      {confirmDialog}
      {data && data.skipped.length > 0 && (
        <div style={{ marginTop: 10 }}>
          <button className="btn sm" onClick={() => setShowSkipped(!showSkipped)}>
            {showSkipped ? "Hide" : "Show"} {data.skipped.length} skipped series
          </button>
          {showSkipped && (
            <table className="data-table" style={{ marginTop: 10 }}>
              <tbody>
                {data.skipped.map((s) => (
                  <tr key={s.series_id}><td><Link to={`/series/${s.series_id}`}>{s.title}</Link></td><td className="health-help">{s.reason}</td></tr>
                ))}
              </tbody>
            </table>
          )}
        </div>
      )}
    </section>
  );
}

// ---- Retired source cleanup (fork) -----------------------------------------

interface PurgeItem { id: number; number: number; file: string; reason?: string; pages?: number }
interface PurgeFindingRow {
  series_id: number;
  title: string;
  linked: boolean;
  broken: PurgeItem[];
  volumes: PurgeItem[];
  typical_pages: number | null;
  kept: number;
}
interface RetiredState {
  running: boolean;
  applying: boolean;
  source: string;
  scanned: number;
  total: number;
  findings: PurgeFindingRow[];
  skipped: { series_id: number; title: string; reason: string }[];
  error: string;
  apply_total: number;
  apply_done: number;
  deleted: number;
  cleared: number;
  removed: number;
  unlinked: number;
}
interface RetiredSource { name: string; label: string; links: number; files: number }

function RetiredSources() {
  const queryClient = useQueryClient();
  const { selected, click, replace } = useRangeSelection<number>();
  const [source, setSource] = useState("");
  const [open, setOpen] = useState<number | null>(null);
  const [confirm, confirmDialog] = useConfirm();
  const { data, error } = useQuery({
    queryKey: ["retired-sources"],
    queryFn: () => api.get<{ sources: RetiredSource[]; state: RetiredState }>("/system/retired-sources"),
    refetchInterval: (query) => (query.state.data?.state.running || query.state.data?.state.applying ? 2000 : false),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["retired-sources"] });
  const scan = useMutation({
    mutationFn: (name: string) => api.post("/system/retired-sources/scan", { source_name: name }),
    onSuccess: () => { replace([]); refresh(); },
  });
  const apply = useMutation({
    mutationFn: (ids: number[]) => api.post("/system/retired-sources/apply", { series_ids: ids }),
    onSuccess: () => { replace([]); refresh(); },
  });
  const st = data?.state;
  const findings = st?.findings ?? [];
  const ids = findings.map((f) => f.series_id);
  const selectedVisible = ids.filter((id) => selected.has(id));
  const busy = !!(st?.running || st?.applying);
  const chosen = findings.filter((f) => selected.has(f.series_id));
  const files = (rows: PurgeFindingRow[]) => rows.reduce((n, f) => n + f.broken.length + f.volumes.length, 0);
  const label = (name: string) => data?.sources.find((s) => s.name === name)?.label ?? sourceLabel(name);
  return (
    <section className="settings-section">
      <h3>Retired source cleanup</h3>
      <p className="section-hint">
        For a source you turned off that is still linked to series or still owns files it downloaded. Its other
        releases are kept (they show under Release on the series page). Only these are removed: broken files
        (0 bytes or unreadable), whole volumes it saved as a single chapter (3× the series' usual page count and
        90+ pages), and its links. A deleted file's chapter is cleared so it's downloaded again from another source,
        or removed if it is a decimal no enabled source lists. Preview first; nothing changes until you click Clean up.
      </p>
      <ErrorNotice error={error || scan.error || apply.error} />
      <div className="issue-bulk-actions">
        <select value={source} onChange={(e) => setSource(e.target.value)} disabled={busy}>
          <option value="">Turned-off source…</option>
          {data?.sources.map((s) => (
            <option key={s.name} value={s.name}>{s.label} ({s.links} links, {s.files} files)</option>
          ))}
        </select>
        <button className="btn primary" disabled={!source || busy || scan.isPending} onClick={() => scan.mutate(source)}>
          <Icon name="scan" /> {st?.running ? `Checking ${st.scanned}/${st.total}…` : "Preview"}
        </button>
        {st?.applying && <span>Cleaning… {st.apply_done}/{st.apply_total} series</span>}
      </div>
      {data && data.sources.length === 0 && <p className="hint">No turned-off source is still linked or owns files.</p>}
      {st?.error && <div className="error-banner">Failed: {st.error}</div>}
      {st && st.source && !st.running && (
        <div className="scan-banner">
          <strong>{label(st.source)}:</strong> {findings.length} series · {findings.reduce((n, f) => n + f.broken.length, 0)} broken
          files · {findings.reduce((n, f) => n + f.volumes.length, 0)} volume archives · {findings.filter((f) => f.linked).length} linked
          {st.skipped.length > 0 && <> · {st.skipped.length} skipped (library not reachable)</>}
          {(st.deleted > 0 || st.unlinked > 0) && (
            <> · done: {st.deleted} files deleted, {st.cleared} chapters to re-download, {st.removed} chapters removed, {st.unlinked} links removed</>
          )}
        </div>
      )}
      {findings.length > 0 && (
        <>
          <div className="issue-bulk-actions">
            <button className="btn" onClick={() => replace(selectedVisible.length === ids.length ? [] : ids)}>
              {selectedVisible.length === ids.length && ids.length > 0 ? "Clear selected" : "Select all"}
            </button>
            <span>{selectedVisible.length} selected</span>
            <button className="btn danger" disabled={selectedVisible.length === 0 || busy || apply.isPending}
              onClick={async () => {
                if (await confirm(`Clean up ${label(st!.source)} in ${chosen.length} series?\n\nDeletes ${files(chosen)} file(s) permanently and removes the source's links. Each series is checked again just before.`, "Clean up")) {
                  apply.mutate(selectedVisible);
                }
              }}>
              Clean up selected
            </button>
          </div>
          <table className="data-table queue-table">
            <thead>
              <tr>
                <th style={{ width: 34 }}></th>
                <th>Series</th>
                <th style={{ width: 120 }}>Broken files</th>
                <th style={{ width: 150 }}>Volume archives</th>
                <th style={{ width: 110 }}>Kept (release)</th>
                <th style={{ width: 70 }}>Linked</th>
                <th style={{ width: 80 }}></th>
              </tr>
            </thead>
            <tbody>
              {findings.map((f) => (
                <Fragment key={f.series_id}>
                  <tr className={selected.has(f.series_id) ? "selected" : undefined}
                    onClick={(e) => {
                      if (!(e.target as Element).closest("a, button, input")) click(ids, f.series_id, e.shiftKey);
                    }}
                    onMouseDown={(e) => { if (e.shiftKey) e.preventDefault(); }}>
                    <td className="cell-select">
                      <input type="checkbox" checked={selected.has(f.series_id)} onChange={() => {}}
                        onClick={(e) => { e.stopPropagation(); click(ids, f.series_id, e.shiftKey); }} />
                    </td>
                    <td><Link to={`/series/${f.series_id}`}>{f.title}</Link></td>
                    <td>{f.broken.length || "—"}</td>
                    <td title={f.typical_pages ? `Usual chapter: ${f.typical_pages} pages` : "Not judged: too few other files to compare"}>
                      {f.volumes.length || "—"}
                    </td>
                    <td>{f.kept || "—"}</td>
                    <td>{f.linked ? "yes" : "—"}</td>
                    <td>
                      {(f.broken.length + f.volumes.length) > 0 && (
                        <button className="btn sm" onClick={() => setOpen(open === f.series_id ? null : f.series_id)}>
                          {open === f.series_id ? "Hide" : "Files"}
                        </button>
                      )}
                    </td>
                  </tr>
                  {open === f.series_id && (
                    <tr><td colSpan={7}>
                      <table className="data-table">
                        <tbody>
                          {f.broken.map((i) => (
                            <tr key={`b${i.id}`}><td style={{ width: 80 }}>{i.number}</td><td>{i.file}</td><td className="health-help">{i.reason}</td></tr>
                          ))}
                          {f.volumes.map((i) => (
                            <tr key={`v${i.id}`}><td style={{ width: 80 }}>{i.number}</td><td>{i.file}</td>
                              <td className="health-help">{i.pages} pages (usual {f.typical_pages})</td></tr>
                          ))}
                        </tbody>
                      </table>
                    </td></tr>
                  )}
                </Fragment>
              ))}
            </tbody>
          </table>
        </>
      )}
      {confirmDialog}
    </section>
  );
}
