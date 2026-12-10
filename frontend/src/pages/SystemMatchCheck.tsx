// Fork: System → Needs Attention — identity check and series probably matched to the wrong manga.
import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api } from "../api/client";
import { EmptyState, ErrorNotice, Spinner } from "../components/common";
import { FixMatchModal } from "../components/FixMatch";
import { SystemPage } from "./System";

interface Suspect {
  series_id: number;
  title: string;
  cover_url: string;
  provider: string;
  provider_id: string;
  folder: string;
  highest_owned: number | null;
  entry_chapters: number | null;
  reasons: string[];
  kavita_match: {
    title: string; year: number | null; total_chapters: string | number | null;
    mangaupdates_id: number | null; anilist_id: number | null;
  } | null;
}

interface IdentityStatus {
  progress: { running: boolean; checked: number; total: number; error: string };
  counts: Record<string, number>;
}

const STATE_LABEL: Record<string, string> = {
  confirmed: "confirmed", conflict: "conflict", review: "need review",
  unverified: "unverified", unchecked: "not checked yet",
  no_mangaupdates: "without a MangaUpdates ID (can't be checked)",
};

// MangaUpdates series pages use the ID in base 36
function entryUrl(provider: string, id: string): string {
  return provider === "mangaupdates"
    ? `https://www.mangaupdates.com/series/${Number(id).toString(36)}`
    : `https://anilist.co/manga/${id}`;
}

function IdentityPanel() {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: ["identity-status"],
    queryFn: () => api.get<IdentityStatus>("/system/identity"),
    refetchInterval: (q) => (q.state.data?.progress.running ? 5000 : 60000),
  });
  const run = useMutation({
    mutationFn: () => api.post("/system/identity/check"),
    onSuccess: () => setTimeout(() => queryClient.invalidateQueries({ queryKey: ["identity-status"] }), 1000),
  });
  if (!data) return null;
  const p = data.progress;
  return (
    <section className="settings-section">
      <h3>Series identity</h3>
      <p className="section-hint">
        Each series' MangaUpdates match is checked automatically against MangaBaka (by ID, not by
        title) and against Kavita's own match for the folder. Agreement confirms it; a disagreement
        is listed below. Checks run in the background and again every 30 days or when a match changes.
      </p>
      <p>
        {Object.entries(data.counts).map(([state, n]) => `${n.toLocaleString()} ${STATE_LABEL[state] ?? state}`).join(" · ")}
      </p>
      {p.running && <p className="health-help">Checking {p.checked} of {p.total}…</p>}
      {p.error && <p className="health-help">{p.error}</p>}
      <button className="btn sm" disabled={p.running || run.isPending} onClick={() => run.mutate()}>
        Check now
      </button>
    </section>
  );
}

