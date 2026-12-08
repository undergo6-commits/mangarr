// Fork: series page -> Chapter sources. Read-only side-by-side view of how
// each linked source numbers this series' chapters (Mangarr Catalog, Batch 1a).
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { ErrorNotice, Modal, Spinner } from "./common";

interface Cell {
  release_id: number;
  external_release_id: string;
  raw_label: string | null;
  raw_name: string | null;
  title: string;
  parsed_number: number | null;
  group: string;
  url: string;
  listed: boolean;
  state: string;
  relation: string;
  method: string;
  decided_by: string;
}

interface Row {
  uuid: string;
  label: string;
  title: string;
  kind: string;
  state: string;
  gap: boolean;
  disagree: boolean;
  cells: Record<string, Cell[]>;
  mangarr: {
    id: number;
    number: number;
    downloaded: boolean;
    monitored: boolean;
    excluded: boolean;
    match: "number" | "ambiguous";
  } | null;
}

interface Column {
  id: number;
  provider: string;
  name: string;
  external_series_id: string;
  title: string;
  url: string;
  listed: number;
  last_success: string | null;
  last_outcome: { outcome: string; observed_at: string; release_count: number; error: string } | null;
}

interface Unresolved {
  reason: string;
  release_id: number;
  raw_label: string | null;
  raw_name: string | null;
  title: string;
  parsed_number: number | null;
  group_name: string;
  provider_key: string;
}

interface Matrix {
  enabled: boolean;
  linked: boolean;
  columns?: Column[];
  rows?: Row[];
  total_rows?: number;
  offset?: number;
  limit?: number;
  unresolved?: Unresolved[];
  counts?: { chapters: number; gaps: number; unresolved: number };
}

const PAGE = 200;
const KIND_LABEL: Record<string, string> = {
  main: "",
  extra: "extra",
  prologue_epilogue: "prologue/epilogue",
  non_story: "not story",
  unknown: "",
};

function cellText(cell: Cell): string {
  // the source's own words first: its label, else its listed name
  if (cell.raw_label) return cell.raw_label;
  if (cell.raw_name) return cell.raw_name;
  return cell.parsed_number == null ? "?" : String(cell.parsed_number);
}

