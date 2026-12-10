// Fork: "Fix match" — point a series at another MangaUpdates or AniList
// entry. The cover, title, description and chapter list follow the entry.
import { useState } from "react";
import { useMutation, useQuery } from "@tanstack/react-query";
import { api } from "../api/client";
import type { MetadataResult } from "../api/types";
import { ErrorNotice, Modal, Spinner } from "./common";

interface Props {
  seriesId: number;
  title: string;
  mangaupdatesId: number | null;
  anilistId: number | null;
  linkedSources: number;
  onClose: () => void;
  onDone: () => void;
}

export function FixMatchModal({ seriesId, title, mangaupdatesId, anilistId, linkedSources, onClose, onDone }: Props) {
  const [provider, setProvider] = useState<"mangaupdates" | "anilist">(
    anilistId && !mangaupdatesId ? "anilist" : "mangaupdates",
  );
  const [input, setInput] = useState(title);
  const [query, setQuery] = useState(title);
  const [relink, setRelink] = useState(true);
  const [removeMissing, setRemoveMissing] = useState(true);
  const [picked, setPicked] = useState<MetadataResult | null>(null);

  const current = provider === "mangaupdates" ? mangaupdatesId : anilistId;
  const search = useQuery({
    queryKey: ["fix-match", seriesId, provider, query],
    queryFn: () =>
      api.get<{
        highest_owned: number | null;
        origin: { source: string; title: string; linked: boolean; highest_listed: number | null } | null;
        results: MetadataResult[];
      }>(
        `/series/${seriesId}/match-candidates?provider=${provider}&q=${encodeURIComponent(query)}`,
      ),
    enabled: query.trim().length > 0,
    staleTime: 5 * 60_000,
  });
  const list = search.data?.results;
  const highest = search.data?.highest_owned ?? null;
  // same slack as the match check: an ongoing entry can lag a few chapters
  const tooShort = (r: MetadataResult) =>
    highest != null && r.total_chapters != null && highest > r.total_chapters + Math.max(10, r.total_chapters * 0.25);
  const apply = useMutation({
    mutationFn: (r: MetadataResult) =>
      api.post<{ removed_links: number; removed_chapters: number }>(`/series/${seriesId}/match`, {
        provider: r.provider || provider,
        provider_id: r.provider_id,
        relink_sources: relink,
        remove_missing_chapters: removeMissing,
      }),
    onSuccess: () => {
      onDone();
      onClose();
    },
  });

  return (
    <Modal title={`Fix match — ${title}`} onClose={onClose}>
      <p className="section-hint">
        The cover, title, description and chapter list come from this entry. Pick the one that is
        really this series. Files and the folder are not changed; the series is refreshed and its
        folder rescanned afterwards.
      </p>
      <form
        className="form-row"
        style={{ gap: 8 }}
        onSubmit={(e) => { e.preventDefault(); setPicked(null); setQuery(input.trim()); }}
      >
        <select value={provider} onChange={(e) => { setPicked(null); setProvider(e.target.value as typeof provider); }}>
          <option value="mangaupdates">MangaUpdates</option>
          <option value="anilist">AniList</option>
        </select>
        <input value={input} onChange={(e) => setInput(e.target.value)} style={{ flex: 1 }}
          placeholder="Title, or another name for it" />
        <button className="btn" type="submit">Search</button>
      </form>
      <ErrorNotice error={search.error} />
      {search.data?.origin && (
        <p className="section-hint" style={{ marginBottom: 4 }}>
          These files came from <strong>{search.data.origin.source}</strong>, which calls it{" "}
          <strong>“{search.data.origin.title}”</strong>
          {search.data.origin.highest_listed != null && <> and lists up to chapter {search.data.origin.highest_listed}</>}
          {!search.data.origin.linked && " (not linked there right now)"}.{" "}
          {search.data.origin.title && search.data.origin.title !== query && (
            <button className="btn sm" type="button"
              onClick={() => { setInput(search.data!.origin!.title); setPicked(null); setQuery(search.data!.origin!.title); }}>
              Search that name
            </button>
          )}
        </p>
      )}
      {highest != null && (
        <p className="section-hint" style={{ marginBottom: 4 }}>
          You have files up to <strong>chapter {highest}</strong>. The right entry should have at least
          about that many chapters.
        </p>
      )}
      {search.isFetching && <Spinner />}
      {list && list.length === 0 && (
        <p className="section-hint">
          No results. Try a shorter or different name{provider === "anilist" ? " (AniList finds little with long titles)" : ""}.
        </p>
      )}
      {provider === "anilist" && list && list.length > 0 && (
        <p className="section-hint">
          AniList only counts chapters for finished series; MangaUpdates shows counts for ongoing ones too.
        </p>
      )}
      <div style={{ maxHeight: 420, overflowY: "auto", marginTop: 8 }}>
        {list?.map((r) => {
          const isCurrent = current != null && String(current) === r.provider_id;
          const isPicked = picked?.provider_id === r.provider_id;
          return (
            <div
              key={`${r.provider}-${r.provider_id}`}
              onClick={() => setPicked(r)}
              style={{
                display: "flex", gap: 12, padding: 8, cursor: "pointer", borderRadius: 6,
                border: `1px solid ${isPicked ? "var(--accent, #5b8def)" : "transparent"}`,
                background: isPicked ? "var(--bg-hover, rgba(127,127,127,0.12))" : undefined,
              }}
            >
              {r.cover_url
                ? <img src={r.cover_url} alt="" style={{ width: 54, height: 78, objectFit: "cover", borderRadius: 4, flex: "none" }} />
                : <div style={{ width: 54, height: 78, flex: "none" }} />}
              <div style={{ minWidth: 0 }}>
                <div>
                  <strong>{r.preferred_title || r.title}</strong>
                  {r.year && <span className="health-help"> ({r.year})</span>}
                  {isCurrent && <span className="pill blue" style={{ marginLeft: 6 }}>Current match</span>}
                  {r.in_library && !isCurrent && <span className="pill" style={{ marginLeft: 6 }}>In library</span>}
                </div>
                <div style={{ fontWeight: 600, color: tooShort(r) ? "var(--danger)" : undefined }}>
                  {r.total_chapters != null ? `${r.total_chapters} chapters`
                    : r.provider === "anilist" && (r.status === "releasing" || r.status === "hiatus")
                      ? "Ongoing: AniList has no chapter count until it ends"
                      : "Chapter count unknown"}
                  {r.total_volumes ? ` · ${r.total_volumes} volumes` : ""}
                  {tooShort(r) && " — fewer than you have"}
                </div>
                <div className="health-help">
                  {[r.kind, r.status].filter(Boolean).join(" · ")}
                </div>
                {r.alt_titles.length > 0 && (
                  <div className="health-help" style={{ whiteSpace: "nowrap", overflow: "hidden", textOverflow: "ellipsis" }}>
                    Also: {r.alt_titles.slice(0, 4).join(" · ")}
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>
      <div style={{ marginTop: 10 }}>
        <label style={{ display: "block" }}>
          <input type="checkbox" checked={relink} onChange={(e) => setRelink(e.target.checked)} />{" "}
          Find download sources again with the new title
          {linkedSources > 0 && <span className="health-help"> (removes the {linkedSources} current link{linkedSources === 1 ? "" : "s"})</span>}
        </label>
        <label style={{ display: "block" }}>
          <input type="checkbox" checked={removeMissing} onChange={(e) => setRemoveMissing(e.target.checked)} />{" "}
          Remove chapters that have no file (they came from the old entry)
        </label>
      </div>
      <ErrorNotice error={apply.error} />
      <div className="modal-actions">
        <button className="btn" onClick={onClose}>Cancel</button>
        <button
          className="btn primary"
          disabled={!picked || apply.isPending || (current != null && picked.provider_id === String(current))}
          onClick={() => picked && apply.mutate(picked)}
        >
          {apply.isPending ? "Switching…" : picked ? `Use “${picked.preferred_title || picked.title}”` : "Pick an entry"}
        </button>
      </div>
    </Modal>
  );
}

/** Series page banner: signs that the series is matched to the wrong entry. */
export function MatchWarning({ seriesId, reasons, onFix, onConfirmed }: {
  seriesId: number;
  reasons: string[];
  onFix: () => void;
  onConfirmed: () => void;
}) {
  const confirm = useMutation({
    mutationFn: () => api.post(`/series/${seriesId}/match-confirm`),
    onSuccess: onConfirmed,
  });
  return (
    <section className="settings-section" style={{ borderLeft: "4px solid var(--warning)", paddingLeft: 12 }}>
      <h3 style={{ marginTop: 0 }}>This series may be matched to the wrong manga</h3>
      <ul style={{ margin: "4px 0 8px 18px" }}>
        {reasons.map((r) => <li key={r}>{r}</li>)}
      </ul>
      <ErrorNotice error={confirm.error} />
      <div style={{ display: "flex", gap: 8 }}>
        <button className="btn primary" onClick={onFix}>Fix Match</button>
        <button className="btn" disabled={confirm.isPending} onClick={() => confirm.mutate()}>
          Match is right
        </button>
      </div>
    </section>
  );
}

const IDENTITY: Record<string, { text: string; cls: string }> = {
  confirmed: { text: "Identity confirmed", cls: "green" },
  conflict: { text: "Identity conflict", cls: "red" },
  review: { text: "Identity needs review", cls: "red" },
  unverified: { text: "Identity unverified", cls: "gray" },
};

/** Next to the series title: result of the automatic identity check. */
export function IdentityChip({ state, reason }: { state: string; reason: string }) {
  const shown = IDENTITY[state];
  if (!shown) return null;
  return (
    <span className={`pill ${shown.cls}`} title={reason}
      style={{ marginLeft: 8, fontSize: 12, verticalAlign: "middle" }}>
      {shown.text}
    </span>
  );
}
