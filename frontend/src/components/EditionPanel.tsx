import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";

type Edition = {id:number; edition_key:string; volume:number; publisher:string; evidence_url:string; expected_chapters:string[]; state:string; inventory:{ready:boolean;reason:string;missing:string[]}};
export function EditionPanel({seriesId}:{seriesId:number}) {
  const [open,setOpen] = useState(false);
  const [key,setKey] = useState("");
  const [volume,setVolume] = useState("1");
  const [publisher,setPublisher] = useState("");
  const [url,setUrl] = useState("");
  const [numbers,setNumbers] = useState("");
  const [verified,setVerified] = useState(false);
  const [busy,setBusy] = useState(false);
  const [message,setMessage] = useState("");
  const client = useQueryClient();
  const queryKey = ["editions",seriesId];
  const query = useQuery({queryKey,queryFn:()=>api.get<Edition[]>(`/identity/editions/${seriesId}`)});
  async function save() {
    if (verified && !window.confirm("Confirm that the publisher evidence establishes this English edition and its complete chapter list?")) return;
    setBusy(true);setMessage("");
    try {
      await api.put(`/identity/editions/${seriesId}`,{edition_key:key,volume:Number(volume),publisher,evidence_url:url,expected_chapters:numbers.split(/[,\s]+/).filter(Boolean),verified});
      await client.invalidateQueries({queryKey});
      setMessage("Publication evidence saved.");
    } catch(e){setMessage(String(e));} finally {setBusy(false);}
  }
  async function compile(id:number) {
    if (!window.confirm("Export a separate volume archive? Original chapters will remain unchanged.")) return;
    setBusy(true);setMessage("");
    try {
      const result = await api.post<{path:string;pages:number}>(`/identity/editions/${seriesId}/${id}/compile`,{});
      setMessage(`Exported ${result.pages} pages to ${result.path}`);
    } catch(e){setMessage(String(e));} finally {setBusy(false);}
  }
  return <section className="card">
    <>
      {query.isLoading && <p>Checking saved editions…</p>}
      {query.data?.length === 0 && <p>No verified edition information is recorded. Chapter downloads can continue normally; official volume export is unavailable.</p>}
      <p>Confirm the series in System → Identity before recording publisher evidence. Export requires an administrator-configured directory.</p>
      {query.isError && <p role="alert">{String(query.error)}</p>}
      {query.data?.map(e=><div key={e.id}>
        <strong>{e.edition_key} · Volume {e.volume}</strong> — {e.state} · {e.inventory.reason}
        <p>{e.publisher} · Expected chapters: {e.expected_chapters.join(", ")}</p>
        {e.inventory.missing.length>0 && <p>Missing: {e.inventory.missing.join(", ")}</p>}
        <button className="btn" disabled={busy||!e.inventory.ready} onClick={()=>void compile(e.id)}>Export volume</button>
      </div>)}
    </>
    <button className="btn" aria-expanded={open} onClick={()=>setOpen(!open)}>{open?"Hide":"Show"} advanced publication evidence</button>
    {open && <>
      <div className="form-row"><label>Edition identifier</label><input value={key} onChange={e=>setKey(e.target.value)}/></div>
      <div className="form-row"><label>Volume</label><input type="number" min="1" value={volume} onChange={e=>setVolume(e.target.value)}/></div>
      <div className="form-row"><label>Publisher</label><input value={publisher} onChange={e=>setPublisher(e.target.value)}/></div>
      <div className="form-row"><label>Publisher evidence URL</label><input value={url} onChange={e=>setUrl(e.target.value)}/></div>
      <div className="form-row"><label>Expected chapters (comma separated)</label><input value={numbers} onChange={e=>setNumbers(e.target.value)}/></div>
      <label><input type="checkbox" checked={verified} onChange={e=>setVerified(e.target.checked)}/> I verified the complete English publication manifest</label>
      <button className="btn" disabled={busy||!key.trim()||!publisher.trim()||!url.trim()||!numbers.trim()} onClick={()=>void save()}>Save edition evidence</button>
    </>}
    {message && <p role="status">{message}</p>}
  </section>;
}
