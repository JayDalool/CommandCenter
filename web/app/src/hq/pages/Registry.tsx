// Agent registry (CC-205): Jay registers and retires agents as records, over ccd's /api/onboarding routes. Records only:
// registering issues no credential, grants no permission and starts no session or pane; the requested permissions are
// shown as "Requested, not granted". The routes answer 404 while config.json's onboarding_groundwork is off (the default),
// and then the page is a Not enabled panel with Jay's steps: no form, no write. Every write (save, register, retire) needs
// Developer Unlock, asked for through devOr before anything is sent. No actor header is sent: the unlock is the guard.
import { useCallback, useEffect, useMemo, useState } from "react";
import "./registry.css";
import { app } from "../../store/app";
import { ApiError } from "../../api/client";
import { href } from "../../lib/router";
import { stamp } from "../../lib/time";
import type { OnbAgent, OnbAgentBody, OnbAgentRow, OnbDraft, OnbIssue, OnbRole, OnbState, OnbValidation } from "../../api/types";
import { ConfirmDialog } from "../../components/Dialog";
import { devOr, unlockDialogOpen, useDevActive } from "../../components/DevMode";
import { Pill, cx, plural } from "./ui";

/** The form's own fields; the role fills the rest of the body (template, model, requested permissions). */
interface Form { role: string; id: string; name: string; title: string; projects: string; reportsTo: string }
const EMPTY: Form = { role: "", id: "", name: "", title: "", projects: "", reportsTo: "" };
/** Fields that have an input: their errors sit beside it and the input points at them (aria-describedby). */
const FIELDS = ["id", "name", "title", "projects", "reportsTo"] as const;

export function bodyOf(f: Form, role: OnbRole | undefined): OnbAgentBody {
  const projects = f.projects.split(",").map((p) => p.trim()).filter(Boolean);
  // reportsTo is left out when empty: the server reads "" as a manager that does not exist.
  return { id: f.id.trim(), name: f.name.trim(), title: f.title.trim(), ...(role ? { template: role.id, model: role.model, requested: role.requested } : {}),
    projects, ...(f.reportsTo.trim() ? { reportsTo: f.reportsTo.trim() } : {}) };
}

/** Why Register is off, or null when it may be pressed. The first reason that applies, in the order Jay fixes things. */
export function registerWhy(opts: { saved: boolean; checked: boolean; v: OnbValidation | null; ticked: ReadonlySet<string> }): string | null {
  if (!opts.saved) return "Save the draft first.";
  if (!opts.checked || !opts.v) return "Validate the draft first.";
  if (opts.v.errors.length) return `${plural(opts.v.errors.length, "problem")} to fix.`;
  const open = opts.v.warnings.filter((w) => !opts.ticked.has(w.code)).length;
  if (open) return `${plural(open, "warning")} not ticked.`;
  return null;
}

/** What a failed write says, in words: ccd's own message, with what Jay can do about the cases that have one. */
export function failText(e: unknown): string {
  const msg = (e as Error).message;
  if (e instanceof ApiError) {
    if (e.status === 0) return "ccd could not be reached, so nothing was confirmed. Check the connection and try again.";
    if (e.status === 403) return `${msg}. Unlock Developer Mode and press again.`;
  }
  return msg;
}

const grantText = (g: string) => (g === "deny" ? "Denied" : g === "approval" ? "Needs approval" : "Allowed");

function NotEnabled() {
  return <section className="hq-panel reg-off" aria-labelledby="reg-off-h">
    <header><h3 id="reg-off-h">Not enabled</h3><Pill tone="idle">Off on this server</Pill></header>
    <p>The agent registry is built but switched off, so nothing can be drafted or registered yet. Nothing is lost, and there is no form here.</p>
    <p>To turn it on, in this order:</p>
    <ol className="reg-steps">
      <li>Set <code>"onboarding_groundwork": true</code> in config.json. It must be the JSON value <code>true</code>, not the word in quotes.</li>
      <li>Restart ccd. It reads the switch once, when it starts.</li>
      <li>Unlock Developer Mode here. Saving, registering and retiring need it.</li>
    </ol>
    <p className="hq-note">This page never changes the switch. It is yours to set, as a separate approval.</p>
  </section>;
}

