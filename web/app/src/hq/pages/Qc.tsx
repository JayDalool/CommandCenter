// QC (CC-122): one card per feature shipped to live, newest release first. Jay passes a card, or fails it with a note
// of up to 500 characters; a fail goes once to the project's lead. Both writes need Developer Unlock (ccd checks it
// too). The cards come from GET /api/qc/cards; the steps come from docs/jay/UI_TESTS.md on the server.
import { useEffect, useState } from "react";
import "./qc.css";
import { app } from "../../store/app";
import { ApiError } from "../../api/client";
import type { QcCard, QcState } from "../../api/types";
import { devOr, unlockDialogOpen, useDevActive } from "../../components/DevMode";
import { Icon } from "../frame/icons";
import { Pill, cx, plural } from "./ui";

export const QC_NOTE_MAX = 500;

/** Characters left for a fail note (never negative: the Send button is off past the limit). */
export function noteLeft(note: string): number {
  return QC_NOTE_MAX - note.length;
}

/** A fail needs a note, and the note must fit. Pass needs nothing. */
export function canFail(note: string): boolean {
  return note.trim().length > 0 && noteLeft(note) >= 0;
}

/** The short status words on a card. */
export function cardState(c: QcCard): { label: string; tone: string } {
  if (c.closed) return { label: "Passed", tone: "ok" };
  if (c.result === "fail") return { label: "Failed, sent to lead", tone: "warn" };
  return { label: "Open", tone: "info" };
}

/** Cards as the server gives them (already newest first), with one card's pass or fail on screen at a time. */
export function QcCards({ cards, active, decide }: {
  cards: QcCard[]; active: boolean;
  decide: (key: string, result: "pass" | "fail", note: string) => void;
}) {
  const [failing, setFailing] = useState<string | null>(null);
  const [note, setNote] = useState("");
  if (cards.length === 0) return <p className="hq-note">Nothing shipped to live yet.</p>;
  return (
    <ul className="qc-list" aria-label="QC cards">
      {cards.map((c) => {
        const st = cardState(c);
        const open = !c.closed;
        return (
          <li key={c.key} className={cx("qc-card", c.closed && "qc-card--closed")} data-key={c.key}>
            <header className="qc-card__head">
              <a className="hq-link" href={c.link || `#/tasks/${c.key}`}>{c.key}</a>
              <span className="qc-card__title">{c.title}</span>
              <Pill tone={st.tone}>{st.label}</Pill>
            </header>
            <p className="qc-card__meta">
              {c.version ? `Release ${c.version}` : "Release unknown"}
              {c.shippedAt ? ` · ${c.shippedAt}` : ""}
              {" · "}{c.evidence.userCheck}
            </p>
            {c.steps && <p className="qc-card__steps">{c.steps}</p>}
            {c.expected && c.expected !== "See the steps." && <p className="qc-card__expected">{c.expected}</p>}
            {c.note && <p className="qc-card__note">Feedback: {c.note}</p>}
            {open && (
              <div className="qc-card__actions">
                <button type="button" className="hq-btn" onClick={() => decide(c.key, "pass", "")}>Pass</button>
                <button type="button" className="hq-btn" disabled={c.result === "fail"}
                  onClick={() => { setFailing(c.key); setNote(""); }}>Fail…</button>
                {!active && <span className="hq-note">Needs Developer Unlock. <button type="button" className="hq-link" onClick={unlockDialogOpen}>Unlock…</button></span>}
              </div>
            )}
            {open && failing === c.key && (
              <form className="qc-card__fail" onSubmit={(e) => { e.preventDefault(); if (canFail(note)) decide(c.key, "fail", note.trim()); }}>
                <label className="hq-label" htmlFor={`qc-note-${c.key}`}>What is wrong</label>
                <textarea id={`qc-note-${c.key}`} className="hq-input" value={note} onChange={(e) => setNote(e.target.value)} rows={3} />
                <span className={cx("qc-card__count", noteLeft(note) < 0 && "qc-card__count--over")}>
                  {noteLeft(note)} characters left
                </span>
                <div className="qc-card__actions">
                  <button type="submit" className="hq-btn" disabled={!canFail(note)}>Send to lead</button>
                  <button type="button" className="hq-link" onClick={() => setFailing(null)}>Cancel</button>
                </div>
              </form>
            )}
          </li>
        );
      })}
    </ul>
  );
}

/** The QC page: the cards, refreshed every minute; a write shows the server's answer, or its refusal. */
export function Qc() {
  const active = useDevActive();
  const [state, setState] = useState<QcState | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const load = () => app.api.qcCards().then((d) => { setState(d); setError(null); })
    .catch((e) => setError(e instanceof ApiError ? e.message : "ccd did not answer"));
  useEffect(() => {
    load();
    const t = window.setInterval(load, 60_000);
    return () => window.clearInterval(t);
  }, []);
  const decide = (key: string, result: "pass" | "fail", note: string) => {
    if (!devOr(() => decide(key, result, note))) return;
    app.api.qcDecide(key, result, note)
      .then((r) => { setMessage(result === "fail" ? `${key} failed. Lead: ${r.lead ?? "not reported"}` : `${key} passed.`); load(); })
      .catch((e) => setMessage(e instanceof ApiError ? e.message : `${key}: not recorded`));
  };
  const cards = state?.cards ?? [];
  const open = cards.filter((c) => !c.closed).length;
  return (
    <section className="hq-page qc-page" aria-labelledby="qc-title">
      <h1 id="qc-title" className="hq-title"><Icon name="check" size={18} /> QC</h1>
      <p className="hq-note">
        {state ? `${plural(open, "card")} to check, ${plural(cards.length - open, "card")} passed.` : "Loading…"}
        {state?.live.sha ? ` Live release ${state.live.sha}.` : ""}
      </p>
      {error && <p className="hq-note" role="alert">Could not read QC: {error}</p>}
      {message && <p className="hq-note" role="status">{message}</p>}
      {state && <QcCards cards={cards} active={active} decide={decide} />}
    </section>
  );
}
