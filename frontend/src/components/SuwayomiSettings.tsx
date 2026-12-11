// Fork: Settings → Suwayomi — connection, extensions, and which Suwayomi
// sources Mangarr uses. Plus the app-wide extension update banner.
import { useMemo, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { SettingsSection } from "./SettingsSection";
import type { Settings as SettingsType, SuwayomiExtension, SuwayomiSource, SuwayomiStatus, SuwayomiUpdates } from "../api/types";
import { ErrorNotice, Spinner, Toggle } from "./common";
import { Icon } from "./Icon";
import { SOURCE_LABELS } from "../sources";
import { useConfirm } from "./Confirm";

export function useSuwayomiLabels() {
  // merged into SOURCE_LABELS so every source list shows readable names
  const { data } = useQuery({
    queryKey: ["suwayomi-labels"],
    queryFn: () => api.get<Record<string, string>>("/suwayomi/labels"),
    staleTime: 60000,
  });
  if (data) Object.assign(SOURCE_LABELS, data);
  return data;
}

/** Address the browser should open for Suwayomi's own web UI. Uses the
 * "Suwayomi web address" setting when set; otherwise the connection URL, with
 * a docker service name or localhost swapped for the host Mangarr is opened on
 * (they run on the same machine, just different ports). */
export function suwayomiWebUrl(settings: SettingsType | undefined): string | null {
  if (!settings || settings.suwayomi_enabled !== "true") return null;
  const explicit = (settings.suwayomi_web_url ?? "").trim();
  if (explicit) return explicit;
  const raw = (settings.suwayomi_url ?? "").trim();
  if (!raw) return null;
  try {
    const u = new URL(raw);
    const host = u.hostname;
    const reachable = host.includes(".") || host.includes(":") || host.startsWith("[");
    if (!reachable || host === "localhost" || host.startsWith("127.")) u.hostname = window.location.hostname;
    return u.toString();
  } catch {
    return null;
  }
}

export function SuwayomiUpdateBanner() {
  const queryClient = useQueryClient();
  const [dismissed, setDismissed] = useState<string>("");
  const { data } = useQuery({
    queryKey: ["suwayomi-updates"],
    queryFn: () => api.get<SuwayomiUpdates>("/suwayomi/updates"),
    refetchInterval: 10 * 60 * 1000,
  });
  const apply = useMutation({
    mutationFn: () => api.post<SuwayomiUpdates>("/suwayomi/updates/apply"),
    onSuccess: (r) => queryClient.setQueryData(["suwayomi-updates"], r),
  });
  if (!data || data.count === 0) return null;
  const key = data.names.join("|");
  if (dismissed === key) return null;
  return (
    <div className="update-banner" role="status">
      <Icon name="download" />
      <span>
        <strong>{data.count} Suwayomi extension update{data.count === 1 ? "" : "s"} available:</strong>{" "}
        {data.names.slice(0, 6).join(", ")}{data.names.length > 6 ? ` and ${data.names.length - 6} more` : ""}
      </span>
      {apply.error && <span style={{ color: "var(--danger)" }}>{(apply.error as Error).message}</span>}
      <button className="btn primary sm" disabled={apply.isPending} onClick={() => apply.mutate()}>
        {apply.isPending ? "Updating…" : "Update all"}
      </button>
      <button className="btn sm" onClick={() => setDismissed(key)}>Later</button>
    </div>
  );
}

/** Connection fields live in the main Settings form (saved with Save Changes). */
export function SuwayomiSettings({
  form,
  setForm,
  savedEnabled,
  savedUrl,
}: {
  form: SettingsType;
  setForm: (f: SettingsType) => void;
  savedEnabled: boolean;
  savedUrl: string;
}) {
  const enabled = form.suwayomi_enabled === "true";
  const url = form.suwayomi_url ?? "";
  const test = useMutation({
    mutationFn: () => api.get<SuwayomiStatus>(`/suwayomi/status?url=${encodeURIComponent(url)}`),
  });
  return (
    <SettingsSection title="Suwayomi (extension sources)">
      <p className="section-hint">
        A headless Suwayomi server runs Tachiyomi/Mihon extensions. Each Suwayomi source you pick below
        becomes a Mangarr source in the priority list above, and downloads go through Suwayomi
        (with its FlareSolverr for Cloudflare sites).
      </p>
      <div className="form-row">
        <label>Use Suwayomi</label>
        <Toggle on={enabled} label="Use Suwayomi" onChange={(v) => setForm({ ...form, suwayomi_enabled: v ? "true" : "false" })} />
      </div>
      <div className="form-row">
        <label>Suwayomi URL</label>
        <input type="text" value={url} placeholder="http://192.168.1.250:4567"
          onChange={(e) => setForm({ ...form, suwayomi_url: e.target.value })} />
        <button className="btn" disabled={!url || test.isPending} onClick={() => test.mutate()}>
          {test.isPending ? "Testing…" : "Test"}
        </button>
      </div>
      <div className="form-row">
        <label>Web address (optional)</label>
        <input type="text" value={form.suwayomi_web_url ?? ""}
          placeholder={suwayomiWebUrl({ ...form, suwayomi_enabled: "true", suwayomi_web_url: "" }) ?? "http://192.168.1.250:4567"}
          onChange={(e) => setForm({ ...form, suwayomi_web_url: e.target.value })} />
      </div>
      <p className="section-hint">
        Opened by the <strong>Suwayomi</strong> link in the sidebar. Leave blank to use the URL above
        (a docker name like <code>suwayomi</code> is swapped for this server's address).
      </p>
      {test.data && (
        test.data.reachable
          ? <p className="section-hint" style={{ color: "var(--success)" }}>Connected: {test.data.version}</p>
          : <div className="error-banner">Not reachable: {test.data.error}</div>
      )}
      <ErrorNotice error={test.error} />
      {savedEnabled && savedUrl ? <SuwayomiManager /> : (
        <p className="section-hint">Turn it on, set the URL and click <strong>Save Changes</strong> to manage extensions and sources here.</p>
      )}
    </SettingsSection>
  );
}

function SuwayomiManager() {
  const [tab, setTab] = useState<"sources" | "extensions">("sources");
  return (
    <div className="suwa-manager">
      <div className="system-tabs" style={{ marginBottom: 12 }}>
        <button className={`btn${tab === "sources" ? " primary" : ""}`} onClick={() => setTab("sources")}>Sources Mangarr uses</button>
        <button className={`btn${tab === "extensions" ? " primary" : ""}`} onClick={() => setTab("extensions")}>Extensions</button>
      </div>
      {tab === "sources" ? <SourcesPicker /> : <Extensions />}
    </div>
  );
}

function SourcesPicker() {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState("");
  const [picked, setPicked] = useState<Set<string> | null>(null);
  const { data, isLoading, error } = useQuery({
    queryKey: ["suwayomi-sources"],
    queryFn: () => api.get<SuwayomiSource[]>("/suwayomi/sources"),
  });
  const current = useMemo(() => new Set((data ?? []).filter((s) => s.selected).map((s) => s.id)), [data]);
  const chosen = picked ?? current;
  const save = useMutation({
    mutationFn: () => api.put<SuwayomiSource[]>("/suwayomi/sources", { ids: [...chosen] }),
    onSuccess: (rows) => {
      queryClient.setQueryData(["suwayomi-sources"], rows);
      setPicked(null);
      // the source list, priorities and labels changed
      queryClient.invalidateQueries({ queryKey: ["settings"] });
      queryClient.invalidateQueries({ queryKey: ["suwayomi-labels"] });
    },
  });
  const changed = picked !== null && (picked.size !== current.size || [...picked].some((id) => !current.has(id)));
  const rows = (data ?? []).filter((s) => !filter || `${s.name} ${s.extension}`.toLowerCase().includes(filter.toLowerCase()));
  if (isLoading) return <Spinner />;
  return (
    <>
      <ErrorNotice error={error || save.error} />
      {data && data.length === 0 ? (
        <p className="section-hint">No sources yet: install extensions on the Extensions tab first.</p>
      ) : (
        <>
          <div className="log-filters">
            <input placeholder="Filter sources…" value={filter} onChange={(e) => setFilter(e.target.value)} />
            <span>{chosen.size} selected</span>
            <button className="btn primary" disabled={!changed || save.isPending} onClick={() => save.mutate()}>
              {save.isPending ? "Saving…" : "Save selection"}
            </button>
          </div>
          <div className="suwa-list">
            {rows.map((s) => (
              <label key={s.id} className="suwa-row">
                <input type="checkbox" checked={chosen.has(s.id)} onChange={(e) => {
                  const next = new Set(chosen);
                  if (e.target.checked) next.add(s.id); else next.delete(s.id);
                  setPicked(next);
                }} />
                <span>{s.name}</span>
                <span className="health-help">{s.lang.toUpperCase()}{s.extension && s.extension !== s.name ? ` · ${s.extension}` : ""}</span>
              </label>
            ))}
          </div>
          <p className="section-hint">
            Saved sources appear at the bottom of the source priority list above (labelled "· Suwayomi"),
            already enabled: move them where you want them and Save Changes. Series link to them the next
            time they refresh, or use a series' Search to link one now.
          </p>
        </>
      )}
    </>
  );
}

function Extensions() {
  const queryClient = useQueryClient();
  const [filter, setFilter] = useState("");
  const [lang, setLang] = useState("en");
  const [refresh, setRefresh] = useState(false);
  const [confirm, confirmDialog] = useConfirm();
  const { data, isLoading, error, isFetching } = useQuery({
    queryKey: ["suwayomi-extensions", lang, refresh],
    queryFn: () => api.get<SuwayomiExtension[]>(`/suwayomi/extensions?lang=${lang}&refresh=${refresh}`),
  });
  const act = useMutation({
    mutationFn: ({ pkg, action }: { pkg: string; action: string }) =>
      api.post<SuwayomiExtension[]>("/suwayomi/extensions", { pkg_names: [pkg], action }),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["suwayomi-extensions"] });
      queryClient.invalidateQueries({ queryKey: ["suwayomi-sources"] });
      queryClient.invalidateQueries({ queryKey: ["suwayomi-updates"] });
    },
  });
  const rows = (data ?? []).filter((e) => !filter || e.name.toLowerCase().includes(filter.toLowerCase()));
  return (
    <>
      {confirmDialog}
      <div className="log-filters">
        <input placeholder="Filter extensions…" value={filter} onChange={(e) => setFilter(e.target.value)} />
        <select value={lang} onChange={(e) => setLang(e.target.value)}>
          <option value="en">English + multi-language</option>
          <option value="">All languages</option>
        </select>
        <button className="btn" disabled={isFetching} onClick={() => { setRefresh(true); void queryClient.invalidateQueries({ queryKey: ["suwayomi-extensions"] }); }}>
          <Icon name="refresh" /> {isFetching ? "Loading…" : "Refresh from store"}
        </button>
      </div>
      <ErrorNotice error={error || act.error} />
      {isLoading ? <Spinner /> : rows.length === 0 ? (
        <p className="section-hint">
          No extensions listed. If this is a new Suwayomi, check that its EXTENSION_STORES setting has
          the extension store, then click Refresh from store.
        </p>
      ) : (
        <div className="suwa-list">
          {rows.map((e) => (
            <div key={e.pkg_name} className="suwa-row">
              {e.icon_url ? <img src={e.icon_url} alt="" width={24} height={24} /> : <span style={{ width: 24 }} />}
              <span>
                {e.name}
                {e.obsolete && <span className="pill red" style={{ marginLeft: 6 }}>obsolete</span>}
                {e.has_update && <span className="pill orange" style={{ marginLeft: 6 }}>update</span>}
              </span>
              <span className="health-help">{e.lang.toUpperCase()} · v{e.version}</span>
              <span className="suwa-actions">
                {e.installed && e.has_update && (
                  <button className="btn sm primary" disabled={act.isPending} onClick={() => act.mutate({ pkg: e.pkg_name, action: "update" })}>Update</button>
                )}
                {e.installed ? (
                  <button className="btn sm" disabled={act.isPending} onClick={async () => {
                    if (await confirm(`Uninstall ${e.name}? Series linked to its sources stop downloading from it.`, "Uninstall")) {
                      act.mutate({ pkg: e.pkg_name, action: "uninstall" });
                    }
                  }}>Uninstall</button>
                ) : (
                  <button className="btn sm" disabled={act.isPending} onClick={() => act.mutate({ pkg: e.pkg_name, action: "install" })}>Install</button>
                )}
              </span>
            </div>
          ))}
        </div>
      )}
    </>
  );
}