/** The permissions a role asks for. A request is not a grant, and the denied ones are denied by their ceiling. */
function Requested({ role, perms }: { role: OnbRole; perms: OnbState["permissions"] }) {
  const asked = Object.values(role.requested).filter((g) => g !== "deny").length;
  return <details className="reg-perms" open>
    <summary>Requested, not granted: {asked} asked for</summary>
    <p className="hq-note">The agent gets none of these. Each ceiling is the most any setting can ever allow.</p>
    <ul>{perms.map((p) => {
      const want = role.requested[p.id];
      const denied = p.ceiling === "deny";
      return <li key={p.id}><code>{p.id}</code>
        <span>{denied ? <Pill tone="bad">Denied</Pill> : want ? <>Requested: {grantText(want).toLowerCase()}</> : <>Not requested</>}</span>
        <small>Ceiling: {grantText(p.ceiling).toLowerCase()}</small></li>;
    })}</ul>
  </details>;
}

function AddAgent({ state, roles, onRegistered }: { state: OnbState; roles: OnbRole[]; onRegistered: (a: OnbAgent) => void }) {
  const active = useDevActive();
  const [f, setF] = useState<Form>(EMPTY);
  const [draft, setDraft] = useState<{ id: string; revision: number; saved: string } | null>(null);
  const [check, setCheck] = useState<{ body: string; v: OnbValidation } | null>(null);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set());
  const [busy, setBusy] = useState(false);
  const [note, setNote] = useState("");
  const [err, setErr] = useState<{ text: string; stale: boolean } | null>(null);

  const role = roles.find((r) => r.id === f.role);
  const body = useMemo(() => bodyOf(f, role), [f, role]);
  const cur = JSON.stringify(body);
  const fresh = check?.body === cur;
  const v = fresh ? check!.v : null;
  const why = registerWhy({ saved: draft?.saved === cur, checked: fresh, v, ticked });
  const issues = (field: string): OnbIssue[] => (v?.errors ?? []).filter((e) => e.field.split(".")[0] === field);
  const loose = (v?.errors ?? []).filter((e) => !(FIELDS as readonly string[]).includes(e.field.split(".")[0]));

  const edit = (patch: Partial<Form>) => { setF((x) => ({ ...x, ...patch })); setNote(""); setErr(null); };
  const pick = (id: string) => {
    const r = roles.find((x) => x.id === id);
    // Prefill from the role. A project role reports to its project's lead, whose ID only Jay knows, so that stays empty.
    edit({ role: id, title: r?.title ?? "", reportsTo: r?.reportsTo === "jay" ? "jay" : "" });
  };
  const fail = (e: unknown) => setErr({ text: failText(e), stale: e instanceof ApiError && e.status === 409 });
  const seen = (d: OnbDraft, saved: string) => {
    setDraft({ id: d.id, revision: d.revision, saved });
    if (d.validation) setCheck({ body: saved, v: d.validation });
  };

  const validate = async () => {
    setBusy(true); setErr(null); setNote("");
    try { const r = await app.api.validateOnboarding(body); setCheck({ body: cur, v: r }); setNote("Checked: nothing was saved."); }
    catch (e) { fail(e); } finally { setBusy(false); }
  };
  const save = () => {
    if (!devOr(save)) return;
    void (async () => {
      setBusy(true); setErr(null); setNote("");
      try {
        const d = draft ? await app.api.updateOnboardingDraft(draft.id, body, draft.revision) : await app.api.createOnboardingDraft(body);
        seen(d, cur); setNote(`Draft saved (revision ${d.revision}).`);
      } catch (e) { fail(e); } finally { setBusy(false); }
    })();
  };
  /** A 409 means the draft moved on: fetch it again, once, when Jay asks. Nothing is resent behind his back. */
  const reload = async () => {
    if (!draft) return;
    setBusy(true);
    try {
      const d = await app.api.onboardingDraft(draft.id);
      const b = d.body;
      setF({ role: b.template ?? "", id: b.id ?? "", name: b.name ?? "", title: b.title ?? "", projects: (b.projects ?? []).join(", "), reportsTo: b.reportsTo ?? "" });
      setDraft({ id: d.id, revision: d.revision, saved: JSON.stringify(b) });
      setCheck(d.validation ? { body: JSON.stringify(b), v: d.validation } : null);
      setErr(null); setNote(`Draft reloaded (revision ${d.revision}).`);
    } catch (e) { fail(e); } finally { setBusy(false); }
  };
  const register = () => {
    if (!draft || why || !devOr(register)) return;
    void (async () => {
      setBusy(true); setErr(null); setNote("");
      try {
        const a = await app.api.registerOnboardingDraft(draft.id, draft.revision, [...ticked]);
        setF(EMPTY); setDraft(null); setCheck(null); setTicked(new Set());
        setNote(`${a.name} is registered: a record only, with no credential and nothing started.`);
        onRegistered(a);
      } catch (e) { fail(e); } finally { setBusy(false); }
    })();
  };
  const tick = (code: string, on: boolean) => setTicked((s) => { const n = new Set(s); if (on) n.add(code); else n.delete(code); return n; });

  const field = (k: (typeof FIELDS)[number], label: string, hint?: string) => {
    const bad = issues(k);
    return <div className="reg-field">
      <label htmlFor={`reg-${k}`}>{label}</label>
      <input id={`reg-${k}`} value={f[k]} onChange={(e) => edit({ [k]: e.target.value })} autoComplete="off" spellCheck={false}
        aria-invalid={bad.length ? true : undefined} aria-describedby={bad.length ? `reg-err-${k}` : hint ? `reg-hint-${k}` : undefined} />
      {hint && !bad.length && <small id={`reg-hint-${k}`} className="hq-note">{hint}</small>}
      {bad.length > 0 && <p id={`reg-err-${k}`} className="reg-err">{bad.map((b) => <span key={b.code}>Problem: {b.message}</span>)}</p>}
    </div>;
  };

  return <section className="hq-panel" aria-labelledby="reg-add-h">
    <header><h3 id="reg-add-h">Add an agent</h3></header>
    {!active && <p className="hq-note reg-unlock">Saving and registering need Developer Unlock. Checking does not.{" "}
      <button type="button" className="hq-btn reg-btn" onClick={unlockDialogOpen}>Unlock</button></p>}
    <div className="reg-field">
      <label htmlFor="reg-role">Role</label>
      <select id="reg-role" value={f.role} onChange={(e) => pick(e.target.value)}>
        <option value="">Choose a role</option>
        {roles.map((r) => <option key={r.id} value={r.id}>{r.title}{r.scope === "company" ? " (company-wide)" : ""}</option>)}
      </select>
    </div>
    {!role ? <p className="hq-note">Choose a role to start. It fills in the title, the model and the permissions it asks for.</p> : <>
      {field("id", "ID", "Lowercase letters, numbers and hyphens. Never reused once registered.")}
      {field("name", "Display name")}
      {field("title", "Title")}
      {field("projects", "Projects", role.scope === "company" ? "Company-wide roles name none." : "One project key, such as commandcenter.")}
      {field("reportsTo", "Reports to", role.reportsTo === "jay" ? "jay" : "jay, or the project lead's agent ID.")}
      <p className="reg-model">Model: <b>{role.model.model}</b>, reasoning {role.model.reasoning ?? "default"}. Set by the role.</p>
      <Requested role={role} perms={state.permissions} />

      {loose.length > 0 && <ul className="reg-err" aria-label="Other problems">{loose.map((b) => <li key={`${b.field}${b.code}`}>Problem: {b.message}</li>)}</ul>}
      {v && v.warnings.length > 0 && <fieldset className="reg-warns">
        <legend>Warnings: tick each to register anyway</legend>
        {v.warnings.map((w) => <label key={w.code + w.field}>
          <input type="checkbox" checked={ticked.has(w.code)} onChange={(e) => tick(w.code, e.target.checked)} />
          <span><code>{w.code}</code> {w.message}</span></label>)}
      </fieldset>}
      {v && !v.errors.length && !v.warnings.length && <p className="hq-note">Checked: no problems and no warnings.</p>}

      <div className="reg-actions">
        <button type="button" className="hq-btn reg-btn" disabled={busy} onClick={() => void validate()}>Validate</button>
        <button type="button" className="hq-btn reg-btn" disabled={busy} onClick={save}>Save draft</button>
        <button type="button" className="hq-btn is-primary reg-btn" disabled={busy || !!why} aria-describedby="reg-why" onClick={register}>Register</button>
      </div>
      <p id="reg-why" className="hq-note">{why ?? "Ready: registering makes a record and nothing else."}</p>
    </>}
    <div aria-live="polite" className="reg-live">{note}</div>
    {err && <div role="alert" className="reg-alert">{err.text}{" "}
      {err.stale && draft && <button type="button" className="hq-btn reg-btn" onClick={() => void reload()}>Reload draft</button>}</div>}
  </section>;
}

