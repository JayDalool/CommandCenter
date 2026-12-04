/** The Task Room sends the ticket, while ccd resolves the lead and builds the CC-107 message. */
import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { vi } from "vitest";

vi.mock("../src/workspace/Terminal", () => ({ TerminalView: () => <div data-testid="term" /> }));

import { PaneBody } from "../src/workspace/Room";
import { app } from "../src/store/app";
import { setDevSession } from "../src/api/developer";
import { unlockDialogGone } from "../src/components/DevMode";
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

it("sends nothing while Developer Mode is locked", () => {
  setDevSession(null);
  open();
  fireEvent.click(button());
  expect(fetchRequest).not.toHaveBeenCalled();
  expect(button()).toBeEnabled();
});

it("keeps the empty-state text and coordinator label", () => {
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
