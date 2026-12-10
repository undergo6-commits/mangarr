// Fork (catalog, Batch 3): the library-wide Catalog page. How far along the
// library is, the big steps in one go (each with a preview), and the series
// that still need you. Per-series questions stay in each series' Chapter
// sources; nothing here touches files on disk.
import { useMemo, useState } from "react";
import { Link } from "react-router-dom";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "../api/client";
import { ErrorNotice, Spinner, Toolbar } from "../components/common";
import { Icon } from "../components/Icon";

type State = "not_checked" | "insufficient" | "update_needed" | "needs_review" | "ready" | "error";

interface SeriesRow {
  id: number;
  title: string;
  controlled: boolean;
  leftovers: string[];
  owned: number;
  state: State;
  bulk_ok: boolean;
  reasons: string[];
  questions: number;
  put_off: number;
  kinds: Record<string, number>;
  agree: { count: number; chapters: number; sources: number } | null;
  split: { count: number; chapters: number } | null;
  whole: { key: string; count: number; chapters: number; sites: number; sentence: string;
    answers: { accept: string; reject: string } } | null;
  set_aside: number;
  downloadable: number;
  held_parts: number;
  identity: string;
  collected: string | null;
}

interface Job {
  running: boolean;
  kind: string;
  done: number;
  total: number;
  ok: number;
  skipped: { series_id: number; reason: string }[];
  skipped_count: number;
  error: string;
}

interface Overview {
  computing: boolean;
  computed_at: string | null;
  error: string;
  totals: {
    series: number;
    states: Partial<Record<State, number>>;
    managed: number;
    questions: number;
    put_off: number;
    ready_to_switch: number;
    agree_series: number;
    split_series: number;
    whole_series: number;
    set_aside: number;
    leftovers: number;
  };
  series: SeriesRow[];
  job: Job;
  collection: { running: boolean; done: number; total: number };
}

const STATE_LABEL: Record<State, string> = {
  ready: "Ready",
  needs_review: "Needs your decision",
  update_needed: "Needs a fresh check",
  not_checked: "Not checked yet",
  insufficient: "Not enough information",
  error: "Couldn't be read",
};

const JOB_LABEL: Record<string, string> = {
  agree: "Confirming chapters where the sites agree",
  split: "Matching chapters released in parts",
  control: "Letting the catalog decide",
  leftovers: "Stopping leftover chapters",
  files: "Checking files",
};

const KIND_LABEL: Record<string, string> = {
  agree: "sites agree",
  whole_or_part: "whole or part?",
  split: "chapters in parts",
  offset: "different numbering",
  combined: "combined releases",
  lonely: "only one site",
  unplaced: "couldn't place",
  reset: "numbering restarts",
};

type Step = "agree" | "split" | "control" | "leftovers" | null;

