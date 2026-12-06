import { useState, useRef, useEffect } from "react";
import { api } from "../api/client";
import { SystemPage } from "./System";

type Item = {
  series_id: number;
  title: string;
  cached_kavita_series_id: number | null;
  mangaupdates_id: number | null;
  kavita_id: number | null;
  catalog_ids: number[];
  state: string;
  reason: string;
  review_token?: string;
  historical?: boolean;
  bulk_eligible?: boolean;
  folder_verified?: boolean;
  lookup_path?: string;
  discovered_kavita_series_id?: number;
  saved_decisions?: Record<string, string>;
  details?: Record<string, { id: number; title: string; native_title: string; authors: unknown; year: number; type: string }>;
};
type Preview = { items: Item[]; next_after_id: number | null };

const buttonStyle = {padding:"8px 12px",border:"1px solid #414650",borderRadius:5,background:"#292e38",color:"inherit",marginRight:4};

export default function Identity() {
  const stop = useRef(false);
  const [parentPaths, setParentPaths] = useState(() => localStorage.getItem("identity-parent-paths") ?? "{}");
  const [filter, setFilter] = useState("unreviewed");
  const [restored] = useState<Preview>(() => {
    try {
      const value = JSON.parse(sessionStorage.getItem("identity-preview-v1") ?? "null");
      if (value && Array.isArray(value.items)) return value;
    } catch { /* unavailable storage */ }
    return {items: [], next_after_id: 0};
  });
  const [items, setItems] = useState<Item[]>(restored.items);
  const [next, setNext] = useState<number | null>(restored.next_after_id);
  useEffect(() => {
    try {
      sessionStorage.setItem("identity-preview-v1", JSON.stringify({
        items: items.map(({review_token, ...item}) => ({...item, review_token: undefined, folder_verified: false, historical: true})),
        next_after_id: next
      }));
    } catch { /* storage quota or disabled */ }
  }, [items, next]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState<Record<string, string>>({});
  async function review(item: Item, id: number, decision: string, activate = false) {
    if (!window.confirm(`Record ${decision} for candidate ${id}${activate ? " and confirm canonical identity" : ""}? Existing source links are unchanged.`)) return;
    setBusy(true);
    setError("");
    try {
      await api.post("/identity/review", { token: item.review_token, catalog_id: id, decision, activate });
      setSaved(old => ({ ...old, [item.series_id + ":" + id]: decision }));
      setItems(old => old.map(i => i.series_id === item.series_id ? { ...i, review_token: undefined, saved_decisions: { ...i.saved_decisions, [id]: decision } } : i));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Review failed");
    } finally { setBusy(false); }
  }
  const eligible = items.filter(i => i.bulk_eligible && i.review_token && !i.historical && !Object.keys(i.saved_decisions ?? {}).length);
  async function approveVerified() {
    if (!window.confirm(`Approve ${eligible.length} verified agreements? Previously reviewed identities and conflicts are excluded.`)) return;
    setBusy(true);
    setError("");
    let count = 0;
    try {
      for (const item of eligible) {
        const id = item.catalog_ids[0];
        await api.post("/identity/review", {token:item.review_token, catalog_id:id, decision:"approved", bulk:true});
        count++;
        setItems(old => old.map(i => i.series_id === item.series_id ? {...i, review_token:undefined, bulk_eligible:false, saved_decisions:{[id]:"approved"}} : i));
      }
    } catch (e) {
      setError(`Saved ${count} approvals before stopping: ${e instanceof Error ? e.message : "Review failed"}`);
    } finally { setBusy(false); }
  }
  async function restoreHistory() {
    setBusy(true);
    setError("");
    try {
      let cursor = 0;
      const restoredItems: Item[] = [];
      for (;;) {
        const rows = await api.get<{series_id:number; title:string; evidence:Item}[]>(`/identity/history?after_id=${cursor}`);
        for (const row of rows) restoredItems.push({...row.evidence,title:row.title,historical:true,review_token:undefined,bulk_eligible:false,folder_verified:false});
        if (rows.length < 100) break;
        cursor = rows[rows.length-1].series_id;
      }
      setItems(restoredItems);
      setNext(restoredItems.length ? restoredItems[restoredItems.length-1].series_id : 0);
      setFilter("all");
    } catch(e) { setError(e instanceof Error ? e.message : "History unavailable"); }
    finally {setBusy(false);}
  }
  async function load(after: number, continuous = false) {
    setBusy(true);
    setError("");
    try {
      const mappings = JSON.parse(parentPaths) as Record<string, string>;
      if (!mappings || typeof mappings !== "object" || Array.isArray(mappings) || Object.values(mappings).some(v => typeof v !== "string")) throw new Error("Enter a JSON object mapping Linux parent paths to Kavita paths");
      localStorage.setItem("identity-parent-paths", parentPaths);
      stop.current = false;
      let cursor: number | null = after;
      let batches = 0;
      do {
        const result: Preview = await api.post<Preview>("/identity/preview", { after_id: cursor, limit: 5, parent_paths: mappings });
        const first = cursor === 0;
        if (first) setSaved({});
        setItems(old => first ? result.items : [...old, ...result.items]);
        setNext(result.next_after_id);
        cursor = result.next_after_id;
        batches++;
      } while (continuous && !stop.current && cursor !== null && batches < 4);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Preview failed");
    } finally {
      setBusy(false);
    }
  }
  return <SystemPage>
    <h1>Identity reconciliation</h1>
    <p>Read-only preview of cached Kavita relationships against MangaBaka via MangaUpdates.
      Agreement is evidence, not confirmation of the local files. Review decisions are saved separately; active identities are not changed.</p>
    <p>Metadata: <a href="https://mangabaka.org/about/data-license" target="_blank" rel="noreferrer">MangaBaka (CC BY-NC-SA 4.0)</a>. Resolved IDs may differ from original IDs. Personal/noncommercial use only unless separately licensed.</p>
    <div style={{marginTop:16}}>
      <label htmlFor="identity-paths">Parent folder mappings (JSON)</label>
      <p>Map a Linux parent directory to the corresponding Kavita directory. Existing explicit root mappings take precedence.</p>
      <textarea id="identity-paths" style={{...buttonStyle,width:"100%",maxWidth:650,minHeight:85}} value={parentPaths} disabled={busy} onChange={e => setParentPaths(e.target.value)} />
    </div>
    <div style={{display:"flex", gap:12, margin:"16px 0", flexWrap:"wrap"}}>
    <button style={buttonStyle} disabled={busy} onClick={() => void restoreHistory()}>Load saved history</button>
    <button style={buttonStyle} disabled={busy} onClick={() => void load(0)}>Start / restart preview</button>
    <button style={buttonStyle} disabled={busy || next === null || next === 0}
      onClick={() => { if (next !== null) void load(next); }}>Check next five</button>
    <button style={buttonStyle} disabled={busy || next === null} onClick={() => void load(next ?? 0, true)}>Check up to 20</button>
    <button style={buttonStyle} disabled={!busy} onClick={() => {stop.current = true;}}>Stop after batch</button>
    <button style={buttonStyle} disabled={busy || !eligible.length} onClick={() => void approveVerified()}>Approve verified ({eligible.length})</button>
    <select style={buttonStyle} value={filter} onChange={e => setFilter(e.target.value)}>{["all","agree","conflict","ambiguous","unavailable","reviewed","unreviewed"].map(f => <option key={f}>{f}</option>)}</select>
    </div>
    {busy && <p role="status">Checking identities…</p>}
    {error && <p role="alert">{error}</p>}
    {items.some(i => i.historical) && <p>Restored historical results from this browser tab. Restart preview to refresh evidence and enable review.</p>}
    <p>{items.length} checked · {items.filter(i => i.state === "agree").length} agree ·
      {" "}{items.filter(i => i.state === "conflict").length} conflicts · {items.filter(i => i.folder_verified).length} folder verified</p>
    <table style={{width:"100%", borderCollapse:"collapse", marginTop:16}}>
      <thead><tr><th>Series</th><th>Kavita MangaBaka ID</th><th>Catalog IDs</th><th>Result</th></tr></thead>
      <tbody>{items.filter(i => filter === "all" || filter === i.state || (filter === "reviewed" && Object.keys(i.saved_decisions ?? {}).length > 0) || (filter === "unreviewed" && !Object.keys(i.saved_decisions ?? {}).length)).map(i => <tr key={i.series_id} style={{borderTop:"1px solid #414650", verticalAlign:"top"}}>
        <td style={{padding:12,width:"30%"}}>{i.title}<div style={{opacity:0.7}}>Kavita series: {i.discovered_kavita_series_id ?? "Not found"} · {i.historical ? "Historical result" : i.folder_verified ? "Folder verified" : "Folder unverified"}</div>{i.lookup_path && <div style={{overflowWrap:"anywhere",opacity:0.7}}>{i.lookup_path}</div>}</td><td>{i.kavita_id ?? "—"}</td>
        <td>{i.catalog_ids.join(", ") || "—"}</td><td style={{padding:12}}><strong style={{color:i.state === "agree" ? "#79c99a" : i.state === "conflict" ? "#ff8585" : "inherit"}}>{i.state}</strong>: {Object.values(i.saved_decisions ?? {}).includes("approved") ? "Approval recorded" : i.reason}
          {Object.entries(i.details ?? {}).map(([original, d]) => <div key={original} style={{padding:12,marginTop:8,border:"1px solid #414650",borderRadius:6}}> 
            <strong>{original} → {d.id}: {d.title}</strong>
            <div>{d.native_title} · {d.year ?? "Unknown year"} · {d.type}</div>
            <div>Authors: {JSON.stringify(d.authors ?? [])}</div>
            <div>Saved decision: {saved[i.series_id + ":" + d.id] ?? i.saved_decisions?.[d.id] ?? "Not reviewed"}</div>
            {i.review_token && <div>
              <button style={buttonStyle} disabled={busy} onClick={() => void review(i, d.id, "approved")}>Approve candidate</button>
              {i.folder_verified && <button style={buttonStyle} disabled={busy} onClick={() => void review(i, d.id, "approved", true)}>Confirm canonical identity</button>}
              <button style={buttonStyle} disabled={busy} onClick={() => void review(i, d.id, "rejected")}>Reject candidate</button>
              
            </div>}
          </div>)}
        </td>
      </tr>)}</tbody>
    </table>
  </SystemPage>;
}
