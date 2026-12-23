// Agent registry (CC-205): HQ's #/registry over ccd's /api/onboarding routes. The server is a stub that records every
// request, so the tests can say what was and was not sent: with the groundwork off nothing is written, and without Developer
// Unlock no write is sent whatever button is pressed. Test data is made up.
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { vi } from "vitest";
import { App } from "../src/App";
import { Registry, bodyOf, registerWhy } from "../src/hq/pages/Registry";
import { app, initial } from "../src/store/app";
import { prefs } from "../src/lib/prefs";
import { developer } from "../src/api/developer";
import { loadHqFrame } from "../src/components/Shell";
import type { OnbAgent, OnbAgentRow, OnbDraft, OnbRole, OnbState, OnbValidation } from "../src/api/types";
import { jsonResponse, state, tasks } from "./helpers";

const STATE: OnbState = { enabled: true, mode: "groundwork", agents: { registered: 1, retired: 1 }, drafts: { open: 0 },
  permissions: [{ id: "repo.read", ceiling: "allow" }, { id: "run.tests", ceiling: "allow" }, { id: "repo.merge", ceiling: "deny" },
    { id: "data.prod", ceiling: "deny" }, { id: "infra.dns", ceiling: "deny" }], note: "Records only." };
const ROLES: OnbRole[] = [
  { id: "lead", title: "Project Lead", scope: "project", seat: "lead", model: { provider: "anthropic", model: "claude-opus-5-5", reasoning: "high" },
    requested: { "repo.read": "allow", "run.tests": "allow" }, reportsTo: "jay" },
  { id: "backend", title: "Backend Engineer", scope: "project", seat: "developer", model: { provider: "anthropic", model: "claude-sonnet-5-5", reasoning: "medium" },
    requested: { "repo.read": "allow" }, reportsTo: "lead" },
];
const AGENTS: OnbAgentRow[] = [
  { id: "agent:ada", name: "Ada", status: "registered" as const, createdAt: 1_795_000_000, retiredAt: null, fromDraft: "d-aaaaaaaaaaaa", version: 1, active: false, credentials: null },
  { id: "agent:old", name: "Olive", status: "retired" as const, createdAt: 1_794_000_000, retiredAt: 1_794_500_000, fromDraft: null, version: 1, active: false, credentials: null },
];
const DETAIL = (i: number): OnbAgent => ({ ...AGENTS[i],
  versions: [{ version: 1, config: { title: "Project Lead", template: "lead", projects: ["commandcenter"], reportsTo: "jay" }, configSha: "x",
    createdAt: 1_795_000_000, createdBy: "jay", note: "registered" }],
  events: [{ id: 7, subject: AGENTS[i].id, at: 1_795_000_000, kind: "registered", actor: "jay", data: {} }] });
const CLEAN: OnbValidation = { ok: true, errors: [], warnings: [] };
const WARN: OnbValidation = { ok: true, errors: [], warnings: [
  { field: "name", code: "confusable_name", message: "\"Adda\" is easy to confuse with Ada." }, { field: "id", code: "draft_id", message: "Another open draft uses this ID." }] };
const BAD: OnbValidation = { ok: false, errors: [{ field: "id", code: "duplicate_id", message: "The ID \"ada\" is already registered." }], warnings: [] };
const DRAFT = (o: Partial<OnbDraft> = {}): OnbDraft => ({ id: "d-bbbbbbbbbbbb", kind: "agent", state: "open", body: {}, bodySha: "s", revision: 1,
  createdAt: 1, updatedAt: 1, closedAt: null, result: null, validation: CLEAN, ...o });

interface Call { method: string; path: string; body: unknown; headers: Record<string, string> }
/** A stand-in for ccd: `answers` maps "METHOD /path" to a body or [status, body]; anything else is a 404 like a switch that is off. */
function serve(answers: Record<string, unknown>) {
  const calls: Call[] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit = {}) => {
    const method = init.method ?? "GET";
    calls.push({ method, path: url, body: init.body ? JSON.parse(String(init.body)) : undefined, headers: (init.headers ?? {}) as Record<string, string> });
    const a = answers[`${method} ${url}`];
    if (a === undefined) return jsonResponse({ error: "onboarding groundwork is off" }, 404);
    return Array.isArray(a) ? jsonResponse(a[1], a[0] as number) : jsonResponse(a);
  });
  return { calls, writes: () => calls.filter((c) => c.method !== "GET") };
}
const ON = (extra: Record<string, unknown> = {}) => ({ "GET /api/onboarding": STATE, "GET /api/onboarding/roles": { roles: ROLES },
  "GET /api/onboarding/agents": { agents: AGENTS }, ...extra });

