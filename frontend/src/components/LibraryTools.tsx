import { Icon } from "./Icon";
import { useEffect, useState } from "react";
import { skipToken, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type {
  Chapter,
  CleanupPlan,
  RenameItem,
  RenameOutcome,
  SeriesFile,
  SeriesFolder,
  SourceCandidate,
  SourceChapterPreview,
  SourceLink,
} from "../api/types";
import { ErrorNotice, Modal, Spinner, chapterLabel, formatBytes } from "./common";
import { FolderBrowser } from "./FolderBrowser";
import { sourceLabel } from "../sources";

/** Lists the folders a series spans (primary + extras) with add/remove and a
 *  way to change the primary. Supports libraries where a series is split
 *  across, e.g., a volumes folder and a chapters folder. */
export function FoldersPanel({
  seriesId,
  onChanged,
}: {
  seriesId: number;
  onChanged: () => void;
}) {
  const queryClient = useQueryClient();
  const [picking, setPicking] = useState<null | "add" | "primary">(null);
  const [volumeOffset, setVolumeOffset] = useState("");
  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["folders", seriesId] });
    onChanged();
  };
  const { data } = useQuery({
    queryKey: ["folders", seriesId],
    queryFn: () => api.get<SeriesFolder[]>(`/series/${seriesId}/folders`),
  });

  const addExtra = useMutation({
    mutationFn: (path: string) => api.post(`/series/${seriesId}/folders`, {
      path,
      volume_offset: volumeOffset === "" ? null : Number(volumeOffset),
    }),
    onSuccess: invalidate,
  });
  const removeExtra = useMutation({
    mutationFn: (id: number) => api.del(`/series/${seriesId}/folders/${id}`),
    onSuccess: invalidate,
  });
  const setPrimary = useMutation({
    mutationFn: (path: string) => api.put(`/series/${seriesId}`, { folder_name: path }),
    onSuccess: invalidate,
  });

  return (
    <div className="folders-panel">
      {data?.map((f) => (
        <div className="folder-line" key={f.id ?? "primary"}>
          <Icon name="folder" /> <code title={f.path}>{f.resolved || f.path || "(unset)"}</code>
          {f.primary && <span className="tag">primary</span>}
          {f.origin && <span className="tag" title="From the root folder's “Files here came from” setting">files from {f.origin}</span>}
          {f.volume_offset !== null && (
            <span className="tag" title="Physical volume minus this offset becomes the series-local volume">
              volume offset +{f.volume_offset}
            </span>
          )}
          {!f.exists && <span className="tag" style={{ color: "var(--danger)" }}>missing</span>}
          {f.primary ? (
            <button className="btn sm" onClick={() => setPicking("primary")}>
              Change
            </button>
          ) : (
            <button className="btn sm" title="Remove" onClick={() => removeExtra.mutate(f.id!)}>
              <Icon name="close" />
            </button>
          )}
        </div>
      ))}
      <button className="btn sm" onClick={() => setPicking("add")}>
        + Add folder
      </button>
      <input
        type="number"
        value={volumeOffset}
        onChange={(event) => setVolumeOffset(event.target.value)}
        placeholder="shared-folder volume offset (optional)"
        title="For a shared folder, physical volume N + offset maps to this series' local volume N"
        style={{ width: "16rem" }}
      />
      {picking && (
        <FolderBrowser
          onPick={(path) => {
            if (picking === "add") addExtra.mutate(path);
            else setPrimary.mutate(path);
            setPicking(null);
          }}
          onClose={() => setPicking(null)}
        />
      )}
    </div>
  );
}

/** Fork: a source entry's chapter list next to the series' — count, first
 *  and last numbers, numbering style and how many of the series' whole
 *  chapters it lists — so a source can be judged before (or after) linking. */
