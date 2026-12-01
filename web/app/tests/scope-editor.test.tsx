/** CC-100: the criteria editor. Save sends only what changed, asks for Developer Unlock past investigation (and to
 *  lower a risky size), explains a refusal without losing the edits, and shows the saved criteria at once. */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import React from "react";
import { vi } from "vitest";
import { app, initial } from "../src/store/app";
import { ApiError } from "../src/api/client";
import { developer } from "../src/api/developer";
import { works } from "../src/tickets/useWork";
import { ScopeEditor } from "../src/tickets/ScopeEditor";
import { UnlockDialog, unlockDialogGone } from "../src/components/DevMode";
import { state, tasks } from "./helpers";
import type { TicketDetail, TicketWork } from "../src/api/types";

const crit = (id: string, text: string, st = "open") => ({ id, text, state: st, by: null, at: null, head: null });
const T = { key: "SV-056", project: "samvision", title: "Valuation", updatedAt: 1, dueAt: null } as unknown as TicketDetail;

function work(over: Partial<TicketWork> = {}): TicketWork {
  return { key: "SV-056", status: "IN_PROGRESS", stage: "BUILD", stages: [], plan: {}, planState: "accepted",
    policy: { plan: "auto", planReasons: [], merge: "owner", ui: false, deploy: false }, gate: null, gateReason: null,
    confirmed: [], branch: null, worktree: null, prs: [], roles: {}, review: { verdict: null, head: null, cycles: 0 },
    verification: null, merge: null, handoff: null, blocked: null, findings: [], size: "standard", requirements: ["keep the URL"],
    criteria: [crit("c1", "First", "pass"), crit("c2", "Second"), crit("c3", "Third")],
    flow: { size: "standard", stage: "build" }, ...over } as unknown as TicketWork;
}

let refresh: ReturnType<typeof vi.fn>;
function mount(w: TicketWork) {
  works.set({ "SV-056": w });
  vi.spyOn(app.api, "taskWork").mockResolvedValue(w);
  return render(<ScopeEditor t={T} />);
}
const edit = () => fireEvent.click(screen.getByRole("button", { name: "Edit" }));
const type = (name: string, v: string) => fireEvent.change(screen.getByRole("textbox", { name }), { target: { value: v } });

beforeEach(() => {
  vi.restoreAllMocks();
  const t = tasks();
  app.store.set({ ...initial, auth: "ok", state: state(), stateAt: Date.now(), tickets: t.tickets, ticketsLoaded: true, taskProjects: t.projects, meta: t.meta });
  developer.set({ active: true } as never);
  refresh = vi.fn().mockResolvedValue(undefined);
  vi.spyOn(app, "refreshTicket").mockImplementation(refresh as never);
});
afterEach(() => { cleanup(); unlockDialogGone(); works.set({}); });

it("reads: each criterion with its id and state, then Edit", () => {
  mount(work());
  const list = screen.getByRole("list", { name: "Criteria" });
  expect(within(list).getAllByRole("listitem").map((li) => li.textContent)).toEqual(["c1FirstPassed", "c2SecondNot checked", "c3ThirdNot checked"]);
  expect(screen.getByText("keep the URL")).toBeInTheDocument();
});

it("is hidden on a closed ticket", () => {
  mount(work({ status: "DONE" }));
  expect(screen.queryByRole("region", { name: "Acceptance criteria" })).toBeNull();
});

