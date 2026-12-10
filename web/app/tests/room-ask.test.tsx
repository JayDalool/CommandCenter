/** The Task Room sends the ticket, while ccd resolves the lead and builds the CC-107 message. */
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";

vi.mock("../src/workspace/Terminal", () => ({ TerminalView: () => <div data-testid="term" /> }));

import { PaneBody } from "../src/workspace/Room";
import { app } from "../src/store/app";
import { setDevSession } from "../src/api/developer";
import { UnlockDialog, unlockDialogGone } from "../src/components/DevMode";
import React from "react";
import type { WorkspaceProject } from "../src/api/types";
import type { Room } from "../src/workspace/rooms";
import { jsonResponse, state } from "./helpers";

const room: Room = { id: "t:CC-107", kind: "task", project: "commandcenter", key: "CC-107", slots: ["claude"], out: {}, where: "wall" };
const proj: WorkspaceProject = { key: "commandcenter", name: "Command Center", prefix: "CC", root: "/srv/x",
  exists: true, branch: "main", github: null, coordinator: { id: "old-pane", name: "cc-lead", status: "idle", cwd: null } };
const open = (project = proj) => render(<PaneBody room={room} tool="claude" proj={project} active />);
const button = () => screen.getByRole("button", { name: /to start it$/ });
const fetchRequest = vi.fn<typeof fetch>();

function updateLead(paneId: string) {
  const s = state();
  s.agents = [];
  s.coordinators = { commandcenter: { name: "command-center", paneId, status: "idle", canonical: true } };
  app.store.patch({ state: s });
}

beforeEach(() => {
  setDevSession("s".repeat(43), 3600);
  fetchRequest.mockReset().mockImplementation(async () => jsonResponse({ ok: true }));
  vi.stubGlobal("fetch", fetchRequest);
  updateLead("old-pane");
});
afterEach(() => { cleanup(); unlockDialogGone(); setDevSession(null); vi.unstubAllGlobals(); });

it("sends only project and ticket after the lead's pane changes", async () => {
  open();
  act(() => updateLead("new-pane"));
  fireEvent.click(button());
  expect(await screen.findByRole("button", { name: "Asked the coordinator" })).toBeDisabled();
  expect(fetchRequest).toHaveBeenCalledExactlyOnceWith("/api/task-room/ask", expect.objectContaining({
    method: "POST", body: JSON.stringify({ project: "commandcenter", ticket: "CC-107" }),
  }));
});

it.each([
  "No project lead is identified. Check the project lead in Workspace and try again.",
  "Several possible project leads are running. Select the lead in Workspace and try again.",
])("shows the refusal as sent and leaves the button enabled", async (error) => {
  fetchRequest.mockImplementationOnce(async () => jsonResponse({ ok: false, error }, 409));
  open({ ...proj, coordinator: null });
  fireEvent.click(button());
  await waitFor(() => expect(app.store.get().toast).toEqual({ tone: "bad", text: error }));
  expect(fetchRequest).toHaveBeenCalledTimes(1);
  expect(button()).toBeEnabled();
});

// Restored from CC-107's room-ask assertions (main), aimed at the fetch-based design. Mapping, for the reviewer:
//  - "the message the lead gets" (5 projects): the UI now sends {project, ticket}; the lead lookup and the whole text
//    are built in ccd (daemon.py around 3753 and 1666). Here: each project's ticket is routed once. The full text is
//    pinned on ccd for samvision (test_api.py test_moved_lead_gets_the_exact_cc107_message).
//  - "uses the canonical name, not the pane's own label": the request carries no lead name or pane label at all.
//  - "says to start in a new pane and rename, never a pane named after the key": a ccd text assertion (test_api.py).
//  - "fails closed when the lead's name is not known": the UI shows ccd's refusal and stays enabled (the it.each above);
//    the four cases map to ccd's refusals (test_api.py test_none_found_or_multiple_refuses_without_prompting).
//  - "no lead running: the old toast, nothing sent": now ccd's 409 refusal, shown as the toast above.
//  - "success toast, and a failed send leaves the button enabled": below.
// CC-107's 5-row table, restored: project key, ticket, the lead's canonical name (shown on the button) and the project's
// display name. The lead-name guarantee itself (canonical name, not the key) is pinned on ccd, test_api.py.
const ROWS: [string, string, string, string][] = [
  ["samvision", "SV-071", "samvision", "SamVision"],
  ["gauzemate", "GM-012", "gauzemate", "GauzeMate"],
  ["mfe", "MFE-9", "mfe", "MFE"],
  ["gyst", "GYST-14", "gyst", "GYST"],
  ["commandcenter", "CC-107", "command-center", "Command Center"],
];
it.each(ROWS)("%s: the button names the lead, the ticket is routed once, and the button says it was asked", async (key, ticket, lead, name) => {
  const r: Room = { id: `t:${ticket}`, kind: "task", project: key, key: ticket, slots: ["claude"], out: {}, where: "wall" };
  const p: WorkspaceProject = { ...proj, key, name, prefix: ticket.split("-")[0], coordinator: { id: "%9", name: lead, status: "idle", cwd: null } };
  render(<PaneBody room={r} tool="claude" proj={p} active />);
  expect(screen.getByRole("button", { name: `Ask ${lead} to start it` })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: /to start it$/ }));
  await screen.findByRole("button", { name: "Asked the coordinator" });
  expect(fetchRequest).toHaveBeenCalledExactlyOnceWith("/api/task-room/ask", expect.objectContaining({
    method: "POST", body: JSON.stringify({ project: key, ticket }),
  }));
});

