// QC (CC-122): the features that shipped to live, newest release first, for Jay to check. Jay passes a card, or fails it
// with a note of up to 500 characters; a fail goes once to the project's lead, and is shown as not delivered until the
// lead has it (a fail that did not reach the lead can be sent again). Both writes need Developer Unlock (ccd checks it
// too). Cards come from GET /api/qc/cards: Command Center tickets that have a line in docs/jay/UI_TESTS.md and a merged PR.
import { useEffect, useState, type ReactNode } from "react";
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

/** The short status words on a card. A fail the lead has not got is said as such, and can be sent again. */
export function cardState(c: QcCard): { label: string; tone: string } {
  if (c.closed) return { label: "Passed", tone: "ok" };
  if (c.result === "fail") return c.sent ? { label: "Failed, sent to lead", tone: "warn" } : { label: "Failed, not delivered", tone: "bad" };
  return { label: "Open", tone: "info" };
}

/** A card's link as an address Jay can open. UI_TESTS lines carry absolute URLs: an https link is kept as it is, and an
 *  http(s) link is kept when it is this app's own origin. "#/..." paths (the ticket) belong to this app's address. */
/** One rule for every link on a card. https, this app's own origin, and "#/" hashes are followed; a local ccd address
 *  (127.0.0.1 or localhost with a "#/" path, which is how UI_TESTS lines write one) is rewritten to this origin. Anything
 *  else (another host, javascript:, a file path or a test name written as a ref) is not a link: null, shown as text. */
export function safeHref(link: string): string | null {
  const here = window.location.origin;
  const t = (link || "").trim();
  if (/^https:\/\//i.test(t)) return t;
  if (t === here || t.startsWith(`${here}/`)) return t;
  const local = /^https?:\/\/(?:127\.0\.0\.1|localhost)(?::\d+)?\/#(\/.*)?$/i.exec(t);
  if (local) return `${here}${window.location.pathname}#${local[1] ?? "/"}`;
  if (t.startsWith("#/")) return `${here}${window.location.pathname}${t}`;
  return null;
}

/** A card's link, or its plain text when no safe address can be made of it (see safeHref). */
function Link({ href, fallback, newTab, children }: { href: string; fallback?: string; newTab?: boolean; children: ReactNode }) {
  const to = safeHref(href) ?? (fallback ? safeHref(fallback) : null);
  if (!to) return <span className="qc-card__ref">{children}</span>;
  return <a className="hq-link" href={to} {...(newTab ? { target: "_blank", rel: "noreferrer" } : {})}>{children}</a>;
}

/** Cards as the server gives them (already newest first), with one card's pass or fail on screen at a time. */
export function QcCards({ cards, active, decide }: {
  cards: QcCard[]; active: boolean;
  decide: (key: string, result: "pass" | "fail", note: string) => Promise<boolean>;
}) {
  const [failing, setFailing] = useState<string | null>(null);
  const [note, setNote] = useState("");
  if (cards.length === 0) return <p className="hq-note">Nothing to check yet.</p>;
  return (
    <ul className="qc-list" aria-label="QC cards">
      {cards.map((c) => {
        const st = cardState(c);
        const open = !c.closed;
        return (
          <li key={c.key} className={cx("qc-card", c.closed && "qc-card--closed")} data-key={c.key}>
            <header className="qc-card__head">
              <Link href={c.ticketLink || `#/tasks/${c.key}`} fallback={`#/tasks/${c.key}`}>{c.key}</Link>
              <span className="qc-card__title">{c.title}</span>
              <Pill tone={st.tone}>{st.label}</Pill>
            </header>
            <p className="qc-card__meta">
              {c.version ? `Live ${c.version}` : "Live release unknown"}
              {c.shippedAt ? ` · released ${c.shippedAt}` : c.releaseNote ? ` · ${c.releaseNote}` : ""}
              {" · "}<Link href={c.ticketLink || `#/tasks/${c.key}`} fallback={`#/tasks/${c.key}`}>{c.evidence.userCheck}</Link>
            </p>
            {c.changed && <p className="qc-card__changed">{c.changed}</p>}
            {c.steps && <p className="qc-card__steps"><b>Check:</b> {c.steps}</p>}
            {c.expected && <p className="qc-card__changed"><b>Expected:</b> {c.expected}</p>}
            {c.link && <p className="qc-card__meta"><Link href={c.link}>Open the screen</Link></p>}
            {c.evidence.screenshots.length > 0 && (
              <ul className="qc-card__shots" aria-label="Evidence">
                {c.evidence.screenshots.map((s) => <li key={s}><Link href={s} newTab>{s}</Link></li>)}
              </ul>
            )}
            {c.note && <p className="qc-card__note">Feedback: {c.note}</p>}
            {open && (
              <div className="qc-card__actions">
                <button type="button" className="hq-btn" onClick={() => { setFailing(null); decide(c.key, "pass", ""); }}>Pass</button>
                <button type="button" className="hq-btn" onClick={() => { setFailing(c.key); setNote(""); }}>
                  {c.result === "fail" ? "Fail again…" : "Fail…"}
                </button>
                {!active && <span className="hq-note">Needs Developer Unlock. <button type="button" className="hq-link" onClick={unlockDialogOpen}>Unlock…</button></span>}
              </div>
            )}
            {open && failing === c.key && (
              <form className="qc-card__fail" onSubmit={async (e) => {
                e.preventDefault();
                if (!canFail(note)) return;
                // The note stays in the box until the server has taken the fail: an error keeps what Jay typed.
                if (await decide(c.key, "fail", note.trim())) { setFailing(null); setNote(""); }
              }}>
                <label className="qc-label" htmlFor={`qc-note-${c.key}`}>What is wrong</label>
                <textarea id={`qc-note-${c.key}`} className="qc-input" value={note} onChange={(e) => setNote(e.target.value)} rows={3} />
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
  const decide = async (key: string, result: "pass" | "fail", note: string): Promise<boolean> => {
    if (!devOr(() => void decide(key, result, note))) return false;
    try {
      const r = await app.api.qcDecide(key, result, note);
      setMessage(result === "pass" ? `${key} passed.` : r.sent ? `${key} failed; the lead has it.` : `${key} failed; the lead did not get it (${r.lead ?? "not reported"}). Send it again.`);
      load();
      return true;
    } catch (e) {
      setMessage(e instanceof ApiError ? e.message : `${key}: not recorded`);
      return false;
    }
  };
  const cards = state?.cards ?? [];
  const open = cards.filter((c) => !c.closed).length;
  return (
    <section className="hq-page qc-page" aria-labelledby="qc-title">
      <h1 id="qc-title" className="qc-title"><Icon name="check" size={18} /> Check what shipped</h1>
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
