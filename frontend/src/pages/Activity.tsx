import { Icon } from "../components/Icon";
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { HistoryItem, QueueItem, QueueState } from "../api/types";
import { EmptyState, ErrorNotice, Spinner, statusPill, Toolbar } from "../components/common";
import { isInteractive, preventShiftTextSelect, useRangeSelection } from "../selection";
import { sourceLabel } from "../sources";
import { useConfirm } from "../components/Confirm";

const QUEUE_SHOWN = 500;

interface QueueSummary {
  total: number;
  queued: number;
  downloading: number;
  failed: number;
  by_source: Record<string, { queued: number; downloading: number; failed: number }>;
}

function Queue() {
  const queryClient = useQueryClient();
  const { selected, click, replace } = useRangeSelection<number>();
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["queue", "list"],
    queryFn: () => api.get<QueueItem[]>(`/queue?limit=${QUEUE_SHOWN}`),
    refetchInterval: 3000,
  });
  // fork: counts for the whole queue; only the first QUEUE_SHOWN rows are listed
  const { data: summary } = useQuery({
    queryKey: ["queue", "summary"],
    queryFn: () => api.get<QueueSummary>("/queue/summary"),
    refetchInterval: 5000,
  });
  const [confirm, confirmDialog] = useConfirm();
  const [bulkSource, setBulkSource] = useState("");
  const removeMatching = useMutation({
    mutationFn: (body: { status: "failed" | "queued"; source_name?: string }) =>
      api.post<{ removed: number }>("/queue/remove-matching", body),
    onSuccess: () => {
      replace([]);
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });
  const bulkRemove = async (status: "failed" | "queued") => {
    const counts = bulkSource ? summary?.by_source[bulkSource] : summary;
    const count = counts ? counts[status] : 0;
    const where = bulkSource ? ` from ${sourceLabel(bulkSource)}` : "";
    const note = status === "failed"
      ? "Removing a failure also lifts its block, so the next new-chapter check may grab those chapters again."
      : "They are not blocked: the next new-chapter check queues them again unless you unmonitor them.";
    if (await confirm(`Remove all ${count.toLocaleString()} ${status} item(s)${where}?\n\n${note}`, "Remove")) {
      removeMatching.mutate({ status, source_name: bulkSource || undefined });
    }
  };

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/queue/${id}`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["queue"] }),
  });

  const retry = useMutation({
    mutationFn: (id: number) => api.post(`/queue/${id}/retry`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["queue"] }),
  });

  // Fork: queue a failed chapter from the next linked source that has it
  interface AlternativeResult { id: number; failed_source: string; queued_from: string | null; queued_from_label: string }
  const [altNote, setAltNote] = useState("");
  const alternative = useMutation({
    mutationFn: (id: number) => api.post<AlternativeResult>(`/queue/${id}/alternative`),
    onSuccess: (r) => {
      setAltNote(`Failed on ${sourceLabel(r.failed_source)} → queued from ${r.queued_from_label || r.queued_from}.`);
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });
  const alternativeSelected = useMutation({
    mutationFn: (ids: number[]) =>
      api.post<{ queued: number; results: AlternativeResult[] }>("/queue/alternative", { ids }),
    onSuccess: (r) => {
      replace([]);
      const missed = r.results.length - r.queued;
      setAltNote(`Queued ${r.queued.toLocaleString()} from another source` +
        (missed ? `; ${missed.toLocaleString()} had no other source with the chapter.` : "."));
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });

  // Fork: Retry every selected failed item from its own source
  const [retryNote, setRetryNote] = useState("");
  const retrySelected = useMutation({
    mutationFn: (ids: number[]) =>
      api.post<{ retried: number; skipped: { id: number; reason: string }[] }>("/queue/retry", { ids }),
    onSuccess: (r) => {
      replace([]);
      const reasons = new Map<string, number>();
      for (const s of r.skipped) reasons.set(s.reason, (reasons.get(s.reason) ?? 0) + 1);
      const detail = [...reasons].map(([reason, n]) => `${n.toLocaleString()}: ${reason}`).join("; ");
      setRetryNote(`Retrying ${r.retried.toLocaleString()}` +
        (r.skipped.length ? `; skipped ${r.skipped.length.toLocaleString()} (${detail}).` : "."));
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });

  const removeSelected = useMutation({
    mutationFn: (ids: number[]) => api.post("/queue/remove", { ids }),
    onSuccess: () => {
      replace([]);
      queryClient.invalidateQueries({ queryKey: ["queue"] });
    },
  });

  if (isLoading) return <Spinner />;
  if (error && !data) return <ErrorNotice error={error} retry={() => void refetch()} />;
  if (!data || data.length === 0)
    return <><ErrorNotice error={error} retry={() => void refetch()} /><EmptyState icon="activity" title="Queue is empty" hint="Grabbed releases will appear here." /></>;

  // only ids still in the queue count (items can finish between refetches)
  const selectedVisible = data.filter((item) => selected.has(item.id)).map((item) => item.id);
  const allSelected = selectedVisible.length === data.length;
  const selectedFailed = data
    .filter((item) => selected.has(item.id) && item.status === "failed" && item.kind === "direct")
    .map((item) => item.id);

  const selectedRetryable = data
    .filter((item) => selected.has(item.id) && item.status === "failed")
    .map((item) => item.id);

  const ids = data.map((item) => item.id);
  const toggle = (id: number, shift: boolean) => click(ids, id, shift);

  return (
    <>
      <ErrorNotice error={error} retry={() => void refetch()} />
      <ErrorNotice error={remove.error || retry.error || removeSelected.error || removeMatching.error
        || alternative.error || alternativeSelected.error || retrySelected.error} />
      {confirmDialog}
      {summary && (
        <div className="queue-summary">
          <span>
            <strong>{summary.total.toLocaleString()}</strong> items · {summary.downloading.toLocaleString()} downloading ·{" "}
            {summary.queued.toLocaleString()} queued · {summary.failed.toLocaleString()} failed
            {summary.total > data.length && <> · showing the first {data.length.toLocaleString()}</>}
          </span>
          <select value={bulkSource} onChange={(e) => setBulkSource(e.target.value)}>
            <option value="">All sources</option>
            {Object.entries(summary.by_source)
              .sort((a, b) => (b[1].failed + b[1].queued) - (a[1].failed + a[1].queued))
              .map(([name, c]) => (
                <option key={name} value={name}>{sourceLabel(name)} ({c.queued.toLocaleString()} queued, {c.failed.toLocaleString()} failed)</option>
              ))}
          </select>
          <button className="btn danger" disabled={removeMatching.isPending} onClick={() => void bulkRemove("failed")}>
            Remove all failed
          </button>
          <button className="btn" disabled={removeMatching.isPending} onClick={() => void bulkRemove("queued")}>
            Remove all queued
          </button>
          {removeMatching.isPending && <span>Removing…</span>}
          {removeMatching.data && <span>Removed {removeMatching.data.removed.toLocaleString()}.</span>}
        </div>
      )}
      <div className="table-actions" style={{ display: "flex", alignItems: "center", gap: 12, marginBottom: 10 }}>
        <button
          className="btn"
          onClick={() => replace(allSelected ? [] : ids)}
        >
          {allSelected ? "Clear selected" : "Select all"}
        </button>
        <span>{selectedVisible.length} selected</span>
        <span style={{ color: "var(--text-faint)", fontSize: "0.85em" }}>Shift-click to select a range</span>
        <button
          className="btn danger"
          disabled={selectedVisible.length === 0 || removeSelected.isPending}
          onClick={() => removeSelected.mutate(selectedVisible)}
        >
          {removeSelected.isPending ? "Removing…" : "Remove selected"}
        </button>
        <button
          className="btn"
          title="Retry each selected failed item from the same source"
          disabled={selectedRetryable.length === 0 || retrySelected.isPending}
          onClick={() => retrySelected.mutate(selectedRetryable)}
        >
          {retrySelected.isPending
            ? "Retrying…"
            : `Retry selected${selectedRetryable.length ? ` (${selectedRetryable.length})` : ""}`}
        </button>
        <button
          className="btn"
          title="Queue each selected failed chapter from the next linked source that has it"
          disabled={selectedFailed.length === 0 || alternativeSelected.isPending}
          onClick={() => alternativeSelected.mutate(selectedFailed)}
        >
          {alternativeSelected.isPending
            ? "Searching other sources…"
            : `Try another source${selectedFailed.length ? ` (${selectedFailed.length})` : ""}`}
        </button>
        {altNote && <span>{altNote}</span>}
        {retryNote && <span>{retryNote}</span>}
      </div>
      <table className="data-table card-table queue-table">
        <thead>
          <tr>
            <th style={{ width: 34 }}>
              <input
                type="checkbox"
                checked={allSelected}
                onChange={() => replace(allSelected ? [] : ids)}
              />
            </th>
            <th>Title</th>
            <th style={{ width: 110 }}>Source</th>
            <th style={{ width: 90 }}>Type</th>
            <th style={{ width: 110 }}>Status</th>
            <th style={{ width: 180 }}>Progress</th>
            <th style={{ width: 132 }}></th>
          </tr>
        </thead>
        <tbody>
          {data.map((item) => (
            <tr
              key={item.id}
              className={selected.has(item.id) ? "selected" : undefined}
              onMouseDown={preventShiftTextSelect}
              onClick={(e) => { if (!isInteractive(e.target)) toggle(item.id, e.shiftKey); }}
            >
              <td className="cell-select">
                <input
                  type="checkbox"
                  checked={selected.has(item.id)}
                  onChange={() => {}}
                  onClick={(e) => toggle(item.id, e.shiftKey)}
                />
              </td>
              <td className="cell-qtitle">
                {item.title || item.series_title}
                {item.status === "failed" && item.error && (
                  <div style={{ color: "var(--danger)", fontSize: "0.85em", marginTop: 2 }}>
                    {item.error}
                  </div>
                )}
              </td>
              <td className="cell-source">{sourceLabel(item.source_name)}</td>
              <td className="cell-type">
                <span className={`pill ${item.kind === "torrent" ? "orange" : "blue"}`}>
                  {item.kind}
                </span>
              </td>
              <td className="cell-status">
                <span className={`pill ${statusPill[item.status] ?? "gray"}`}>{item.status}</span>
              </td>
              <td className="cell-progress">
                <div className="progress-bar">
                  <div style={{ width: `${Math.round(item.progress * 100)}%` }} />
                  <span>{Math.round(item.progress * 100)}%</span>
                </div>
              </td>
              <td className="cell-remove">
                <div className="queue-actions">
                  {item.status === "failed" && (
                    <button
                      className="btn icon-btn"
                      title="Retry download"
                      aria-label={`Retry ${item.title || item.series_title}`}
                      disabled={retry.isPending}
                      onClick={() => retry.mutate(item.id)}
                    >
                      <Icon name="refresh" />
                    </button>
                  )}
                  {item.status === "failed" && item.kind === "direct" && (
                    <button
                      className="btn icon-btn"
                      title="Try another source"
                      aria-label={`Try another source for ${item.title || item.series_title}`}
                      disabled={alternative.isPending}
                      onClick={() => alternative.mutate(item.id)}
                    >
                      <Icon name="arrow-right" />
                    </button>
                  )}
                  <button
                    className="btn icon-btn"
                    title="Remove"
                    aria-label={`Remove ${item.title || item.series_title}`}
                    disabled={remove.isPending}
                    onClick={() => remove.mutate(item.id)}
                  >
                    <Icon name="close" />
                  </button>
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

function History() {
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["history"],
    queryFn: () => api.get<HistoryItem[]>("/history"),
    refetchInterval: 5000,
  });

  if (isLoading) return <Spinner />;
  if (error && !data) return <ErrorNotice error={error} retry={() => void refetch()} />;
  if (!data || data.length === 0) return <><ErrorNotice error={error} retry={() => void refetch()} /><EmptyState icon="history" title="No history yet" /></>;

  return (
    <>
    <ErrorNotice error={error} retry={() => void refetch()} />
    <table className="data-table card-table history-table">
      <thead>
        <tr>
          <th style={{ width: 100 }}>Event</th>
          <th style={{ width: 220 }}>Series</th>
          <th>Detail</th>
          <th style={{ width: 110 }}>Source</th>
          <th style={{ width: 170 }}>Date</th>
        </tr>
      </thead>
      <tbody>
        {data.map((ev) => (
          <tr key={ev.id}>
            <td className="cell-event">
              <span className={`pill ${statusPill[ev.event] ?? "gray"}`}>{ev.event}</span>
            </td>
            <td className="cell-series">{ev.series_title}</td>
            <td className="cell-detail" style={{ color: "var(--text-dim)", wordBreak: "break-all" }}>{ev.detail}</td>
            <td className="cell-source">{sourceLabel(ev.source_name)}</td>
            <td className="cell-date" style={{ color: "var(--text-dim)" }}>
              {new Date(ev.created_at).toLocaleString()}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
    </>
  );
}

// Fork: pause/resume the direct-download queue
function QueueControls() {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: ["queue-state"],
    queryFn: () => api.get<QueueState>("/queue/state"),
    refetchInterval: 3000,
  });
  const toggle = useMutation({
    mutationFn: (pause: boolean) => api.post<QueueState>(pause ? "/queue/pause" : "/queue/resume"),
    onSuccess: (state) => queryClient.setQueryData(["queue-state"], state),
  });
  if (!data) return null;
  return (
    <>
      <span className="queue-state" title="Direct downloads running / parallel limit (Settings → Media Management)">
        {data.paused
          ? data.active_direct > 0
            ? `Paused · finishing ${data.active_direct}`
            : "Paused"
          : `${data.active_direct}/${data.parallel_limit} downloading`}
      </span>
      <button
        className={`btn${data.paused ? " primary" : ""}`}
        disabled={toggle.isPending}
        title={data.paused ? "Start downloading again" : "Stop starting new downloads; running ones finish"}
        onClick={() => toggle.mutate(!data.paused)}
      >
        <Icon name={data.paused ? "play" : "pause"} /> {data.paused ? "Resume" : "Pause"}
      </button>
    </>
  );
}

export default function Activity() {
  const [tab, setTab] = useState<"queue" | "history">("queue");
  return (
    <>
      <Toolbar title="Activity">
        <button className={`btn${tab === "queue" ? " primary" : ""}`} onClick={() => setTab("queue")}>
          Queue
        </button>
        <button
          className={`btn${tab === "history" ? " primary" : ""}`}
          onClick={() => setTab("history")}
        >
          History
        </button>
        <QueueControls />
      </Toolbar>
      <div className="content">{tab === "queue" ? <Queue /> : <History />}</div>
    </>
  );
}