it("the request carries no lead name and no pane label", async () => {
  open({ ...proj, coordinator: { id: "%9", name: "sv-064", status: "idle", cwd: null } });
  fireEvent.click(button());
  await waitFor(() => expect(fetchRequest).toHaveBeenCalledTimes(1));
  const body = String(fetchRequest.mock.calls[0][1]?.body ?? "");
  expect(body).not.toContain("sv-064");
  expect(body).not.toContain("lead");
  expect(JSON.parse(body)).toEqual({ project: "commandcenter", ticket: "CC-107" });
});

it("success toast names the ticket, and the button stays asked", async () => {
  open();
  fireEvent.click(button());
  await waitFor(() => expect(app.store.get().toast).toEqual({ tone: "ok", text: "Asked the coordinator to start cc-107" }));
  expect(screen.getByRole("button", { name: "Asked the coordinator" })).toBeDisabled();
});

it("sends nothing while Developer Mode is locked", () => {
  setDevSession(null);
  open();
  fireEvent.click(button());
  expect(fetchRequest).not.toHaveBeenCalled();
  expect(button()).toBeEnabled();
});

// CC-126: the label names the lead as the live store has it now, not the name from the workspace load.
it("the button names the lead as it is now, after a rename in the live store", () => {
  open({ ...proj, coordinator: { id: "old-pane", name: "old-lead-name", status: "idle", cwd: null } });
  expect(button()).toHaveTextContent("Ask command-center to start it");
  act(() => {
    const s = state();
    s.agents = [];
    s.coordinators = { commandcenter: { name: "renamed-lead", paneId: "old-pane", status: "idle", canonical: true } };
    app.store.patch({ state: s });
  });
  expect(button()).toHaveTextContent("Ask renamed-lead to start it");
});

it("keeps the empty-state text and coordinator label", () => {
  // No live lead in the store: the label falls back to the name from the workspace load (CC-126 keeps that fallback).
  const s = state();
  s.agents = [];
  s.coordinators = {};
  app.store.patch({ state: s });
  open();
  expect(screen.getByText("NO TASK SESSION")).toBeInTheDocument();
  expect(screen.getByText("No Claude task session for CC-107 is running (it would be named cc-107). Command Center never starts one itself.")).toBeInTheDocument();
  expect(screen.getByRole("button", { name: "Ask cc-lead to start it" })).toBeEnabled();
});

it("offers no ask button when several sessions already exist", () => {
  const s = state();
  const a = { ...s.agents[0], agent: "claude", live: true, agent_name: "cc-107", label: "cc-107" };
  s.agents = [{ ...a, id: "%1" }, { ...a, id: "%2" }];
  app.store.patch({ state: s });
  open();
  expect(screen.getByText("SEVERAL SESSIONS")).toBeInTheDocument();
  expect(screen.queryByRole("button", { name: /to start it/ })).toBeNull();
});

describe("Developer Mode, on this design (the ccd call carries only project and ticket)", () => {
  // The dialog is mounted as the shell mounts it: its own `cc:dev-unlock` listener opens it, and the unlock runs the
  // pressed action from the dialog, with no second press (the CC-107 test, ported to the fetch-based ask).
  function Host() {
    const [open, setOpen] = React.useState(false);
    React.useEffect(() => {
      const on = () => setOpen(true);
      window.addEventListener("cc:dev-unlock", on);
      return () => window.removeEventListener("cc:dev-unlock", on);
    }, []);
    return open ? <UnlockDialog onClose={() => setOpen(false)} /> : null;
  }
  it("locked: the press waits for unlock in the dialog, then sends once", async () => {
    setDevSession(null);
    vi.spyOn(app.api, "developerStatus").mockResolvedValue({ active: false, expiresIn: null, tokenFile: null } as never);
    vi.spyOn(app.api, "unlock").mockResolvedValue({ ok: true, session: "s".repeat(43), expiresIn: 3600 } as never);
    render(<><Host /><PaneBody room={room} tool="claude" proj={proj} active /></>);
    fireEvent.click(button());
    expect(fetchRequest).not.toHaveBeenCalled();
    fireEvent.change(await screen.findByLabelText("Developer token"), { target: { value: "k".repeat(43) } });
    fireEvent.click(screen.getByRole("button", { name: "Unlock and continue" }));  // the dialog runs the pressed action
    await waitFor(() => expect(fetchRequest).toHaveBeenCalledTimes(1));
    expect(fetchRequest).toHaveBeenCalledWith("/api/task-room/ask", expect.objectContaining({
      method: "POST", body: JSON.stringify({ project: "commandcenter", ticket: "CC-107" }),
    }));
  });
});
