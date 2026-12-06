import { useState } from "react";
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
  saved_decisions?: Record<string, string>;
  details?: Record<string, { id: number; title: string; native_title: string; authors: unknown; year: number; type: string }>;
};
type Preview = { items: Item[]; next_after_id: number | null };

export default function Identity() {
  const [items, setItems] = useState<Item[]>([]);
  const [next, setNext] = useState<number | null>(0);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState<Record<string, string>>({});
  async function review(item: Item, id: number, decision: string) {
    if (!window.confirm(`Record ${decision} for candidate ${id}? This does not change active sources.`)) return;
    setBusy(true);
    setError("");
    try {
      await api.post("/identity/review", { token: item.review_token, catalog_id: id, decision });
      setSaved(old => ({ ...old, [item.series_id + ":" + id]: decision }));
      setItems(old => old.map(i => i.series_id === item.series_id ? { ...i, review_token: undefined, saved_decisions: { ...i.saved_decisions, [id]: decision } } : i));
    } catch (e) {
      setError(e instanceof Error ? e.message : "Review failed");
    } finally { setBusy(false); }
  }
  async function load(after: number) {
    setBusy(true);
    setError("");
    try {
      const result = await api.post<Preview>("/identity/preview", { after_id: after, limit: 5 });
      if (after === 0) setSaved({});
      setItems(old => after === 0 ? result.items : [...old, ...result.items]);
      setNext(result.next_after_id);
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
    <button disabled={busy} onClick={() => void load(0)}>Start / restart preview</button>
    <button disabled={busy || next === null || next === 0}
      onClick={() => { if (next !== null) void load(next); }}>Check next five</button>
    {busy && <p role="status">Checking identities…</p>}
    {error && <p role="alert">{error}</p>}
    <p>{items.length} checked · {items.filter(i => i.state === "agree").length} agree ·
      {" "}{items.filter(i => i.state === "conflict").length} conflicts</p>
    <table>
      <thead><tr><th>Series</th><th>Kavita MangaBaka ID</th><th>Catalog IDs</th><th>Result</th></tr></thead>
      <tbody>{items.map(i => <tr key={i.series_id}>
        <td>{i.title}</td><td>{i.kavita_id ?? "—"}</td>
        <td>{i.catalog_ids.join(", ") || "—"}</td><td>{i.state}: {i.reason}
          {Object.entries(i.details ?? {}).map(([original, d]) => <div key={original}>
            <strong>{original} → {d.id}: {d.title}</strong>
            <div>{d.native_title} · {d.year ?? "Unknown year"} · {d.type}</div>
            <div>Authors: {JSON.stringify(d.authors ?? [])}</div>
            <div>Saved decision: {saved[i.series_id + ":" + d.id] ?? i.saved_decisions?.[d.id] ?? "Not reviewed"}</div>
            {i.review_token && <div>
              <button disabled={busy} onClick={() => void review(i, d.id, "approved")}>Approve candidate</button>
              <button disabled={busy} onClick={() => void review(i, d.id, "rejected")}>Reject candidate</button>
              
            </div>}
          </div>)}
        </td>
      </tr>)}</tbody>
    </table>
  </SystemPage>;
}