function Detail({ id, onRetired }: { id: string; onRetired: () => void }) {
  const [a, setA] = useState<OnbAgent | null>(null);
  const [err, setErr] = useState<string | null>(null);
  const [asking, setAsking] = useState(false);
  const [note, setNote] = useState("");
  useEffect(() => {
    let live = true;
    setA(null); setErr(null); setNote("");
    app.api.onboardingAgent(id).then((x) => { if (live) setA(x); }).catch((e) => { if (live) setErr(failText(e)); });
    return () => { live = false; };
  }, [id]);
  const retire = () => {
    if (!devOr(retire)) return;
    void app.api.retireOnboardingAgent(id).then((x) => { setA(x); setNote(`${x.name} is retired. This is final.`); onRetired(); })
      .catch((e) => setErr(failText(e)));
  };
  if (err && !a) return <p role="alert" className="reg-alert">{err}</p>;
  if (!a) return <p role="status" className="hq-empty">Loading the agent…</p>;
  const done = a.status === "retired";
  return <section className="reg-detail" aria-labelledby="reg-detail-h">
    <header><h4 id="reg-detail-h">{a.name}</h4>
      {done ? <Pill tone="idle">Retired (final)</Pill> : <Pill tone="ok">Registered</Pill>}</header>
    <p className="hq-note"><code>{a.id}</code> · registered {stamp(a.createdAt)}{a.retiredAt ? ` · retired ${stamp(a.retiredAt)}` : ""}.
      A record only: no credential, and nothing running.</p>
    <h5>Versions</h5>
    <ul className="reg-rows">{a.versions.map((v) => <li key={v.version}><b>Version {v.version}</b> {v.note} · by {v.createdBy} · {stamp(v.createdAt)}
      <small>{[v.config.title, v.config.template, ((v.config.projects as string[] | undefined) ?? []).join(", "), v.config.reportsTo && `reports to ${String(v.config.reportsTo)}`]
        .filter(Boolean).join(" · ")}</small></li>)}</ul>
    <h5>Audit trail</h5>
    {a.events.length === 0 ? <p className="hq-empty">No events.</p>
      : <ul className="reg-rows">{a.events.map((e) => <li key={e.id}><b>{e.kind}</b> · by {e.actor} · {stamp(e.at)}</li>)}</ul>}
    {done ? <p className="hq-note">Retired (final): the ID is never reused and nothing about this agent changes again.</p>
      : <button type="button" className="hq-btn reg-btn is-danger" onClick={() => { if (devOr(() => setAsking(true))) setAsking(true); }}>Retire {a.name}…</button>}
    <div aria-live="polite" className="reg-live">{note}</div>
    {err && <p role="alert" className="reg-alert">{err}</p>}
    {asking && <ConfirmDialog title={`Retire ${a.name}? This is final`} danger confirmLabel={`Retire ${a.name}`}
      onClose={() => setAsking(false)} onConfirm={retire}>
      Retire {a.name} ({a.id}). This is final: the ID is never reused and a retired agent never changes. Nothing is revoked, because registering issued nothing.
    </ConfirmDialog>}
  </section>;
}

