import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { api } from "../api/client";

type SourceReview = {
  series_id: number;
  canonical_titles: string[];
  links: {source:string; external_id:string; title:string; state:string}[];
};
const labels: Record<string,string> = {
  duplicate: "Duplicate provider assignment",
  unverified: "Insufficient evidence",
  title_agrees: "Title agrees (not verified)",
  review_required: "Review required",
};
export function SourceReviewPanel({seriesId}:{seriesId:number}) {
  const [open,setOpen] = useState(false);
  const query = useQuery({
    queryKey:["source-review",seriesId], enabled:open,
    queryFn:()=>api.get<SourceReview>(`/identity/source-review/${seriesId}`),
  });
  return <section className="card">
    <button className="btn" onClick={()=>setOpen(!open)}>{open?"Hide":"Show"} source identity review</button>
    {open && <>
      <p>Local evidence only. No source links are changed by this review.</p>
      <button className="btn" disabled={query.isFetching} onClick={()=>void query.refetch()}>Refresh evidence</button>
      {query.isFetching && <p>Checking stored links…</p>}
      {query.isError && <p role="alert">{String(query.error)}</p>}
      {query.data && <>
        {!query.data.canonical_titles.length && <p>Confirm canonical identity before assessing title agreement.</p>}
        {!query.data.links.length && <p>No linked sources.</p>}
        <table><thead><tr><th>Source</th><th>Stored title / ID</th><th>Assessment</th></tr></thead>
          <tbody>{query.data.links.map(link=><tr key={link.source}>
            <td>{link.source}</td><td>{link.title || "Unknown title"}<div>{link.external_id}</div></td>
            <td>{labels[link.state] || link.state}</td>
          </tr>)}</tbody>
        </table>
      </>}
    </>}
  </section>;
}