const unlockAsked = vi.fn();
const settle = async () => { for (let i = 0; i < 4; i++) await act(async () => {}); };
async function open() { render(<Registry />); await settle(); }
const unlock = (on: boolean) => developer.set({ active: on, expiresAt: on ? Date.now() + 3_600_000 : null, error: null });
const pickRole = async (id = "lead") => { fireEvent.change(screen.getByLabelText("Role"), { target: { value: id } }); await settle(); };
const type = (label: string, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });
const press = async (name: string | RegExp) => { fireEvent.click(screen.getByRole("button", { name })); await settle(); };

beforeEach(() => { unlockAsked.mockClear(); window.addEventListener("cc:dev-unlock", unlockAsked); unlock(false); });
afterEach(() => { window.removeEventListener("cc:dev-unlock", unlockAsked); cleanup(); unlock(false); vi.unstubAllGlobals(); vi.restoreAllMocks(); prefs.patch({ ui: "classic" }); });

describe("with the groundwork off (the default)", () => {
  it("says Not enabled with Jay's steps in order, shows no form and sends nothing but the one read", async () => {
    const s = serve({});
    await open();
    expect(screen.getByRole("heading", { name: "Not enabled" })).toBeInTheDocument();
    const items = Array.from(document.querySelectorAll("ol.reg-steps li")).map((li) => li.textContent);
    expect(items).toHaveLength(3);
    expect(items[0]).toMatch(/onboarding_groundwork.*true.*config\.json/);
    expect(items[1]).toMatch(/Restart ccd/);
    expect(items[2]).toMatch(/Unlock Developer Mode/);
    expect(screen.queryByText("Add an agent")).toBeNull();
    expect(screen.queryByLabelText("Role")).toBeNull();
    expect(screen.queryByRole("button", { name: /Save draft|Register|Validate/ })).toBeNull();
    expect(s.calls.map((c) => `${c.method} ${c.path}`)).toEqual(["GET /api/onboarding"]);
  });
  it("names the page's fixed note: records only, and a link to Budgets", async () => {
    serve({});
    await open();
    expect(document.querySelector(".reg-fixed")).toHaveTextContent(/no permission, token, session or pane/);
    expect(screen.getByRole("link", { name: "Budgets" })).toHaveAttribute("href", "#/budgets");
  });
  it("a failed first read says so in an alert, with a way to try again, and is not 'Not enabled'", async () => {
    serve({ "GET /api/onboarding": [500, { error: "database is locked" }] });
    await open();
    expect(screen.getByRole("alert")).toHaveTextContent("database is locked");
    expect(screen.queryByText("Not enabled")).toBeNull();
    expect(screen.getByRole("button", { name: "Try again" })).toBeInTheDocument();
  });
});