type Rows = { s: "loading" } | { s: "failed"; error: string } | { s: "on"; rows: OnbAgentRow[] };

function Registered({ state, roles, rows, reload, open, setOpen }: {
  state: OnbState; roles: OnbRole[]; rows: Rows; reload: () => void; open: string | null; setOpen: (id: string | null) => void;
}) {
  return <div className="reg-grid">
    <section className="hq-panel" aria-labelledby="reg-list-h">
      <header><h3 id="reg-list-h">Agents <small>{state.agents.registered} registered · {state.agents.retired} retired</small></h3></header>
      {rows.s === "loading" && <p role="status" className="hq-empty">Loading agents…</p>}
      {rows.s === "failed" && <p role="alert" className="reg-alert">Could not read the agents: {rows.error}{" "}
        <button type="button" className="hq-btn reg-btn" onClick={reload}>Try again</button></p>}
      {rows.s === "on" && rows.rows.length === 0 && <p className="hq-empty">No agents yet. Add one from a role.</p>}
      {rows.s === "on" && rows.rows.length > 0 && <ul className="reg-list">{rows.rows.map((r) => <li key={r.id}>
        <button type="button" className={cx("reg-agent", open === r.id && "is-open")} aria-pressed={open === r.id} onClick={() => setOpen(open === r.id ? null : r.id)}>
          <b>{r.name}</b>{" "}<code>{r.id}</code>{" "}
          {r.status === "retired" ? <Pill tone="idle">Retired (final)</Pill> : <Pill tone="ok">Registered</Pill>}{" "}
          <small>Version {r.version}</small></button></li>)}</ul>}
      {open && <Detail key={open} id={open} onRetired={reload} />}
    </section>
    <AddAgent state={state} roles={roles} onRegistered={(a) => { reload(); setOpen(a.id); }} />
  </div>;
}