export function CatalogChaptersModal({ seriesId, title, onClose }: {
  seriesId: number;
  title: string;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<"all" | "gaps" | "disagree">("all");
  const [offset, setOffset] = useState(0);
  const key = ["catalog-chapters", seriesId, filter, offset];
  const matrix = useQuery({
    queryKey: key,
    queryFn: () => api.get<Matrix>(
      `/catalog/series/${seriesId}/chapters?filter=${filter}&offset=${offset}&limit=${PAGE}`),
  });
  const collect = useMutation({
    mutationFn: () => api.post<{ sources: { source: string; outcome: string; releases: number; error: string }[] }>(
      `/catalog/series/${seriesId}/collect`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["catalog-chapters", seriesId] }),
  });

  const data = matrix.data;
  const columns = data?.columns ?? [];
  return (
    <Modal title={`Chapter sources — ${title}`} onClose={onClose}>
      <p className="section-hint" style={{ marginTop: 0 }}>
        How each linked source numbers this series. Cells show the source's own label (or its listed
        name when it gives no label). Rows are proposals from matching labels only: sources that
        number differently show up as separate rows. Nothing here changes chapters or downloads.
      </p>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginBottom: 12 }}>
        <button className="btn" onClick={() => collect.mutate()} disabled={collect.isPending || !data?.enabled}
          title="Ask every linked source for its chapter list now">
          {collect.isPending ? "Collecting…" : "Collect now"}
        </button>
        {(["all", "gaps", "disagree"] as const).map((f) => (
          <button key={f} className={`btn${filter === f ? " primary" : ""}`}
            onClick={() => { setFilter(f); setOffset(0); }}>
            {f === "all" ? "All rows" : f === "gaps" ? "Missing on a source" : "Labels disagree"}
          </button>
        ))}
        {data?.counts && (
          <span className="section-hint">
            {data.counts.chapters} rows · {data.counts.gaps} missing on some source ·{" "}
            {data.counts.unresolved} unresolved
          </span>
        )}
      </div>
      {collect.isError && <ErrorNotice error={collect.error} />}
      {collect.data && (
        <p className="section-hint">
          {collect.data.sources.length === 0 ? "No enabled linked sources." :
            collect.data.sources.map((s) => `${s.source}: ${s.outcome}${s.outcome === "failed" ? ` (${s.error})` : ` (${s.releases})`}`).join(" · ")}
        </p>
      )}
      {matrix.isLoading && <Spinner />}
      {matrix.isError && <ErrorNotice error={matrix.error} retry={() => matrix.refetch()} />}
      {data && !data.enabled && (
        <p>The catalog is off. Turn it on in Settings → Catalog.</p>
      )}
      {data && data.enabled && !data.linked && (
        <p>Nothing recorded for this series yet. Press <b>Collect now</b>, or wait for its next refresh.</p>
      )}
      {data?.linked && (
        <>
          <div style={{ display: "flex", gap: 12, flexWrap: "wrap", marginBottom: 8 }}>
            {columns.map((c) => (
              <span key={c.id} className="section-hint" title={c.title}>
                <b>{c.name}</b>: {c.listed} listed
                {c.last_outcome && c.last_outcome.outcome !== "complete" && (
                  <span className={`pill ${c.last_outcome.outcome === "failed" ? "red" : "orange"}`} style={{ marginLeft: 4 }}
                    title={c.last_outcome.error || undefined}>
                    {c.last_outcome.outcome}
                  </span>
                )}
              </span>
            ))}
          </div>
          <div style={{ overflowX: "auto" }}>
            <table className="data-table">
              <thead>
                <tr>
                  <th>Chapter</th>
                  {columns.map((c) => <th key={c.id}>{c.name}</th>)}
                  <th title="The Mangarr chapter with the same number. Only a guess until mappings are confirmed.">
                    In Mangarr
                  </th>
                </tr>
              </thead>
              <tbody>
                {(data.rows ?? []).map((row) => (
                  <tr key={row.uuid}>
                    <td title={row.title || undefined}>
                      <b>{row.label}</b>
                      {KIND_LABEL[row.kind] && <span className="pill gray" style={{ marginLeft: 4 }}>{KIND_LABEL[row.kind]}</span>}
                      {row.disagree && <span className="pill orange" style={{ marginLeft: 4 }}>labels differ</span>}
                    </td>
                    {columns.map((c) => {
                      const items = row.cells[String(c.id)] ?? [];
                      if (items.length === 0) return <td key={c.id} style={{ color: "var(--text-dim)" }}>—</td>;
                      return (
                        <td key={c.id}>
                          {items.map((cell) => (
                            <div key={cell.release_id}
                              title={[cell.raw_name, cell.title, cell.group, cell.listed ? "" : "no longer listed"]
                                .filter(Boolean).join(" · ") || undefined}
                              style={{ opacity: cell.listed ? 1 : 0.5 }}>
                              {cell.url ? <a href={cell.url} target="_blank" rel="noreferrer">{cellText(cell)}</a> : cellText(cell)}
                              {cell.group && <span style={{ color: "var(--text-dim)" }}> · {cell.group}</span>}
                            </div>
                          ))}
                        </td>
                      );
                    })}
                    <td>
                      {row.mangarr ? (
                        <span title="Matched by number, not confirmed">
                          {row.mangarr.downloaded ? "on disk" : row.mangarr.excluded ? "excluded" : "missing"}
                          {row.mangarr.match === "ambiguous" && <span className="pill orange" style={{ marginLeft: 4 }}>same number twice</span>}
                        </span>
                      ) : <span style={{ color: "var(--text-dim)" }}>—</span>}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          {(data.total_rows ?? 0) > PAGE && (
            <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 8 }}>
              <button className="btn" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Previous</button>
              <span className="section-hint">
                {offset + 1}–{Math.min(offset + PAGE, data.total_rows ?? 0)} of {data.total_rows}
              </span>
              <button className="btn" disabled={offset + PAGE >= (data.total_rows ?? 0)}
                onClick={() => setOffset(offset + PAGE)}>Next</button>
            </div>
          )}
          {(data.unresolved?.length ?? 0) > 0 && (
            <>
              <h4>Unresolved releases</h4>
              <table className="data-table">
                <thead><tr><th>Source</th><th>Release</th><th>Why</th></tr></thead>
                <tbody>
                  {data.unresolved!.map((u) => (
                    <tr key={u.release_id}>
                      <td>{columns.find((c) => c.provider === u.provider_key)?.name ?? u.provider_key}</td>
                      <td>{u.raw_label ?? u.raw_name ?? u.title ?? u.parsed_number}{u.group_name && ` · ${u.group_name}`}</td>
                      <td>{u.reason}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </>
          )}
        </>
      )}
    </Modal>
  );
}