describe("with it on", () => {
  it("lists agents with their status as text, and says so when there are none", async () => {
    serve(ON());
    await open();
    expect(screen.getByRole("button", { name: /Ada/ })).toHaveTextContent("Registered");
    expect(screen.getByRole("button", { name: /Olive/ })).toHaveTextContent("Retired (final)");
    cleanup();
    serve(ON({ "GET /api/onboarding/agents": { agents: [] } }));
    await open();
    expect(screen.getByText("No agents yet. Add one from a role.")).toBeInTheDocument();
  });
  it("reading the list failing says so, and 403 and network errors read in words", async () => {
    serve(ON({ "GET /api/onboarding/agents": [403, { error: "forbidden" }] }));
    await open();
    expect(screen.getByRole("alert")).toHaveTextContent(/Could not read the agents: forbidden. Unlock Developer Mode/);
    cleanup();
    vi.stubGlobal("fetch", (url: string) => url === "/api/onboarding" ? Promise.resolve(jsonResponse(STATE))
      : url.endsWith("/roles") ? Promise.resolve(jsonResponse({ roles: ROLES })) : Promise.reject(new TypeError("down")));
    await open();
    expect(screen.getByRole("alert")).toHaveTextContent(/ccd could not be reached/);
  });
  it("prefills from a role and shows its permissions as requested, not granted, with the denied ones marked Denied", async () => {
    serve(ON());
    await open();
    expect(screen.getByText(/Choose a role to start/)).toBeInTheDocument();
    await pickRole("lead");
    expect(screen.getByLabelText("Title")).toHaveValue("Project Lead");
    expect(screen.getByLabelText("Reports to")).toHaveValue("jay");
    expect(screen.getByText(/Requested, not granted/)).toBeInTheDocument();
    const perms = document.querySelector(".reg-perms")!;
    const row = (id: string) => within(perms as HTMLElement).getByText(id).closest("li")!;
    expect(row("repo.read")).toHaveTextContent("Requested: allowed");
    for (const id of ["repo.merge", "data.prod", "infra.dns"]) expect(row(id)).toHaveTextContent("Denied");
    await pickRole("backend");
    expect(screen.getByLabelText("Reports to")).toHaveValue("");
    expect(bodyOf({ role: "backend", id: " bo ", name: "Bo", title: "T", projects: "commandcenter, ", reportsTo: "" }, ROLES[1])).toEqual({
      id: "bo", name: "Bo", title: "T", template: "backend", model: ROLES[1].model, requested: ROLES[1].requested, projects: ["commandcenter"] });
  });
  it("Validate lists a problem beside its field, sends one read-only request and saves nothing", async () => {
    const s = serve(ON({ "POST /api/onboarding/validate": BAD }));
    await open();
    await pickRole();
    type("ID", "ada");
    await press("Validate");
    const id = screen.getByLabelText("ID");
    expect(id).toHaveAttribute("aria-invalid", "true");
    expect(document.getElementById(id.getAttribute("aria-describedby")!)).toHaveTextContent("Problem: The ID \"ada\" is already registered.");
    expect(s.writes().map((c) => c.path)).toEqual(["/api/onboarding/validate"]);
    expect(s.writes()[0].body).toMatchObject({ kind: "agent", body: { id: "ada", template: "lead" } });
    expect(unlockAsked).not.toHaveBeenCalled();
  });
  it("each warning is a labelled checkbox with its code, and Register says why it is off", async () => {
    unlock(true);
    serve(ON({ "POST /api/onboarding/drafts": DRAFT({ validation: WARN }) }));
    await open();
    await pickRole();
    type("ID", "adda"); type("Display name", "Adda");
    expect(screen.getByRole("button", { name: "Register" })).toBeDisabled();
    expect(document.getElementById("reg-why")).toHaveTextContent("Save the draft first.");
    await press("Save draft");
    const boxes = screen.getAllByRole("checkbox");
    expect(boxes.map((b) => (b as HTMLInputElement).labels?.[0]?.textContent)).toEqual([
      expect.stringContaining("confusable_name"), expect.stringContaining("draft_id")]);
    expect(screen.getByRole("button", { name: "Register" })).toBeDisabled();
    expect(document.getElementById("reg-why")).toHaveTextContent("2 warnings not ticked.");
    fireEvent.click(boxes[0]);
    expect(document.getElementById("reg-why")).toHaveTextContent("1 warning not ticked.");
    fireEvent.click(boxes[1]);
    expect(screen.getByRole("button", { name: "Register" })).toBeEnabled();
  });
  it("Register stays off while an error remains, and editing after a check asks for another check", () => {
    const ok = new Set<string>();
    expect(registerWhy({ saved: true, checked: true, v: BAD, ticked: ok })).toBe("1 problem to fix.");
    expect(registerWhy({ saved: true, checked: false, v: CLEAN, ticked: ok })).toBe("Validate the draft first.");
    expect(registerWhy({ saved: true, checked: true, v: CLEAN, ticked: ok })).toBeNull();
  });
});

describe("writes need Developer Unlock (a write opens the dialog and sends nothing)", () => {
  it("Save draft", async () => {
    const s = serve(ON());
    await open();
    await pickRole();
    type("ID", "bo"); type("Display name", "Bo");
    await press("Save draft");
    expect(unlockAsked).toHaveBeenCalledTimes(1);
    expect(s.writes()).toEqual([]);
  });
  it("Register", async () => {
    unlock(true);
    const s = serve(ON({ "POST /api/onboarding/drafts": DRAFT() }));
    await open();
    await pickRole();
    type("ID", "bo"); type("Display name", "Bo");
    await press("Save draft");
    expect(screen.getByRole("button", { name: "Register" })).toBeEnabled();
    unlock(false);
    await press("Register");
    expect(unlockAsked).toHaveBeenCalledTimes(1);
    expect(s.writes().map((c) => c.path)).toEqual(["/api/onboarding/drafts"]);
  });
  it("Retire, at the button and again at the confirmation", async () => {
    const s = serve(ON({ "GET /api/onboarding/agents/agent%3Aada": DETAIL(0) }));
    await open();
    await press(/^Ada agent:ada Registered Version 1$/);
    await press("Retire Ada…");
    expect(unlockAsked).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(s.writes()).toEqual([]);
    // unlocked for the confirmation, then locked again before its button: still nothing is sent
    unlock(true);
    await press("Retire Ada…");
    unlock(false);
    await press("Retire Ada");
    expect(unlockAsked).toHaveBeenCalledTimes(2);
    expect(s.writes()).toEqual([]);
  });
});