function SourceChapterPreviewPanel({
  seriesId,
  sourceName,
  externalId,
  label,
  onClose,
}: {
  seriesId: number;
  sourceName: string;
  externalId: string;
  label: string;
  onClose: () => void;
}) {
  const { data, isFetching, error } = useQuery({
    queryKey: ["source-chapters", seriesId, sourceName, externalId],
    queryFn: () => {
      const params = new URLSearchParams({ source_name: sourceName, external_id: externalId });
      return api.get<SourceChapterPreview>(`/series/${seriesId}/sources/chapters?${params}`);
    },
    staleTime: 5 * 60 * 1000,
  });
  const list = (numbers: number[]) => numbers.map((n) => String(n)).join(", ");
  const color = data?.style === "whole" ? "var(--success)" : data?.style === "empty" ? "var(--text-dim)" : "var(--danger)";
  return (
    <div className="settings-section" style={{ marginTop: 10 }}>
      <div style={{ display: "flex", alignItems: "center", gap: 8 }}>
        <strong>Chapters on {sourceLabel(sourceName)}</strong>
        <span className="muted">{label}</span>
        <button className="btn sm" style={{ marginLeft: "auto" }} onClick={onClose}>Close</button>
      </div>
      {isFetching && <Spinner />}
      <ErrorNotice error={error} />
      {data && (
        <>
          <p style={{ color }}>{data.note}</p>
          <table className="data-table">
            <tbody>
              <tr><td style={{ width: 190 }}>Chapters listed</td>
                <td>{data.count} ({data.whole_count} whole, {data.decimal_count} decimal{data.split_count ? `, ${data.split_count} without their whole chapter` : ""})</td></tr>
              <tr><td>First</td><td>{list(data.first) || "—"}</td></tr>
              {data.last.length > 0 && <tr><td>Last</td><td>{list(data.last)}</td></tr>}
              <tr><td>Series' whole chapters listed</td>
                <td>{data.covered_whole} of {data.tracked_whole}</td></tr>
              <tr><td>Not on the series' list</td>
                <td>{data.untracked_count ? `${data.untracked_count}: ${list(data.untracked_sample)}${data.untracked_count > data.untracked_sample.length ? " …" : ""}` : "—"}</td></tr>
            </tbody>
          </table>
        </>
      )}
    </div>
  );
}

/** Edit a series' source links: remove wrong links, search a source and pick
 *  the right entry, and re-sync the chapter list from the corrected links. */
