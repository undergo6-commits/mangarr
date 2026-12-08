// Fork: series page -> Chapter sources (Mangarr Catalog). How each linked
// source numbers this series, what the catalog proposes, and your decisions.
// Nothing here changes chapters, files or downloads.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { ErrorNotice, Modal, Spinner } from "./common";

interface Cell {
  mapping_id: number;
  release_id: number;
  part: number | null;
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
  evidence: Record<string, unknown>;
}

interface Row {
  uuid: string;
  label: string;
  title: string;
  kind: string;
  gap: boolean;
  disagree: boolean;
  parts: number;
  needs_review: boolean;
  cells: Record<string, Cell[]>;
  mangarr: { id: number; downloaded: boolean; excluded: boolean; match: "number" | "ambiguous" } | null;
}

interface Column {
  id: number;
  provider: string;
  name: string;
  title: string;
  listed: number;
  last_outcome: { outcome: string; error: string } | null;
}

interface Loose {
  release_id: number;
  raw_label: string | null;
  raw_name: string | null;
  title: string;
  parsed_number: number | null;
  group_name: string;
  provider_key: string;
  reason?: string;
}

interface Matrix {
  enabled: boolean;
  linked: boolean;
  columns?: Column[];
  rows?: Row[];
  total_rows?: number;
  unresolved?: Loose[];
  rejected?: Loose[];
  notes?: string[];
  counts?: { chapters: number; gaps: number; unresolved: number };
}

interface Pattern {
  key: string;
  name: string;
  kind: string;
  description: string;
  count: number;
  examples: { source: string; chapter: string }[];
}

interface Plan {
  controlled: boolean;
  confirmed_chapters: number;
  downloadable: string[];
  held: { label: string; reason: string }[];
  sources: string[];
}

interface Review {
  patterns: Pattern[];
  history: { id: number; action: string; entity_type: string; created_at: string; reason: string; revoked_at: string | null }[];
}

type Filter = "all" | "gaps" | "disagree" | "review";
const PAGE = 200;
const FILTERS: [Filter, string][] = [
  ["all", "All rows"],
  ["review", "Needs review"],
  ["disagree", "Numbering differs"],
  ["gaps", "Missing on a source"],
];
const KIND_LABEL: Record<string, string> = { extra: "extra", prologue_epilogue: "prologue/epilogue", non_story: "not story" };
const RELATION_LABEL: Record<string, string> = {
  offset: "offset", combined: "combined", partial: "partial", extra: "extra",
};

/** "Weeb Central (EN) · Suwayomi" -> "Weeb Central (EN)" */
export function shortSourceName(name: string): string {
  return name.replace(/\s*·\s*Suwayomi$/i, "");
}

function sourceText(c: { raw_label: string | null; raw_name: string | null; title?: string; parsed_number: number | null }): string {
  return c.raw_label ?? c.raw_name ?? (c.title || (c.parsed_number == null ? "?" : String(c.parsed_number)));
}

function groupText(group: string): string {
  return group && group.toLowerCase() !== "unknown" ? group : "";
}