describe("saving and registering with Developer Unlock", () => {
  it("saves a draft, registers it with its revision and ticked warning codes, and sends no actor header", async () => {
    unlock(true);
    const s = serve(ON({
      "POST /api/onboarding/drafts": DRAFT({ revision: 1, validation: WARN }),
      "POST /api/onboarding/drafts/d-bbbbbbbbbbbb/register": DETAIL(0),
    }));
    await open();
    await pickRole();
    type("ID", "adda"); type("Display name", "Adda"); type("Projects", "commandcenter");
    await press("Save draft");
    for (const b of screen.getAllByRole("checkbox")) fireEvent.click(b);
    await press("Register");
    const [save, reg] = s.writes();
    expect(save).toMatchObject({ method: "POST", path: "/api/onboarding/drafts", body: { kind: "agent", body: { id: "adda", name: "Adda", template: "lead", projects: ["commandcenter"] } } });
    expect(reg).toMatchObject({ method: "POST", path: "/api/onboarding/drafts/d-bbbbbbbbbbbb/register", body: { revision: 1, acknowledge: ["confusable_name", "draft_id"] } });
    for (const c of s.calls) expect(Object.keys(c.headers).map((h) => h.toLowerCase())).not.toContain("x-ccd-actor");
    expect(s.writes()).toHaveLength(2);
    expect(screen.getByText(/Ada is registered: a record only/)).toBeInTheDocument();
  });
  it("a second save of the same draft is an update with its revision", async () => {
    unlock(true);
    const s = serve(ON({ "POST /api/onboarding/drafts": DRAFT({ revision: 1 }), "PUT /api/onboarding/drafts/d-bbbbbbbbbbbb": DRAFT({ revision: 2 }) }));
    await open();
    await pickRole();
    type("ID", "bo"); await press("Save draft");
    type("ID", "bob"); await press("Save draft");
    expect(s.writes()[1]).toMatchObject({ method: "PUT", body: { revision: 1, body: { id: "bob" } } });
  });
  it("a 409 shows the server's words, sends no second request, and offers to reload the draft", async () => {
    unlock(true);
    const s = serve(ON({ "POST /api/onboarding/drafts": DRAFT({ revision: 1 }),
      "PUT /api/onboarding/drafts/d-bbbbbbbbbbbb": [409, { error: "the draft changed (revision 3); reload it and try again" }],
      "GET /api/onboarding/drafts/d-bbbbbbbbbbbb": DRAFT({ revision: 3, body: { id: "bob", name: "Bob", template: "lead", title: "Project Lead", projects: [] } }) }));
    await open();
    await pickRole();
    type("ID", "bo"); await press("Save draft");
    type("ID", "bob"); await press("Save draft");
    expect(screen.getByRole("alert")).toHaveTextContent("the draft changed (revision 3); reload it and try again");
    expect(s.writes()).toHaveLength(2);
    await press("Reload draft");
    expect(screen.getByLabelText("ID")).toHaveValue("bob");
    expect(screen.getByText("Draft reloaded (revision 3).")).toBeInTheDocument();
    expect(s.writes()).toHaveLength(2);
  });
  it("a 409 on Register for a warning not acknowledged shows the message and does not retry", async () => {
    unlock(true);
    const s = serve(ON({ "POST /api/onboarding/drafts": DRAFT(),
      "POST /api/onboarding/drafts/d-bbbbbbbbbbbb/register": [409, { error: "acknowledge these warnings first: draft_id" }] }));
    await open();
    await pickRole();
    type("ID", "bo"); await press("Save draft");
    await press("Register");
    expect(screen.getByRole("alert")).toHaveTextContent("acknowledge these warnings first: draft_id");
    expect(s.writes()).toHaveLength(2);
  });
});

