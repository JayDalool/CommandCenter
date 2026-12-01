// CC-100: a ticket's acceptance criteria, requirements, size and due date on its HQ page, and the editor for them.
// It saves through the existing criteria work op (POST /api/tasks/{key}/work/criteria); ccd stays the only enforcer
// and the checks here are a convenience in front of it: they stop a save that ccd would refuse and say why.
// Priority is not here: the pane's own Priority select already changes it (it needs no Developer Unlock).
import { useEffect, useRef, useState } from "react";
import { app } from "../store/app";
import { ApiError } from "../api/client";
import { developer } from "../api/developer";
import { devOr, useDevActive } from "../components/DevMode";
import { useWork, works } from "./useWork";
import type { Criterion, TicketDetail, TicketSize, TicketWork } from "../api/types";

const MAX_CRITERIA = 20;      // ccd's flow.MAX_CRITERIA and MAX_REQUIREMENTS
const MAX_REQUIREMENTS = 20;
const SIZES: TicketSize[] = ["small", "standard", "risky"];
const CLOSED = ["DONE", "CANCELLED", "DENIED"];
const STATE_WORD = { open: "Not checked", pass: "Passed", fail: "Failed" } as const;

interface Row { k: number; id: string | null; text: string }
let seq = 0;
const rowOf = (id: string | null, text: string): Row => ({ k: ++seq, id, text });

// ccd reads and writes due dates as days in America/Winnipeg (pipeline.DUE_TZ), so "today" and the shown date are too:
// the browser's own zone would call a due date past or not at the wrong hour (CC-100).
const TZ = "America/Winnipeg";
const dayOf = (d: Date) => d.toLocaleDateString("en-CA", { timeZone: TZ });
const localDay = (at: number | null | undefined) => (at ? dayOf(new Date(at * 1000)) : "");
const today = () => dayOf(new Date());
/** What a criteria list says, for comparing two copies of it. */
const sig = (c: { id: string | null; text: string }[]) => JSON.stringify(c.map((x) => [x.id, x.text]));
const same = (a: unknown[], b: unknown[]) => a.length === b.length && a.every((x, i) => x === b[i]);

/** ccd's rule for "past investigation" (pipeline.define: not INBOX/PROPOSED, not a plan still in investigation). */
const early = (status: string, stage: string | null | undefined) =>
  status === "INBOX" || status === "PROPOSED" || (status === "RESEARCHING" && stage === "investigate");

const PAST_LINE = "This ticket is past investigation. Only you change its scope now, with Developer Unlock. Nothing was saved.";
const LOWER_LINE = "Lowering a risky ticket needs Developer Unlock. Nothing was saved.";

