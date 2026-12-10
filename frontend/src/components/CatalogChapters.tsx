// Fork: series page -> Chapter sources (Mangarr Catalog).
// Top to bottom: what the sources say in one line, who decides downloads,
// the questions that need an answer (each with its answers as buttons), and,
// folded away, everything ignored, the full side-by-side comparison and the
// decision history.
import { Fragment, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { sourceLabel } from "../sources";
import { ErrorNotice, Modal, Spinner } from "./common";

interface Cell {
  mapping_id: number;
  release_id: number;
  part: number | null;
  raw_label: string | null;
  raw_name: string | null;
  title: string;
  parsed_number: number | null;
  group: string;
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
  parts: number;
  cells: Record<string, Cell[]>;
  mangarr: { downloaded: boolean; excluded: boolean; match: "number" | "ambiguous" } | null;
}

interface Column {
  id: number;
  provider: string;
  name: string;
  listed: number;
  last_success: string | null;
  last_outcome: { outcome: string; error: string } | null;
}

interface Loose {
  release_id: number;
  raw_label: string | null;
  raw_name: string | null;
  title: string;
  parsed_number: number | null;
  provider_key: string;
}

interface Matrix {
  enabled: boolean;
  linked: boolean;
  columns?: Column[];
  rows?: Row[];
  total_rows?: number;
  rejected?: Loose[];
  counts?: { chapters: number; gaps: number; unresolved: number };
}

interface Item {
  key: string;
  kind: "agree" | "offset" | "split" | "combined" | "whole_or_part" | "lonely" | "unplaced" | "reset";
  sentence: string;
  count?: number;
  release_id?: number;
  label?: string | null;
  part_hint?: boolean;
  deferred?: boolean;
  set_aside?: boolean;
  answers?: { accept: string; reject: string };
}

interface Review {
  items: Item[];
  history: { id: number; action: string; entity_type: string; created_at: string; reason: string; revoked_at: string | null }[];
}

interface Plan {
  controlled: boolean;
  confirmed_chapters: number;
  downloadable: string[];
  held: { label: string; reason: string }[];
}

type Filter = "all" | "gaps" | "disagree";
const PAGE = 200;

/** "Weeb Central (EN) · Suwayomi" -> "Weeb Central (EN)"; built-in "mangadex" -> "MangaDex" */
export function shortSourceName(name: string): string {
  return sourceLabel(name).replace(/\s*·\s*Suwayomi$/i, "");
}

function sourceText(c: { raw_label: string | null; raw_name: string | null; title?: string; parsed_number: number | null }): string {
  return c.raw_name ?? c.raw_label ?? (c.title || (c.parsed_number == null ? "?" : String(c.parsed_number)));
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
  const [editing, setEditing] = useState<{ release_id: number; text: string; source: string; row?: string; label?: string } | null>(null);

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
  const collect = useMutation({
    mutationFn: () => api.post<{ sources: { name: string; outcome: string; error: string }[] }>(
      `/catalog/series/${seriesId}/collect`),
    onSuccess: refresh,
  });
  const decidePattern = useMutation({
    mutationFn: (p: { key: string; accept: boolean; expected_count?: number }) =>
      api.post(`/catalog/series/${seriesId}/review`, p),
    onSuccess: refresh,
  });
  const decideRelease = useMutation({
    mutationFn: (p: { release_id: number; body: unknown }) =>
      api.post(`/catalog/series/${seriesId}/releases/${p.release_id}`, p.body),
    onSuccess: refresh,
  });
  // Batch 2.5: a series that isn't fully ready can still be switched on,
  // after a plain warning listing what's open
  const [notReady, setNotReady] = useState<{ message: string; reasons: string[] } | null>(null);
  const control = useMutation({
    mutationFn: (p: { enabled: boolean; confirm?: boolean }) =>
      api.post<{ controlled: boolean; created?: number; linked?: number; collisions?: string[]; conflicts?: string[] }>(
        `/catalog/series/${seriesId}/control`, p),
    onMutate: () => setNotReady(null),
    onSuccess: () => {
      refresh();
      queryClient.invalidateQueries({ queryKey: ["series", seriesId] });
    },
    onError: (err) => {
      try {
        const detail = JSON.parse((err as Error).message);
        if (detail?.needs_confirm) setNotReady({ message: detail.message, reasons: detail.reasons ?? [] });
      } catch {
        /* an ordinary error: shown below */
      }
    },
  });

  const data = matrix.data;
  const columns = (data?.columns ?? []).filter((c) => c.listed > 0);
  const nameOf = (provider: string) =>
    shortSourceName(data?.columns?.find((c) => c.provider === provider)?.name ?? provider);
  const allItems = review.data?.items ?? [];
  // put-off questions ("Not sure — decide later") are listed after the rest
  const items = allItems.filter((it) => !it.deferred && !it.set_aside);
  const putOff = allItems.filter((it) => it.deferred);
  // parts whose numbering doesn't say which part they are, for chapters available whole
  const setAside = allItems.filter((it) => it.set_aside && !it.deferred);
  const history = review.data?.history ?? [];
  const defer = useMutation({
    mutationFn: (p: { key: string; deferred: boolean }) => api.post(`/catalog/series/${seriesId}/defer`, p),
    onSuccess: refresh,
  });
  const busy = decidePattern.isPending || decideRelease.isPending || defer.isPending;
  const lastChecked = columns.map((c) => c.last_success).filter(Boolean).sort().pop();
  const failed = columns.filter((c) => c.last_outcome?.outcome === "failed");

  function keep(it: Item) {
    if (it.release_id == null || !it.label) return;
    decideRelease.mutate({ release_id: it.release_id, body: { action: "map", targets: [{ label: it.label, relation: "exact" }] } });
  }
  function part1(it: Item) {
    if (it.release_id == null || !it.label) return;
    decideRelease.mutate({ release_id: it.release_id, body: { action: "map", targets: [{ label: it.label, part: 1, relation: "split_part" }] } });
  }
  const ignore = (releaseId: number) => decideRelease.mutate({ release_id: releaseId, body: { action: "reject" } });
  const undo = (releaseId: number) => decideRelease.mutate({ release_id: releaseId, body: { action: "clear" } });

  return (
    <Modal title={`Chapter sources — ${title}`} onClose={onClose} wide>
      {matrix.isLoading && <Spinner />}
      {matrix.isError && <ErrorNotice error={matrix.error} retry={() => matrix.refetch()} />}
      {data && !data.enabled && <p>The catalog is off. Turn it on in Settings → Catalog.</p>}

      {data?.enabled && (
        <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap", marginBottom: 12 }}>
          <span>
            {linked
              ? <>{data.counts?.chapters ?? 0} chapters from {columns.length} source{columns.length === 1 ? "" : "s"}
                {lastChecked && <span className="section-hint"> · checked {new Date(lastChecked).toLocaleString()}</span>}</>
              : "Nothing recorded for this series yet."}
          </span>
          <button className="btn" onClick={() => collect.mutate()} disabled={collect.isPending}
            title="Ask every linked source for its chapter list now">
            {collect.isPending ? "Checking…" : "Check sources now"}
          </button>
          {failed.length > 0 && (
            <span className="pill red" title={failed.map((c) => `${shortSourceName(c.name)}: ${c.last_outcome?.error}`).join("\n")}>
              {failed.length} source{failed.length === 1 ? "" : "s"} didn't answer
            </span>
          )}
        </div>
      )}
      {collect.isError && <ErrorNotice error={collect.error} />}
      {decidePattern.isError && <ErrorNotice error={decidePattern.error} />}
      {decideRelease.isError && <ErrorNotice error={decideRelease.error} />}

      {linked && plan.data && (
        <div className="settings-section" style={{ marginBottom: 12 }}>
          <h4 style={{ marginTop: 0 }}>Downloads</h4>
          {plan.data.controlled ? (
            <p>
              <b>The catalog decides</b> what this series downloads: only chapters you confirmed, only from releases
              you confirmed. {plan.data.downloadable.length} of {plan.data.confirmed_chapters} confirmed chapters can be
              downloaded{plan.data.held.length > 0 && <>; {plan.data.held.length} held (extras, until Settings → Catalog →
              Extras is on, or chapters you confirmed only as parts): <span title={plan.data.held.map((h) => `${h.label}: ${h.reason}`).join("\n")}>
              {plan.data.held.slice(0, 6).map((h) => h.label).join(", ")}{plan.data.held.length > 6 ? "…" : ""}</span></>}.
            </p>
          ) : (
            <p>
              <b>Mangarr's own rules</b> decide what this series downloads. When the catalog decides instead, it only
              downloads chapters you confirmed below, from the releases you confirmed: a site that numbers a chapter
              differently still gets the right one, and chapters you already have are kept.
              {" "}{plan.data.downloadable.length} chapters are ready for that.
            </p>
          )}
          {control.isError && !notReady && <ErrorNotice error={control.error} />}
          {notReady && (
            <div className="settings-section" style={{ marginBottom: 8 }}>
              <p style={{ marginTop: 0 }}><b>Not fully ready.</b> {notReady.message}</p>
              {notReady.reasons.length > 0 && (
                <ul>{notReady.reasons.map((r) => <li key={r}>{r}</li>)}</ul>
              )}
              <button className="btn" disabled={control.isPending}
                onClick={() => control.mutate({ enabled: true, confirm: true })}>Let the catalog decide anyway</button>
              <button className="btn" style={{ marginLeft: 8 }} onClick={() => setNotReady(null)}>Not now</button>
            </div>
          )}
          {control.data?.controlled && (
            <p className="section-hint">
              {control.data.created ?? 0} chapter(s) added, {control.data.linked ?? 0} matched to your existing chapters
              {(control.data.collisions?.length ?? 0) > 0 && `; can't be shown in Mangarr's list: ${control.data.collisions!.join("; ")}`}
            </p>
          )}
          <button className="btn" disabled={control.isPending || (!plan.data.controlled && plan.data.downloadable.length === 0)}
            onClick={() => control.mutate({ enabled: !plan.data!.controlled })}>
            {plan.data.controlled ? "Go back to Mangarr's rules" : "Let the catalog decide"}
          </button>
          {!plan.data.controlled && items.length > 0 && (
            <span className="section-hint" style={{ marginLeft: 8 }}>Answer the questions below first.</span>
          )}
        </div>
      )}

      {linked && review.data && (
        <div className="settings-section" style={{ marginBottom: 12 }}>
          <h4 style={{ marginTop: 0 }}>
            {items.length === 0 ? "Nothing needs your decision" : `Needs your decision (${items.length})`}
            {putOff.length > 0 && <span className="section-hint"> · {putOff.length} put off</span>}
          </h4>
          {items.length === 0 && (
            <p className="section-hint">Every release from every source is matched to a chapter. New chapters will show up here.</p>
          )}
          {[...items, ...putOff].map((it) => (
            <div key={it.key} style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap",
              padding: "8px 0", borderTop: "1px solid var(--border)", opacity: it.deferred ? 0.7 : 1 }}>
              <span style={{ flex: "1 1 420px" }}>{it.deferred && <i>Put off: </i>}{it.sentence}</span>
              <span style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                {(it.kind === "whole_or_part" || it.kind === "reset") && (
                  <>
                    <button className="btn primary" disabled={busy}
                      onClick={() => decidePattern.mutate({ key: it.key, accept: true, expected_count: it.count })}>
                      {it.answers?.accept ?? "Yes"}</button>
                    <button className="btn" disabled={busy}
                      onClick={() => decidePattern.mutate({ key: it.key, accept: false, expected_count: it.count })}>
                      {it.answers?.reject ?? "No"}</button>
                  </>
                )}
                {it.kind === "agree" && (
                  <button className="btn primary" disabled={busy}
                    onClick={() => decidePattern.mutate({ key: it.key, accept: true, expected_count: it.count })}>Confirm</button>
                )}
                {(it.kind === "offset" || it.kind === "split" || it.kind === "combined") && (
                  <>
                    <button className="btn primary" disabled={busy}
                      onClick={() => decidePattern.mutate({ key: it.key, accept: true, expected_count: it.count })}>Yes</button>
                    <button className="btn" disabled={busy}
                      onClick={() => decidePattern.mutate({ key: it.key, accept: false, expected_count: it.count })}>No</button>
                  </>
                )}
                {it.kind === "lonely" && (
                  <>
                    <button className="btn" disabled={busy} onClick={() => keep(it)}>Keep</button>
                    <button className="btn primary" disabled={busy} onClick={() => ignore(it.release_id!)}>Ignore it</button>
                  </>
                )}
                {it.kind === "unplaced" && (
                  <>
                    {it.label && (
                      <button className="btn" disabled={busy} onClick={() => keep(it)}>
                        {it.part_hint ? `Whole chapter ${it.label}` : `It's chapter ${it.label}`}
                      </button>
                    )}
                    {it.part_hint && it.label && (
                      <button className="btn" disabled={busy} onClick={() => part1(it)}>Only part 1</button>
                    )}
                    <button className="btn" disabled={busy} onClick={() => ignore(it.release_id!)}>Ignore it</button>
                  </>
                )}
                <button className="btn" disabled={busy}
                  title={it.deferred ? "Ask again" : "Nothing is decided; this stops blocking the series"}
                  onClick={() => defer.mutate({ key: it.key, deferred: !it.deferred })}>
                  {it.deferred ? "Bring back" : "Not sure — decide later"}</button>
              </span>
            </div>
          ))}
          {defer.isError && <ErrorNotice error={defer.error} />}
          {setAside.length > 0 && (
            <details style={{ marginTop: 8 }}>
              <summary>Parts not needed ({setAside.length})</summary>
              <p className="section-hint">These parts' numbering doesn't say which part they are, and their
                chapters are available whole, so they aren't asked about or used. You can still place one.</p>
              {setAside.map((it) => (
                <div key={it.key} style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap",
                  padding: "4px 0" }}>
                  <span style={{ flex: "1 1 420px" }} className="section-hint">{it.sentence}</span>
                  <button className="btn" disabled={busy} onClick={() => ignore(it.release_id!)}>Ignore it</button>
                </div>
              ))}
            </details>
          )}
        </div>
      )}

      {linked && (
        <>
          {(data?.rejected?.length ?? 0) > 0 && (
            <details style={{ marginBottom: 8 }}>
              <summary>Ignored releases ({data!.rejected!.length})</summary>
              <table className="data-table">
                <tbody>
                  {data!.rejected!.map((u) => (
                    <tr key={u.release_id}>
                      <td>{nameOf(u.provider_key)}</td>
                      <td>{sourceText(u)}</td>
                      <td><button className="btn" disabled={busy} onClick={() => undo(u.release_id)}>Undo</button></td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </details>
          )}

          <details style={{ marginBottom: 8 }}>
            <summary>Compare all sources side by side</summary>
            <p className="section-hint">
              One row per chapter, one column per site, showing what each site calls it. ✓ = you confirmed it.
              Click any entry to change what it is.
            </p>
            <div style={{ display: "flex", gap: 8, marginBottom: 8, flexWrap: "wrap" }}>
              {([["all", "All chapters"], ["disagree", "Sites number it differently"], ["gaps", "Missing on a site"]] as [Filter, string][])
                .map(([f, label]) => (
                  <button key={f} className={`btn${filter === f ? " primary" : ""}`}
                    onClick={() => { setFilter(f); setOffset(0); setEditing(null); }}>{label}</button>
                ))}
            </div>
            <div className="catalog-scroll">
              <table className="data-table catalog-table">
                <thead>
                  <tr>
                    <th>Chapter</th>
                    <th title="Whether you have this chapter in Mangarr">You</th>
                    {columns.map((c) => <th key={c.id} title={`${c.name}: ${c.listed} chapters`}>{shortSourceName(c.name)}</th>)}
                  </tr>
                </thead>
                <tbody>
                  {(data?.rows ?? []).map((row) => (
                    <Fragment key={row.uuid}>
                      <tr>
                        <td title={row.title || undefined}>
                          <b>{row.label}</b>
                          {row.parts > 0 && <span className="pill blue" style={{ marginLeft: 4 }}>{row.parts} parts</span>}
                        </td>
                        <td>
                          {row.mangarr
                            ? (row.mangarr.downloaded ? "have it" : row.mangarr.excluded ? "excluded" : "missing")
                            : <span style={{ color: "var(--text-dim)" }}>—</span>}
                        </td>
                        {columns.map((c) => {
                          const cells = [...(row.cells[String(c.id)] ?? [])].sort((a, b) => (a.part ?? 0) - (b.part ?? 0));
                          if (cells.length === 0) return <td key={c.id} style={{ color: "var(--text-dim)" }}>—</td>;
                          return (
                            <td key={c.id}>
                              {cells.map((cell) => (
                                <div key={cell.mapping_id}
                                  className={`catalog-cell${editing?.release_id === cell.release_id ? " selected" : ""}`}
                                  style={{ opacity: cell.listed ? 1 : 0.5 }}
                                  title={[sourceText(cell), groupText(cell.group), cell.evidence?.why ? String(cell.evidence.why) : "",
                                    "click to change"].filter(Boolean).join(" · ")}
                                  onClick={() => setEditing({ release_id: cell.release_id, text: sourceText(cell),
                                    source: shortSourceName(c.name), row: row.uuid, label: row.label })}>
                                  {cell.part != null && <span className="pill blue" style={{ marginRight: 4 }}>part {cell.part}</span>}
                                  {sourceText(cell)}
                                  {cell.decided_by === "manual" && <span style={{ marginLeft: 4, color: "var(--success)" }}>✓</span>}
                                </div>
                              ))}
                            </td>
                          );
                        })}
                      </tr>
                      {editing?.row === row.uuid && (
                        <tr>
                          <td colSpan={columns.length + 2}>
                            <ReleaseEditor release={editing} busy={busy}
                              onSave={(body) => decideRelease.mutate(
                                { release_id: editing.release_id, body }, { onSuccess: () => setEditing(null) })}
                              onCancel={() => setEditing(null)} />
                          </td>
                        </tr>
                      )}
                    </Fragment>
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
          </details>

          {history.length > 0 && (
            <details>
              <summary>Your past decisions ({history.length})</summary>
              <ul className="section-hint">
                {history.map((h) => (
                  <li key={h.id}>
                    {new Date(h.created_at).toLocaleString()}: {h.action} {h.entity_type === "pattern" ? "a pattern" : "a release"}
                    {h.reason && ` (${h.reason})`}{h.revoked_at && " — undone"}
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

type EditKind = "exact" | "split_part" | "combined";

function ReleaseEditor({ release, busy, onSave, onCancel }: {
  release: { release_id: number; text: string; source: string; label?: string };
  busy: boolean;
  onSave: (body: unknown) => void;
  onCancel: () => void;
}) {
  const [kind, setKind] = useState<EditKind>("exact");
  const [label, setLabel] = useState(release.label ?? "");
  const [part, setPart] = useState("1");
  const [last, setLast] = useState("");

  function save() {
    if (kind === "split_part") {
      onSave({ action: "map", targets: [{ label, part: Number(part), relation: "split_part" }] });
    } else if (kind === "combined") {
      const targets: { label: string; relation: string }[] = [];
      for (let n = Number(label); Number.isInteger(n) && n <= Number(last) && targets.length < 20; n++) {
        targets.push({ label: String(n), relation: "combined" });
      }
      onSave({ action: "map", targets });
    } else {
      onSave({ action: "map", targets: [{ label, relation: "exact" }] });
    }
  }

  return (
    <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", padding: "4px 0" }}>
      <span><b>{release.source}</b> “{release.text}”</span>
      <select value={kind} onChange={(e) => setKind(e.target.value as EditKind)} aria-label="What it is">
        <option value="exact">is chapter</option>
        <option value="split_part">is a part of chapter</option>
        <option value="combined">covers chapters</option>
      </select>
      <input type="text" value={label} onChange={(e) => setLabel(e.target.value)} placeholder="chapter #"
        style={{ width: 80 }} aria-label="Chapter" />
      {kind === "split_part" && (
        <>part <input type="number" min={1} max={20} value={part} onChange={(e) => setPart(e.target.value)}
          style={{ width: 60 }} aria-label="Part" /></>
      )}
      {kind === "combined" && (
        <>to <input type="text" value={last} onChange={(e) => setLast(e.target.value)} style={{ width: 70 }}
          aria-label="Last chapter" /></>
      )}
      <button className="btn primary" disabled={busy || !label} onClick={save}>Save</button>
      <button className="btn" disabled={busy} onClick={() => onSave({ action: "reject" })}>Ignore it</button>
      <button className="btn" disabled={busy} title="Let the catalog decide again"
        onClick={() => onSave({ action: "clear" })}>Undo my choice</button>
      <button className="btn" onClick={onCancel}>Cancel</button>
    </div>
  );
}
