// Fork: System → Database — backups, restore, compaction, integrity, cleanup.
import { useRef, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Link } from "react-router-dom";
import { api, apiDownload, apiUpload } from "../api/client";
import type { DatabaseBackup, DatabaseInfo } from "../api/types";
import { ErrorNotice, formatBytes, Modal, Spinner, Toolbar } from "../components/common";
import { Icon } from "../components/Icon";
import { SystemTabs } from "./System";
import { useConfirm } from "../components/Confirm";

const KIND_LABEL: Record<DatabaseBackup["kind"], string> = {
  scheduled: "Scheduled",
  manual: "Manual",
  "pre-restore": "Before restore",
  uploaded: "Uploaded",
};

export default function Database() {
  const queryClient = useQueryClient();
  const upload = useRef<HTMLInputElement>(null);
  const [restoring, setRestoring] = useState<DatabaseBackup | null>(null);
  const [restartNote, setRestartNote] = useState("");
  const [message, setMessage] = useState("");
  const [confirm, confirmDialog] = useConfirm();
  const { data, isLoading, error, refetch } = useQuery({
    queryKey: ["database"],
    queryFn: () => api.get<DatabaseInfo>("/system/database"),
  });
  const { data: settings } = useQuery({
    queryKey: ["settings"],
    queryFn: () => api.get<Record<string, string>>("/settings"),
  });
  const refresh = () => queryClient.invalidateQueries({ queryKey: ["database"] });

  const backup = useMutation({
    mutationFn: () => api.post<DatabaseBackup>("/system/database/backups"),
    onSuccess: (b) => { setMessage(`Backup created: ${b.name}`); refresh(); },
  });
  const remove = useMutation({
    mutationFn: (name: string) => api.del(`/system/database/backups/${encodeURIComponent(name)}`),
    onSuccess: refresh,
  });
  const uploadBackup = useMutation({
    mutationFn: (file: File) => apiUpload<DatabaseBackup>("/system/database/backups/upload", file),
    onSuccess: (b) => { setMessage(`Uploaded as ${b.name}. Use Restore on it to apply it.`); refresh(); },
  });
  const restore = useMutation({
    mutationFn: (name: string) =>
      api.post<{ detail: string }>(`/system/database/backups/${encodeURIComponent(name)}/restore`),
    onSuccess: (r) => { setRestoring(null); setRestartNote(r.detail); },
  });
  const integrity = useMutation({
    mutationFn: () => api.post<{ ok: boolean; result: string }>("/system/database/integrity"),
    onSuccess: (r) => setMessage(r.ok ? "Integrity check passed." : `Integrity check found problems:\n${r.result}`),
  });
  const vacuum = useMutation({
    mutationFn: () => api.post<{ before_bytes: number; after_bytes: number }>("/system/database/vacuum"),
    onSuccess: (r) => {
      setMessage(`Compacted: ${formatBytes(r.before_bytes)} → ${formatBytes(r.after_bytes)}`);
      refresh();
    },
  });
  const cleanup = useMutation({
    mutationFn: () => api.post<Record<string, number>>("/system/database/cleanup", {
      retention_days: Number(settings?.history_retention_days ?? 0),
    }),
    onSuccess: (r) => {
      const total = Object.values(r).reduce((a, b) => a + b, 0);
      const parts = Object.entries(r).filter(([, n]) => n > 0).map(([k, n]) => `${n} ${k.replace(/_/g, " ")}`);
      setMessage(total ? `Removed ${parts.join(", ")}.` : "Nothing to clean up.");
      refresh();
    },
  });

  const busy = backup.isPending || vacuum.isPending || integrity.isPending || cleanup.isPending
    || restore.isPending || uploadBackup.isPending;
  const retention = Number(settings?.history_retention_days ?? 0);

  if (restartNote) {
    return (
      <>
        <Toolbar title="System"><SystemTabs /></Toolbar>
        <div className="content"><div className="scan-banner"><strong>{restartNote}</strong></div></div>
      </>
    );
  }

  return (
    <>
      <Toolbar title="System">
        <SystemTabs />
        <button className="btn" disabled={busy} onClick={() => backup.mutate()}>
          <Icon name="download" /> {backup.isPending ? "Backing up…" : "Back up now"}
        </button>
        <button className="btn" disabled={busy} onClick={() => upload.current?.click()}>
          <Icon name="arrow-up" /> {uploadBackup.isPending ? "Uploading…" : "Upload backup"}
        </button>
        <input
          ref={upload}
          type="file"
          accept=".zip,.db"
          style={{ display: "none" }}
          onChange={(e) => {
            const file = e.target.files?.[0];
            if (file) uploadBackup.mutate(file);
            e.target.value = "";
          }}
        />
      </Toolbar>
      <div className="content db-page">
        <ErrorNotice error={error} retry={() => void refetch()} />
        <ErrorNotice error={backup.error || remove.error || uploadBackup.error || restore.error
          || integrity.error || vacuum.error || cleanup.error} />
        {message && <div className="scan-banner" style={{ whiteSpace: "pre-wrap" }}>{message}</div>}
        {isLoading || !data ? <Spinner /> : (
          <>
            <section className="settings-section">
              <h3>Maintenance</h3>
              <p className="section-hint">
                Database {formatBytes(data.database_bytes)}
                {data.wal_bytes > 0 && <> · write-ahead log {formatBytes(data.wal_bytes)}</>}
              </p>
              <div className="db-actions">
                <div>
                  <button className="btn" disabled={busy} onClick={() => vacuum.mutate()}>
                    <Icon name="cleanup" /> {vacuum.isPending ? "Compacting…" : "Compact"}
                  </button>
                  <span>Rebuilds the file to reclaim space. Pauses the queue and waits for running downloads first; resumes afterwards.</span>
                </div>
                <div>
                  <button className="btn" disabled={busy} onClick={() => integrity.mutate()}>
                    <Icon name="check" /> {integrity.isPending ? "Checking…" : "Check integrity"}
                  </button>
                  <span>Runs SQLite's full integrity check.</span>
                </div>
                <div>
                  <button className="btn" disabled={busy} onClick={() => cleanup.mutate()}>
                    <Icon name="cleanup" /> {cleanup.isPending ? "Cleaning…" : "Clean up"}
                  </button>
                  <span>
                    Removes rows left behind by deleted series
                    {retention > 0
                      ? `, plus history and finished downloads older than ${Math.max(30, retention)} days`
                      : ". History is kept (set a retention period in Settings → Database)"}.
                    Failed downloads are always kept because they drive source cooldowns.
                  </span>
                </div>
              </div>
            </section>

            <section className="settings-section">
              <h3>Backups</h3>
              <p className="section-hint">
                {settings?.backup_enabled === "false"
                  ? "Scheduled backups are off."
                  : `Scheduled every ${settings?.backup_interval_hours ?? 24} h, keeping the newest ${settings?.backup_retention ?? 7}.`}
                {" "}Manual, uploaded and before-restore backups are kept until you delete them.
                Change the schedule in <Link to="/settings">Settings</Link>.
              </p>
              {data.backups.length === 0 ? (
                <p className="section-hint">No backups yet.</p>
              ) : (
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Created</th>
                      <th style={{ width: 130 }}>Type</th>
                      <th style={{ width: 100 }}>Size</th>
                      <th style={{ width: 250 }}></th>
                    </tr>
                  </thead>
                  <tbody>
                    {data.backups.map((b) => (
                      <tr key={b.name}>
                        <td title={b.name}>{new Date(b.created_at).toLocaleString()}</td>
                        <td><span className="pill gray">{KIND_LABEL[b.kind]}</span></td>
                        <td>{formatBytes(b.size)}</td>
                        <td>
                          <div className="queue-actions">
                            <button className="btn sm" onClick={() => void apiDownload(
                              `/system/database/backups/${encodeURIComponent(b.name)}`, b.name,
                            )}>Download</button>
                            <button className="btn sm" disabled={busy} onClick={() => setRestoring(b)}>Restore</button>
                            <button
                              className="btn sm danger"
                              disabled={busy || remove.isPending}
                              onClick={async () => { if (await confirm(`Delete backup ${b.name}?`)) remove.mutate(b.name); }}
                            >Delete</button>
                          </div>
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              )}
            </section>

            <section className="settings-section">
              <h3>Tables</h3>
              <table className="data-table">
                <thead><tr><th>Table</th><th style={{ width: 140 }}>Rows</th></tr></thead>
                <tbody>
                  {Object.entries(data.tables).map(([name, count]) => (
                    <tr key={name}><td>{name}</td><td>{count.toLocaleString()}</td></tr>
                  ))}
                </tbody>
              </table>
            </section>
          </>
        )}
      </div>
      {confirmDialog}
      {restoring && (
        <Modal title="Restore backup" onClose={() => setRestoring(null)}>
          <p>
            Replace the current database with the backup from{" "}
            <strong>{new Date(restoring.created_at).toLocaleString()}</strong>?
          </p>
          <p className="form-hint">
            The queue is paused, a "Before restore" backup of the current database is saved,
            then Mangarr restarts with the restored data. Everything changed since this backup
            (series added, chapters downloaded, settings) is rolled back. Files on disk are not
            touched. The queue stays paused after the restart; resume it on the Activity page.
          </p>
          <ErrorNotice error={restore.error} />
          <div className="modal-actions">
            <button className="btn" onClick={() => setRestoring(null)}>Cancel</button>
            <button className="btn danger" disabled={restore.isPending} onClick={() => restore.mutate(restoring.name)}>
              {restore.isPending ? "Restoring…" : "Restore and restart"}
            </button>
          </div>
        </Modal>
      )}
    </>
  );
}