export function CatalogChaptersModal({ seriesId, title, onClose }: {
  seriesId: number;
  title: string;
  onClose: () => void;
}) {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState<Filter>("all");
  const [offset, setOffset] = useState(0);
  const [editing, setEditing] = useState<{ release_id: number; text: string; source: string } | null>(null);
  const matrix = useQuery({
    queryKey: ["catalog-chapters", seriesId, filter, offset],
    queryFn: () => api.get<Matrix>(`/catalog/series/${seriesId}/chapters?filter=${filter}&offset=${offset}&limit=${PAGE}`),
  });
  const linked = !!matrix.data?.linked;
  const review = useQuery({
    queryKey: ["catalog-review", seriesId],
    queryFn: () => api.get<Review>(`/catalog/series/${seriesId}/review`),
    enabled: linked,
  });
  const plan = useQuery({
    queryKey: ["catalog-plan", seriesId],
    queryFn: () => api.get<Plan>(`/catalog/series/${seriesId}/plan`),
    enabled: linked,
  });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["catalog-chapters", seriesId] });
    queryClient.invalidateQueries({ queryKey: ["catalog-review", seriesId] });
    queryClient.invalidateQueries({ queryKey: ["catalog-plan", seriesId] });
  };
  const control = useMutation({
    mutationFn: (enabled: boolean) =>
      api.post<{ controlled: boolean; created?: number; linked?: number; collisions?: string[]; conflicts?: string[] }>(
        `/catalog/series/${seriesId}/control`, { enabled }),
    onSuccess: () => {
      refresh();
      queryClient.invalidateQueries({ queryKey: ["series", seriesId] });
    },
  });
  const collect = useMutation({
    mutationFn: () => api.post<{ sources: { name: string; outcome: string; releases: number; error: string }[] }>(
      `/catalog/series/${seriesId}/collect`),
    onSuccess: refresh,
  });
  const decide = useMutation({
    mutationFn: (p: { key: string; accept: boolean; expected_count: number }) =>
      api.post(`/catalog/series/${seriesId}/review`, p),
    onSuccess: refresh,
  });

  const data = matrix.data;
  const columns = (data?.columns ?? []).filter((c) => c.listed > 0);
  const nameOf = (provider: string) =>
    shortSourceName(data?.columns?.find((c) => c.provider === provider)?.name ?? provider);
  const patterns = review.data?.patterns ?? [];
  const history = review.data?.history ?? [];

  return (
    <Modal title={`Chapter sources — ${title}`} onClose={onClose} wide>
      <p className="section-hint" style={{ marginTop: 0 }}>
        Each column is a linked source; cells show the source's own label or listed name. The catalog
        proposes which chapter each release is (numbering offsets, chapters released in parts, ranges):
        accept or reject a whole pattern under Suggestions, or click a cell to set one release yourself.
        Your decisions are kept and automation never changes them. Nothing here changes chapters or
        downloads yet.
      </p>
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginBottom: 10 }}>
        <button className="btn" onClick={() => collect.mutate()} disabled={collect.isPending || !data?.enabled}
          title="Ask every linked source for its chapter list now">
          {collect.isPending ? "Collecting…" : "Collect now"}
        </button>
        {FILTERS.map(([f, label]) => (
          <button key={f} className={`btn${filter === f ? " primary" : ""}`}
            onClick={() => { setFilter(f); setOffset(0); }}>
            {label}
          </button>
        ))}
        {data?.counts && (
          <span className="section-hint">
            {data.counts.chapters} chapters · {data.counts.gaps} missing on some source ·{" "}
            {data.counts.unresolved} not placed
          </span>
        )}
      </div>
      {collect.isError && <ErrorNotice error={collect.error} />}
      {collect.data && (
        <p className="section-hint">
          {collect.data.sources.length === 0 ? "No enabled linked sources." :
            collect.data.sources.map((s) => `${shortSourceName(s.name)}: ${
              s.outcome === "failed" ? `failed (${s.error})` : `${s.releases}`}`).join(" · ")}
        </p>
      )}
      {matrix.isLoading && <Spinner />}
      {matrix.isError && <ErrorNotice error={matrix.error} retry={() => matrix.refetch()} />}
      {data && !data.enabled && <p>The catalog is off. Turn it on in Settings → Catalog.</p>}
      {data && data.enabled && !data.linked && (
        <p>Nothing recorded for this series yet. Press <b>Collect now</b>, or wait for its next refresh.</p>
      )}

      {linked && plan.data && (
        <div className="settings-section" style={{ marginBottom: 12 }}>
          <h4 style={{ marginTop: 0 }}>
            Downloads {plan.data.controlled
              ? <span className="pill green">controlled by the catalog</span>
              : <span className="pill gray">legacy rules</span>}
          </h4>
          <p className="section-hint">
            {plan.data.confirmed_chapters} chapters have confirmed mappings; {plan.data.downloadable.length} have a
            confirmed whole release{plan.data.sources.length > 0 && ` (from ${plan.data.sources.join(", ")})`}
            {plan.data.held.length > 0 && `; ${plan.data.held.length} are held because only parts are confirmed (${
              plan.data.held.slice(0, 8).map((h) => h.label).join(", ")}${plan.data.held.length > 8 ? ", …" : ""})`}.
            {" "}When the catalog controls this series, it only expects chapters you confirmed and downloads only
            confirmed whole releases, each for the chapter it is mapped to; if your preferred source has no confirmed
            release for a chapter, the next source with one is used. Automatic torrent grabs are off for it.
            Chapters, files and downloads you already have are kept.
          </p>
          {control.isError && <ErrorNotice error={control.error} />}
          {control.data?.controlled && (
            <p className="section-hint">
              {control.data.created ?? 0} chapter(s) added, {control.data.linked ?? 0} linked
              {(control.data.collisions?.length ?? 0) > 0 && `; not represented: ${control.data.collisions!.join("; ")}`}
              {(control.data.conflicts?.length ?? 0) > 0 && `; conflicts: ${control.data.conflicts!.join("; ")}`}
            </p>
          )}
          <button className="btn" disabled={control.isPending || (!plan.data.controlled && plan.data.downloadable.length === 0)}
            onClick={() => control.mutate(!plan.data!.controlled)}>
            {plan.data.controlled ? "Return to legacy rules" : "Let the catalog control downloads"}
          </button>
        </div>
      )}

      {linked && patterns.length > 0 && (
        <div className="settings-section" style={{ marginBottom: 12 }}>
          <h4 style={{ marginTop: 0 }}>Suggestions</h4>
          {decide.isError && <ErrorNotice error={decide.error} />}
          <table className="data-table">
            <tbody>
              {patterns.map((p) => (
                <tr key={p.key}>
                  <td><b>{shortSourceName(p.name)}</b></td>
                  <td>
                    {p.count} {p.description}
                    <div className="section-hint">
                      {p.examples.map((e) => `${e.source} → ${e.chapter}`).join(" · ")}
                      {p.count > p.examples.length && " · …"}
                    </div>
                  </td>
                  <td style={{ whiteSpace: "nowrap" }}>
                    <button className="btn" disabled={decide.isPending}
                      onClick={() => decide.mutate({ key: p.key, accept: true, expected_count: p.count })}>Accept</button>{" "}
                    <button className="btn" disabled={decide.isPending}
                      onClick={() => decide.mutate({ key: p.key, accept: false, expected_count: p.count })}>Reject</button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {editing && (
        <ReleaseEditor seriesId={seriesId} release={editing} onDone={() => { setEditing(null); refresh(); }}
          onCancel={() => setEditing(null)} />
      )}

      {linked && (
        <>
          <div style={{ display: "flex", gap: 8, flexWrap: "wrap", marginBottom: 6 }}>
            {columns.filter((c) => c.last_outcome && c.last_outcome.outcome !== "complete").map((c) => (
              <span key={c.id} className={`pill ${c.last_outcome!.outcome === "failed" ? "red" : "orange"}`}
                title={c.last_outcome!.error || undefined}>
                {shortSourceName(c.name)}: {c.last_outcome!.outcome}
              </span>
            ))}
          </div>
          <div style={{ overflowX: "auto" }}>
            <table className="data-table catalog-table">
              <thead>
                <tr>
                  <th>Chapter</th>
                  {columns.map((c) => (
                    <th key={c.id} title={`${c.name}: ${c.listed} listed`}>{shortSourceName(c.name)}</th>
                  ))}
                  <th title="The Mangarr chapter with the same number. Only a guess until mappings are confirmed.">In Mangarr</th>
                </tr>
              </thead>
              <tbody>
                {(data?.rows ?? []).map((row) => (
                  <tr key={row.uuid}>
                    <td title={row.title || undefined}>
                      <b>{row.label}</b>
                      {row.parts > 0 && <span className="pill blue" style={{ marginLeft: 4 }}>{row.parts} parts</span>}
                      {KIND_LABEL[row.kind] && <span className="pill gray" style={{ marginLeft: 4 }}>{KIND_LABEL[row.kind]}</span>}
                    </td>
                    {columns.map((c) => {
                      const items = [...(row.cells[String(c.id)] ?? [])].sort((a, b) => (a.part ?? 0) - (b.part ?? 0));
                      if (items.length === 0) return <td key={c.id} style={{ color: "var(--text-dim)" }}>—</td>;
                      return (
                        <td key={c.id}>
                          {items.map((cell) => (
                            <div key={cell.mapping_id}
                              className={`catalog-cell${editing?.release_id === cell.release_id ? " selected" : ""}`}
                              style={{ opacity: cell.listed ? 1 : 0.5 }}
                              title={[cell.title, groupText(cell.group), cell.listed ? "" : "no longer listed",
                                cell.evidence?.why ? String(cell.evidence.why) : "",
                                cell.decided_by === "manual" ? `your decision (${cell.state})` : `proposed (${cell.method})`]
                                .filter(Boolean).join(" · ")}
                              onClick={() => setEditing({ release_id: cell.release_id, text: sourceText(cell), source: shortSourceName(c.name) })}>
                              {cell.part != null && <span className="pill blue" style={{ marginRight: 4 }}>p{cell.part}</span>}
                              {sourceText(cell)}
                              {RELATION_LABEL[cell.relation] && (
                                <span className="pill orange" style={{ marginLeft: 4 }}>{RELATION_LABEL[cell.relation]}</span>
                              )}
                              {cell.decided_by === "manual" && <span style={{ marginLeft: 4, color: "var(--success)" }}>✓</span>}
                              {groupText(cell.group) && <span style={{ color: "var(--text-dim)" }}> · {groupText(cell.group)}</span>}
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
          {(data?.total_rows ?? 0) > PAGE && (
            <div style={{ display: "flex", gap: 8, alignItems: "center", marginTop: 8 }}>
              <button className="btn" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - PAGE))}>Previous</button>
              <span className="section-hint">
                {offset + 1}–{Math.min(offset + PAGE, data?.total_rows ?? 0)} of {data?.total_rows}
              </span>
              <button className="btn" disabled={offset + PAGE >= (data?.total_rows ?? 0)}
                onClick={() => setOffset(offset + PAGE)}>Next</button>
            </div>
          )}
          <LooseList title="Not placed" items={data?.unresolved ?? []} nameOf={nameOf}
            onEdit={(u) => setEditing({ release_id: u.release_id, text: sourceText(u), source: nameOf(u.provider_key) })} />
          <LooseList title="You rejected" items={data?.rejected ?? []} nameOf={nameOf}
            onEdit={(u) => setEditing({ release_id: u.release_id, text: sourceText(u), source: nameOf(u.provider_key) })} />
          {history.length > 0 && (
            <details style={{ marginTop: 12 }}>
              <summary>Your decisions ({history.length})</summary>
              <ul className="section-hint">
                {history.map((h) => (
                  <li key={h.id}>
                    {new Date(h.created_at).toLocaleString()}: {h.action} {h.entity_type}
                    {h.reason && ` (${h.reason})`}{h.revoked_at && " — withdrawn"}
                  </li>
                ))}
              </ul>
            </details>
          )}
        </>
      )}
    </Modal>
  );
}

function LooseList({ title, items, nameOf, onEdit }: {
  title: string;
  items: Loose[];
  nameOf: (provider: string) => string;
  onEdit: (item: Loose) => void;
}) {
  if (items.length === 0) return null;
  return (
    <>
      <h4>{title} ({items.length})</h4>
      <table className="data-table">
        <thead><tr><th>Source</th><th>Release</th><th>Why</th><th /></tr></thead>
        <tbody>
          {items.map((u) => (
            <tr key={u.release_id}>
              <td>{nameOf(u.provider_key)}</td>
              <td>{sourceText(u)}{groupText(u.group_name) && ` · ${groupText(u.group_name)}`}</td>
              <td>{u.reason ?? ""}</td>
              <td><button className="btn" onClick={() => onEdit(u)}>Set…</button></td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

type EditKind = "exact" | "split_part" | "combined" | "extra";

function ReleaseEditor({ seriesId, release, onDone, onCancel }: {
  seriesId: number;
  release: { release_id: number; text: string; source: string };
  onDone: () => void;
  onCancel: () => void;
}) {
  const [kind, setKind] = useState<EditKind>("exact");
  const [label, setLabel] = useState("");
  const [part, setPart] = useState("1");
  const [last, setLast] = useState("");
  const [reason, setReason] = useState("");
  const send = useMutation({
    mutationFn: (body: unknown) => api.post(`/catalog/series/${seriesId}/releases/${release.release_id}`, body),
    onSuccess: onDone,
  });

  function save() {
    let targets: { label: string; part?: number; relation: string }[];
    if (kind === "split_part") {
      targets = [{ label, part: Number(part), relation: "split_part" }];
    } else if (kind === "combined") {
      const start = Number(label);
      const end = Number(last);
      targets = [];
      for (let n = start; Number.isInteger(start) && Number.isInteger(end) && n <= end && targets.length < 20; n++) {
        targets.push({ label: String(n), relation: "combined" });
      }
    } else {
      targets = [{ label, relation: kind }];
    }
    send.mutate({ action: "map", targets, reason });
  }

  return (
    <div className="settings-section" style={{ marginBottom: 12 }}>
      <h4 style={{ marginTop: 0 }}>{release.source}: “{release.text}”</h4>
      {send.isError && <ErrorNotice error={send.error} />}
      <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap" }}>
        <select value={kind} onChange={(e) => setKind(e.target.value as EditKind)} aria-label="What it is">
          <option value="exact">is chapter</option>
          <option value="split_part">is a part of chapter</option>
          <option value="combined">covers chapters</option>
          <option value="extra">is the extra</option>
        </select>
        <input type="text" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="e.g. 45 or 45.5"
          style={{ width: 120 }} aria-label="Chapter" />
        {kind === "split_part" && (
          <>part <input type="number" min={1} max={20} value={part} onChange={(e) => setPart(e.target.value)}
            style={{ width: 64 }} aria-label="Part" /></>
        )}
        {kind === "combined" && (
          <>to <input type="text" value={last} onChange={(e) => setLast(e.target.value)} style={{ width: 80 }}
            aria-label="Last chapter" /></>
        )}
        <input type="text" value={reason} onChange={(e) => setReason(e.target.value)}
          placeholder="why (optional)" style={{ width: 220 }} aria-label="Reason" />
      </div>
      <div className="modal-actions" style={{ justifyContent: "flex-start", marginTop: 8 }}>
        <button className="btn primary" disabled={send.isPending || !label} onClick={save}>Save</button>
        <button className="btn" disabled={send.isPending}
          title="This release isn't a chapter of this series, or shouldn't be used"
          onClick={() => send.mutate({ action: "reject", reason })}>Don't use</button>
        <button className="btn" disabled={send.isPending}
          title="Withdraw your decision for this release; the catalog proposes again"
          onClick={() => send.mutate({ action: "clear" })}>Clear my decision</button>
        <button className="btn" onClick={onCancel}>Cancel</button>
      </div>
    </div>
  );
}