export function ScopeEditor({ t }: { t: TicketDetail }) {
  const [work, setWork] = useWork(t.key);
  const unlocked = useDevActive();
  const [editing, setEditing] = useState(false);
  const [rows, setRows] = useState<Row[]>([]);
  const [reqs, setReqs] = useState<Row[]>([]);
  const [size, setSize] = useState<TicketSize | "">("");
  const [due, setDue] = useState("");
  const [note, setNote] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // CC-100: ccd refused the save because a field moved since this draft started; the draft stays, and Jay may reload.
  const [stale, setStale] = useState(false);
  // CC-100: the ticket the draft was made for. The pane reuses this component when Jay moves to another ticket, and a
  // draft once went to the wrong ticket; the mount is keyed by ticket and every send names this key and re-checks it.
  const draftKey = useRef(t.key);
  // The values the draft was opened on: changes are measured against these, never against the live copy, which a
  // refresh can replace while Jay types (an untouched field would then count as his change and overwrite the other
  // update). A save that finds the live copy different from this for a field he changed refuses instead.
  const base = useRef<{ crit: Criterion[]; reqs: string[]; size: string; due: string } | null>(null);
  // One number per draft; an Unlock callback only runs for the draft and the attempt that queued it. DevMode keeps
  // every queued callback and runs them all, so older attempts, a closed draft or another ticket become no-ops.
  const draftId = useRef(0);
  const queued = useRef<object | null>(null);
  const sending = useRef(false);
  const editBtn = useRef<HTMLButtonElement>(null);
  const focusRow = useRef<number | null>(null);
  const refocus = useRef(false);
  const focusSave = useRef(false);
  const saveBtn = useRef<HTMLButtonElement>(null);
  const inputs = useRef(new Map<number, HTMLInputElement>());

  useEffect(() => {
    if (focusRow.current != null) { inputs.current.get(focusRow.current)?.focus(); focusRow.current = null; }
    if (focusSave.current) { saveBtn.current?.focus(); focusSave.current = false; }
  });
  useEffect(() => () => { draftId.current++; queued.current = null; }, []);
  useEffect(() => { if (!editing && refocus.current) { refocus.current = false; editBtn.current?.focus(); } }, [editing]);

  if (!work || CLOSED.includes(work.status)) return null;
  const crit: Criterion[] = work.criteria ?? [];
  const wReqs = work.requirements ?? [];
  const isEarly = early(work.status, work.flow?.stage);
  const dueNow = localDay(t.dueAt);

  const openWith = (w: TicketWork, dueDay: string, keepFocus = false) => {
    const c = w.criteria ?? [], r = w.requirements ?? [];
    const first = c.map((x) => rowOf(x.id, x.text));
    // CC-100 (c5): the Reload button unmounts when the draft restarts; without this focus falls to the page body and
    // Esc no longer reaches the editor. The first field (or Save, with no criteria) takes it.
    if (keepFocus) { if (first.length) focusRow.current = first[0].k; else focusSave.current = true; }
    setRows(first);
    setReqs(r.map((x) => rowOf(null, x)));
    setSize(w.size ?? "");
    setDue(dueDay);
    setNote(null);
    setStale(false);
    draftKey.current = t.key;
    base.current = { crit: c.map((x) => ({ ...x })), reqs: [...r], size: w.size ?? "", due: dueDay };
    draftId.current++;
    queued.current = null;
    setEditing(true);
  };
  const open = () => openWith(work, dueNow);
  /** Throw the draft away and start again from what ccd stores now (after a save was refused as stale). */
  const reload = async () => {
    const key = draftKey.current;
    if (busy || key !== t.key) return;
    // CC-100: the answer belongs to this draft only, as on the save path. Cancel, Esc, a newer draft or
    // a second Reload (whichever answers first reopens, which bumps draftId) invalidate it, and a late answer then neither reopens the editor, nor moves focus, nor
    // replaces what is on screen.
    const id = draftId.current;
    try {
      const [tk, wk] = await Promise.all([app.api.task(key), app.api.taskWork(key)]);
      if (key !== draftKey.current || id !== draftId.current) return;
      setWork(wk);
      openWith(wk, localDay(tk.dueAt), true);
    } catch {
      if (id === draftId.current) setNote("Could not reload the ticket. Your draft is still here.");
    }
  };
  const close = () => { refocus.current = true; draftId.current++; queued.current = null; setEditing(false); setNote(null); };

  // Small only exists before investigation (ccd 409s past intake); a ticket already small keeps its own option.
  const sizes = SIZES.filter((s) => s !== "small" || work.status === "INBOX" || work.status === "PROPOSED" || work.size === "small");

  const addRow = (list: Row[], set: (r: Row[]) => void, max: number) => {
    if (list.length >= max) return;
    const r = rowOf(null, "");
    set([...list, r]);
    focusRow.current = r.k;
  };

  /** The changed fields in this draft, against the values it was opened on. */
  const diff = () => {
    const b = base.current!;
    const kept = rows.map((r) => ({ ...r, text: r.text.trim() })).filter((r) => r.text);
    const newReqs = reqs.map((r) => r.text.trim()).filter(Boolean);
    const body: Record<string, unknown> = {};
    const criteriaChanged = sig(kept) !== sig(b.crit);
    // A new row is sent as {new:true}: a bare text is read by ccd as "the criterion with these words", which would give
    // a removed passed criterion its id and Passed state back.
    if (criteriaChanged) body.criteria = kept.map((r) => (r.id ? { id: r.id, text: r.text } : { new: true, text: r.text }));
    if (!same(newReqs, b.reqs)) body.requirements = newReqs;
    if (size && size !== b.size) body.size = size;
    if (due && due !== b.due) body.due = due;     // an empty date means unchanged: ccd takes a date or nothing
    return { body, kept, criteriaChanged };
  };
  /** The live copy differs from the draft's opening values in a field this draft changes. */
  const conflicting = (body: Record<string, unknown>, fresh?: { work: TicketWork; dueAt: number | null }) => {
    const b = base.current!;
    const live = fresh ? fresh.work : works.get()[draftKey.current];
    if (!live || live === "missing") return false;
    return ("criteria" in body && sig(live.criteria ?? []) !== sig(b.crit))
      || ("requirements" in body && !same(live.requirements ?? [], b.reqs))
      || ("size" in body && (live.size ?? "") !== b.size)
      // The due date is on the ticket, not the work record: compare the latest ticket's day (Winnipeg) with the opening one.
      || ("due" in body && localDay(fresh ? fresh.dueAt : app.store.get().details[draftKey.current]?.dueAt) !== b.due);
  };

  const save = () => {
    const { body, kept, criteriaChanged } = diff();
    if (!kept.length && work.size) { setNote("A ticket keeps at least one acceptance criterion."); return; }
    // Only a date Jay changed is checked: an overdue ticket keeps its date, and saving criteria must not need it fixed.
    if ("due" in body && String(body.due) < today()) { setNote("The due date cannot be in the past."); return; }
    if (!Object.keys(body).length) { close(); return; }
    if (conflicting(body)) { setNote("This ticket changed while you were editing. Nothing was saved. Cancel, then edit it again."); return; }

    const sizeChanged = "size" in body;
    const touchesScope = criteriaChanged || "requirements" in body || sizeChanged;
    const lowersRisky = sizeChanged && work.size === "risky" && size !== "risky";
    const needsUnlock = (touchesScope && !isEarly) || lowersRisky;
    // Nothing is sent without Unlock; once Jay unlocks, the same save runs again, once.
    if (needsUnlock && !developer.get().active) {
      setNote(lowersRisky && isEarly ? LOWER_LINE : PAST_LINE);
      const token = {}, id = draftId.current;
      queued.current = token;       // a newer attempt replaces this one; the older callback then does nothing
      devOr(() => { if (queued.current !== token || draftId.current !== id) return; queued.current = null; void send(body, id, true); });
      return;
    }
    void send(body, draftId.current);
  };

  const send = async (body: Record<string, unknown>, id: number, recheck = false) => {
    const key = draftKey.current;
    if (id !== draftId.current || sending.current) return;
    if (key !== t.key) { setNote("This draft was made for another ticket and was not sent."); return; }
    const changed = "This ticket changed while you were editing. Nothing was saved. Cancel, then edit it again.";
    sending.current = true;
    setBusy(true);
    setStale(false);
    try {
      // After Unlock the page's copy can be minutes old (the CLI may have changed the ticket meanwhile), so the check
      // runs on a fresh read of the ticket and its work record, never on the cache.
      let fresh: { work: TicketWork; dueAt: number | null } | undefined;
      if (recheck) {
        try {
          const [tk, wk] = await Promise.all([app.api.task(key), app.api.taskWork(key)]);
          fresh = { work: wk, dueAt: tk.dueAt };
        } catch { setNote("Could not re-check the ticket before saving. Nothing was saved."); return; }
        if (id !== draftId.current) return;
      }
      if (conflicting(body, fresh)) { setNote(changed); return; }
      // CC-100: the values this draft started from, for each field it changes, so ccd can refuse the save inside its
      // own write when one of them moved after the check above. Always the draft's own, never a fresh read: a resume
      // after Unlock must not re-base onto an edit made in between.
      const b = base.current!;
      const sentBase: Record<string, unknown> = {};
      if ("criteria" in body) sentBase.criteria = b.crit.map((c) => ({ id: c.id, text: c.text }));
      if ("requirements" in body) sentBase.requirements = b.reqs;
      if ("size" in body) sentBase.size = b.size;
      if ("due" in body) sentBase.due = b.due;
      const next = await app.api.workOp(key, "criteria", { ...body, base: sentBase });
      setWork(next);
      app.toast(`${key}: scope saved`);
      close();
    } catch (e) {
      // ccd writes nothing on a refusal, and Jay's edits stay in the form so he can retry or copy them.
      const m = e instanceof Error ? e.message : String(e);
      if (e instanceof ApiError && e.status === 409 && m.includes("since your draft")) { setStale(true); setNote(m); }
      else setNote(e instanceof ApiError && e.status === 403 && m.startsWith("Developer Unlock") ? PAST_LINE : `${m}. Nothing was saved.`);
    } finally { sending.current = false; setBusy(false); }
  };

  if (!editing) {
    return <section aria-label="Acceptance criteria" className="td-crit">
      <div className="td-sec-title">Acceptance criteria <button type="button" ref={editBtn} className="btn is-quiet is-sm" onClick={open}>Edit</button></div>
      {crit.length ? <ol className="td-crit-list" aria-label="Criteria">{crit.map((c) => <li key={c.id}>
        <span className="mono-xs muted">{c.id}</span><span className="td-crit-text">{c.text}</span>
        <span className={`mono-xs ${c.state === "pass" ? "ok-t" : c.state === "fail" ? "bad-t" : "faint"}`}>{STATE_WORD[c.state]}</span></li>)}</ol>
        : <p className="muted">No acceptance criteria yet.</p>}
      {wReqs.length > 0 && <><div className="td-sec-title" style={{ marginTop: 10 }}>Requirements</div>
        <ul className="td-crit-list is-plain">{wReqs.map((r, i) => <li key={i}><span className="td-crit-text">{r}</span></li>)}</ul></>}
      <div className="mono-xs muted" style={{ marginTop: 8 }}>Size {work.size ?? "not set"} · Due {dueNow || "not set"}</div>
    </section>;
  }

  const rowInputs = (list: Row[], set: (r: Row[]) => void, max: number, label: (r: Row, i: number) => string, len: number) =>
    list.map((r, i) => <div className="td-crit-row" key={r.k}>
      {r.id && <span className="mono-xs muted td-crit-id">{r.id}</span>}
      <input className="input grow" value={r.text} maxLength={len} aria-label={label(r, i)}
        ref={(el) => { if (el) inputs.current.set(r.k, el); else inputs.current.delete(r.k); }}
        onChange={(e) => set(list.map((x) => (x.k === r.k ? { ...x, text: e.target.value } : x)))}
        onKeyDown={(e) => {
          if (e.key === "Enter" && !e.ctrlKey && !e.metaKey) {      // Enter walks to the next row, or adds one at the end
            e.preventDefault();
            const nxt = list[i + 1];
            if (nxt) inputs.current.get(nxt.k)?.focus(); else addRow(list, set, max);
          }
        }} />
      <button type="button" className="btn is-sm" aria-label={`Remove ${label(r, i)}`}
        onClick={() => set(list.filter((x) => x.k !== r.k))}>Remove</button>
    </div>);

  return <section aria-label="Acceptance criteria" className="td-crit">
    <div className="td-sec-title">Acceptance criteria</div>
    <form className="stack" style={{ gap: 8 }} noValidate data-scope-editing=""
      onSubmit={(e) => { e.preventDefault(); if (!busy) save(); }}
      onKeyDown={(e) => {
        if (e.key === "Escape") { e.stopPropagation(); close(); }
        if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) { e.preventDefault(); (e.currentTarget as HTMLFormElement).requestSubmit(); }
      }}>
      {rowInputs(rows, setRows, MAX_CRITERIA, (r, i) => (r.id ? `Criterion ${r.id}` : `New criterion ${i + 1}`), 300)}
      <div><button type="button" className="btn is-sm" disabled={rows.length >= MAX_CRITERIA}
        onClick={() => addRow(rows, setRows, MAX_CRITERIA)}>Add criterion</button>
        <span className="muted mono-xs" style={{ marginLeft: 8 }}>{rows.length} of {MAX_CRITERIA}</span></div>
      <div className="muted mono-xs">Changing a criterion's text marks it Not checked again.</div>

      <div className="td-sec-title" style={{ marginTop: 6 }}>Requirements</div>
      {rowInputs(reqs, setReqs, MAX_REQUIREMENTS, (_r, i) => `Requirement ${i + 1}`, 500)}
      <div><button type="button" className="btn is-sm" disabled={reqs.length >= MAX_REQUIREMENTS}
        onClick={() => addRow(reqs, setReqs, MAX_REQUIREMENTS)}>Add requirement</button></div>

      <div className="td-crit-pair">
        <label className="stack" style={{ gap: 2 }}><span className="mono-xs muted">Size</span>
          <select className="select" value={size} aria-label="Size" onChange={(e) => setSize(e.target.value as TicketSize)}>
            {!size && <option value="">Not set</option>}
            {sizes.map((s) => <option key={s} value={s}>{s}</option>)}</select></label>
        <label className="stack" style={{ gap: 2 }}><span className="mono-xs muted">Due date</span>
          <input className="input" type="date" value={due} min={today()} aria-label="Due date" onChange={(e) => setDue(e.target.value)} />
          {!due && <span className="mono-xs muted">{dueNow ? `Left empty: the due date stays ${dueNow}.` : "Left empty: no due date is set."}</span>}</label>
      </div>

      {note && <div role="status" className="td-crit-note">{note}</div>}
      <div className="row" style={{ flexWrap: "wrap" }}>
        <button type="submit" ref={saveBtn} className="btn is-primary is-sm" disabled={busy}>Save</button>
        <button type="button" className="btn is-sm" onClick={close}>Cancel</button>
        {stale && <button type="button" className="btn is-sm" disabled={busy} onClick={() => void reload()}>Reload stored values</button>}
        {note && !unlocked && !stale && <button type="button" className="btn is-jay is-sm" onClick={() => { if (devOr(save)) save(); }}>Developer Unlock</button>}
        <span className="muted mono-xs">Ctrl+Enter save · Esc cancel</span>
      </div>
    </form>
  </section>;
}
