import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";

type SourceReview = {
  series_id: number;
  canonical_titles: string[];
  identity_state?: "confirmed" | "stale" | "approved_not_active" | "unconfirmed";
  catalog_id?: number | null;
  approved_catalog_ids?: number[];
  links: {source:string; external_id:string; title:string; state:string}[];
};
const labels: Record<string,string> = {
  duplicate: "Duplicate provider assignment",
  unverified: "Catalog title evidence unavailable",
  title_agrees: "Title agrees (not verified)",
  review_required: "Review required",
};
export function SourceReviewPanel({seriesId}:{seriesId:number}) {
  const [open,setOpen] = useState(false);
  const [source,setSource] = useState("");
  const [offset,setOffset] = useState(0);
  const [selected,setSelected] = useState("");
  const [numbers,setNumbers] = useState("");
  const [message,setMessage] = useState("");
  const [busy,setBusy] = useState(false);
  const client = useQueryClient();
  const releases = useQuery({
    queryKey:["provider-releases",seriesId,source,offset], enabled:open && !!source,
    queryFn:()=>api.get<{source_series_id:string;items:{release_id:string;provider_number:string;title:string;language:string;group:string;state:string;canonical_numbers:string[]}[];next_offset:number|null}>(`/identity/provider-releases/${seriesId}?source_name=${encodeURIComponent(source)}&offset=${offset}`),
    staleTime:60000, retry:false,
  });
  const mappings = useQuery({
    queryKey:["release-mappings",seriesId],enabled:open,
    queryFn:()=>api.get<{id:number;source_name:string;provider_number:string;canonical_numbers:string[];state:string;current:boolean}[]>(`/identity/release-mappings/${seriesId}`),
  });
  async function saveMapping() {
    const release = releases.data?.items.find(r=>r.release_id===selected);
    if (!release || !releases.data || !window.confirm("Approve this release mapping as reviewed evidence? Conflicting mappings may block automatic downloads.")) return;
    setBusy(true);setMessage("");
    try {
      await api.put(`/identity/release-mappings/${seriesId}`,{
        source_name:source,source_series_id:releases.data.source_series_id,
        release_id:release.release_id,provider_number:release.provider_number,
        canonical_numbers:numbers.split(/[,\\s]+/).filter(Boolean),
      });
      await client.invalidateQueries({queryKey:["release-mappings",seriesId]});
      setMessage("Mapping saved.");
    } catch(e){setMessage(String(e));} finally {setBusy(false);}
  }
  const query = useQuery({
    queryKey:["source-review",seriesId],
    queryFn:()=>api.get<SourceReview>(`/identity/source-review/${seriesId}`),
  });
  return <section className="card">
    <h3>Linked download sources</h3>
    <>
      <p>Local evidence only. No source links are changed by this review.</p>
      <button className="btn" disabled={query.isFetching} onClick={()=>void query.refetch()}>Refresh evidence</button>
      {query.isFetching && <p>Checking stored links…</p>}
      {query.isError && <p role="alert">{String(query.error)}</p>}
      {query.data && <>
        <div className="scan-banner">
          <strong>{query.data.identity_state === "confirmed" ? "Identity confirmed" :
            query.data.identity_state === "approved_not_active" ? "Match approved — activation needed" :
            query.data.identity_state === "stale" ? "Identity needs revalidation" : "Identity not confirmed"}</strong>
          <p>{query.data.identity_state === "confirmed" ? "An active catalog identity is assigned to this series." :
            query.data.identity_state === "approved_not_active" ? "A catalog match was approved. Open System → Identity, check this series again and activate the verified match." :
            "Use System → Identity to compare catalog matches before confirming this series."}</p>
        </div>
        {!query.data.canonical_titles.length && <p>Confirm canonical identity before assessing title agreement.</p>}
        {!query.data.links.length && <p>No linked sources.</p>}
        <table className="data-table"><thead><tr><th>Source</th><th>Provider title</th><th>Assessment</th></tr></thead>
          <tbody>{query.data.links.map(link=><tr key={link.source}>
            <td title={link.source}>{link.source.startsWith("suwa-") ? "Suwayomi" : link.source}</td><td>{link.title || "Unknown title"}</td>
            <td>{labels[link.state] || link.state}</td>
          </tr>)}</tbody>
        </table>
      </>}
    </>
    <button className="btn" aria-expanded={open} onClick={()=>setOpen(!open)}>{open?"Hide":"Show"} advanced chapter mapping</button>
    {open && <>
      <h3>Chapter release mapping</h3>
      <p>Review provider numbering against local chapters. Conflicting reviewed mappings can block automatic downloads. Renumbered downloads are not supported yet.</p>
      <select disabled={busy} value={source} onChange={e=>{setSource(e.target.value);setOffset(0);setSelected("");setNumbers("");}}>
        <option value="">Select a linked provider</option>
        {query.data?.links.map(l=><option key={l.source} value={l.source}>{l.source}</option>)}
      </select>
      {releases.isFetching && <p>Loading provider releases…</p>}
      {releases.isError && <p role="alert">{String(releases.error)}</p>}
      {releases.data && <>
        <select disabled={busy} value={selected} onChange={e=>{setSelected(e.target.value);setNumbers(releases.data.items.find(r=>r.release_id===e.target.value)?.canonical_numbers.join(", ")||"");}}>
          <option value="">Select release</option>
          {releases.data.items.map(r=><option key={r.release_id} value={r.release_id}>{r.provider_number} · {r.title} · {r.language} · {r.group} · {r.state}</option>)}
        </select>
        <button className="btn" disabled={busy||offset===0} onClick={()=>{setOffset(Math.max(0,offset-100));setSelected("");}}>Previous</button>
        <button className="btn" disabled={busy||releases.data.next_offset===null} onClick={()=>{setOffset(releases.data.next_offset!);setSelected("");}}>Next</button>
        <label>Canonical chapter numbers <input disabled={busy} value={numbers} onChange={e=>setNumbers(e.target.value)}/></label>
        <button className="btn" disabled={busy||!selected||!numbers.trim()} onClick={()=>void saveMapping()}>Approve mapping</button>
      </>}
      {message && <p role="status">{message}</p>}
      {mappings.isError && <p role="alert">{String(mappings.error)}</p>}
      <h4>Saved mappings (first 100)</h4>
      {mappings.data?.map(m=><p key={m.id}>{m.source_name}: {m.provider_number} → {m.canonical_numbers.join(", ")} · {m.current?m.state:"Stale"}</p>)}
    </>}
  </section>;
}