export function SystemMatchCheck() {
  const queryClient = useQueryClient();
  const [fixing, setFixing] = useState<Suspect | null>(null);
  const { data, error, isLoading } = useQuery({
    queryKey: ["match-check"],
    queryFn: () => api.get<{ suspects: Suspect[] }>("/system/match-check"),
  });
  const refresh = () => {
    queryClient.invalidateQueries({ queryKey: ["match-check"] });
    queryClient.invalidateQueries({ queryKey: ["health"] });
    queryClient.invalidateQueries({ queryKey: ["series"] });
  };
  const confirm = useMutation({
    mutationFn: (id: number) => api.post(`/series/${id}/match-confirm`),
    onSuccess: refresh,
  });
  // two clicks: the first arms the button, the second switches the match
  const [armed, setArmed] = useState<number | null>(null);
  const kavitaFix = useMutation({
    mutationFn: (s: Suspect) => api.post(`/series/${s.series_id}/match`, {
      provider: s.kavita_match!.mangaupdates_id ? "mangaupdates" : "anilist",
      provider_id: String(s.kavita_match!.mangaupdates_id ?? s.kavita_match!.anilist_id),
      relink_sources: true,
      remove_missing_chapters: true,
    }),
    onSuccess: () => { setArmed(null); refresh(); },
  });
  const suspects = data?.suspects ?? [];
  return (
    <SystemPage>
      <ErrorNotice error={error || confirm.error || kavitaFix.error} />
      <IdentityPanel />
      <p className="section-hint">
        Each series is matched to a MangaUpdates/AniList entry, which supplies its title and cover.
        These are series where that entry may be the wrong one, because it doesn't fit what you
        have: chapters far beyond the entry's count, linked sites using a different name, or a
        folder name the entry doesn't list. Check the entry, then use{" "}
        <strong>Choose a different entry</strong> if it's wrong, or{" "}
        <strong>Keep this match</strong> if it's right.
      </p>
      {isLoading ? <Spinner /> : suspects.length === 0 ? (
        <EmptyState icon="check" title="No suspicious matches" />
      ) : (
        <section className="settings-section">
          <h3>{suspects.length} series where the matched entry may be wrong</h3>
          <table className="data-table">
            <thead>
              <tr>
                <th style={{ width: 52 }}></th>
                <th style={{ width: "36%" }}>Matched entry and your folder</th>
                <th>Why it may be wrong</th>
                <th style={{ width: 260 }}></th>
              </tr>
            </thead>
            <tbody>
              {suspects.map((s) => (
                <tr key={s.series_id}>
                  <td>{s.cover_url && <img src={s.cover_url} alt="" style={{ width: 40, height: 58, objectFit: "cover", borderRadius: 3 }} />}</td>
                  <td>
                    <div className="health-help">Matched to</div>
                    <Link to={`/series/${s.series_id}`}>{s.title}</Link>
                    <div className="health-help" style={{ whiteSpace: "nowrap" }}>
                      {s.provider === "mangaupdates" ? "MangaUpdates" : "AniList"} {s.provider_id}
                      {" · "}
                      <a href={entryUrl(s.provider, s.provider_id)} target="_blank" rel="noreferrer">
                        Open entry
                      </a>
                    </div>
                    {s.folder && <div className="health-help" style={{ marginTop: 4 }}>Your folder: “{s.folder}”</div>}
                  </td>
                  <td>
                    <ul style={{ margin: 0, paddingLeft: 16 }}>
                      {s.reasons.map((r) => <li key={r} className="health-help">{r}</li>)}
                    </ul>
                    {s.kavita_match && (
                      <div className="health-help" style={{ marginTop: 4 }}>
                        Kavita's match: <strong>{s.kavita_match.title}</strong>
                        {s.kavita_match.year ? ` (${s.kavita_match.year})` : ""}
                        {s.kavita_match.total_chapters ? ` · ${s.kavita_match.total_chapters} chapters` : ""}
                      </div>
                    )}
                  </td>
                  <td>
                    {s.kavita_match && armed !== s.series_id && (
                      <button className="btn sm primary" style={{ marginBottom: 4 }}
                        title="Switch this series to the entry Kavita matched (sources found again, chapters without files removed)"
                        onClick={() => setArmed(s.series_id)}>
                        Use Kavita's match…
                      </button>
                    )}
                    {s.kavita_match && armed === s.series_id && (
                      <div style={{ marginBottom: 4 }}>
                        <div className="health-help">
                          Switch to “{s.kavita_match.title}”? Download sources are found again; files stay.
                        </div>
                        <button className="btn sm primary" disabled={kavitaFix.isPending}
                          onClick={() => kavitaFix.mutate(s)}>
                          {kavitaFix.isPending ? "Switching…" : "Yes, switch"}
                        </button>{" "}
                        <button className="btn sm" disabled={kavitaFix.isPending} onClick={() => setArmed(null)}>
                          Cancel
                        </button>
                      </div>
                    )}{" "}
                    <button className="btn sm" onClick={() => setFixing(s)}>Choose a different entry</button>{" "}
                    <button className="btn sm" disabled={confirm.isPending} onClick={() => confirm.mutate(s.series_id)}>
                      Keep this match
                    </button>
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </section>
      )}
      {fixing && (
        <FixMatchModal
          seriesId={fixing.series_id}
          title={fixing.folder || fixing.title}
          mangaupdatesId={fixing.provider === "mangaupdates" ? Number(fixing.provider_id) : null}
          anilistId={fixing.provider === "anilist" ? Number(fixing.provider_id) : null}
          linkedSources={0}
          onClose={() => setFixing(null)}
          onDone={refresh}
        />
      )}
    </SystemPage>
  );
}
