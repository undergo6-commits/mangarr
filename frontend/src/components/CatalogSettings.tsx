// Fork: Settings -> Catalog. The on/off switch is saved with the page; the
// MangaBaka import and the status are live actions.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { SettingsSection } from "./SettingsSection";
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
  backfill: { running: boolean; done: number; total: number; failed: number; error: string; remaining_saved: number;
    failed_saved?: number };
}

export function CatalogSettings({ form, setForm }: { form: SettingsType; setForm: (f: SettingsType) => void }) {
  const queryClient = useQueryClient();
  const status = useQuery({
    queryKey: ["catalog-status"],
    queryFn: () => api.get<CatalogStatus>("/catalog/status"),
    refetchInterval: (query) =>
      query.state.data?.mangabaka_import.running || query.state.data?.backfill?.running ? 3000 : false,
  });
  const start = useMutation({
    mutationFn: (kind: "download" | "import-file") => api.post(`/catalog/mangabaka/${kind}`),
    onSettled: () => setTimeout(() => queryClient.invalidateQueries({ queryKey: ["catalog-status"] }), 500),
  });
  const backfill = useMutation({
    mutationFn: (scope: "missing" | "all" | "resume" | "retry" | "stop") =>
      scope === "stop" ? api.del("/catalog/backfill") : api.post("/catalog/backfill", { scope }),
    onSettled: () => queryClient.invalidateQueries({ queryKey: ["catalog-status"] }),
  });
  const s = status.data;
  const bf = s?.backfill;
  const job = s?.mangabaka_import;
  const mb = s?.mangabaka;

  return (
    <SettingsSection title="Catalog">
      <div className="form-row">
        <label>Mangarr Catalog</label>
        <Toggle on={form.catalog_enabled === "true"}
          onChange={(value) => setForm({ ...form, catalog_enabled: value ? "true" : "false" })}
          label="Record what each source lists" />
      </div>
      <p className="section-hint">
        On: every chapter refresh also records each linked source's chapter list (original labels
        included) in a separate catalog database, and each series page gets <b>Chapter sources</b>,
        a side-by-side view of how the sources number its chapters. Recording never changes chapters, files or
        downloads. Downloads change only for a series you switch to <b>Let the catalog decide</b> (in its Chapter
        sources); every other series keeps Mangarr's own rules. Off: nothing is recorded, and switched series
        wait instead of downloading.
      </p>
      <div className="form-row">
        <label>Confirm automatically</label>
        <Toggle on={form.catalog_auto_confirm === "true"}
          onChange={(value) => setForm({ ...form, catalog_auto_confirm: value ? "true" : "false" })}
          label="Confirm matches the sites agree on, and the next chapter on a trusted site" />
      </div>
      <p className="section-hint">
        On: releases at least two sites number the same way, and the next chapter on a site whose numbering you
        confirmed, are confirmed without asking and can be downloaded. Different numbering is always asked. The
        Catalog page lists them per series, with Leave out. Off: every automatic confirmation goes back to being a
        suggestion.
      </p>
      <div className="form-row">
        <label>Extras</label>
        <Toggle on={form.catalog_extras === "true"}
          onChange={(value) => setForm({ ...form, catalog_extras: value ? "true" : "false" })}
          label="Download bonus chapters, omakes and specials" />
      </div>
      <p className="section-hint">
        For series the catalog manages. On: confirmed extras get their own chapter and are downloaded like any
        other chapter. Off: they are held (listed, not downloaded).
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
      <h4>Analyze my library</h4>
      <p className="section-hint">
        Normal refreshes record series as they come up. To analyze the whole library now, Mangarr checks
        every series with linked sources: one series at a time, each source keeping its own rate limits, so a
        large library takes a while. It can be stopped and resumed, and survives a restart. Results and the
        next steps are on the <a href="/catalog">Catalog</a> page.
      </p>
      {backfill.isError && <ErrorNotice error={backfill.error} />}
      <div className="form-row" style={{ gap: 8, flexWrap: "wrap" }}>
        {bf?.running ? (
          <button className="btn" onClick={() => backfill.mutate("stop")}>Stop</button>
        ) : (
          <>
            <button className="btn" disabled={!s?.enabled || backfill.isPending}
              title="Series not fully collected yet" onClick={() => backfill.mutate("missing")}>Analyze new series</button>
            <button className="btn" disabled={!s?.enabled || backfill.isPending}
              title="Every series with linked sources, again" onClick={() => backfill.mutate("all")}>Analyze all again</button>
            {(bf?.remaining_saved ?? 0) > 0 && (
              <button className="btn" disabled={!s?.enabled || backfill.isPending}
                onClick={() => backfill.mutate("resume")}>Resume ({bf!.remaining_saved} left)</button>
            )}
            {(bf?.failed_saved ?? 0) > 0 && (
              <button className="btn" disabled={!s?.enabled || backfill.isPending}
                title="Series where a source didn't answer last time"
                onClick={() => backfill.mutate("retry")}>Retry failed ({bf!.failed_saved})</button>
            )}
          </>
        )}
      </div>
      {bf && (bf.running || bf.done > 0) && (
        <p className="section-hint">
          {bf.running ? "Analyzing: " : "Last run: "}{bf.done} of {bf.total} series
          {bf.failed > 0 && `, ${bf.failed} failed`}{bf.error && ` — ${bf.error}`}
        </p>
      )}
      {!s?.enabled && <p className="section-hint">Turn the catalog on and save first.</p>}

      <p className="section-hint">
        MangaBaka data is free for personal, non-commercial use; credit MangaBaka and the original
        providers. Each installation downloads its own copy.
      </p>
    </SettingsSection>
  );
}