describe("an agent's page and retiring it", () => {
  it("shows its versions and its audit trail", async () => {
    serve(ON({ "GET /api/onboarding/agents/agent%3Aada": DETAIL(0) }));
    await open();
    await press(/^Ada agent:ada Registered Version 1$/);
    const d = within(document.querySelector(".reg-detail") as HTMLElement);
    expect(d.getByText("Version 1")).toBeInTheDocument();
    expect(d.getByText(/Project Lead · lead · commandcenter · reports to jay/)).toBeInTheDocument();
    expect(d.getByText("registered")).toBeInTheDocument();      // the event's kind
    expect(d.getByText(/A record only: no credential, and nothing running/)).toBeInTheDocument();
  });
  it("a retired agent is Retired (final) in words and has no actions", async () => {
    serve(ON({ "GET /api/onboarding/agents/agent%3Aold": DETAIL(1) }));
    await open();
    await press(/^Olive agent:old Retired \(final\) Version 1$/);
    const d = within(document.querySelector(".reg-detail") as HTMLElement);
    expect(d.getByText("Retired (final)")).toBeInTheDocument();
    expect(d.queryByRole("button")).toBeNull();
  });
  it("the confirmation names the agent, says final, starts on Cancel, and Escape cancels without a request", async () => {
    unlock(true);
    const s = serve(ON({ "GET /api/onboarding/agents/agent%3Aada": DETAIL(0) }));
    await open();
    await press(/^Ada agent:ada Registered Version 1$/);
    await press("Retire Ada…");
    const dlg = screen.getByRole("dialog", { name: /Retire Ada\? This is final/ });
    expect(dlg).toHaveTextContent(/never reused/);
    expect(dlg).toHaveTextContent(/This is final/);
    expect(document.activeElement).toBe(within(dlg).getByRole("button", { name: "Cancel" }));
    // focus stays inside: Tab from the last control wraps to the first
    const last = within(dlg).getByRole("button", { name: "Retire Ada" });
    last.focus();
    fireEvent.keyDown(dlg, { key: "Tab" });
    expect(dlg.contains(document.activeElement)).toBe(true);
    fireEvent.keyDown(dlg, { key: "Escape" });
    expect(screen.queryByRole("dialog")).toBeNull();
    expect(s.writes()).toEqual([]);
  });
  it("confirming retires once and the agent reads Retired (final)", async () => {
    unlock(true);
    const s = serve(ON({ "GET /api/onboarding/agents/agent%3Aada": DETAIL(0),
      "POST /api/onboarding/agents/agent%3Aada/retire": { ...DETAIL(0), status: "retired", retiredAt: 1_795_100_000 } }));
    await open();
    await press(/^Ada agent:ada Registered Version 1$/);
    await press("Retire Ada…");
    await press("Retire Ada");
    expect(s.writes().map((c) => `${c.method} ${c.path}`)).toEqual(["POST /api/onboarding/agents/agent%3Aada/retire"]);
    expect(within(document.querySelector(".reg-detail") as HTMLElement).getByText("Retired (final)")).toBeInTheDocument();
    expect(screen.getByText("Ada is retired. This is final.")).toBeInTheDocument();
  });
});

describe("the screen in the app", () => {
  function load() {
    const t = tasks();
    app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true,
      taskProjects: t.projects, meta: t.meta });
  }
  it("Classic at #/registry says it is in the HQ preview, not a broken page", async () => {
    vi.spyOn(app, "boot").mockResolvedValue(undefined);
    vi.stubGlobal("fetch", () => new Promise(() => {}));
    load();
    prefs.patch({ ui: "classic" });
    location.hash = "#/registry";
    await loadHqFrame();
    const v = render(<App />);
    await settle();
    expect(v.container.querySelector(".hq-page")).toBeNull();
    expect(v.container.querySelector("#main")).toHaveTextContent("Agent registry is in the HQ preview");
  });
  it("HQ at #/registry shows the page", async () => {
    vi.spyOn(app, "boot").mockResolvedValue(undefined);
    serve({});
    load();
    prefs.patch({ ui: "hq" });
    location.hash = "#/registry";
    await loadHqFrame();
    const v = render(<App />);
    await waitFor(() => expect(v.container.querySelector(".reg-page")).not.toBeNull());
    await settle();
    expect(screen.getByRole("heading", { name: "Not enabled" })).toBeInTheDocument();
  });
});