it("Save sends kept criteria as {id,text}, new ones as text, and only the fields that changed", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  mount(work());
  edit();
  type("Criterion c1", "First, reworded");
  fireEvent.click(screen.getByRole("button", { name: "Remove Criterion c2" }));
  fireEvent.click(screen.getByRole("button", { name: "Add criterion" }));
  type("New criterion 3", "Fourth");
  fireEvent.click(screen.getByRole("button", { name: "Add requirement" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Requirement 2" }), { target: { value: "no new route" } });
  fireEvent.change(screen.getByRole("combobox", { name: "Size" }), { target: { value: "risky" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
  expect(op).toHaveBeenCalledWith("SV-056", "criteria", {
    criteria: [{ id: "c1", text: "First, reworded" }, { id: "c3", text: "Third" }, { new: true, text: "Fourth" }],
    requirements: ["keep the URL", "no new route"], size: "risky",
    // CC-100: the values the draft started from, for every field it changes, so ccd can refuse a stale save.
    base: { criteria: [{ id: "c1", text: "First" }, { id: "c2", text: "Second" }, { id: "c3", text: "Third" }],
      requirements: ["keep the URL"], size: "standard" } });
});

it("a save with nothing changed sends nothing", () => {
  const op = vi.spyOn(app.api, "workOp");
  mount(work());
  edit();
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(op).not.toHaveBeenCalled();
  expect(screen.getByRole("button", { name: "Edit" })).toBeInTheDocument();
});

it("past investigation without Unlock: explains, sends nothing, opens the dialog; after Unlock the same body is sent once", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  developer.set({ active: false } as never);
  const dialog = vi.fn();
  window.addEventListener("cc:dev-unlock", dialog);
  mount(work());
  edit();
  type("Criterion c2", "Second, reworded");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByRole("status")).toHaveTextContent("past investigation. Only you change its scope now, with Developer Unlock. Nothing was saved.");
  expect(dialog).toHaveBeenCalled();
  expect(op).not.toHaveBeenCalled();
  developer.set({ active: true } as never);
  // The dialog (mounted by the shell in the app) settles with ok: here the shell is absent, so press the button.
  fireEvent.click(screen.getByRole("button", { name: "Developer Unlock" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
  expect(op).toHaveBeenCalledWith("SV-056", "criteria", { criteria: [{ id: "c1", text: "First" }, { id: "c2", text: "Second, reworded" }, { id: "c3", text: "Third" }],
    base: { criteria: [{ id: "c1", text: "First" }, { id: "c2", text: "Second" }, { id: "c3", text: "Third" }] } });
  window.removeEventListener("cc:dev-unlock", dialog);
});

it("a 403 from ccd explains why, keeps the edits and leaves the works store alone", async () => {
  const w = work();
  vi.spyOn(app.api, "workOp").mockRejectedValue(new ApiError(403, "Developer Unlock required: changing a ticket past investigation is Jay's"));
  mount(w);
  edit();
  type("Criterion c1", "Kept edit");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("Nothing was saved."));
  expect(screen.getByRole("textbox", { name: "Criterion c1" })).toHaveValue("Kept edit");
  expect(works.get()["SV-056"]).toBe(w);
  expect(refresh).not.toHaveBeenCalled();
});

it("a 409 shows ccd's own words and keeps the edits", async () => {
  vi.spyOn(app.api, "workOp").mockRejectedValue(new ApiError(409, "SV-056 is past investigation; only Jay edits its criteria now"));
  mount(work());
  edit();
  type("Criterion c1", "Kept");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("only Jay edits its criteria now"));
  expect(screen.getByRole("textbox", { name: "Criterion c1" })).toHaveValue("Kept");
});

it("lowering a risky size asks for Unlock first, even during investigation", () => {
  const op = vi.spyOn(app.api, "workOp");
  developer.set({ active: false } as never);
  mount(work({ status: "RESEARCHING", size: "risky", flow: { size: "risky", stage: "investigate" } } as never));
  edit();
  fireEvent.change(screen.getByRole("combobox", { name: "Size" }), { target: { value: "standard" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByRole("status")).toHaveTextContent("Lowering a risky ticket needs Developer Unlock");
  expect(op).not.toHaveBeenCalled();
});

it("during investigation a scope edit needs no Unlock", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  developer.set({ active: false } as never);
  mount(work({ status: "RESEARCHING", flow: { size: "standard", stage: "investigate" } } as never));
  edit();
  type("Criterion c1", "Early edit");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
});

it("small is offered only before investigation; the due date has a minimum of today and cannot be cleared", () => {
  const { unmount } = mount(work());
  edit();
  expect(within(screen.getByRole("combobox", { name: "Size" })).queryByRole("option", { name: "small" })).toBeNull();
  unmount();
  mount(work({ status: "INBOX", flow: { size: "standard", stage: "intake" } } as never));
  edit();
  expect(within(screen.getByRole("combobox", { name: "Size" })).getByRole("option", { name: "small" })).toBeInTheDocument();
});

// ccd's day is America/Winnipeg (pipeline.DUE_TZ), so the minimum is Winnipeg's today whatever zone the browser or CI is
// in. Only Date is faked, so waitFor and the rest keep real timers. 03:00 UTC is 21:00 the day before in Winnipeg (UTC
// says the 1st, Winnipeg the 30th); 07:00 UTC is past midnight there.
it.each([["2026-12-01T03:00:00Z", "2026-11-30"], ["2026-12-01T07:00:00Z", "2026-12-01"]])(
  "the due date's minimum is today in Winnipeg, not the browser's zone (%s)", (now, day) => {
    vi.useFakeTimers({ toFake: ["Date"], now: new Date(now) });
    try {
      mount(work());
      edit();
      expect(screen.getByLabelText("Due date")).toHaveAttribute("min", day);
    } finally { vi.useRealTimers(); }
  });

it("a past or cleared due date is not sent", () => {
  const op = vi.spyOn(app.api, "workOp");
  mount(work({ status: "INBOX", flow: { size: "standard", stage: "intake" } } as never));
  edit();
  fireEvent.change(screen.getByLabelText("Due date"), { target: { value: "2000-01-01" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByRole("status")).toHaveTextContent("cannot be in the past");
  fireEvent.change(screen.getByLabelText("Due date"), { target: { value: "" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));      // cleared: nothing to send, and it says so
  expect(op).not.toHaveBeenCalled();
});

it("after a resolved save the section shows the returned criteria and the ticket is refreshed", async () => {
  const saved = work({ criteria: [crit("c1", "First, reworded"), crit("c4", "Fresh")] } as never);
  vi.spyOn(app.api, "workOp").mockResolvedValue(saved);
  mount(work());
  edit();
  type("Criterion c1", "First, reworded");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.getByText("Fresh")).toBeInTheDocument());
  expect(refresh).toHaveBeenCalledWith("SV-056");
  expect(screen.queryByText("Third")).toBeNull();
});

it("a draft made for one ticket is never sent for another (CC-100 user check)", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  const other = { ...T, key: "CC-032" } as TicketDetail;
  const first = work();
  const second = { ...work(), key: "CC-032" } as TicketWork;
  works.set({ "SV-056": first, "CC-032": second });
  vi.spyOn(app.api, "taskWork").mockImplementation(async (k: string) => (k === "CC-032" ? second : first));
  // Without a key on the mount, the same component instance is reused, as the pane did before the fix.
  const view = render(<ScopeEditor t={T} />);
  edit();
  type("Criterion c1", "SV-056 draft");
  view.rerender(<ScopeEditor t={other} />);
  fireEvent.click(await screen.findByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("another ticket"));
  expect(op).not.toHaveBeenCalled();
  // Keyed (as the pane mounts it): the draft is dropped and the editor is closed.
  view.rerender(<ScopeEditor key="CC-032" t={other} />);
  expect(screen.queryByRole("textbox", { name: "Criterion c1" })).toBeNull();
});

const winnipegToday = () => new Date().toLocaleDateString("en-CA", { timeZone: "America/Winnipeg" });   // same zone as the product

it("an overdue due date Jay did not change does not block a save; the minimum is today in Winnipeg", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  works.set({ "SV-056": work({ status: "INBOX", flow: { size: "standard", stage: "intake" } } as never) });
  vi.spyOn(app.api, "taskWork").mockResolvedValue(works.get()["SV-056"] as TicketWork);
  render(<ScopeEditor t={{ ...T, dueAt: 1_000_000_000 } as TicketDetail} />);      // 2001: long overdue
  edit();
  expect(screen.getByLabelText("Due date")).toHaveAttribute("min", winnipegToday());
  type("Criterion c1", "Reworded");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
  expect(op.mock.calls[0][2]).not.toHaveProperty("due");
});

it("a new row with the words of a removed row is sent as a new row, never as plain text", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  mount(work());
  edit();
  fireEvent.click(screen.getByRole("button", { name: "Remove Criterion c2" }));
  fireEvent.click(screen.getByRole("button", { name: "Add criterion" }));
  type("New criterion 3", "Second");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
  expect(op.mock.calls[0][2]).toEqual({ criteria: [{ id: "c1", text: "First" }, { id: "c3", text: "Third" }, { new: true, text: "Second" }],
    base: { criteria: [{ id: "c1", text: "First" }, { id: "c2", text: "Second" }, { id: "c3", text: "Third" }] } });
});

it("a refresh while editing does not turn an untouched field into a change, and a changed field that moved underneath is refused", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  mount(work());
  edit();
  // Someone else changes the criteria and the size while this draft is open.
  act(() => works.set({ "SV-056": work({ size: "risky", criteria: [crit("c1", "First, by someone else"), crit("c2", "Second"), crit("c3", "Third")] } as never) }));
  fireEvent.click(screen.getByRole("button", { name: "Add requirement" }));
  fireEvent.change(screen.getByRole("textbox", { name: "Requirement 2" }), { target: { value: "mine" } });
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
  expect(op.mock.calls[0][2]).toEqual({ requirements: ["keep the URL", "mine"], base: { requirements: ["keep the URL"] } });      // only what Jay touched
  cleanup();
  op.mockClear();
  mount(work());
  edit();
  act(() => works.set({ "SV-056": work({ criteria: [crit("c1", "First, by someone else"), crit("c2", "Second"), crit("c3", "Third")] } as never) }));
  type("Criterion c2", "Mine");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByRole("status")).toHaveTextContent("changed while you were editing");
  expect(op).not.toHaveBeenCalled();
});

describe("a save waiting for Unlock", () => {
  function Host() {
    const [open, setOpen] = React.useState(false);
    React.useEffect(() => {
      const on = () => setOpen(true);
      window.addEventListener("cc:dev-unlock", on);
      return () => window.removeEventListener("cc:dev-unlock", on);
    }, []);
    return open ? <UnlockDialog onClose={() => setOpen(false)} /> : null;
  }
  const unlockWith = async () => {
    vi.spyOn(app.api, "developerStatus").mockResolvedValue({ active: false, expiresIn: null, tokenFile: null } as never);
    vi.spyOn(app.api, "unlock").mockResolvedValue({ ok: true, session: "s".repeat(43), expiresIn: 3600 } as never);
    await screen.findByLabelText("Developer token");
    fireEvent.change(screen.getByLabelText("Developer token"), { target: { value: "k".repeat(43) } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock and continue" }));
  };
  const queue = () => {
    developer.set({ active: false } as never);
    const view = render(<><Host /><ScopeEditor key="SV-056" t={T} /></>);
    edit();
    type("Criterion c2", "Reworded");
    return view;
  };

  it("pressing Save twice then unlocking sends the draft once", async () => {
    const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
    mount(work()); cleanup();
    vi.spyOn(app.api, "task").mockResolvedValue(T);          // the re-read after Unlock sees nothing new
    works.set({ "SV-056": work() });
    queue();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await act(async () => {});
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await unlockWith();
    await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
    await act(async () => {});
    expect(op).toHaveBeenCalledTimes(1);
  });

  it("a discarded draft is not saved when Jay unlocks afterwards", async () => {
    const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
    works.set({ "SV-056": work() });
    queue();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    fireEvent.click(within(screen.getByRole("region", { name: "Acceptance criteria" })).getByRole("button", { name: "Cancel" }));
    await unlockWith();
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(op).not.toHaveBeenCalled();
  });

  it("a draft whose ticket was left is not saved when Jay unlocks afterwards", async () => {
    const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
    works.set({ "SV-056": work(), "CC-032": { ...work(), key: "CC-032" } as TicketWork });
    vi.spyOn(app.api, "taskWork").mockResolvedValue(work());
    const view = queue();
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    view.rerender(<><Host /><ScopeEditor key="CC-032" t={{ ...T, key: "CC-032" } as TicketDetail} /></>);
    await unlockWith();
    await act(async () => { await new Promise((r) => setTimeout(r, 20)); });
    expect(op).not.toHaveBeenCalled();
  });

  it("after Unlock the save re-reads the ticket: a due date changed meanwhile is not overwritten", async () => {
    const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
    works.set({ "SV-056": work() });
    const fresh = vi.spyOn(app.api, "task").mockResolvedValue({ ...T, dueAt: 1_950_000_000 } as TicketDetail);   // the CLI moved it
    vi.spyOn(app.api, "taskWork").mockResolvedValue(work());
    queue();
    fireEvent.change(screen.getByLabelText("Due date"), { target: { value: "2999-01-01" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));       // the page's cache still shows the old date
    await unlockWith();
    await waitFor(() => expect(fresh).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent("changed while you were editing"));
    expect(op).not.toHaveBeenCalled();
  });
});

it("a due date changed elsewhere while the draft is open is not overwritten, also after Unlock", async () => {
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  const withDue = (dueAt: number) => app.store.patch({ details: { ...app.store.get().details, "SV-056": { ...T, dueAt } as TicketDetail } });
  withDue(1_900_000_000);
  works.set({ "SV-056": work({ status: "INBOX", flow: { size: "standard", stage: "intake" } } as never) });
  render(<ScopeEditor t={{ ...T, dueAt: 1_900_000_000 } as TicketDetail} />);
  edit();
  fireEvent.change(screen.getByLabelText("Due date"), { target: { value: "2999-01-01" } });
  withDue(1_950_000_000);                                  // the CLI moved it meanwhile
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(screen.getByRole("status")).toHaveTextContent("changed while you were editing");
  expect(op).not.toHaveBeenCalled();
});

it("a save ccd refuses as stale shows its line, keeps the draft, and Reload starts again from the stored values (CC-100)", async () => {
  const line = "SV-056: the criteria changed since your draft; nothing was saved";
  const op = vi.spyOn(app.api, "workOp").mockRejectedValue(new ApiError(409, line));
  mount(work());
  edit();
  type("Criterion c1", "My wording");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(line));
  expect(screen.getByRole("status").textContent).toBe(line);                 // ccd's one line, not doubled
  expect((screen.getByRole("textbox", { name: "Criterion c1" }) as HTMLInputElement).value).toBe("My wording");
  const stored = work({ criteria: [crit("c1", "First, by someone else"), crit("c2", "Second"), crit("c3", "Third")] } as never);
  vi.spyOn(app.api, "taskWork").mockResolvedValue(stored);
  vi.spyOn(app.api, "task").mockResolvedValue(T);
  fireEvent.click(screen.getByRole("button", { name: "Reload stored values" }));
  await waitFor(() => expect((screen.getByRole("textbox", { name: "Criterion c1" }) as HTMLInputElement).value).toBe("First, by someone else"));
  expect(screen.queryByRole("button", { name: "Reload stored values" })).toBeNull();
  // c5: focus stays inside the editor (the first field), so Esc still closes it.
  expect(screen.getByRole("textbox", { name: "Criterion c1" })).toHaveFocus();
  fireEvent.keyDown(document.activeElement as Element, { key: "Escape" });
  expect(screen.queryByRole("textbox", { name: "Criterion c1" })).toBeNull();      // Esc from there closes the editor
  edit();
  // The next save is measured against the reloaded values.
  op.mockResolvedValue(stored);
  type("Criterion c2", "Mine now");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(2));
  expect((op.mock.calls[1][2] as { base: { criteria: { text: string }[] } }).base.criteria[0].text).toBe("First, by someone else");
});

it("a resume after Unlock sends the draft's own base, not a re-read one (CC-100)", async () => {
  developer.set({ active: false } as never);
  const op = vi.spyOn(app.api, "workOp").mockResolvedValue(work());
  mount(work());
  edit();
  type("Criterion c2", "Reworded");
  fireEvent.click(screen.getByRole("button", { name: "Save" }));
  expect(op).not.toHaveBeenCalled();
  // Something unrelated moves in the live copy (the draft does not touch size); the base must stay what the draft opened on.
  act(() => works.set({ "SV-056": work({ size: "risky" } as never) }));
  developer.set({ active: true } as never);
  fireEvent.click(screen.getByRole("button", { name: "Developer Unlock" }));
  await waitFor(() => expect(op).toHaveBeenCalledTimes(1));
  expect((op.mock.calls[0][2] as { base: unknown }).base).toEqual({
    criteria: [{ id: "c1", text: "First" }, { id: "c2", text: "Second" }, { id: "c3", text: "Third" }] });
});

// CC-100: a late "Reload stored values" answer belongs to the draft and the press that asked for it.
describe("a pending Reload", () => {
  const stored = () => work({ criteria: [crit("c1", "Stored now"), crit("c2", "Second"), crit("c3", "Third")] } as never);
  function pending() {
    vi.spyOn(app.api, "workOp").mockRejectedValue(new ApiError(409, "SV-056: the criteria changed since your draft; nothing was saved"));
    mount(work());
    edit();
    type("Criterion c1", "My wording");
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    return screen.findByRole("button", { name: "Reload stored values" }).then((btn) => {
      const answers: Array<() => void> = [];
      vi.spyOn(app.api, "task").mockImplementation(() => new Promise((res) => { answers.push(() => res(T)); }));
      vi.spyOn(app.api, "taskWork").mockImplementation(() => Promise.resolve(stored()));
      return { btn, answer: async (i = 0) => { await act(async () => { answers[i](); }); } };
    });
  }
  const closed = () => expect(screen.queryByRole("textbox", { name: "Criterion c1" })).toBeNull();

  it("after Cancel, a late answer does not reopen the editor", async () => {
    const { btn, answer } = await pending();
    fireEvent.click(btn);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await answer();
    closed();
    expect(screen.getByRole("button", { name: "Edit" })).toHaveFocus();
  });

  it("after Esc, a late answer does not reopen the editor", async () => {
    const { btn, answer } = await pending();
    fireEvent.click(btn);
    fireEvent.keyDown(screen.getByRole("textbox", { name: "Criterion c1" }), { key: "Escape" });
    await answer();
    closed();
  });

  it("a second Reload makes the first answer a no-op, even when it arrives last", async () => {
    const { btn, answer } = await pending();
    fireEvent.click(btn);
    fireEvent.click(btn);
    await answer(1);                                              // the newer press answers first and wins
    const box = screen.getByRole("textbox", { name: "Criterion c1" }) as HTMLInputElement;
    expect(box.value).toBe("Stored now");
    type("Criterion c1", "Typed after the reload");
    await answer(0);                                              // the older one must not replace this draft
    expect((screen.getByRole("textbox", { name: "Criterion c1" }) as HTMLInputElement).value).toBe("Typed after the reload");
  });

  it("a new draft opened meanwhile is not replaced, and focus stays where Jay put it", async () => {
    const { btn, answer } = await pending();
    fireEvent.click(btn);
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    edit();                                                       // a newer draft
    type("Criterion c2", "Newer draft");
    (screen.getByRole("textbox", { name: "Criterion c2" }) as HTMLInputElement).focus();
    await answer();
    expect((screen.getByRole("textbox", { name: "Criterion c2" }) as HTMLInputElement).value).toBe("Newer draft");
    expect(screen.getByRole("textbox", { name: "Criterion c2" })).toHaveFocus();
  });
});
