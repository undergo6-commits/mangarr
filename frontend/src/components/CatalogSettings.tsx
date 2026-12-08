// Fork: Settings -> Catalog. The on/off switch is saved with the page; the
// MangaBaka import and the status are live actions.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import type { Settings as SettingsType } from "../api/types";
import { ErrorNotice, Toggle, formatBytes } from "./common";

export interface CatalogStatus {
  enabled: boolean;
  linked_series: number;
  schema_version: number;
  series: number;
  providers: number;
  provider_entries: number;
  releases: number;
  releases_with_raw_label: number;
  chapters: number;
  mappings: number;
  unresolved: number;
  manual_decisions: number;
  last_observation: string | null;
  failed_observations_24h: number;
  mangabaka: {
    imported: boolean;
    manual_folder?: string;
    error?: string;
    built_at?: string;
    series_rows?: string;
    source?: string;
    sha1?: string;
    namespaces?: string;
    column_count?: string;
  };
  mangabaka_import: { running: boolean; step: string; error: string; done_bytes: number; total_bytes: number };
}

export function CatalogSettings({ form, setForm }: { form: SettingsType; setForm: (f: SettingsType) => void }) {
  const queryClient = useQueryClient();
  const status = useQuery({
    queryKey: ["catalog-status"],
    queryFn: () => api.get<CatalogStatus>("/catalog/status"),
    refetchInterval: (query) => (query.state.data?.mangabaka_import.running ? 2000 : false),
  });
  const start = useMutation({
    mutationFn: (kind: "download" | "import-file") => api.post(`/catalog/mangabaka/${kind}`),
    onSettled: () => setTimeout(() => queryClient.invalidateQueries({ queryKey: ["catalog-status"] }), 500),
  });
  const s = status.data;
  const job = s?.mangabaka_import;
  const mb = s?.mangabaka;

  return (
    <div className="settings-section">
      <h3>Catalog</h3>
      <div className="form-row">
        <label>Mangarr Catalog</label>
        <Toggle on={form.catalog_enabled === "true"}
          onChange={(value) => setForm({ ...form, catalog_enabled: value ? "true" : "false" })}
          label="Record what each source lists" />
      </div>
      <p className="section-hint">
        On: every chapter refresh also records each linked source's chapter list (original labels
        included) in a separate catalog database, and each series page gets <b>Chapter sources</b>,
        a side-by-side view of how the sources number its chapters. This testing stage never
        changes chapters, files or downloads. Off: nothing is recorded.
      </p>

      <h4>MangaBaka snapshot</h4>
      {status.isError && <ErrorNotice error={status.error} />}
      {mb && (
        mb.imported ? (
          <p className="section-hint">
            Imported {mb.built_at ? new Date(mb.built_at).toLocaleString() : ""} —{" "}
            {Number(mb.series_rows ?? 0).toLocaleString()} series, {mb.column_count} columns, IDs for{" "}
            {mb.namespaces?.split(",").join(", ")}. Source: {mb.source}
            {mb.sha1 ? " (checksum verified)" : " (no checksum)"}. The identity check uses this
            copy instead of asking MangaBaka.
            {mb.error && <><br />Problem: {mb.error}</>}
          </p>
        ) : (
          <p className="section-hint">
            Not imported. The identity check asks MangaBaka's API until a snapshot is imported.
          </p>
        )
      )}
      <div className="form-row" style={{ gap: 8, flexWrap: "wrap" }}>
        <button className="btn" disabled={job?.running || start.isPending}
          title="Download tonight's dump from MangaBaka (about 400 MB; needs ~12 GB free while importing)"
          onClick={() => start.mutate("download")}>
          Download from MangaBaka
        </button>
        <button className="btn" disabled={job?.running || start.isPending}
          title="Import a dump you placed in the manual folder"
          onClick={() => start.mutate("import-file")}>
          Import file
        </button>
      </div>
      {mb?.manual_folder && (
        <p className="section-hint">
          To import a file you already have, put <code>series.sqlite</code> (or{" "}
          <code>series.sqlite.tar.gz</code>, with its <code>.sha1</code> if you have it) in{" "}
          <code>{mb.manual_folder}</code> and press Import file. A hard link is used when possible,
          so a 3 GB file is not copied. The previous snapshot is kept until the new one passes
          every check.
        </p>
      )}
      {job && (job.running || job.error || job.step === "done") && (
        <p className="section-hint">
          {job.running ? "Importing: " : "Last import: "}{job.step}
          {job.total_bytes > 0 && job.running && ` (${formatBytes(job.done_bytes)} of ${formatBytes(job.total_bytes)})`}
          {job.error && <><br /><span style={{ color: "var(--danger)" }}>{job.error}</span></>}
        </p>
      )}

      {s && (
        <>
          <h4>Collected so far</h4>
          <p className="section-hint">
            {s.linked_series} series linked · {s.provider_entries} source entries ·{" "}
            {s.releases.toLocaleString()} releases ({s.releases_with_raw_label.toLocaleString()} with the
            source's own label) · {s.chapters.toLocaleString()} chapter rows ·{" "}
            {s.unresolved} unresolved · last update{" "}
            {s.last_observation ? new Date(s.last_observation).toLocaleString() : "never"}
            {s.failed_observations_24h > 0 && ` · ${s.failed_observations_24h} failed source answers in 24 h`}
          </p>
        </>
      )}
      <p className="section-hint">
        MangaBaka data is free for personal, non-commercial use; credit MangaBaka and the original
        providers. Each installation downloads its own copy.
      </p>
    </div>
  );
}