export default function Catalog() {
  const queryClient = useQueryClient();
  const { data, isLoading, error } = useQuery({
    queryKey: ["catalog-overview"],
    queryFn: () => api.get<Overview>("/catalog/overview"),
    refetchInterval: (query) =>
      query.state.data?.computing || query.state.data?.job.running || query.state.data?.collection.running
        ? 3000 : 60000,
  });
  const refresh = useMutation({
    mutationFn: () => api.post<Overview>("/catalog/overview/refresh"),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["catalog-overview"] }),
  });
  const bulk = useMutation({
    mutationFn: (p: { kind: string; items: unknown[] }) => api.post<Job>("/catalog/bulk", p),
    onSuccess: () => {
      setStep(null);
      queryClient.invalidateQueries({ queryKey: ["catalog-overview"] });
    },
  });
  const [answering, setAnswering] = useState<number | null>(null);
  // answered questions disappear at once (by series and wording), even if
  // the list on screen is a moment behind; a new question for the series shows
  const [answered, setAnswered] = useState<Set<string>>(new Set());
  const [answerErrors, setAnswerErrors] = useState<Record<number, string>>({});
  const answer = useMutation({
    mutationFn: async (p: { row: SeriesRow; choice: "accept" | "reject" | "later" }) => {
      setAnswering(p.row.id);
      const q = p.row.whole!;
      if (p.choice === "later") {
        await api.post(`/catalog/series/${p.row.id}/defer`, { key: q.key, deferred: true });
      } else {
        await api.post(`/catalog/series/${p.row.id}/review`,
          { key: q.key, accept: p.choice === "accept", expected_count: q.count });
      }
      setAnswered((prev) => new Set(prev).add(`${p.row.id}|${q.sentence}`));
      return api.post<SeriesRow>(`/catalog/overview/series/${p.row.id}`);
    },
    onSuccess: (_data, p) => setAnswerErrors((prev) => {
      const next = { ...prev };
      delete next[p.row.id];
      return next;
    }),
    onError: (err, p) => setAnswerErrors((prev) => ({
      ...prev, [p.row.id]: err instanceof Error ? err.message : "Couldn't save the answer",
    })),
    onSettled: () => {
      setAnswering(null);
      queryClient.invalidateQueries({ queryKey: ["catalog-overview"] });
    },
  });
  const [wholeShown, setWholeShown] = useState(20);
  const [wholeOpen, setWholeOpen] = useState(false);
  const [step, setStep] = useState<Step>(null);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [filter, setFilter] = useState<State | "managed" | "all">("needs_review");
  const [shown, setShown] = useState(100);

  const rows = data?.series ?? [];
  const candidates = useMemo(() => ({
    agree: rows.filter((r) => r.agree),
    split: rows.filter((r) => r.split),
    control: rows.filter((r) => r.bulk_ok && !r.controlled),
    leftovers: rows.filter((r) => r.leftovers.length > 0),
  }), [rows]);

  function open(next: Step) {
    setStep(next);
    if (next === "agree") {
      // preselected: two or more sites agree (one site "agreeing" with itself proves nothing)
      setPicked(new Set(candidates.agree.filter((r) => (r.agree?.sources ?? 0) >= 2).map((r) => r.id)));
    } else if (next) {
      setPicked(new Set(candidates[next].map((r) => r.id)));
    }
  }
  function toggle(id: number) {
    const next = new Set(picked);
    if (next.has(id)) next.delete(id); else next.add(id);
    setPicked(next);
  }
  function apply() {
    if (step === "agree") {
      bulk.mutate({ kind: "agree", items: candidates.agree.filter((r) => picked.has(r.id))
        .map((r) => ({ series_id: r.id, expected: r.agree!.count })) });
    } else if (step === "split") {
      bulk.mutate({ kind: "split", items: candidates.split.filter((r) => picked.has(r.id))
        .map((r) => ({ series_id: r.id, expected: r.split!.count })) });
    } else if (step) {
      bulk.mutate({ kind: step, items: candidates[step].filter((r) => picked.has(r.id)).map((r) => r.id) });
    }
  }

  const list = rows
    .filter((r) => filter === "all" || (filter === "managed" ? r.controlled : r.state === filter))
    .sort((a, b) => b.questions - a.questions || a.title.localeCompare(b.title));
  const t = data?.totals;
  const wholeRows = rows.filter((r) => r.whole && !answered.has(`${r.id}|${r.whole.sentence}`))
    .sort((a, b) => a.title.localeCompare(b.title));
  const job = data?.job;
  const busy = bulk.isPending || !!job?.running;
  // parts are no longer proposed (your sites don't split chapters): these two
  // steps only show up if a library still has something for them
  const showSplit = candidates.split.length > 0;
  const showWhole = wholeRows.length > 0;
  const nControl = 2 + Number(showSplit) + Number(showWhole);

  return (
    <>
      <Toolbar title="Catalog">
        <button className="btn" disabled={refresh.isPending || data?.computing} onClick={() => refresh.mutate()}>
          <Icon name="refresh" /> {data?.computing ? "Checking…" : "Check again"}
        </button>
      </Toolbar>
      <div className="content">
        <ErrorNotice error={error || refresh.error || bulk.error} />
        <p className="section-hint" style={{ marginTop: 0 }}>
          The catalog compares what every site lists, so Mangarr downloads the right chapter even when sites
          number them differently. This page shows how far along your library is and does the big steps in one
          go. Nothing here changes files on disk, and every step can be undone per series in its Chapter sources.
        </p>
        {data?.error && <div className="error-banner">{data.error}</div>}
        {isLoading || !data ? <Spinner /> : !data.computed_at ? (
          <p>Checking every series for the first time; this takes a minute or two…</p>
        ) : (
          <>
            <div className="stat-tiles">
              <div><span>Series</span><strong>{t!.series.toLocaleString()}</strong>
                <small>{data.computing ? "updating…" : `checked ${new Date(data.computed_at).toLocaleTimeString()}`}</small></div>
              <div><span>Ready</span><strong>{(t!.states.ready ?? 0).toLocaleString()}</strong>
                <small>{t!.managed.toLocaleString()} managed by the catalog</small></div>
              <div><span>Need your decision</span><strong>{(t!.states.needs_review ?? 0).toLocaleString()}</strong>
                <small>{t!.questions.toLocaleString()} questions{t!.put_off ? ` · ${t!.put_off} put off` : ""}
                  {t!.set_aside ? ` · ${t!.set_aside.toLocaleString()} unclear parts set aside` : ""}</small></div>
              <div><span>Not checked / not enough info</span>
                <strong>{((t!.states.not_checked ?? 0) + (t!.states.update_needed ?? 0) + (t!.states.insufficient ?? 0)).toLocaleString()}</strong>
                <small>run Analyze in Settings → Catalog</small></div>
            </div>

            {job && (job.running || job.total > 0) && (
              <div className="scan-banner">
                <strong>{JOB_LABEL[job.kind] ?? job.kind}: </strong>
                {job.running ? `${job.done} of ${job.total} series…` : `done: ${job.ok} of ${job.total} series.`}
                {job.skipped_count > 0 && (
                  <details style={{ marginTop: 4 }}>
                    <summary>{job.skipped_count} skipped</summary>
                    {job.skipped.map((s) => (
                      <div key={s.series_id} className="section-hint">
                        <Link to={`/series/${s.series_id}?sources`}>
                          {rows.find((r) => r.id === s.series_id)?.title ?? `Series ${s.series_id}`}</Link>: {s.reason}
                      </div>
                    ))}
                  </details>
                )}
                {job.error && <div>{job.error}</div>}
              </div>
            )}

            <section className="settings-section">
              <h3>Big steps</h3>
              <StepRow
                n={1} title="Confirm chapters where the sites agree"
                text={`${candidates.agree.length} series have chapters that the sites list the same way. Confirming
                  them lets downloads use those sites. Only what the preview shows is confirmed; anything that
                  changed meanwhile is skipped.`}
                count={candidates.agree.length} busy={busy} active={step === "agree"}
                onPreview={() => open(step === "agree" ? null : "agree")} />
              {showSplit && <StepRow
                n={2} title="Match chapters released in parts"
                text={`${candidates.split.length} series have sites that release some chapters in parts (like
                  12.1, 12.2). Matching them makes each part count toward its chapter. Mangarr still prefers a
                  whole copy when one exists; parts whose numbering doesn't say which part they are are set
                  aside when the chapter is available whole.`}
                count={candidates.split.length} busy={busy} active={step === "split"}
                onPreview={() => open(step === "split" ? null : "split")} />}
              {showWhole && <StepRow
                n={2 + Number(showSplit)} title="Whole chapter or only part 1?"
                text={`${wholeRows.length} series have sites that list a chapter as one release while other sites
                  release it in parts. Only you can tell if the single copy is the whole chapter. "Not sure" puts
                  a series off without deciding anything.`}
                count={wholeRows.length} busy={false} active={wholeOpen}
                label={wholeOpen ? "Close" : `Answer (${wholeRows.length})`}
                onPreview={() => setWholeOpen(!wholeOpen)} />}
              {showWhole && wholeOpen && (
                <div className="settings-section" style={{ marginTop: 8, maxHeight: 480, overflow: "auto" }}>
                  {wholeRows.slice(0, wholeShown).map((r) => (
                    <div key={r.id} style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap",
                      padding: "6px 0", borderTop: "1px solid var(--border)" }}>
                      <span style={{ flex: "1 1 420px" }}>
                        <Link to={`/series/${r.id}?sources`}>{r.title}</Link>: {r.whole!.sentence}
                      </span>
                      <span style={{ display: "flex", gap: 6, flexWrap: "wrap" }}>
                        <button className="btn primary" disabled={answer.isPending}
                          onClick={() => answer.mutate({ row: r, choice: "accept" })}>{r.whole!.answers.accept}</button>
                        <button className="btn" disabled={answer.isPending}
                          onClick={() => answer.mutate({ row: r, choice: "reject" })}>{r.whole!.answers.reject}</button>
                        <button className="btn" disabled={answer.isPending}
                          onClick={() => answer.mutate({ row: r, choice: "later" })}>Not sure — decide later</button>
                        {answering === r.id && <span className="section-hint">saving…</span>}
                      </span>
                      {answerErrors[r.id] && (
                        <div className="error-banner" style={{ flexBasis: "100%" }}>
                          {answerErrors[r.id]}. Open the series to answer it there, or click "Check again" at the top.
                        </div>
                      )}
                    </div>
                  ))}
                  {wholeRows.length > wholeShown && (
                    <button className="btn" onClick={() => setWholeShown(wholeShown + 20)}>
                      Show more ({wholeRows.length - wholeShown} left)</button>
                  )}
                </div>
              )}
              <StepRow
                n={nControl} title="Let the catalog decide for ready series"
                text={`${candidates.control.length} series are fully ready: nothing open, nothing held. Their downloads will follow the confirmed chapters only. "Go back to Mangarr's
                  rules" in a series undoes it; nothing downloaded is touched.`}
                count={candidates.control.length} busy={busy} active={step === "control"}
                onPreview={() => open(step === "control" ? null : "control")} />
              <StepRow
                n={nControl + 1} title="Stop wanting leftover chapters"
                text={`${t!.leftovers} wanted chapters in ${candidates.leftovers.length} catalog-managed series
                  aren't listed by any site (usually old numbering like 1.1), so they will never download. They
                  are excluded, not deleted, and can be included again on the series page. Chapters a site lists
                  but that aren't confirmed yet are never included here.`}
                count={candidates.leftovers.length} busy={busy} active={step === "leftovers"}
                onPreview={() => open(step === "leftovers" ? null : "leftovers")} />

              {step && (
                <div className="settings-section" style={{ marginTop: 8 }}>
                  <div style={{ display: "flex", gap: 8, alignItems: "center", flexWrap: "wrap", marginBottom: 8 }}>
                    <strong>Preview: {picked.size} of {candidates[step].length} series picked</strong>
                    <button className="btn" onClick={() => setPicked(new Set(candidates[step].map((r) => r.id)))}>Pick all</button>
                    <button className="btn" onClick={() => setPicked(new Set())}>Pick none</button>
                    <button className="btn primary" disabled={busy || picked.size === 0} onClick={apply}>
                      {step === "agree" ? `Confirm for ${picked.size} series`
                        : step === "split" ? `Match parts for ${picked.size} series`
                        : step === "control" ? `Let the catalog decide for ${picked.size} series`
                        : `Stop wanting leftovers in ${picked.size} series`}
                    </button>
                    <button className="btn" onClick={() => setStep(null)}>Cancel</button>
                  </div>
                  {step === "agree" && (
                    <p className="section-hint">Series where only one site answered aren't picked: one site agreeing
                      with itself proves nothing. Check those in the series first.</p>
                  )}
                  <div style={{ maxHeight: 420, overflow: "auto" }}>
                    <table className="data-table">
                      <thead><tr>
                        <th style={{ width: 36 }} />
                        <th>Series</th>
                        {step === "agree" && <><th style={{ width: 100 }}>Chapters</th><th style={{ width: 80 }}>Sites</th></>}
                        {step === "split" && <th style={{ width: 160 }}>Chapters in parts</th>}
                        {step === "control" && <th style={{ width: 160 }}>Can download</th>}
                        {step === "leftovers" && <th>Chapters it stops wanting</th>}
                      </tr></thead>
                      <tbody>
                        {candidates[step].map((r) => (
                          <tr key={r.id}>
                            <td><input type="checkbox" checked={picked.has(r.id)} onChange={() => toggle(r.id)} /></td>
                            <td><Link to={`/series/${r.id}?sources`}>{r.title}</Link></td>
                            {step === "agree" && <><td>{r.agree!.chapters}</td><td>{r.agree!.sources}</td></>}
                            {step === "split" && <td>{r.split!.chapters}</td>}
                            {step === "control" && <td>{r.downloadable} chapters</td>}
                            {step === "leftovers" && <td>{r.leftovers.slice(0, 12).join(", ")}{r.leftovers.length > 12 ? "…" : ""}</td>}
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </div>
              )}
            </section>

            <FilesSection busy={busy} />
            <ShadowSection />

            <section className="settings-section">
              <h3>Series</h3>
              <div className="status-chips" style={{ marginBottom: 8 }}>
                {(["needs_review", "ready", "managed", "update_needed", "not_checked", "insufficient", "all"] as const).map((f) => {
                  const count = f === "all" ? rows.length : f === "managed" ? t!.managed : (t!.states[f] ?? 0);
                  if (!count && f !== filter) return null;
                  return (
                    <button key={f} className={`btn${filter === f ? " primary" : ""}`}
                      onClick={() => { setFilter(f); setShown(100); }}>
                      {f === "all" ? "All" : f === "managed" ? "Managed by the catalog" : STATE_LABEL[f]} ({count})
                    </button>
                  );
                })}
              </div>
              <table className="data-table">
                <thead><tr>
                  <th>Series</th>
                  <th style={{ width: 170 }}>Status</th>
                  <th style={{ width: 90 }}>Questions</th>
                  <th>What's open</th>
                </tr></thead>
                <tbody>
                  {list.slice(0, shown).map((r) => (
                    <tr key={r.id}>
                      <td><Link to={`/series/${r.id}?sources`}>{r.title}</Link></td>
                      <td>{STATE_LABEL[r.state] ?? r.state}{r.controlled && <span className="pill gray" style={{ marginLeft: 6 }}>managed</span>}</td>
                      <td>{r.questions || ""}{r.put_off ? <span className="section-hint"> +{r.put_off} put off</span> : null}</td>
                      <td className="section-hint">
                        {Object.entries(r.kinds).map(([k, n]) => `${KIND_LABEL[k] ?? k}${n > 1 ? ` ×${n}` : ""}`).join(" · ")
                          || r.reasons.join(" ")}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
              {list.length > shown && (
                <button className="btn" style={{ marginTop: 8 }} onClick={() => setShown(shown + 200)}>
                  Show more ({list.length - shown} left)
                </button>
              )}
              {list.length === 0 && <p className="section-hint">No series here.</p>}
            </section>
          </>
        )}
      </div>
    </>
  );
}

function StepRow({ n, title, text, count, busy, active, onPreview, label }: {
  n: number; title: string; text: string; count: number; busy: boolean; active: boolean; onPreview: () => void;
  label?: string;
}) {
  return (
    <div style={{ display: "flex", gap: 12, alignItems: "center", flexWrap: "wrap", padding: "8px 0",
      borderTop: "1px solid var(--border)" }}>
      <span style={{ flex: "1 1 420px" }}>
        <strong>{n}. {title}</strong>
        <br /><span className="section-hint">{text}</span>
      </span>
      <button className={`btn${active ? " primary" : ""}`} disabled={busy || count === 0} onClick={onPreview}>
        {label ?? (active ? "Close preview" : count === 0 ? "Nothing to do" : `Preview (${count})`)}
      </button>
    </div>
  );
}

interface ShadowItem {
  series: string; site: string; release: string; chapter: string; rule: string; why: string;
  first_seen: string; status: "waiting" | "agreed" | "contradicted"; you_said: string | null;
}

const RULE_LABEL: Record<string, string> = {
  agree: "Sites agree",
  next: "Next chapter on a trusted site",
  offset: "Different numbering",
};

// Batch 4: automatic checking in shadow mode. Shows what the rules would
// confirm and how that compares with your own decisions; changes nothing.
function ShadowSection() {
  const { data } = useQuery({
    queryKey: ["catalog-shadow"],
    queryFn: () => api.get<{
      rules: Record<string, { waiting: number; agreed: number; contradicted: number }>;
      recent: ShadowItem[]; contradicted: ShadowItem[]; since: string | null;
    }>("/catalog/shadow"),
    refetchInterval: 120000,
  });
  const [show, setShow] = useState<"recent" | "contradicted" | null>(null);
  const queryClient = useQueryClient();
  const auto = useQuery({
    queryKey: ["catalog-auto"],
    queryFn: () => api.get<{ series_id: number | null; title: string; count: number }[]>("/catalog/auto"),
    refetchInterval: 120000,
  });
  const leaveOut = useMutation({
    mutationFn: (id: number) => api.post(`/catalog/series/${id}/auto/leave-out`),
    onSuccess: () => queryClient.invalidateQueries({ queryKey: ["catalog-auto"] }),
  });
  if (!data) return null;
  const rules = Object.entries(data.rules);
  const items = show === "contradicted" ? data.contradicted : show === "recent" ? data.recent : [];
  return (
    <section className="settings-section">
      <h3>Automatic checking</h3>
      {(auto.data?.length ?? 0) > 0 && (
        <details style={{ marginBottom: 8 }}>
          <summary>Confirmed automatically: {auto.data!.reduce((n, a) => n + a.count, 0).toLocaleString()} releases
            in {auto.data!.length} series</summary>
          <table className="data-table"><tbody>
            {auto.data!.slice(0, 200).map((a, i) => (
              <tr key={a.series_id ?? `x${i}`}>
                <td>{a.series_id ? <Link to={`/series/${a.series_id}?sources`}>{a.title}</Link> : a.title}</td>
                <td style={{ width: 90 }}>{a.count}</td>
                <td style={{ width: 120 }}>{a.series_id && (
                  <button className="btn" disabled={leaveOut.isPending} title="Undo them and stop confirming automatically here"
                    onClick={() => leaveOut.mutate(a.series_id!)}>Leave out</button>)}</td>
              </tr>
            ))}
          </tbody></table>
        </details>
      )}
      <p className="section-hint">
        Mangarr is trying out rules that would confirm reliable chapter matches without asking you. For now they
        only take notes: nothing is confirmed and downloads don't change. When you decide one of these yourself,
        it's scored. A rule goes live only after you've seen it agree with you.
        {data.since && ` Watching since ${new Date(data.since).toLocaleDateString()}.`}
      </p>
      {rules.length === 0 ? <p className="section-hint">Nothing noted yet; it fills as sources are checked.</p> : (
        <table className="data-table">
          <thead><tr><th>Rule</th><th style={{ width: 140 }}>Would confirm</th>
            <th style={{ width: 140 }}>Agreed with you</th><th style={{ width: 140 }}>Disagreed</th></tr></thead>
          <tbody>
            {rules.map(([rule, n]) => (
              <tr key={rule}>
                <td>{RULE_LABEL[rule] ?? rule}</td>
                <td>{n.waiting.toLocaleString()}</td>
                <td>{n.agreed.toLocaleString()}</td>
                <td>{n.contradicted ? <b>{n.contradicted.toLocaleString()}</b> : 0}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
      <div style={{ display: "flex", gap: 8, marginTop: 8 }}>
        <button className={`btn${show === "recent" ? " primary" : ""}`} onClick={() => setShow(show === "recent" ? null : "recent")}>
          Latest notes</button>
        {data.contradicted.length > 0 && (
          <button className={`btn${show === "contradicted" ? " primary" : ""}`}
            onClick={() => setShow(show === "contradicted" ? null : "contradicted")}>
            Where it disagreed ({data.contradicted.length})</button>
        )}
      </div>
      {items.length > 0 && (
        <div style={{ maxHeight: 360, overflow: "auto", marginTop: 8 }}>
          <table className="data-table">
            <thead><tr><th>Series</th><th>Site's copy</th><th style={{ width: 80 }}>Chapter</th>
              <th>Why</th><th style={{ width: 120 }}>Status</th></tr></thead>
            <tbody>
              {items.map((it, i) => (
                <tr key={i}>
                  <td>{it.series}</td>
                  <td>{it.site}: {it.release}</td>
                  <td>{it.chapter}</td>
                  <td className="section-hint">{it.why}</td>
                  <td>{it.status === "waiting" ? "not decided yet" : it.status === "agreed" ? "you agreed"
                    : `you said ${it.you_said}`}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  );
}

interface FileItem {
  chapter_id: number; series_id: number; series: string; number: number; file: string;
  v: "disagree" | "part" | "combined"; labels: string[]; how: string;
}

interface FileReport {
  files: number; verified: number; unchecked: number; no_evidence: number; flagged: number;
  items: FileItem[]; more: number;
}

const HOW_LABEL: Record<string, string> = {
  download: "the release it was downloaded from",
  "file name": "the folder's site lists this file name",
  "site numbering": "the folder's site numbers it that way",
  title: "its title",
};

// Catalog file check: files linked to catalog chapters by number alone, checked against
// real evidence of which chapter they are. Only reports; changes no file.
function FilesSection({ busy }: { busy: boolean }) {
  const queryClient = useQueryClient();
  const { data } = useQuery({
    queryKey: ["catalog-files"],
    queryFn: () => api.get<FileReport>("/catalog/files"),
    refetchInterval: busy ? 5000 : 120000,
  });
  const start = useMutation({
    mutationFn: (p: { scope: string; recheck: boolean }) => api.post("/catalog/files/check", p),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ["catalog-overview"] });
      queryClient.invalidateQueries({ queryKey: ["catalog-files"] });
    },
  });
  const [show, setShow] = useState(false);
  if (!data) return null;
  const describe = (it: FileItem) => {
    const ch = it.labels.join(", ");
    if (it.v === "part") return `only part of chapter ${ch}`;
    if (it.v === "combined") return `chapters ${ch} together`;
    return `chapter ${ch}`;
  };
  return (
    <section className="settings-section">
      <h3>Files on disk</h3>
      <p className="section-hint">
        When a series was switched over, its files were matched to chapters by the number in their name. That is
        wrong when a file came from a site that numbers differently. Checking looks for real evidence: the release
        Mangarr downloaded it from, the site the folder came from, or a chapter title. A bare number never counts.
        Checking only collects evidence: nothing is confirmed, and no file is moved, renamed or downloaded.
      </p>
      <div className="stat-tiles">
        <div><span>Files</span><strong>{data.files.toLocaleString()}</strong><small>linked to the catalog</small></div>
        <div><span>Evidence matches</span><strong>{data.verified.toLocaleString()}</strong><small>not confirmed yet</small></div>
        <div><span>Don't match</span><strong>{data.flagged.toLocaleString()}</strong><small>evidence says another chapter</small></div>
        <div><span>Number only</span><strong>{(data.unchecked + data.no_evidence).toLocaleString()}</strong>
          <small>{data.no_evidence.toLocaleString()} checked, no evidence · {data.unchecked.toLocaleString()} not checked</small></div>
      </div>
      <ErrorNotice error={start.error} />
      <div style={{ display: "flex", gap: 8, marginTop: 8, flexWrap: "wrap" }}>
        <button className="btn primary" disabled={busy || start.isPending}
          onClick={() => start.mutate({ scope: "managed", recheck: false })}>
          Check files of managed series</button>
        <button className="btn" disabled={busy || start.isPending}
          onClick={() => start.mutate({ scope: "linked", recheck: true })}>
          Check every linked series again</button>
        {data.flagged > 0 && (
          <button className={`btn${show ? " primary" : ""}`} onClick={() => setShow(!show)}>
            Files that don't match ({data.flagged.toLocaleString()})</button>
        )}
      </div>
      {show && data.items.length > 0 && (
        <div style={{ maxHeight: 420, overflow: "auto", marginTop: 8 }}>
          <table className="data-table">
            <thead><tr><th>Series</th><th style={{ width: 90 }}>Linked as</th><th>File</th>
              <th>Evidence says</th><th>Because of</th></tr></thead>
            <tbody>
              {data.items.map((it) => (
                <tr key={it.chapter_id}>
                  <td><Link to={`/series/${it.series_id}?sources`}>{it.series}</Link></td>
                  <td>{it.number}</td>
                  <td className="section-hint">{it.file}</td>
                  <td>{describe(it)}</td>
                  <td className="section-hint">{HOW_LABEL[it.how] ?? it.how}</td>
                </tr>
              ))}
            </tbody>
          </table>
          {data.more > 0 && <p className="section-hint">…and {data.more.toLocaleString()} more.</p>}
        </div>
      )}
    </section>
  );
}