export function SourcesModal({
  seriesId,
  links,
  onClose,
  onChanged,
}: {
  seriesId: number;
  links: SourceLink[];
  onClose: () => void;
  onChanged: () => void;
}) {
  const queryClient = useQueryClient();
  const invalidate = () => {
    queryClient.invalidateQueries({ queryKey: ["series", seriesId] });
    onChanged();
  };
  const [source, setSource] = useState("");
  const [query, setQuery] = useState("");
  const [results, setResults] = useState<SourceCandidate[] | null>(null);
  const [resyncMsg, setResyncMsg] = useState("");
  const [preview, setPreview] = useState<SourceCandidate | null>(null);
  const [chapterPreview, setChapterPreview] = useState<{ source: string; id: string; label: string; from: "linked" | "result" } | null>(null);
  const details = useQuery({
    queryKey: ["source-details", seriesId, preview?.source_name, preview?.external_id],
    queryFn: preview ? () => {
      const params = new URLSearchParams({
        source_name: preview.source_name,
        external_id: preview.external_id,
      });
      return api.get<SourceCandidate>(`/series/${seriesId}/sources/details?${params}`);
    } : skipToken,
  });

  const { data: sources } = useQuery({
    queryKey: ["sources"],
    queryFn: () => api.get<string[]>("/sources"),
  });

  const remove = useMutation({
    mutationFn: (id: number) => api.del(`/series/${seriesId}/sources/${id}`),
    onSuccess: invalidate,
  });
  const search = useMutation({
    mutationFn: () =>
      api.get<SourceCandidate[]>(
        `/series/${seriesId}/sources/search?source_name=${source}&query=${encodeURIComponent(query)}`,
      ),
    onSuccess: (matches) => {
      setResults(matches);
      setPreview(null);
    },
  });
  const setLink = useMutation({
    mutationFn: (c: SourceCandidate) =>
      api.post(`/series/${seriesId}/sources`, {
        source_name: c.source_name,
        external_id: c.external_id,
        external_title: c.title,
        external_url: c.url,
      }),
    onSuccess: () => {
      setResults(null);
      setPreview(null);
      setQuery("");
      invalidate();
    },
  });
  const resync = useMutation({
    mutationFn: () => api.post<{ chapters: number; matched_chapters: number }>(
      `/series/${seriesId}/resync`,
    ),
    // drop an earlier run's success line so a failed re-sync can't look like one
    onMutate: () => setResyncMsg(""),
    onSuccess: (r) => {
      setResyncMsg(`Rebuilt: ${r.chapters} chapters, ${r.matched_chapters} adopted from disk.`);
      invalidate();
    },
  });

  return (
    <Modal title="Edit sources" onClose={onClose}>
      <p className="section-hint">
        Current links. Remove a wrong one, then search the correct source below and pick the
        right entry. After fixing links, re-sync to rebuild the chapter list.
      </p>
      <table className="data-table">
        <tbody>
          {links.length === 0 && (
            <tr><td className="muted">No source links.</td></tr>
          )}
          {links.map((l) => (
            <tr key={l.id}>
              <td><span className="pill blue">{sourceLabel(l.source_name)}</span></td>
              <td>{l.external_title || l.external_id}</td>
              <td style={{ width: 90 }}>
                <button className="btn sm" title="Show this source's chapter numbers"
                  onClick={() => setChapterPreview({ source: l.source_name, id: l.external_id, label: l.external_title || l.external_id, from: "linked" })}>
                  Chapters
                </button>
              </td>
              <td style={{ width: 40 }}>
                <button className="btn sm" title="Remove" onClick={() => remove.mutate(l.id)}>
                  <Icon name="close" />
                </button>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
      <ErrorNotice error={remove.error} />
      {chapterPreview?.from === "linked" && (
        <SourceChapterPreviewPanel
          key={`${chapterPreview.source}:${chapterPreview.id}`}
          seriesId={seriesId}
          sourceName={chapterPreview.source}
          externalId={chapterPreview.id}
          label={chapterPreview.label}
          onClose={() => setChapterPreview(null)}
        />
      )}

      <h4 className="files-heading">Add / fix a source</h4>
      <div className="form-row">
        <select value={source} onChange={(e) => setSource(e.target.value)}>
          <option value="">Source…</option>
          {sources?.map((s) => <option key={s} value={s}>{sourceLabel(s)}</option>)}
        </select>
        <input
          placeholder="Search title…"
          value={query}
          onChange={(e) => setQuery(e.target.value)}
          onKeyDown={(e) => e.key === "Enter" && source && query && search.mutate()}
          style={{ flex: 1 }}
        />
        <button className="btn" disabled={!source || !query || search.isPending}
          onClick={() => search.mutate()}>
          Search
        </button>
      </div>
      {search.isError && <div className="error-banner">{(search.error as Error).message}</div>}
      {results && (
        <table className="data-table">
          <tbody>
            {results.length === 0 && <tr><td className="muted">No matches.</td></tr>}
            {results.map((c) => (
              <tr key={c.external_id}>
                <td>
                  {c.title}
                  {(c.source_name === "fanfox" || c.source_name === "toonily") && (
                    <button className="btn sm" style={{ marginLeft: 8 }} onClick={() => setPreview(c)}>Details</button>
                  )}
                </td>
                <td style={{ width: 90 }}>
                  <button className="btn sm" title="Show this entry's chapter numbers before linking it"
                    onClick={() => setChapterPreview({ source: c.source_name, id: c.external_id, label: c.title, from: "result" })}>
                    Chapters
                  </button>
                </td>
                <td style={{ width: 70 }}>
                  <button className="btn sm primary" onClick={() => setLink.mutate(c)}>
                    Use
                  </button>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      {chapterPreview?.from === "result" && (
        <SourceChapterPreviewPanel
          key={`${chapterPreview.source}:${chapterPreview.id}`}
          seriesId={seriesId}
          sourceName={chapterPreview.source}
          externalId={chapterPreview.id}
          label={chapterPreview.label}
          onClose={() => setChapterPreview(null)}
        />
      )}
      {preview && (
        <div>
          <h4>{details.data?.title ?? preview.title}</h4>
          {(details.data?.cover_url || preview.cover_url) && (
            <img src={details.data?.cover_url || preview.cover_url} alt="" width={80} referrerPolicy="no-referrer" />
          )}
          {details.isFetching && <Spinner />}
          <ErrorNotice error={details.error} />
          {(details.data?.alt_titles ?? preview.alt_titles).length > 0 && (
            <p>{(details.data?.alt_titles ?? preview.alt_titles).join(" · ")}</p>
          )}
          {details.data?.description && <p>{details.data.description}</p>}
        </div>
      )}
      <ErrorNotice error={setLink.error} />

      <div style={{ marginTop: 16, display: "flex", gap: 10, alignItems: "center" }}>
        <button className="btn danger" disabled={resync.isPending} onClick={() => resync.mutate()}>
          {resync.isPending ? "Re-syncing…" : "Re-sync chapters from links"}
        </button>
        {resyncMsg && <span style={{ fontSize: 13, color: "var(--success)" }}>{resyncMsg}</span>}
      </div>
      <ErrorNotice error={resync.error} />
    </Modal>
  );
}

/** Interactive duplicate/orphan cleanup: pick which copy to keep per duplicate
 *  group, choose which stray files to delete. Sensible defaults pre-selected. */
export function CleanupModal({
  seriesId,
  onClose,
  onDone,
}: {
  seriesId: number;
  onClose: () => void;
  onDone: () => void;
}) {
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["cleanup", seriesId],
    queryFn: () => api.get<CleanupPlan>(`/series/${seriesId}/cleanup`),
  });
  // per duplicate group: the path to KEEP; per orphan: whether to DELETE
  const [keepers, setKeepers] = useState<Record<number, string>>({});
  const [orphanDel, setOrphanDel] = useState<Record<string, boolean>>({});
  const [result, setResult] = useState<{ deleted: number; freed_bytes: number; repointed: number; skipped: number } | null>(null);

  useEffect(() => {
    if (!data) return;
    const k: Record<number, string> = {};
    data.groups.forEach((g, i) => {
      k[i] = (g.files.find((f) => f.keep) ?? g.files[0]).path;
    });
    setKeepers(k);
    setOrphanDel(Object.fromEntries([...data.orphans, ...data.overlaps].map((o) => [o.path, !o.keep])));
  }, [data]);

  const deletePaths = () => {
    const del: string[] = [];
    data?.groups.forEach((g, i) => {
      g.files.forEach((f) => {
        if (f.path !== keepers[i]) del.push(f.path);
      });
    });
    [...(data?.orphans ?? []), ...(data?.overlaps ?? [])].forEach((o) => {
      if (orphanDel[o.path]) del.push(o.path);
    });
    return del;
  };

  const apply = useMutation({
    mutationFn: () => api.post<typeof result>(`/series/${seriesId}/cleanup`, { delete: deletePaths() }),
    onSuccess: (r) => {
      setResult(r);
      onDone();
    },
  });

  const toDelete = deletePaths();

  return (
    <Modal title="Clean up files" onClose={onClose}>
      {isLoading ? (
        <Spinner />
      ) : isError ? (
        <div className="error-banner">{(error as Error).message}</div>
      ) : result ? (
        <>
          <p className="section-hint">
            Deleted {result.deleted} file{result.deleted === 1 ? "" : "s"} ({formatBytes(result.freed_bytes)} freed)
            {result.repointed > 0 && `, re-pointed ${result.repointed} chapter(s)`}
            {result.skipped > 0 && `, skipped ${result.skipped}`}.
          </p>
          <div style={{ textAlign: "right" }}>
            <button className="btn primary" onClick={onClose}>Done</button>
          </div>
        </>
      ) : !data || (data.groups.length === 0 && data.orphans.length === 0 && data.overlaps.length === 0) ? (
        <p style={{ color: "var(--text-dim)" }}>No duplicates or stray files — nothing to clean up.</p>
      ) : (
        <>
          {data.overlaps.length > 0 && (
            <>
              <h4 className="files-heading">Overlapping files</h4>
              <p className="section-hint">
                These files cover chapters also available in files recommended to keep.
                Cleanup will move chapter references to surviving files and skip deletions
                that would remove the last copy of a tracked chapter.
              </p>
              {data.overlaps.map((o) => (
                <label key={o.path} className="cleanup-row">
                  <input
                    type="checkbox"
                    checked={!!orphanDel[o.path]}
                    onChange={(e) => setOrphanDel({ ...orphanDel, [o.path]: e.target.checked })}
                  />
                  <span className={orphanDel[o.path] ? "del" : ""}>{o.name}</span>
                  <span className="cleanup-meta">
                    {formatBytes(o.size)}
                    <span className="tag">in use</span>
                    {orphanDel[o.path] && <span className="tag danger-tag">delete</span>}
                  </span>
                </label>
              ))}
            </>
          )}
          {data.groups.length > 0 && (
            <>
              <h4 className="files-heading">Duplicates — choose the copy to keep</h4>
              {data.groups.map((g, i) => (
                <div key={g.label} className="cleanup-group">
                  <div className="cleanup-label">{g.label}</div>
                  {g.files.map((f) => (
                    <label key={f.path} className="cleanup-row">
                      <input
                        type="radio"
                        name={`grp${i}`}
                        checked={keepers[i] === f.path}
                        onChange={() => setKeepers({ ...keepers, [i]: f.path })}
                      />
                      <span className={keepers[i] === f.path ? "keep" : "del"}>{f.name}</span>
                      <span className="cleanup-meta">
                        {formatBytes(f.size)}
                        {f.referenced && <span className="tag">in use</span>}
                        {keepers[i] !== f.path && <span className="tag danger-tag">delete</span>}
                      </span>
                    </label>
                  ))}
                </div>
              ))}
            </>
          )}
          {data.orphans.length > 0 && (
            <>
              <h4 className="files-heading">Stray files</h4>
              {data.orphans.map((o) => (
                <label key={o.path} className="cleanup-row">
                  <input
                    type="checkbox"
                    checked={!!orphanDel[o.path]}
                    onChange={(e) => setOrphanDel({ ...orphanDel, [o.path]: e.target.checked })}
                  />
                  <span className={orphanDel[o.path] ? "del" : ""}>{o.name}</span>
                  <span className="cleanup-meta">
                    {formatBytes(o.size)}
                    {orphanDel[o.path] && <span className="tag danger-tag">delete</span>}
                  </span>
                </label>
              ))}
            </>
          )}
          {apply.isError && <div className="error-banner">{(apply.error as Error).message}</div>}
          <div style={{ marginTop: 16, display: "flex", gap: 8, justifyContent: "flex-end" }}>
            <button className="btn" onClick={onClose}>Cancel</button>
            <button
              className="btn danger"
              disabled={apply.isPending || toDelete.length === 0}
              onClick={() => apply.mutate()}
            >
              Delete {toDelete.length} file{toDelete.length === 1 ? "" : "s"}
            </button>
          </div>
        </>
      )}
    </Modal>
  );
}

/** Preview + apply renames into mangarr's naming convention (Sonarr-style). */
export function RenameModal({
  seriesId,
  onClose,
  onDone,
}: {
  seriesId: number;
  onClose: () => void;
  onDone: () => void;
}) {
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["rename", seriesId],
    queryFn: () => api.get<RenameItem[]>(`/series/${seriesId}/rename`),
  });
  const [outcomes, setOutcomes] = useState<RenameOutcome[] | null>(null);
  // which rows are checked, keyed by row index; default all on when data loads
  const [selected, setSelected] = useState<Set<number>>(new Set());
  useEffect(() => {
    // default-select only the items that can actually be renamed (not conflicts)
    if (data) setSelected(new Set(data.map((_, i) => i).filter((i) => !data[i].conflict)));
  }, [data]);

  const toggle = (i: number) =>
    setSelected((prev) => {
      const next = new Set(prev);
      next.has(i) ? next.delete(i) : next.add(i);
      return next;
    });
  const selectable = (data ?? []).map((_, i) => i).filter((i) => !data![i].conflict);
  const allOn = selectable.length > 0 && selectable.every((i) => selected.has(i));
  const toggleAll = () => setSelected(allOn ? new Set() : new Set(selectable));

  const apply = useMutation({
    mutationFn: () => {
      const chapterIds = (data ?? [])
        .filter((_, i) => selected.has(i))
        .flatMap((item) => item.chapter_ids);
      return api.post<RenameOutcome[]>(`/series/${seriesId}/rename`, {
        chapter_ids: chapterIds,
      });
    },
    onSuccess: (res) => {
      setOutcomes(res);
      onDone();
    },
  });

  return (
    <Modal title="Rename files" onClose={onClose}>
      {isLoading ? (
        <Spinner />
      ) : isError ? (
        <div className="error-banner">{(error as Error).message}</div>
      ) : outcomes ? (
        <>
          <p className="section-hint">
            {outcomes.filter((o) => o.status === "renamed").length} renamed,{" "}
            {outcomes.filter((o) => o.status !== "renamed").length} skipped.
          </p>
          <table className="data-table">
            <tbody>
              {outcomes.map((o, i) => (
                <tr key={i}>
                  <td>{o.status === "renamed" ? <Icon name="check" /> : <Icon name="warning" />}</td>
                  <td>{o.new_name}</td>
                  <td style={{ color: "var(--text-faint)" }}>
                    {o.status !== "renamed" ? o.status.replace("skipped-", "") : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          <div style={{ marginTop: 14, textAlign: "right" }}>
            <button className="btn primary" onClick={onClose}>Done</button>
          </div>
        </>
      ) : !data || data.length === 0 ? (
        <p style={{ color: "var(--text-dim)" }}>
          Everything already matches your naming convention — nothing to rename.
        </p>
      ) : (
        <>
          <p className="section-hint">
            Select the files to rename (format preserved). {selected.size} of {data.length} selected.
            {data.some((i) => i.conflict) && (
              <>
                {" "}
                <span style={{ color: "var(--danger)" }}>
                  <Icon name="warning" /> some targets already exist (a duplicate file) and can't be renamed.
                </span>
              </>
            )}
          </p>
          <table className="data-table rename-table">
            <thead>
              <tr>
                <th style={{ width: 28 }}>
                  <input type="checkbox" checked={allOn} onChange={toggleAll} title="Select all" />
                </th>
                <th>Current</th>
                <th></th>
                <th>New</th>
              </tr>
            </thead>
            <tbody>
              {data.map((i, idx) => (
                <tr key={idx} className={selected.has(idx) ? "" : "row-off"}>
                  <td>
                    <input
                      type="checkbox"
                      checked={selected.has(idx)}
                      disabled={i.conflict}
                      onChange={() => toggle(idx)}
                    />
                  </td>
                  <td className="old">{i.current_name}</td>
                  <td className="arrow"><Icon name="arrow-right" /></td>
                  <td className="new">
                    {i.new_name}
                    {i.conflict && (
                      <span className="tag" style={{ color: "var(--danger)" }}>already exists</span>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
          {apply.isError && (
            <div className="error-banner">{(apply.error as Error).message}</div>
          )}
          <div style={{ marginTop: 14, display: "flex", gap: 8, justifyContent: "flex-end" }}>
            <button className="btn" onClick={onClose}>Cancel</button>
            <button
              className="btn primary"
              disabled={apply.isPending || selected.size === 0}
              onClick={() => apply.mutate()}
            >
              Organize {selected.size} file{selected.size === 1 ? "" : "s"}
            </button>
          </div>
        </>
      )}
    </Modal>
  );
}

/** Two inputs to map a whole-volume archive to a chapter range. */
function RangeMapper({ onMap }: { onMap: (from: number, to: number) => void }) {
  const [from, setFrom] = useState("");
  const [to, setTo] = useState("");
  const valid = from !== "" && to !== "";
  return (
    <div className="range-mapper">
      <input
        type="number"
        placeholder="ch"
        value={from}
        onChange={(e) => setFrom(e.target.value)}
      />
      <span>–</span>
      <input type="number" placeholder="ch" value={to} onChange={(e) => setTo(e.target.value)} />
      <button
        className="btn sm"
        disabled={!valid}
        onClick={() => valid && onMap(Number(from), Number(to))}
      >
        Map range
      </button>
    </div>
  );
}

/** Fork: the Unmatched list for chapters-only libraries. Every row starts
 *  ticked with the number read from its file name; untick the wrong ones (or
 *  fix their number) and map the rest in one go. Mapping only changes
 *  Mangarr's chapter list; no file on disk is touched. */
function UnmatchedNumberList({ seriesId, files, onMapped }: {
  seriesId: number;
  files: SeriesFile[];
  onMapped: () => void;
}) {
  const [numbers, setNumbers] = useState<Record<string, string>>({});
  const [ticked, setTicked] = useState<Set<string>>(new Set());
  const [seen, setSeen] = useState<Set<string>>(new Set());
  // pre-tick rows the first time they appear, when the name gave a number
  useEffect(() => {
    const fresh = files.filter((f) => !seen.has(f.path));
    if (fresh.length === 0) return;
    setSeen((prev) => new Set([...prev, ...fresh.map((f) => f.path)]));
    setNumbers((prev) => {
      const next = { ...prev };
      for (const f of fresh) next[f.path] = f.chapter_number != null ? String(f.chapter_number) : "";
      return next;
    });
    setTicked((prev) => {
      const next = new Set(prev);
      for (const f of fresh) if (f.chapter_number != null && f.chapter_number >= 0) next.add(f.path);
      return next;
    });
  }, [files, seen]);

  const valid = (path: string) => {
    const value = (numbers[path] ?? "").trim();
    return value !== "" && Number.isFinite(Number(value)) && Number(value) >= 0;
  };
  const paths = files.map((f) => f.path);
  const selected = paths.filter((p) => ticked.has(p));
  const ready = selected.filter(valid);
  const allTicked = paths.length > 0 && selected.length === paths.length;
  const someTicked = selected.length > 0 && !allTicked;

  const map = useMutation({
    mutationFn: (items: { file_path: string; number: number }[]) =>
      api.post<{ mapped: number; skipped: { file_path: string; reason: string }[] }>(
        `/series/${seriesId}/files/map-numbers`, { items }),
    onSuccess: onMapped,
  });

  const toggle = (path: string) =>
    setTicked((prev) => {
      const next = new Set(prev);
      if (next.has(path)) next.delete(path); else next.add(path);
      return next;
    });
  const nameOf = (path: string) => files.find((f) => f.path === path)?.name ?? path.split(/[\\/]/).pop();

  return (
    <>
      <div className="issue-bulk-actions">
        <label className="chapter-select-all-label">
          <input
            type="checkbox"
            aria-label="Select all unmatched files"
            checked={allTicked}
            ref={(el) => { if (el) el.indeterminate = someTicked; }}
            onChange={() => setTicked(allTicked ? new Set() : new Set(paths))}
          />
          <span>Select all</span>
        </label>
        <span>{selected.length} selected</span>
        <button
          className="btn primary"
          disabled={ready.length === 0 || map.isPending}
          onClick={() => map.mutate(ready.map((p) => ({ file_path: p, number: Number(numbers[p]) })))}
        >
          {map.isPending ? `Mapping ${ready.length}…` : `Map ${ready.length} selected`}
        </button>
        {selected.length > ready.length && (
          <span className="hint">{selected.length - ready.length} ticked without a chapter number</span>
        )}
      </div>
      <ErrorNotice error={map.error} />
      {map.data && (
        <div className="scan-banner">
          <strong>Mapped {map.data.mapped} file{map.data.mapped === 1 ? "" : "s"}.</strong>
          {map.data.skipped.map((s) => (
            <div key={s.file_path} className="health-help">{nameOf(s.file_path)}: {s.reason}</div>
          ))}
        </div>
      )}
      <table className="data-table">
        <tbody>
          {files.map((f) => (
            <tr key={f.path} className={ticked.has(f.path) ? "selected" : undefined}>
              <td style={{ width: 32 }}>
                <input
                  type="checkbox"
                  aria-label={`Select ${f.name}`}
                  checked={ticked.has(f.path)}
                  onChange={() => toggle(f.path)}
                />
              </td>
              <td>{f.name}</td>
              <td style={{ width: 150 }}>
                <div className="range-mapper">
                  <span>Ch.</span>
                  <input
                    type="number"
                    step="any"
                    min={0}
                    placeholder="number"
                    value={numbers[f.path] ?? ""}
                    onChange={(e) => {
                      const value = e.target.value;
                      setNumbers((prev) => ({ ...prev, [f.path]: value }));
                    }}
                  />
                </div>
              </td>
            </tr>
          ))}
        </tbody>
      </table>
    </>
  );
}

/** Lists media files found in the series folder; unmatched ones can be
 *  mapped to a chapter (or a chapter range for whole-volume archives). */
export function FilesModal({
  seriesId,
  chapters,
  onClose,
  onChanged,
}: {
  seriesId: number;
  chapters: Chapter[];
  onClose: () => void;
  onChanged: () => void;
}) {
  const queryClient = useQueryClient();
  const { data, isLoading, isError, error } = useQuery({
    queryKey: ["series-files", seriesId],
    queryFn: () => api.get<SeriesFile[]>(`/series/${seriesId}/files`),
  });

  const map = useMutation({
    mutationFn: (args: { file_path: string; chapter_id: number }) =>
      api.post(`/series/${seriesId}/files/map`, args),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series-files", seriesId] });
      onChanged();
    },
  });

  const { data: settings } = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.get<Record<string, string>>("/settings"),
  });
  const chaptersOnly = settings?.chapters_only === "true";
  const mapRange = useMutation({
    mutationFn: (args: { file_path: string; from_number: number; to_number: number }) =>
      api.post(`/series/${seriesId}/files/map-range`, args),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["series-files", seriesId] });
      onChanged();
    },
  });

  // a volume archive is matched by covering chapters, not by being a
  // single chapter — only files covering nothing need manual mapping
  const unmatched =
    data?.filter((f) => f.matched_chapter_id == null && f.covered_count === 0) ?? [];
  const matched =
    data?.filter((f) => f.matched_chapter_id != null || f.covered_count > 0) ?? [];

  return (
    <Modal title="Files on disk" onClose={onClose}>
      {isLoading ? (
        <Spinner />
      ) : isError ? (
        <div className="error-banner">{(error as Error).message}</div>
      ) : !data || data.length === 0 ? (
        <p style={{ color: "var(--text-dim)" }}>No media files found in the series folder.</p>
      ) : (
        <>
          {unmatched.length > 0 && (
            <>
              <h4 className="files-heading">Unmatched ({unmatched.length})</h4>
              <p className="section-hint">
                {chaptersOnly
                  ? "These files couldn't be matched automatically. Each is ticked with the chapter number read from its name: untick or fix any that are wrong, then map the rest. A chapter the series doesn't have yet is added. Files on disk are not changed."
                  : "These files couldn't be matched automatically. Map one to a chapter if it belongs."}
              </p>
              {chaptersOnly ? (
                <UnmatchedNumberList
                  seriesId={seriesId}
                  files={unmatched}
                  onMapped={() => {
                    queryClient.invalidateQueries({ queryKey: ["series-files", seriesId] });
                    onChanged();
                  }}
                />
              ) : (<>
              <ErrorNotice error={map.error || mapRange.error} />
              <table className="data-table">
                <tbody>
                  {unmatched.map((f) => (
                    <tr key={f.path}>
                      <td>
                        {f.name}
                        {f.volume_number != null && (
                          <span className="tag">vol {f.volume_number}</span>
                        )}
                      </td>
                      <td style={{ width: 180 }}>
                        <select
                          defaultValue=""
                          onChange={(e) =>
                            e.target.value &&
                            map.mutate({ file_path: f.path, chapter_id: Number(e.target.value) })
                          }
                        >
                          <option value="">Map to chapter…</option>
                          {chapters.map((c) => (
                            <option key={c.id} value={c.id}>
                              {chapterLabel(c.number, c.volume)}
                            </option>
                          ))}
                        </select>
                      </td>
                      <td style={{ width: 210 }}>
                        <RangeMapper
                          onMap={(from_number, to_number) =>
                            mapRange.mutate({ file_path: f.path, from_number, to_number })
                          }
                        />
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              </>)}
            </>
          )}
          <h4 className="files-heading">Matched ({matched.length})</h4>
          <table className="data-table">
            <tbody>
              {matched.map((f) => (
                <tr key={f.path}>
                  <td>{f.name}</td>
                  <td style={{ color: "var(--text-faint)" }}>
                    {f.chapter_number != null
                      ? `Ch. ${f.chapter_number}`
                      : f.volume_number != null
                      ? `Vol. ${f.volume_number} — covers ${f.covered_count} chapter${
                          f.covered_count === 1 ? "" : "s"
                        }`
                      : ""}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </Modal>
  );
}