type Gate = { s: "loading" } | { s: "off" } | { s: "failed"; error: string } | { s: "on"; state: OnbState; roles: OnbRole[] };

export function Registry() {
  const [gate, setGate] = useState<Gate>({ s: "loading" });
  const [rows, setRows] = useState<Rows>({ s: "loading" });
  const [open, setOpen] = useState<string | null>(null);
  const load = useCallback(() => {
    setGate({ s: "loading" });
    // The state read decides everything: a 404 is the switch being off, and then no other request is made.
    app.api.onboardingState().then(async (state) => {
      const roles = await app.api.onboardingRoles().then((r) => r.roles).catch(() => [] as OnbRole[]);
      setGate({ s: "on", state, roles });
    }).catch((e) => setGate(e instanceof ApiError && e.status === 404 ? { s: "off" } : { s: "failed", error: failText(e) }));
  }, []);
  const loadRows = useCallback(() => {
    app.api.onboardingAgents().then((r) => setRows({ s: "on", rows: r.agents }))
      .catch((e) => setRows({ s: "failed", error: failText(e) }));
  }, []);
  useEffect(load, [load]);
  const on = gate.s === "on";
  useEffect(() => { if (on) loadRows(); }, [on, loadRows]);
  const refresh = () => { loadRows(); app.api.onboardingState().then((state) => setGate((g) => g.s === "on" ? { ...g, state } : g)).catch(() => undefined); };

  return <div className="hq-page reg-page">
    <header className="hq-hero"><div><h2>Agent registry</h2>
      <p>Register and retire agents as records. Registering gives an agent a name and an ID, nothing more.</p></div></header>
    <p className="hq-note reg-fixed">Records only: no permission, token, session or pane is granted or started here. Budgets are in shadow:
      see <a className="hq-link" href={href("budgets")}>Budgets</a>.</p>
    {gate.s === "loading" && <p role="status" className="hq-empty">Loading…</p>}
    {gate.s === "failed" && <p role="alert" className="reg-alert">Could not read the registry: {gate.error}{" "}
      <button type="button" className="hq-btn reg-btn" onClick={load}>Try again</button></p>}
    {gate.s === "off" && <NotEnabled />}
    {gate.s === "on" && <Registered state={gate.state} roles={gate.roles} rows={rows} reload={refresh} open={open} setOpen={setOpen} />}
  </div>;
}
