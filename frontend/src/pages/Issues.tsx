import { useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { IssueScanResult, LibraryIssue } from "../api/types";
import { EmptyState, ErrorNotice, Spinner, Toolbar } from "../components/common";
import { IssueCard } from "../components/MetadataIssues";
import { Icon } from "../components/Icon";
import { useRangeSelection } from "../selection";

export default function Issues() {
  const queryClient = useQueryClient();
  const [tab, setTab] = useState<"active" | "ignored">("active");
  const ignored = tab === "ignored";
  const { selected, click, replace } = useRangeSelection<string>();
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["issues", ignored],
    queryFn: () => api.get<LibraryIssue[]>(`/issues?ignored=${ignored}`),
    refetchInterval: 30000,
  });
  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["issues"] });
    queryClient.invalidateQueries({ queryKey: ["series-issues"] });
  };
  const bulk = useMutation({
    mutationFn: (ids: string[]) =>
      api.post<{ updated: number }>("/issues/bulk-state", { ids, ignored: !ignored }),
    onSuccess: () => {
      replace([]);
      invalidate();
    },
  });
  const fix = useMutation({
    mutationFn: (ids: string[]) =>
      api.post<{ applied: number; skipped: number; errors: string[] }>("/issues/bulk-resolve", { ids }),
    onSuccess: () => {
      replace([]);
      invalidate();
    },
  });
  const switchTab = (next: "active" | "ignored") => {
    replace([]);
    setTab(next);
  };
  const ids = (data ?? []).map((issue) => issue.id);
  // only ids still listed count (a scan can remove issues between refetches)
  const selectedVisible = ids.filter((id) => selected.has(id));
  const allSelected = ids.length > 0 && selectedVisible.length === ids.length;
  const scan = useMutation({
    mutationFn: () => api.post<IssueScanResult>("/issues/scan"),
    onSuccess: invalidate,
  });
  // fork (catalog): chapter questions live on the Catalog page; only a count here
  const catalog = useQuery({
    queryKey: ["catalog-overview", "summary"],
    queryFn: () => api.get<{ totals: { questions: number; states: Record<string, number> } }>(
      "/catalog/overview?summary=true"),
    refetchInterval: 60000,
  });
  const catalogWaiting = catalog.data?.totals.states.needs_review ?? 0;
  return (
    <>
      <Toolbar title="Issues">
        <button className={`btn${tab === "active" ? " primary" : ""}`} onClick={() => switchTab("active")}>
          Active
        </button>
        <button className={`btn${tab === "ignored" ? " primary" : ""}`} onClick={() => switchTab("ignored")}>
          Ignored
        </button>
        <button className="btn" disabled={scan.isPending} onClick={() => scan.mutate()}>
          <Icon name="scan" /> {scan.isPending ? "Scanning…" : "Scan metadata"}
        </button>
      </Toolbar>
      <div className="content issues-page">
        <ErrorNotice error={error || scan.error || bulk.error || fix.error} retry={() => void refetch()} />
        {catalogWaiting > 0 && (
          <div className="scan-banner">
            {catalogWaiting} series have chapter questions for the catalog. <Link to="/catalog">Open Catalog</Link>
          </div>
        )}
        {fix.data && (
          <div className="scan-banner">
            <strong>Applied {fix.data.applied} fix{fix.data.applied === 1 ? "" : "es"}.</strong>
            {fix.data.skipped > 0 && <> {fix.data.skipped} skipped (changed since listed; scan and review again).</>}
            {fix.data.errors.map((e, i) => <div key={i} className="health-help">{e}</div>)}
          </div>
        )}
        {scan.data && (
          <div className="scan-banner">
            <strong>Metadata scan complete.</strong> {scan.data.active} active, {scan.data.ignored} ignored.
          </div>
        )}
        {isLoading ? <Spinner /> : !data || data.length === 0 ? (
          <EmptyState
            icon={ignored ? "history" : "check"}
            title={ignored ? "No ignored issues" : "No active issues"}
            hint={ignored ? "Ignored metadata warnings remain here until fixed." : "Scan metadata to check files now."}
          />
        ) : (
          <>
            <div className="issue-bulk-actions">
              <button className="btn" onClick={() => replace(allSelected ? [] : ids)}>
                {allSelected ? "Clear selected" : "Select all"}
              </button>
              <span>{selectedVisible.length} selected</span>
              <button
                className="btn primary"
                disabled={selectedVisible.length === 0 || bulk.isPending}
                onClick={() => bulk.mutate(selectedVisible)}
              >
                {bulk.isPending
                  ? (ignored ? "Moving…" : "Ignoring…")
                  : (ignored ? "Move selected to active" : "Ignore selected")}
              </button>
              {!ignored && (
                <button
                  className="btn"
                  disabled={selectedVisible.length === 0 || fix.isPending}
                  title="Apply each selected issue's recommended change to its ComicInfo.xml"
                  onClick={() => fix.mutate(selectedVisible)}
                >
                  {fix.isPending ? `Applying ${selectedVisible.length}…` : "Apply recommended fixes"}
                </button>
              )}
              <span className="hint">Shift-click to select a range</span>
            </div>
            <div className="issue-list">
              {data.map((issue) => (
                <IssueCard
                  key={issue.id}
                  issue={issue}
                  onChanged={invalidate}
                  selected={selected.has(issue.id)}
                  onSelect={(shift) => click(ids, issue.id, shift)}
                />
              ))}
            </div>
          </>
        )}
      </div>
    </>
  );
}
