// Fork: System → Match Check — series probably matched to the wrong manga.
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
  const suspects = data?.suspects ?? [];
  return (
    <SystemPage>
      <ErrorNotice error={error || confirm.error} />
      <p className="section-hint">
        Series whose MangaUpdates/AniList entry doesn't fit what you have: chapters far beyond the
        entry's count, linked sites using a different name, or a folder name the entry doesn't know.
        Use <strong>Fix Match</strong> to pick the right entry, or <strong>Match is right</strong> to
        stop the warning for this entry.
      </p>
      {isLoading ? <Spinner /> : suspects.length === 0 ? (
        <EmptyState icon="check" title="No suspicious matches" />
      ) : (
        <section className="settings-section">
          <h3>{suspects.length} series to review</h3>
          <table className="data-table">
            <thead>
              <tr>
                <th style={{ width: 52 }}></th>
                <th>Series</th>
                <th>Why</th>
                <th style={{ width: 230 }}></th>
              </tr>
            </thead>
            <tbody>
              {suspects.map((s) => (
                <tr key={s.series_id}>
                  <td>{s.cover_url && <img src={s.cover_url} alt="" style={{ width: 40, height: 58, objectFit: "cover", borderRadius: 3 }} />}</td>
                  <td>
                    <Link to={`/series/${s.series_id}`}>{s.title}</Link>
                    <div className="health-help">
                      {s.provider === "mangaupdates" ? "MangaUpdates" : "AniList"} {s.provider_id}
                      {s.folder && <> · folder “{s.folder}”</>}
                    </div>
                  </td>
                  <td>
                    <ul style={{ margin: 0, paddingLeft: 16 }}>
                      {s.reasons.map((r) => <li key={r} className="health-help">{r}</li>)}
                    </ul>
                  </td>
                  <td>
                    <button className="btn sm primary" onClick={() => setFixing(s)}>Fix Match</button>{" "}
                    <button className="btn sm" disabled={confirm.isPending} onClick={() => confirm.mutate(s.series_id)}>
                      Match is right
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
